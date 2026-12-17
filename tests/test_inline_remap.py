import json
import unittest

import test_dispositions as fixtures
from test_codex_review_gate import gate


class InlineRemapTests(unittest.TestCase):
    def setUp(self):
        self.fixture = f = fixtures.DispositionTests()
        f.setUp()
        f.comments = f.comments[:1]
        f.inline = f.inline[:1]
        f.reviews = f.reviews[:1]
        f.resolved = {11: True}
        self.head = f.pr["head"]["sha"]
        self.patch = "v1:" + "f" * 40
        f.api.pr_patch_id = lambda *_: self.patch
        f.api.force_push_ancestors = lambda *_: list(self.saved)
        self.saved = {}
        f.api.pages = lambda path, key=None: self.saved_pages(path) if path.startswith("commits/") else f.pages(path)
        f.decision("inline:11")
        for comment in f.inline:
            comment.update(commit_id=self.head, original_commit_id="b" * 40, path="sample.swift",
                           line=244, original_line=230, side="RIGHT", subject_type="line",
                           diff_hunk="@@ -229,2 +230,2 @@\n+sample")
        self.original = self.replay("c" * 40)

    def saved_pages(self, path):
        head = path.split("/")[1]
        if head not in self.saved:
            return []
        return [{"id": 500, "name": gate.EVIDENCE_CHECK, "head_sha": head,
                 "app": {"id": gate.ACTIONS_APP_ID}, "status": "completed", "conclusion": "success",
                 "external_id": f"codex-gate-v1:owner/repo:1:{head}",
                 "output": {"text": json.dumps(self.saved[head])}}]

    def replay(self, destination):
        f = self.fixture
        state, first, second = f.verdict()
        self.assertEqual((first[0], second[0]), ("pending", "success"))
        self.saved = {f.pr["head"]["sha"]: state}
        f.pr["head"]["sha"] = destination
        f.metadata["code_review"] = dict(commit_sha=destination, status="running",
                                         has_any_findings=None, has_unresolved_findings=None)
        f.refresh_summary(status="Running", completion=120)
        f.comments[0]["updated_at"] = fixtures.iso(125)
        for comment in f.inline:
            comment["commit_id"] = destination
        return state

    def test_remapped_thread_carries_live_hashes_to_next_replay(self):
        snap = self.fixture.api.snapshot(1)
        self.assertTrue(snap["carried"]["dispositions_preserved"])
        self.assertNotEqual(snap["inventory_digest"], self.original["inventory_digest"])
        state = self.replay("e" * 40)
        self.assertEqual(state["inventory_digest"], snap["inventory_digest"])
        proof = state["proof"]
        self.assertEqual(proof["replies"][0]["digest"], snap["dispositions"]["inline:11"]["digest"])
        self.assertEqual(proof["digest"], gate.digest(proof["replies"]))
        self.assertEqual(self.fixture.verdict()[2][0], "success")

    def test_changed_or_partial_remaps_do_not_carry(self):
        f = self.fixture
        for index, field, value in (
            (0, "commit_id", self.head), (1, "commit_id", self.head),
            (0, "original_commit_id", "f" * 40), (1, "commit_id", "f" * 40),
            (0, "body", "New finding"), (1, "body", f.inline[1]["body"] + " Extra."),
            (0, "line", 245), (1, "path", "different.swift"), (0, "diff_hunk", "other"),
        ):
            with self.subTest(index=index, field=field), fixtures.mock.patch.dict(f.inline[index], {field: value}):
                self.assertEqual(f.verdict()[2][0], "pending")

    def test_invalid_decision_or_mismatched_evidence_blocks_remap(self):
        f = self.fixture
        for target, changes in (
            (f.resolved, {11: False}),
            (f.edit_metadata, {"Decision_101": {"lastEditedAt": fixtures.iso(130)}}),
            (f.permission, {"permission": "read"}),
            (self.original, {"inventory_digest": None}),
            (self.original, {"patch_id": "v1:" + "0" * 40}),
            (self.original["proof"]["replies"][0], {"digest": "0" * 64}),
            (self.original["disposition_floors"], {"inline:11": 102}),
        ):
            with self.subTest(changes=changes), fixtures.mock.patch.dict(target, changes):
                self.assertEqual(f.verdict()[2][0], "pending")
