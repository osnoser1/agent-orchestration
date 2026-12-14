"""Same-family range-diff evidence and review policy."""

import unittest

from tests import test_land_receipts as receipts
from tests._isolation import isolate_module

setUpModule = isolate_module


class SameFamilyRangeDiff(receipts.ReceiptFixture, unittest.TestCase):
    rebase = receipts.RebaseReview.rebase
    record = receipts.RebaseReview.record

    def setUp(self):
        super().setUp()
        catalog = self.root / "range-catalog.yaml"
        catalog.write_text(self.catalog.read_text() + "  - id: engine-b-review\n    family: family-b\n")
        self.catalog = catalog

    def test_single_family_accepts_independent_range_diff(self):
        self.policy.write_text("- Repo-name: example\n")
        self.scope()
        self.review("approved", "pool-a", "engine-a-review")
        self.rebase(record_author=False)
        self.cli("scope", "--repo", str(self.checkout), "--base", self.range[1], "--ref", self.ref,
                 "--author", "pool-a:engine-a@high", "--author-role", "implementer")
        available = ("--available", "pool-a:engine-a")
        self.record("--implementer", "engine-a", "--reviewer", "pool-a:engine-a-review@high")
        self.assertIn("review receipt: same-family", self.land(*available, risk="low"))

    def test_strict_policy_holds_same_family_range_diff_with_cross_family_command(self):
        self.scope()
        self.review("approved", "pool-b", "engine-b")
        self.rebase()
        self.record("--reviewer", "pool-b:engine-b-review@high")
        out = self.land("--available", "pool-a:engine-a,pool-b:engine-b", rc=3)
        self.assertIn("cross-family", out)
        self.assertIn("orch.py review-round", out)
        self.assertIn("--rebase-from", out)
        self.assertEqual(out.count("orch.py review-round"), 1)
        self.assertIn("action: land now", self.land("--available", "pool-b:engine-b"))

    def test_record_rejects_same_family_when_strict_and_other_family_available(self):
        self.scope()
        self.review("approved", "pool-b", "engine-b")
        self.rebase()
        out = self.record("--reviewer", "pool-b:engine-b-review@high", "--available",
                          "pool-a:engine-a,pool-b:engine-b", rc=1)
        self.assertIn("cross-family", out)
        self.assertIn("--catalog", out)

    def test_missing_prior_review_preserves_explicit_paths_and_strict_requirement(self):
        self.scope()
        self.rebase()
        ledger = self.root / "other-ledger.jsonl"
        assets = self.env["AGENT_ORCHESTRATION_ASSETS"]
        out = self.record("--ledger", str(ledger), "--assets", assets,
                          "--rebase-from", f"{self.base}..{self.head}", rc=1)
        self.assertIn("cross-family", out)
        self.assertIn(f"--ledger {ledger}", out)
        self.assertIn(f"--assets {assets}", out)
        self.assertIn(f"--catalog {self.catalog}", out)

    def test_nonqualifying_prior_review_preserves_explicit_paths(self):
        self.scope()
        self.review("same-family", "pool-a", "engine-a-review")
        self.rebase()
        assets = self.env["AGENT_ORCHESTRATION_ASSETS"]
        out = self.record("--available", "pool-a:engine-a,pool-b:engine-b",
                          "--assets", assets, "--ledger", str(self.ledger), rc=1)
        self.assertIn("cross-family", out)
        for name, value in (("assets", assets), ("catalog", self.catalog), ("ledger", self.ledger)):
            self.assertIn(f"--{name} {value}", out)

    def test_range_diff_rejects_implementer_run(self):
        self.scope()
        self.review("approved", "pool-b", "engine-b")
        self.rebase()
        self.cli("review-round", "--repo-dir", str(self.checkout), "--ref", self.ref,
                 "--self", "--run-id", "range-diff")
        out = self.record(rc=1)
        self.assertIn("range-diff", out)
        self.assertIn("orch.py review-round", out)

