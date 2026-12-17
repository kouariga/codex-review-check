import copy
import json
import unittest
from unittest import mock

from test_codex_review_gate import FakeGitHub, gate, sample
from test_dispositions import DispositionTests, iso


DIFF_BASE = """diff --git a/src/app.py b/src/app.py
index 1111111..2222222 100644
--- a/src/app.py
+++ b/src/app.py
@@ -1,3 +1,4 @@
 def greet():
+    # added greeting
     return "hello"
"""

DIFF_REBASED = """diff --git a/src/app.py b/src/app.py
index 9999999..aaaaaaa 100644
--- a/src/app.py
+++ b/src/app.py
@@ -42,3 +42,4 @@
 def greet():
+    # added greeting
     return "hello"
"""

DIFF_MODIFIED = """diff --git a/src/app.py b/src/app.py
index 9999999..bbbbbbb 100644
--- a/src/app.py
+++ b/src/app.py
@@ -42,3 +42,4 @@
 def greet():
+    # modified during conflict resolution
     return "hello"
"""


class PatchIdTests(unittest.TestCase):
    def test_compute_patch_id_matches_across_rebased_offsets_and_rejects_edits_and_whitespace(self):
        first = gate.compute_patch_id(DIFF_BASE)
        rebased = gate.compute_patch_id(DIFF_REBASED)
        modified = gate.compute_patch_id(DIFF_MODIFIED)
        ws_changed = gate.compute_patch_id(DIFF_REBASED.replace('return "hello"', 'return "h ello"'))
        indent_changed = gate.compute_patch_id(DIFF_REBASED.replace('+    # added greeting', '+        # added greeting'))
        self.assertIsNotNone(first)
        self.assertEqual(first, rebased)
        self.assertNotEqual(first, modified)
        self.assertNotEqual(first, ws_changed)
        self.assertNotEqual(first, indent_changed)
        self.assertIsNone(gate.compute_patch_id(""))
        self.assertIsNone(gate.compute_patch_id("   \n"))

    def test_pr_patch_id_handles_binary_blobs_and_truncation_fail_closed(self):
        api = gate.GitHub("unused", "owner/repo")
        base_sha, head_sha = "1" * 40, "2" * 40
        api.repo_call = mock.Mock(return_value={
            "files": [{"filename": "src/app.py", "status": "modified", "patch": "@@ ..."}]
        })
        api.call_text = mock.Mock(return_value=DIFF_BASE)
        text_pid = api.pr_patch_id(base_sha, head_sha)
        self.assertTrue(text_pid.startswith("v1:"))

        # Binary file blob SHA changes must alter patch_id.
        api.repo_call = mock.Mock(return_value={
            "files": [
                {"filename": "src/app.py", "status": "modified", "patch": "@@ ..."},
                {"filename": "assets/logo.png", "status": "modified", "sha": "a" * 40},
            ]
        })
        bin_a = api.pr_patch_id(base_sha, head_sha)
        api.repo_call = mock.Mock(return_value={
            "files": [
                {"filename": "src/app.py", "status": "modified", "patch": "@@ ..."},
                {"filename": "assets/logo.png", "status": "modified", "sha": "b" * 40},
            ]
        })
        bin_b = api.pr_patch_id(base_sha, head_sha)
        self.assertIsNotNone(bin_a)
        self.assertIsNotNone(bin_b)
        self.assertNotEqual(bin_a, bin_b)

        # Missing blob SHA on binary/patchless file fails closed.
        api.repo_call = mock.Mock(return_value={
            "files": [{"filename": "assets/logo.png", "status": "modified"}]
        })
        self.assertIsNone(api.pr_patch_id(base_sha, head_sha))

        # 300-file compare ceiling fails closed.
        api.repo_call = mock.Mock(return_value={
            "files": [{"filename": f"f{i}.py", "status": "modified", "patch": "@@"} for i in range(300)]
        })
        self.assertIsNone(api.pr_patch_id(base_sha, head_sha))


class RebaseCarryForwardTests(unittest.TestCase):
    def test_pure_stack_retarget_with_matching_patch_id_keeps_acceptance(self):
        pid = "v1:" + "f" * 40
        clean = sample(completed=True, base={"ref": "feat-1", "sha": "1" * 40}) | {"patch_id": pid}
        state = gate.initialize(clean, 0)
        self.assertEqual(gate.observe(state, clean, 30)[0], "pending")
        retargeted = clean | {"base": {"ref": "main", "sha": "2" * 40}}
        self.assertEqual(gate.observe(state, retargeted, 60)[0], "success")

        # Without matching patch_id, retargeting to another branch fails closed.
        mismatch = clean | {"base": {"ref": "main", "sha": "2" * 40}, "patch_id": "v1:" + "e" * 40}
        self.assertEqual(gate.observe(copy.deepcopy(state), mismatch, 60)[0], "stale")

    def test_clean_acceptance_carries_forward_across_pure_rebase_even_while_new_review_runs(self):
        h1, h2 = "a" * 40, "b" * 40
        pid = "v1:" + "9" * 40
        running_on_h2 = {
            "comment_id": 1,
            "reviews": {"code_review": {"commit_sha": h2, "status": "running",
                                        "has_any_findings": None, "has_unresolved_findings": None}},
            "digest": "running-h2",
            "current_head": True,
            "completed": False,
            "failed": False,
            "unresolved": False,
            "unknown_findings": True,
            "has_findings": False,
            "clean": False,
        }
        carried = {
            "source_head": h1,
            "patch_id": pid,
            "conclusion": "success",
            "proof": {"kind": "clean_codex", "digest": "clean-h1"},
            "inventory_digest": "empty-inv",
        }
        snap = sample(head=h2, completed=False, structured=running_on_h2) | {
            "patch_id": pid,
            "inventory_digest": "empty-inv",
            "carried": carried,
        }
        state = gate.initialize(snap, 0)
        self.assertEqual(gate.observe(state, snap, 0)[0], "pending")
        status, reason = gate.observe(state, snap, 30)
        self.assertEqual(status, "success")
        self.assertIn("carried forward", reason)
        self.assertEqual(state["proof"]["carried_from"], h1)
        self.assertEqual(state["proof"]["patch_id"], pid)

        # If patch_id differs (rebase conflict resolution / edit), carry-forward is refused.
        edited = snap | {"patch_id": "v1:" + "8" * 40}
        self.assertEqual(gate.observe(gate.initialize(edited, 0), edited, 30)[0], "pending")

        # If new review on H2 completes with findings, carry-forward is refused.
        with_findings = copy.deepcopy(running_on_h2) | {
            "completed": True, "unknown_findings": False, "has_findings": True, "unresolved": True,
        }
        snap_findings = snap | {"structured": with_findings, "completed": True}
        self.assertEqual(gate.observe(gate.initialize(snap_findings, 0), snap_findings, 30)[0], "pending")

        # If new finding enters inventory (inventory_digest changed), carry-forward is refused.
        snap_inv = snap | {"inventory_digest": "changed-inv"}
        self.assertEqual(gate.observe(gate.initialize(snap_inv, 0), snap_inv, 30)[0], "pending")

    def test_verified_dispositions_carry_forward_end_to_end_across_pure_rebase(self):
        h1, h2 = "a" * 40, "b" * 40
        pid = "v1:" + "7" * 40
        fixture = DispositionTests()
        fixture.setUp()
        fixture.decisions()

        # First accept H1 and capture its saved codex-review-evidence check run.
        fixture.api.pr_patch_id = mock.Mock(return_value=pid)
        fixture.api.force_push_ancestors = mock.Mock(return_value=[])
        snap_h1 = fixture.api.snapshot(1)
        state_h1, _, second_h1 = fixture.verdict(snap_h1)
        self.assertEqual(second_h1[0], "success")
        h1_evidence = {
            "id": 500,
            "name": gate.EVIDENCE_CHECK,
            "head_sha": h1,
            "app": {"id": gate.ACTIONS_APP_ID},
            "conclusion": "success",
            "external_id": f"codex-gate-v1:owner/repo:1:{h1}",
            "output": {"text": json.dumps(state_h1)},
        }

        # Now pure-rebase H1 -> H2 onto newer main (same patch_id); Codex summary starts running on H2.
        fixture.pr["head"]["sha"] = h2
        fixture.pr["base"] = {"ref": "main", "sha": "e" * 40}
        fixture.metadata["code_review"] = {
            "commit_sha": h2, "status": "running",
            "has_any_findings": None, "has_unresolved_findings": None,
        }
        fixture.refresh_summary(status="Running", completion=120)
        fixture.comments[0]["updated_at"] = iso(125)
        fixture.api.force_push_ancestors = mock.Mock(return_value=[h1])
        orig_pages = fixture.api.pages

        def pages_with_h1(path, key=None):
            if path == f"commits/{h1}/check-runs?filter=all":
                return [h1_evidence]
            return orig_pages(path)

        fixture.api.pages = pages_with_h1
        snap_h2 = fixture.api.snapshot(1)
        self.assertTrue(snap_h2["carried"]["dispositions_preserved"])
        state_h2, _, second_h2 = fixture.verdict(snap_h2)
        self.assertEqual(second_h2[0], "success")
        self.assertEqual(state_h2["proof"]["kind"], "verified_dispositions")
        self.assertEqual(state_h2["proof"]["carried_from"], h1)

        # Reopening any thread blocks carry-forward immediately.
        fixture.resolved[11] = False
        self.assertEqual(fixture.verdict()[2][0], "pending")
        fixture.resolved[11] = True

        # Editing a carried disposition blocks carry-forward immediately.
        fixture.edit_metadata["Decision_101"] = {"lastEditedAt": iso(130)}
        self.assertEqual(fixture.verdict()[2][0], "pending")
        fixture.edit_metadata.clear()

        # Changing patch_id (conflict edit) blocks carry-forward immediately.
        fixture.api.pr_patch_id = mock.Mock(return_value="v1:" + "6" * 40)
        self.assertEqual(fixture.verdict()[2][0], "pending")

    def test_post_rebase_dispositions_accept_when_codex_reviewed_patch_equivalent_prior_head(self):
        h1, h2 = "a" * 40, "b" * 40
        pid = "v1:" + "5" * 40
        fixture = DispositionTests()
        fixture.setUp()
        # H1 was observed (pending, not yet accepted) with patch_id=pid; Codex completed on H1.
        h1_pending_state = {"version": 1, "head": h1, "base": {"ref": "feat-1", "sha": "1" * 40},
                            "started": 0, "patch_id": pid}
        h1_evidence = {
            "id": 501,
            "name": gate.EVIDENCE_CHECK,
            "head_sha": h1,
            "app": {"id": gate.ACTIONS_APP_ID},
            "conclusion": "failure",
            "external_id": f"codex-gate-v1:owner/repo:1:{h1}",
            "output": {"text": json.dumps(h1_pending_state)},
        }
        # PR was pure-rebased to H2 on main; maintainer posts dispositions referencing H1 (or H2).
        fixture.pr["head"]["sha"] = h2
        fixture.pr["base"] = {"ref": "main", "sha": "e" * 40}
        fixture.decisions()  # these cite Head: H1 and Base: main@dddd...
        fixture.api.pr_patch_id = mock.Mock(return_value=pid)
        fixture.api.force_push_ancestors = mock.Mock(return_value=[h1])
        orig_pages = fixture.api.pages

        def pages_with_h1(path, key=None):
            if path == f"commits/{h1}/check-runs?filter=all":
                return [h1_evidence]
            return orig_pages(path)

        fixture.api.pages = pages_with_h1
        state_h2, _, second_h2 = fixture.verdict()
        self.assertEqual(second_h2[0], "success")
        self.assertEqual(state_h2["proof"]["kind"], "verified_dispositions")
        self.assertEqual(state_h2["proof"]["carried_from"], h1)

    def test_carried_verified_dispositions_respects_higher_disposition_floor(self):
        h1, h2 = "a" * 40, "b" * 40
        pid = "v1:" + "4" * 40
        fixture = DispositionTests()
        fixture.setUp()
        fixture.decisions()
        fixture.api.pr_patch_id = mock.Mock(return_value=pid)
        fixture.api.force_push_ancestors = mock.Mock(return_value=[])
        snap_h1 = fixture.api.snapshot(1)
        state_h1, _, second_h1 = fixture.verdict(snap_h1)
        self.assertEqual(second_h1[0], "success")
        h1_evidence = {
            "id": 502,
            "name": gate.EVIDENCE_CHECK,
            "head_sha": h1,
            "app": {"id": gate.ACTIONS_APP_ID},
            "conclusion": "success",
            "external_id": f"codex-gate-v1:owner/repo:1:{h1}",
            "output": {"text": json.dumps(state_h1)},
        }
        fixture.pr["head"]["sha"] = h2
        fixture.pr["base"] = {"ref": "main", "sha": "e" * 40}
        fixture.metadata["code_review"] = {
            "commit_sha": h2, "status": "running",
            "has_any_findings": None, "has_unresolved_findings": None,
        }
        fixture.refresh_summary(status="Running", completion=120)
        fixture.comments[0]["updated_at"] = iso(125)
        fixture.api.force_push_ancestors = mock.Mock(return_value=[h1])
        orig_pages = fixture.api.pages
        fixture.api.pages = lambda path, key=None: (
            [h1_evidence] if path == f"commits/{h1}/check-runs?filter=all" else orig_pages(path)
        )
        snap_h2 = fixture.api.snapshot(1)
        state = gate.initialize(snap_h2, 130)
        state["disposition_floors"] = {"inline:11": 999}
        self.assertEqual(gate.observe(state, snap_h2, 130)[0], "pending")
        self.assertEqual(gate.observe(state, snap_h2, 160)[0], "pending")

    def test_mixed_head_structured_failure_blocks_carried_acceptance(self):
        h1, h2 = "a" * 40, "b" * 40
        pid = "v1:" + "3" * 40
        mixed_failed = {
            "comment_id": 1,
            "reviews": {
                "code_review": {"commit_sha": h2, "status": "failed",
                                "has_any_findings": None, "has_unresolved_findings": None},
                "security_review": {"commit_sha": h1, "status": "completed",
                                    "has_any_findings": False, "has_unresolved_findings": False},
            },
            "digest": "mixed-failed",
            "current_head": False,
            "completed": False,
            "failed": True,
            "unresolved": False,
            "unknown_findings": True,
            "has_findings": False,
            "clean": False,
        }
        carried = {
            "source_head": h1,
            "patch_id": pid,
            "conclusion": "success",
            "proof": {"kind": "clean_codex", "digest": "clean-h1"},
            "inventory_digest": "empty-inv",
        }
        snap = sample(head=h2, completed=False, structured=mixed_failed) | {
            "patch_id": pid,
            "inventory_digest": "empty-inv",
            "carried": carried,
        }
        state = gate.initialize(snap, 0)
        self.assertEqual(gate.observe(state, snap, 0)[0], "failure")

    def test_prior_target_feedback_marker_accepted_on_patch_equivalent_retarget(self):
        import contextlib, io
        h1 = "a" * 40
        pid = "v1:" + "2" * 40
        prior_base = {"ref": "feat-1", "sha": "1" * 40}
        new_base = {"ref": "main", "sha": "2" * 40}
        clean = sample(head=h1, base=new_base, completed=True) | {"patch_id": pid}
        feedback_marker = {
            "id": 90,
            "name": gate.FEEDBACK_CHECK,
            "head_sha": h1,
            "app": {"id": gate.ACTIONS_APP_ID},
            "status": "completed",
            "conclusion": "neutral",
            "external_id": f"codex-feedback-v1:owner/repo:1:{h1}",
            "output": {"text": json.dumps({
                "version": 1, "head": h1, "base": prior_base,
                "patch_id": pid, "disposition_floors": {"inline:11": 202},
            })},
        }
        api = FakeGitHub([clean, clean])
        api.pr_patch_id = mock.Mock(return_value=pid)
        orig_pages = api.pages
        api.pages = lambda path, key=None: [feedback_marker] + orig_pages(path, key)
        orig_call = api.repo_call
        api.repo_call = lambda path, data=None, method=None: (
            orig_call(path, data, method) | {"base": new_base}
            if path == "pulls/1" else orig_call(path, data, method)
        )
        now = [0]
        with contextlib.redirect_stdout(io.StringIO()):
            ok = gate.run(api, 1, lambda: now[0], lambda s: now.__setitem__(0, now[0] + s), expected_head=h1)
        self.assertTrue(ok)
        self.assertEqual(json.loads(api.check["output"]["text"])["disposition_floors"]["inline:11"], 202)
