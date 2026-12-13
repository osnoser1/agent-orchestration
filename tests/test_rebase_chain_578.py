"""Carry landing evidence through a rebase."""

import unittest

from tests import test_land_receipts as receipts
from tests._isolation import isolate_module

setUpModule = isolate_module


class RebaseChain(receipts.ReceiptFixture, unittest.TestCase):
    rebase = receipts.RebaseReview.rebase

    def resolved_chain(self):
        self.scope()
        first = self.head
        self.record("r1", first, "--finding-class", "security", result="findings")
        self.record("r2", self.advance("Fix the finding"), "--delta-from", first, "--resolves", "r1")
        self.assertIn("action: land now", self.land())
        self.rebase()

    def carry(self):
        self.record("range-diff", self.range[3], "--rebase-from", f"{self.base}..{self.head}",
                    "--implementer", "engine-b", "--reviewer", "pool-a:engine-a@high",
                    base=self.range[1], reviewer=None)
        self.assertIn("action: land now", self.land())

    def test_resolved_chain_survives_rebase(self):
        self.resolved_chain()
        self.carry()

    def test_wide_delta_reuses_contained_fix_after_rebase(self):
        original = self.head
        self.record("original", original)
        middle = self.advance("Intermediate update")
        self.record("finding", middle, "--finding-class", "security", result="findings")
        self.record("fix", self.advance("Fix"), "--delta-from", middle, "--resolves", "finding")
        self.record("wide", self.advance("Final update"), "--delta-from", original)
        self.assertIn("action: land now", self.land())
        self.rebase()
        self.carry()

    def test_equivalent_patch_without_an_exact_round(self):
        self.scope()
        self.record("original", self.head)
        self.git("commit", "--amend", "-qm", "Reword the original patch")
        self.head = self.git("rev-parse", "HEAD")
        self.range = ["--base", self.base, "--head", self.head]
        self.scope()
        self.assertIn("action: land now", self.land())
        self.rebase()
        self.carry()

    def test_nonblocking_source_is_ready_for_rebase(self):
        self.scope()
        self.record("follow-up", self.head, "--finding-class", "follow-up", result="findings")
        self.assertIn("action: land now", self.land())
        self.rebase()
        self.carry()

    def test_full_nonblocking_report_supersedes_old_chain_even_in_shallow_clone(self):
        self.resolved_chain()
        report = self.root / "report"
        report.write_text("VERDICT: findings\nFINDINGS: follow-up=1 accepted-risk=1\n")
        self.cli("review-round", "--repo-dir", str(self.checkout), "--ref", self.ref, *self.range,
                 "--run-id", "full", "--implementer", "engine-b", "--reviewer", "pool-a:engine-a@high",
                 "--from-report", str(report), "--evidence", "checks:green")
        self.assertIn("action: land now", self.land())
        shallow = self.root / "shallow"
        self.git("branch", "old", self.head)
        self.git("clone", "-q", "--no-single-branch", "--depth=4", self.checkout.as_uri(), str(shallow))
        self.checkout = shallow
        self.assertEqual(self.git("rev-parse", "--is-shallow-repository"), "true")
        self.assertIn("action: land now", self.land())

    def test_divergent_history_names_rebase_review(self):
        self.resolved_chain()
        self.assertEqual(self.git("rev-parse", "--is-shallow-repository"), "false")
        out = self.land(rc=3)
        self.assertNotIn("shallow", out)
        self.assertIn(f"{self.head} is not an ancestor of {self.range[3]}", out)
        self.assertIn(f"--rebase-from {self.base}..{self.head}", out)
