"""Landing checks for findings between the endpoints of a review delta."""

import unittest

from tests._isolation import isolate_module
from tests.test_land_receipts import ReceiptFixture

setUpModule = isolate_module


class DeltaFindings(ReceiptFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.review_limit(12)

    def test_linear_delta_cannot_skip_an_intermediate_finding(self):
        original = self.head
        self.record("original", original)
        intermediate = self.advance("First update")
        self.record("finding", intermediate, "--finding-class", "security", result="findings")
        current = self.advance("Second update")

        self.record("incomplete", current, "--delta-from", original)
        self.assertIn("--resolves finding", self.land(rc=3))
        self.record("fix", current, "--delta-from", original, "--resolves", "finding")
        self.assertIn("action: land now", self.land())

    def test_linear_delta_can_reuse_an_intermediate_fix_review(self):
        original = self.head
        self.record("original", original)
        intermediate = self.advance("First update")
        self.record("finding", intermediate, "--finding-class", "security", result="findings")
        fixed = self.advance("Fix the finding")
        self.record("fix", fixed, "--delta-from", intermediate, "--resolves", "finding")
        current = self.advance("Second update")
        self.record("wide", current, "--delta-from", original)

        self.assertIn("action: land now", self.land())
        later = self.advance("Follow-up update")
        self.record("follow-up", later, "--delta-from", current)
        self.assertIn("action: land now", self.land())

    def test_high_risk_delta_cannot_reuse_a_same_family_fix_review(self):
        original = self.head
        self.record("original", original)
        intermediate = self.advance("First update")
        self.record("finding", intermediate, "--finding-class", "security", result="findings")
        fixed = self.advance("Fix the finding")
        later = self.advance("Second update")
        original_ledger = self.ledger.read_text()

        for reviewer in ("pool-c:engine-a@high", "pool-a:engine-a@high", "pool-c:engine-a-review@high"):
            for head in (fixed, later):
                with self.subTest(reviewer=reviewer, head=head):
                    self.ledger.write_text(original_ledger)
                    self.range = ["--base", self.base, "--head", head]
                    self.record("fix", fixed, "--delta-from", intermediate, "--resolves", "finding",
                                reviewer=reviewer)
                    self.record("wide", head, "--delta-from", original)

                    self.assertIn("--resolves finding", self.land(risk="high", rc=3))
                    self.record("verified", head, "--delta-from", original, "--resolves", "finding")
                    self.assertIn("action: land now", self.land(risk="high"))

    def test_linear_delta_cannot_reuse_a_fix_review_after_its_head(self):
        original = self.head
        self.record("original", original)
        intermediate = self.advance("First update")
        self.record("finding", intermediate, "--finding-class", "security", result="findings")
        current = self.advance("Second update")
        fixed = self.advance("Fix the finding")
        self.record("fix", fixed, "--delta-from", intermediate, "--resolves", "finding")
        self.range = ["--base", self.base, "--head", current]
        self.record("wide", current, "--delta-from", original)

        self.assertIn("--resolves finding", self.land(rc=3))

    def test_late_intermediate_finding_survives_a_previous_full_review(self):
        original = self.head
        self.record("original", original)
        intermediate = self.advance("First update")
        current = self.advance("Second update")
        self.record("delta", current, "--delta-from", original)
        self.record("full-current", current)
        self.assertIn("action: land now", self.land())

        self.record("late", intermediate, "--finding-class", "security", result="findings")
        self.assertIn(f"review findings: late on {self.base}..{intermediate}", self.land(rc=3))
        self.record("fix", current, "--delta-from", original, "--resolves", "late")
        self.assertIn("action: land now", self.land())

    def test_linear_delta_cannot_resolve_findings_on_a_side_branch(self):
        original = self.head
        self.record("original", original)
        current = self.advance("Main feature update")
        self.git("checkout", "-q", "--detach", original)
        side = self.advance("Unrelated feature update")
        self.record("side", side, "--finding-class", "security", result="findings")
        self.git("checkout", "-q", "--detach", current)
        self.range = ["--base", self.base, "--head", current]

        error = self.record("wrong", current, "--delta-from", original, "--resolves", "side", rc=1)
        self.assertIn("--resolves side is outside review", error)
        self.record("delta", current, "--delta-from", original)
        self.assertIn("action: land now", self.land())
