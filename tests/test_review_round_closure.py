"""Exercise review-round closure and land-check on committed ranges."""

import json
import shlex
from pathlib import Path
import unittest

from tests._isolation import isolate_module
from tests.test_land_receipts import ReceiptFixture

setUpModule = isolate_module


class ReviewRoundClosure(ReceiptFixture, unittest.TestCase):
    def test_round_one_follow_ups_allow_landing(self):
        self.scope()
        out = self.record("follow-ups", self.head, "--finding-class", "follow-up", result="findings")
        self.assertIn("round: 1/3", out)
        self.assertIn("file 1 follow-up issue(s)", out)
        command = shlex.split(out.split("then run ")[-1])
        self.assertEqual(command[:2], ["orch.py", "land-check"])
        self.assertIn("action: land now", self.cli(*("low" if arg == "$REVIEW_RISK" else arg for arg in command[1:])))

    def test_mixed_findings_still_hold(self):
        self.record("mixed", self.head, "--finding-class", "follow-up", "--finding-class", "security",
                    result="findings")
        self.assertIn("review findings: mixed", self.land(risk="low", rc=3))

    def test_policy_can_keep_the_pre_cap_hold(self):
        assets = Path(self.env["AGENT_ORCHESTRATION_ASSETS"])
        self.policy.write_text("- Repo-name: example\n")
        self.record("follow-ups", self.head, "--finding-class", "follow-up", result="findings")
        assets.write_text("preferences: {review: {block_followups_before_cap: true}}\n")
        self.assertIn("review findings: follow-ups", self.land(risk="low", rc=3))
        self.policy.write_text('- Repo-name: example\n- Review-options: {"block_followups_before_cap": false}\n')
        self.assertIn("action: land now", self.land(risk="low"))
        assets.unlink()
        self.policy.write_text('- Repo-name: example\n- Review-options: {"block_followups_before_cap": true}\n')
        self.assertIn("review findings: follow-ups", self.land(risk="low", rc=3))

    def test_clean_delta_resolves_two_earlier_runs_without_a_new_id_on_retry(self):
        first = self.head
        self.record("first-findings", first, "--finding-class", "regression-vs-base", result="findings")
        middle = self.advance("First fix")
        self.record("second-findings", middle, "--delta-from", first, "--finding-class", "security", result="findings")
        current = self.advance("Second fix")
        args = ("verified", current, "--delta-from", middle, "--resolves", "second-findings")
        self.assertIn("resolved findings: first-findings, second-findings", self.record(*args))
        ledger = self.ledger.read_bytes()
        self.assertIn("resolved findings: first-findings, second-findings", self.record(*args))
        self.assertEqual(self.ledger.read_bytes(), ledger)
        self.assertIn("action: land now", self.land())

    def test_nonblocking_delta_leaves_off_chain_findings_for_explicit_resolution(self):
        self.policy.write_text(self.policy.read_text().replace(
            '"cross_family_high_risk": true', '"cross_family_high_risk": true, "max_rounds": 5'))
        first = self.head
        self.record("predecessor", first, "--finding-class", "security", result="findings")
        current = self.advance("Fix findings")
        self.record("parallel", current, "--finding-class", "data-loss", result="findings")
        self.assertIn("resolved findings: predecessor", self.record(
            "delta", current, "--delta-from", first, "--finding-class", "follow-up", result="findings"))
        hold = self.land(rc=3)
        self.assertIn("review findings: parallel", hold)
        self.assertIn("orch.py review-round", hold)
        self.assertIn("--resolves parallel", hold)
        self.record("verify-parallel", current, "--finding-class", "accepted-risk", "--resolves", "parallel",
                    result="findings")
        self.assertIn("action: land now", self.land())

    def test_nonblocking_delta_does_not_auto_resolve_regression_against_base(self):
        first = self.head
        self.record("regression", first, "--finding-class", "regression-vs-base", result="findings")
        current = self.advance("Update the index")
        self.assertNotIn("resolved findings:", self.record(
            "delta", current, "--delta-from", first, "--finding-class", "follow-up", result="findings"))
        self.assertIn("regression", self.land(rc=3))
        self.record("full-with-follow-up", current, "--finding-class", "follow-up", result="findings")
        self.assertIn("--resolves regression", self.land(rc=3))
        self.assertIn("resolved findings: regression", self.record("fix-verified", current, "--delta-from", first))
        self.assertIn("action: land now", self.land())

    def test_clean_legacy_delta_covers_earlier_findings(self):
        previous = self.head
        self.record("f1", previous, "--finding-class", "security", result="findings")
        current = self.advance("Update the index")
        self.record("delta", current, "--delta-from", previous)
        rows = [json.loads(line) for line in self.ledger.read_text().splitlines()]
        receipt = next(row for row in rows if row.get("event") == "review-round" and row.get("run_id") == "delta")
        receipt.pop("resolves")
        self.ledger.write_text("".join(json.dumps(row) + "\n" for row in rows))
        self.assertIn("action: land now", self.land())
        reviews = [json.loads(line) for line in self.ledger.read_text().splitlines()]
        self.assertEqual([row for row in reviews if row.get("event") == "review-round"],
                         [row for row in rows if row.get("event") == "review-round"])
        self.record("late", previous, "--finding-class", "security", result="findings")
        self.assertIn(f"--delta-from {previous} --resolves late", self.land(rc=3))
        self.record("full-current", current)
        self.assertIn("action: land now", self.land())
        self.record("later", previous, "--finding-class", "security", result="findings")
        self.assertIn("--resolves later", self.land(rc=3))
