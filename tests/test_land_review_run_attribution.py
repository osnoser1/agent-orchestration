"""Landing supersession with implementer and reviewer run IDs."""

import json
from pathlib import Path
import unittest

from tests._isolation import isolate_module
from tests.test_land_receipts import ReceiptFixture, behaviour

setUpModule = isolate_module


class LandReviewRunAttribution(ReceiptFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.review_limit(12)

    def test_implementer_runs_cannot_supersede_predecessor_findings(self):
        self.policy.write_text("- Repo-name: example\n")
        self.git("remote", "add", "origin", "https://github.com/acme/example.git")
        self.ref = "github.com/acme/example#9"
        original = self.head
        self.record("original", original)
        current = self.advance("Update the index")
        self.record("delta", current, "--delta-from", original)
        self.record("late", original, "--finding-class", "security", result="findings")
        initial = self.ledger.read_bytes()
        hold = f"review findings: late on {self.base}..{original}"
        for location, stored_ref in (
            (("--repo-dir", str(self.checkout)), self.ref),
            (("--repo", "example"), "github.com-acme-example#9"),
        ):
            for implementer_first in (True, False):
                with self.subTest(location=location, implementer_first=implementer_first):
                    self.ledger.write_bytes(initial)
                    if not implementer_first:
                        self.record("worker", current, reviewer="pool-a:engine-z@high")
                    self.cli("log", "--outcome", "incomplete", "--role", "implementer", "--run-id", "worker",
                             "--effective", "pool-a:engine-a@high", "--provider", "pool-a", "--model", "engine-a",
                             "--effort", "high", "--complexity", "standard", "--risk", "low",
                             "--ref", self.ref, *location)
                    rows = [json.loads(line) for line in self.ledger.read_text().splitlines()]
                    self.assertEqual(rows[-1]["ref"], self.ref)
                    rows[-1]["ref"] = stored_ref
                    self.ledger.write_text("".join(json.dumps(row) + "\n" for row in rows))
                    if implementer_first:
                        self.record("worker", current, reviewer="pool-a:engine-z@high")
                    self.assertIn(hold, self.land(risk="low", rc=3))
                    self.record("independent", current, reviewer="pool-a:engine-z@high")
                    self.assertIn("action: land now", self.land(risk="low"))

    def test_alternate_name_implementer_cannot_supersede_findings(self):
        self.policy.write_text("- Repo-name: example\n")
        original = self.head
        self.record("original", original)
        current = self.advance("Update the index")
        self.record("delta", current, "--delta-from", original)
        self.record("late", original, "--finding-class", "security", result="findings")
        self.cli("log", "--outcome", "incomplete", "--role", "implementer", "--run-id", "worker",
                 "--effective", "pool-a:engine-a@high", "--provider", "pool-a", "--model", "engine-a",
                 "--effort", "high", "--complexity", "standard", "--risk", "low",
                 "--ref", self.ref, "--repo", "alternate", "--repo-dir", str(self.checkout))
        row = json.loads(self.ledger.read_text().splitlines()[-1])
        self.record("worker", current, reviewer="pool-a:engine-z@high")
        for risk in ("low", "medium", "high"):
            with self.subTest(risk=risk):
                self.assertIn(f"review findings: late on {self.base}..{original}", self.land(risk=risk, rc=3))
        self.assertEqual(row["checkout_head"], current)

    def test_select_records_checkout_and_resolved_findings_still_land(self):
        self.policy.write_text("- Repo-name: example\n")
        self.cli("log", "--event", "select", "--role", "implementer", "--repo-dir", str(self.checkout),
                 "--ref", self.ref, "--provider", "pool-a", "--model", "engine-a", "--effort", "high",
                 "--complexity", "standard", "--risk", "low")
        self.assertEqual(json.loads(self.ledger.read_text().splitlines()[-1])["checkout_head"], self.head)
        original = self.head
        self.record("findings", original, "--finding-class", "security", result="findings")
        current = self.advance("Fix finding")
        self.record("fixed", current, "--delta-from", original, "--resolves", "findings")
        self.assertIn("action: land now", self.land(risk="low"))

    def test_implementer_run_attribution_is_scoped_to_repo_ref_and_role(self):
        self.policy.write_text("- Repo-name: example\n")
        Path(self.env["AGENT_ORCHESTRATION_ASSETS"]).write_text(
            "version: 1\npreferences:\n  ledger: {repo_aliases: {former-name: example}}\n  review: {max_rounds: 12}\n"
        )
        original = self.head
        self.record("original", original)
        current = self.advance("Update the index")
        self.record("delta", current, "--delta-from", original)
        self.record("late", original, "--finding-class", "security", result="findings")
        self.record("shared", current, reviewer="pool-a:engine-z@high")
        initial = self.ledger.read_text()
        attempt = {"run_id": "shared",
                   "repo": "example", "ref": self.ref, "role": "implementer"}
        complete = {**attempt, "event": "complete", "outcome": "ok"}
        for row, holds in (
            ({**complete, "repo": "former-name"}, True),
            ({**attempt, "event": "select"}, True),
            ({**complete, "ref": "EX-999"}, False),
            ({**complete, "repo": "other"}, False),
            ({**complete, "repo": "other", "checkout_head": self.head}, True),
            ({**complete, "role": "reviewer"}, False),
        ):
            with self.subTest(row=row):
                self.ledger.write_text(initial + json.dumps(row) + "\n")
                if holds:
                    self.assertIn(f"review findings: late on {self.base}..{original}", self.land(risk="low", rc=3))
                else:
                    self.assertIn("action: land now", self.land(risk="low"))

    def test_findings_from_a_reused_implementer_run_are_recorded_and_hold_landing(self):
        self.cli("review-round", "--repo-dir", str(self.checkout), "--ref", self.ref,
                 "--self", "--run-id", "shared")
        self.record("shared", self.head, "--finding-class", "security", result="findings")
        rows = [json.loads(line) for line in self.ledger.read_text().splitlines()]
        self.assertEqual(
            [row["event"] for row in rows if row.get("run_id") == "shared"],
            ["self-review", "review-round"],
        )
        self.assertIn("review findings: shared", self.land(risk="low", rc=3))

    def test_identified_intermediate_full_review_keeps_supersession_after_second_range_diff(self):
        original = self.head
        self.record("original", original)
        current = self.advance("Update the index")
        self.record("delta", current, "--delta-from", original)
        self.record("full-source", current)
        middle_base, middle = behaviour.fixture_rebase(self.checkout, self.env, self.base, current)
        self.range = ["--base", middle_base, "--head", middle]
        self.cli("scope", "--repo", str(self.checkout), "--base", middle_base,
                 "--ref", self.ref, "--author", "pool-a:engine-a@high", "--author-role", "orchestrator")
        self.record("first-rebase", middle, "--rebase-from", f"{self.base}..{current}",
                    "--delta-from", self.git("rev-parse", "HEAD^"), base=middle_base)
        self.record("late", original, "--finding-class", "security", result="findings")
        final_base, final = behaviour.fixture_rebase(self.checkout, self.env, middle_base, middle, suffix="-again")
        self.range = ["--base", final_base, "--head", final]
        self.cli("scope", "--repo", str(self.checkout), "--base", final_base,
                 "--ref", self.ref, "--author", "pool-a:engine-a@high", "--author-role", "orchestrator")
        initial = self.ledger.read_bytes()
        hold = f"review findings: late on {self.base}..{original}"
        for reviewer, relation, self_review, expected_hold in (
            ("pool-b:engine-b@high", "cross-family", False, False),
            ("pool-a:engine-z@high", "same-family", False, False),
            ("pool-a:engine-z@high", None, False, True),
            (None, None, False, True),
            ("pool-a:engine-z@high", "same-family", True, True),
        ):
            with self.subTest(reviewer=reviewer, relation=relation, self_review=self_review):
                self.ledger.write_bytes(initial)
                self.record("full-middle", middle, base=middle_base, reviewer=reviewer)
                if reviewer and relation is None:
                    rows = [json.loads(line) for line in self.ledger.read_text().splitlines()]
                    next(row for row in rows if row.get("run_id") == "full-middle").pop("relation")
                    self.ledger.write_text("".join(json.dumps(row) + "\n" for row in rows))
                self.record("second-rebase", final, "--rebase-from", f"{middle_base}..{middle}",
                            "--delta-from", self.git("rev-parse", "HEAD^"), base=final_base)
                if self_review:
                    self.cli("review-round", "--repo-dir", str(self.checkout), "--ref", self.ref,
                             "--self", "--run-id", "full-middle")
                if expected_hold:
                    self.assertIn(hold, self.land(rc=3))
                else:
                    self.assertIn("action: land now", self.land())
