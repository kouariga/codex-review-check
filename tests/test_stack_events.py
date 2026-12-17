import copy
import unittest

from test_codex_review_gate import FakeGitHub, gate, sample
from test_required_gate import HEAD, saved_check

REPLAY = "b" * 40
PATCH = "v1:" + "1" * 40
INTERMEDIATE = "v1:" + "2" * 40
PARENT = {"ref": "feature", "sha": "c" * 40}


class StackEvents(unittest.TestCase):
    def setUp(self):
        clean = sample(completed=True, base=PARENT, patch_id=PATCH, inventory_digest=gate.digest([]))
        self.state = gate.initialize(clean, 0)
        gate.observe(self.state, clean, 0)
        self.assertEqual(gate.observe(self.state, clean, 30)[0], "success")
        self.checks = [saved_check(conclusion="success", state=self.state)]
        self.api = gate.GitHub("unused", "owner/repo")
        self.api.force_push_ancestors = lambda *_: [HEAD]
        self.api.pages = lambda *_: self.checks

    def feedback(self, floor):
        data = dict(version=1, head=HEAD, base=PARENT, patch_id=PATCH,
                    disposition_floors={"inline:11": floor})
        self.checks.append(dict(saved_check(gate.FEEDBACK_CHECK, "neutral", 2, data),
                                status="completed", external_id=f"codex-feedback-v1:owner/repo:1:{HEAD}"))

    def retarget(self, live_head):
        api = FakeGitHub([], copy.deepcopy(self.checks[0]))
        api.pr_patch_id = lambda *_: INTERMEDIATE
        api.pages = lambda *_: self.checks
        call = api.repo_call

        def request(path, data=None, method=None):
            result = call(path, data, method)
            if path == "pulls/1":
                result["head"]["sha"] = live_head
            return result

        api.repo_call = request
        self.assertFalse(gate.run(api, 1, expected_head=HEAD))
        if api.writes:
            self.checks.append(api.check)

    def replay(self, patch=PATCH):
        carried = self.api.carried_evidence(1, REPLAY, patch, None, [])
        snap = sample(head=REPLAY, patch_id=patch, inventory_digest=gate.digest([]), carried=carried)
        state = gate.initialize(snap, 60)
        self.assertEqual(gate.observe(state, snap, 60)[0], "pending")
        return state, gate.observe(state, snap, 90)[0]

    def test_retarget_before_replay_or_delivered_after_push(self):
        for live_head in (HEAD, REPLAY):
            with self.subTest(live_head=live_head):
                self.checks = self.checks[:1]
                if live_head == REPLAY:
                    self.assertEqual(self.replay()[1], "success")
                self.retarget(live_head)
                state, result = self.replay()
                self.assertEqual(result, "success")
                self.assertEqual(state["proof"]["carried_from"], HEAD)
                self.assertEqual(self.replay(INTERMEDIATE)[1], "pending")

    def test_prior_feedback_is_retained_on_retarget(self):
        self.feedback(202)
        self.retarget(HEAD)
        self.assertEqual(self.replay()[0]["disposition_floors"]["inline:11"], 202)

    def test_malformed_feedback_blocks_retarget(self):
        self.feedback(True)
        with self.assertRaises(ValueError):
            self.retarget(HEAD)
        self.assertEqual(self.replay()[1], "pending")

    def test_missing_proof_digest_cannot_carry(self):
        for value in (None, "", 42):
            self.state["proof"]["digest"] = value
            self.checks = [saved_check(conclusion="success", state=self.state)]
            self.assertEqual(self.replay()[1], "pending")

    def test_revoked_approval_cannot_be_used_as_a_pending_review(self):
        newer = dict(version=1, head=HEAD, patch_id=PATCH)
        self.checks.append(saved_check(conclusion="failure", identifier=5, state=newer))
        self.assertIsNone(self.api.carried_evidence(1, REPLAY, PATCH, None, []))

    def test_later_failure_or_missing_digest_never_restores_older_success(self):
        for change, conclusion in (({}, "failure"), ({"inventory_digest": None}, "success"),
                                   ({"patch_id": None}, "success"), ({"proof": {}}, "success")):
            with self.subTest(change=change, conclusion=conclusion):
                self.checks[1:] = [saved_check(conclusion=conclusion, identifier=5, state=self.state | change)]
                self.assertEqual(self.replay()[1], "pending")
