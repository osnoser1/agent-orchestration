"""Landing checks for findings between the endpoints of a review delta."""

import unittest

from tests._isolation import isolate_module
from tests.test_land_receipts import ReceiptFixture

setUpModule = isolate_module


class DeltaFindings(ReceiptFixture, unittest.TestCase):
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
