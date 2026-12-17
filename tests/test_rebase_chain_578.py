"""Carry landing evidence through a rebase."""

import unittest

from tests import test_land_receipts as receipts
from tests._isolation import isolate_module

setUpModule = isolate_module


class RebaseChain(receipts.ReceiptFixture, unittest.TestCase):
    def rebase(self):
        receipts.RebaseReview.rebase(self, separate_fix=True)

    def resolved_chain(self):
        self.review_limit(4)
        self.scope()
        first = self.head
        self.record("r1", first, "--finding-class", "security", result="findings")
        self.record("r2", self.advance("Fix the finding"), "--delta-from", first, "--resolves", "r1")
        self.assertIn("action: land now", self.land())
        self.rebase()

    def carry(self):
        self.record("range-diff", self.range[3], "--rebase-from", f"{self.base}..{self.head}",
                    "--delta-from", self.git("rev-parse", "HEAD^"),
                    "--implementer", "engine-b", "--reviewer", "pool-a:engine-a@high",
                    base=self.range[1], reviewer=None)
        self.assertIn("action: land now", self.land())

    def test_resolved_chain_survives_rebase(self):
        self.resolved_chain()
        self.carry()

    def test_wide_delta_reuses_contained_fix_after_rebase(self):
        self.review_limit(6)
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
        self.git("update-ref", "refs/remotes/origin/main", self.range[1])
        self.git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        self.assertEqual(self.git("rev-parse", "--is-shallow-repository"), "true")
        self.assertIn("action: land now", self.land())

    def test_divergent_history_names_rebase_review(self):
        self.resolved_chain()
        self.assertEqual(self.git("rev-parse", "--is-shallow-repository"), "false")
        out = self.land(rc=3)
        self.assertNotIn("shallow", out)
        self.assertIn(f"{self.head} is not an ancestor of {self.range[3]}", out)
        self.assertIn(f"--rebase-from {self.base}..{self.head}", out)

    def test_rebase_onto_a_merge_commit_offers_range_diff(self):
        self.resolved_chain()
        base, rebased = self.range[1], self.range[3]
        self.git("checkout", "-q", "--detach", self.base)
        self.git("commit", "--allow-empty", "-qm", "Independent upstream work")
        side = self.git("rev-parse", "HEAD")
        self.git("checkout", "-q", "--detach", base)
        self.git("merge", "-q", "--no-ff", "-m", "Merge upstream work", side)
        target = self.git("rev-parse", "HEAD")
        self.git("update-ref", "refs/remotes/origin/main", target)
        self.git("cherry-pick", f"{base}..{rebased}")
        self.range = ["--base", target, "--head", self.git("rev-parse", "HEAD")]
        self.cli("scope", "--repo", str(self.checkout), "--base", target, "--ref", self.ref,
                 "--author", "pool-b:engine-b@high", "--author-role", "implementer")
        out = self.land(rc=3)
        self.assertIn(f"{self.head} is not an ancestor of {self.range[3]}", out)
        self.assertIn(f"--rebase-from {self.base}..{self.head}", out)
        self.carry()

    def test_dirty_source_reports_the_tree_state(self):
        self.scope()
        self.record("clean", self.head)
        self.record("dirty", self.head, "--dirty")
        self.rebase()
        out = receipts.RebaseReview.record(self, rc=1)
        self.assertIn("action: review the committed range", out)
        self.assertIn("dirty tree", out)
        self.assertNotIn("resolve all findings", out)

    def test_unbound_source_requests_range_evidence(self):
        self.scope()
        self.record("clean", self.head)
        self.cli("review-round", "--repo-dir", str(self.checkout), "--ref", self.ref,
                 "--run-id", "unbound", "--result", "clean")
        self.rebase()
        out = receipts.RebaseReview.record(self, rc=1)
        self.assertIn("action: record range evidence for the latest unbound review", out)
        self.assertNotIn("resolve all findings", out)
