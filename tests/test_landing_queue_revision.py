"""Queue policy, explicit admission, and manual landing routes."""

import json
from pathlib import Path
import unittest

from tests._isolation import isolate_module
from tests._landing_adapter_fixture import LandingAdapterFixture

setUpModule = isolate_module


class QueuePolicy(LandingAdapterFixture, unittest.TestCase):
    def preference(self, mode):
        Path(self.env["AGENT_ORCHESTRATION_ASSETS"]).write_text(
            f"preferences: {{landing: {{merge_queue: {mode}}}}}\n")

    def test_due_retro_advised_for_manual_and_receipt_queue(self):
        self.set_base_policy(self.base_policy() + "- Merge-queue: on\n")
        self.adopt_policy_tip()
        self.assertNotIn("retro due", self.land())
        with self.ledger.open("a") as ledger:
            ledger.write(json.dumps({"event": "friction", "repo": "example", "severity": "P1",
                                     "category": "navigation", "ref": "work"}) + "\n")
        manual = self.land()
        prepared = self.prepare()
        queued = self.execute("merge")
        for output, ending in ((manual, "action: use the queue commands above"),
                               (prepared, "action: pass the receipt"), (queued, "action: queued")):
            with self.subTest(ending=ending):
                self.assertIn("advisory: retro due for example", output)
                self.assertTrue(output.splitlines()[-1].startswith(ending), output)
        self.receipt.write_text("{}")
        held = self.execute("merge", rc=3)
        self.assertNotIn("retro due", held)
        self.assertIn("hold landing", held)

    def test_required_cannot_override_direct_policy_or_failed_check(self):
        self.preference("required")
        tip = self.set_base_policy(self.base_policy() + '- Merge-queue: off\n'
                                   '- Merged-result check: ["python3", "-c", "raise SystemExit(1)"]\n')
        self.git("update-ref", "refs/remotes/origin/main", tip)
        for command in (self.prepare, self.land):
            with self.subTest(command=command.__name__):
                out = command(rc=3)
                self.assertIn("target moved", out)
                self.assertIn("merged-result:", out)
        self.assertFalse(self.receipt.exists())
        self.assertEqual(self.operations(), ["read"])

    def test_queue_policy_precedence_matrix(self):
        base = self.base_policy()
        for policy in ("off", "on", None):
            self.set_base_policy(base + (f"- Merge-queue: {policy}\n" if policy else ""))
            self.set_forge(merge_queue=True)
            for mode in ("required", "off", "auto"):
                with self.subTest(policy=policy, mode=mode):
                    self.preference(mode)
                    enabled = policy == "on" or (policy is None and mode != "off")
                    out = self.prepare(rc=0 if enabled else 3)
                    if enabled:
                        self.assertIs(json.loads(self.receipt.read_text())["queue"], True)
                    else:
                        self.assertIn("target moved", out)

    def test_required_needs_queue_evidence(self):
        self.preference("required")
        self.set_base_policy(self.base_policy())
        self.assertIn("--adapter", self.prepare(rc=3))
        self.assertFalse(self.receipt.exists())

    def test_detected_queue_still_runs_mandatory_check(self):
        self.set_base_policy(self.base_policy() + '- Merged-result check: ["python3", "-c", "raise SystemExit(1)"]\n')
        self.set_forge(merge_queue=True)
        self.assertIn("target moved", self.prepare(rc=3))

    def test_explicit_queue_then_merge_with_queue_policy_off(self):
        self.set_base_policy(self.base_policy() + "- Merge-queue: off\n")
        self.adopt_policy_tip()
        self.assertIn("--operation queue or merge", self.prepare())
        saved = self.receipt.read_bytes()
        self.assertIn("action: queued", self.execute("queue"))
        self.assertEqual(self.receipt.read_bytes(), saved)
        self.assertIn("action: merged", self.execute("merge"))
        self.assertEqual([op for op in self.operations() if op != "read"], ["queue", "merge"])

    def test_explicit_queue_then_merge_is_read_only(self):
        self.set_base_policy(self.base_policy() + "- Merge-queue: on\n")
        self.adopt_policy_tip()
        self.prepare()
        self.execute("queue")
        saved = self.receipt.read_bytes()
        out = self.execute("merge")
        self.assertIn("queued", out)
        self.assertIn("orch.py land-check --status", out)
        self.set_base_policy(self.base_policy())
        self.assertIn("orch.py land-check --status", self.execute("merge"))
        self.assertEqual(self.receipt.read_bytes(), saved)
        self.assertEqual([op for op in self.operations() if op != "read"], ["queue"])

    def github_manual(self):
        repo = "github.com/team/example"
        self.git("remote", "set-url", "origin", f"https://{repo}.git")
        self.ref = repo + "#7"
        self.target.update(repo=repo, target=self.ref)
        self.set_forge()
        self.set_base_policy(self.base_policy() + "- Merge-queue: on\n- Land: trusted-land --verify-receipt\n")
        self.adopt_policy_tip()
        return self.cli("land-check", "--repo", str(self.checkout), "--ref", self.ref, "--risk", "high")

    def test_manual_github_respects_land(self):
        decision = self.github_manual()
        self.policy.write_text(self.base_policy().replace("trusted-land", "candidate-land"))
        explicit = self.land()
        receipt = self.cli("land-check", "--repo", str(self.checkout), "--ref", self.ref, "--risk", "high",
                           "--target", self.ref, "--forge-state", str(self.forge), "--write-receipt", str(self.receipt))
        for out in (decision, receipt, explicit):
            with self.subTest(out=out):
                self.assertIn("trusted-land --verify-receipt", out)
                self.assertNotIn("enqueuePullRequest", out)

    def test_manual_github_status_is_json(self):
        out = self.github_manual()
        self.assertNotIn("--web", out)
        self.assertIn("mergeQueueEntry", out)
        self.assertIn("gh api", out)
        self.assertIn("mergeCommit", out)
