"""Same-family range-diff evidence and review policy."""

import unittest

from tests import test_land_receipts as receipts
from tests._isolation import isolate_module

setUpModule = isolate_module


class SameFamilyRangeDiff(receipts.ReceiptFixture, unittest.TestCase):
    rebase = receipts.RebaseReview.rebase
    record = receipts.RebaseReview.record

    def test_single_family_accepts_independent_range_diff(self):
        self.policy.write_text("- Repo-name: example\n")
        self.scope()
        self.review("approved", "pool-a", "engine-a")
        self.rebase(record_author=False)
        self.cli("scope", "--repo", str(self.checkout), "--base", self.range[1], "--ref", self.ref,
                 "--author", "pool-a:engine-a@high", "--author-role", "implementer")
        available = ("--available", "pool-a:engine-a")
        self.record("--implementer", "engine-a", "--reviewer", "pool-a:engine-a@high")
        self.assertIn("review receipt: same-family", self.land(*available, risk="low"))

    def test_strict_policy_holds_same_family_range_diff_with_cross_family_command(self):
        self.scope()
        self.review("approved", "pool-b", "engine-b")
        self.rebase()
        self.record("--reviewer", "pool-b:engine-b@high")
        out = self.land("--available", "pool-a:engine-a,pool-b:engine-b", rc=3)
        self.assertIn("cross-family", out)
        self.assertIn("orch.py review-round", out)
        self.assertIn("--rebase-from", out)
        self.assertIn("cross-family", self.land("--available", "pool-b:engine-b", rc=3))

    def test_range_diff_rejects_implementer_run(self):
        self.scope()
        self.review("approved", "pool-b", "engine-b")
        self.rebase()
        self.cli("review-round", "--repo-dir", str(self.checkout), "--ref", self.ref,
                 "--self", "--run-id", "range-diff")
        out = self.record(rc=1)
        self.assertIn("range-diff", out)
        self.assertIn("orch.py review-round", out)

