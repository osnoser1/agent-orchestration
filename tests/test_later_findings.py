"""Landing must respect the order of overlapping reviews."""

import unittest

from tests._isolation import isolate_module
from tests.test_land_receipts import ReceiptFixture

setUpModule = isolate_module


class LaterFindings(ReceiptFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.parent = self.head
        self.advance("Follow-up")

    def finding(self, kind="security", **kwargs):
        flags = ("--finding-class", kind) if kind else ()
        self.record("late", self.parent, *flags, result="findings", **kwargs)

    def test_later_finding_requires_resolution(self):
        self.record("first", self.head)
        self.finding()
        held = self.land(risk="low", rc=3)
        self.assertIn(f"--base {self.base} --head {self.parent}", held)
        self.assertIn("--resolves late", held)
        self.record("fixed", self.parent, "--resolves", "late")
        self.assertIn("action: land now", self.land(risk="low"))

    def test_newer_full_review_covers_the_finding(self):
        self.record("first", self.head)
        self.finding()
        self.record("second", self.head)
        self.assertIn("action: land now", self.land(risk="low"))

    def test_earlier_finding_stays_covered(self):
        self.finding()
        self.record("first", self.head)
        self.assertIn("action: land now", self.land(risk="low"))

    def test_blocking_classes_and_unclassified_findings(self):
        for kind in ("regression-vs-base", "security", "data-loss", "false-pass", "hang", None):
            with self.subTest(kind=kind):
                self.ref = f"EX-{kind}"
                self.scope()
                self.record("first", self.head)
                self.finding(kind)
                self.assertIn("--resolves late", self.land(risk="low", rc=3))

    def test_contained_range_with_a_different_base(self):
        middle = self.parent
        self.parent = self.head
        self.advance("Final")
        self.record("first", self.head)
        self.finding(base=middle)
        self.assertIn("--resolves late", self.land(risk="low", rc=3))
        self.record("verified", self.parent, base=middle)
        self.assertIn("action: land now", self.land(risk="low"))

    def test_delta_with_explicit_resolution(self):
        self.record("first", self.head)
        self.finding()
        self.record("verified", self.head, "--delta-from", self.parent, "--resolves", "late")
        self.assertIn("action: land now", self.land(risk="low"))

    def test_unrelated_full_review_cannot_clear_a_finding(self):
        self.review_limit(5)
        self.record("first", self.head)
        self.finding()
        self.record("suffix", self.head, base=self.parent)
        self.assertIn("--resolves late", self.land(risk="low", rc=3))

    def test_follow_up_is_not_a_blocker(self):
        self.record("first", self.head)
        self.finding("follow-up")
        self.assertIn("action: land now", self.land(risk="low"))

    def test_divergent_finding_is_outside_the_landing_range(self):
        self.record("first", self.head)
        self.git("checkout", "-q", "--detach", self.base)
        self.git("commit", "--allow-empty", "-qm", "Different branch")
        other = self.git("rev-parse", "HEAD")
        self.record("other", other, "--finding-class", "security", result="findings")
        self.git("checkout", "-q", "--detach", self.head)
        self.assertIn("action: land now", self.land(risk="low"))
