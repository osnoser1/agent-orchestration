"""Evidence for rebasing a reviewed merge of the target branch."""

import shlex
import unittest
from unittest.mock import patch

from tests._isolation import isolate_module
from tests._orch_test_support import orch
from tests.test_land_receipts import ReceiptFixture, behaviour

setUpModule = isolate_module

evidence = orch._sibling_module("orch_review_range_evidence")
cap = orch._sibling_module("orch_review_cap")


class RebasedMerge(ReceiptFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        (self.old, self.merge), (self.tip, self.second) = behaviour.fixture_automatic_merges(
            self.checkout, self.env, self.base, self.head, 2)
        self.git("rebase", "--onto", self.tip, self.old, self.merge)
        self.rebased = self.git("rev-parse", "HEAD")
        behaviour.fixture_target(self.checkout, self.env, self.tip)

    def test_only_one_old_base_merge_can_disappear(self):
        def allowed(*missing, base=self.old, added=()):
            return evidence.dropped_base_merge(orch, self.checkout, base, set(missing), set(added))

        self.assertTrue(allowed(self.merge))
        duplicate = self.git("commit-tree", self.merge + "^{tree}", "-p", self.head, "-p", self.old, "-m", "Again")
        self.assertFalse(allowed(self.merge, duplicate))
        self.assertFalse(allowed(self.merge, added=[self.second]))
        self.assertFalse(allowed(self.merge, base=self.base))
        parents_line = f"{self.merge} {self.head} {self.old}"
        for status in [(1, parents_line), (0, parents_line)]:
            with patch.object(orch, "_git", side_effect=[status, (1 if status[0] else 128, "")]), \
                    patch.object(orch._sibling_module("orch_merge_review"), "_remerge_empty", return_value=True):
                self.assertFalse(allowed(self.merge))
        for parents in [(self.base, self.old), (self.head, self.old, self.tip)]:
            args = [value for parent in parents for value in ("-p", parent)]
            tree = self.git("rev-parse", self.old + "^{tree}")
            merge = self.git("commit-tree", tree, *args, "-m", "Not a two-parent branch update")
            with patch.object(orch._sibling_module("orch_merge_review"), "_remerge_empty", return_value=True):
                self.assertFalse(allowed(merge))
        with patch.object(orch._sibling_module("orch_merge_review"), "_remerge_empty", side_effect=ValueError):
            self.assertFalse(allowed(self.merge))

    def test_dropped_merge_cannot_mask_another_dropped_commit(self):
        self.git("checkout", "--detach", self.merge)
        extra = self.advance("Another reviewed commit")
        inputs = orch._sibling_module("orch_review_inputs")
        with self.assertRaisesRegex(ValueError, "other dropped commits"):
            inputs.range_diff_pair(orch, self.checkout, (self.old, extra), (self.tip, self.rebased))

    def test_evil_merge_requires_the_printed_full_review(self):
        self.git("checkout", "--detach", self.merge)
        (self.checkout / "extra").write_text("introduced only by the merge\n")
        self.git("add", "extra")
        self.git("commit", "--amend", "--no-edit")
        self.base = self.old
        evil = self.git("rev-parse", "HEAD")
        self.scope()
        self.record("original", evil)
        self.git("checkout", "--detach", self.rebased)
        self.base = self.tip
        self.range = ["--base", self.tip, "--head", self.rebased]
        self.scope()
        out = self.record("comparison", self.rebased, "--rebase-from", f"{self.old}..{evil}", rc=1)
        self.assertIn("review unpaired merge commits with a full review", out)
        command = shlex.split(out.split("full review: ", 1)[1])
        self.assertNotIn("--rebase-from", command)
        report = self.root / "review.txt"
        report.write_text("VERDICT: clean\n")
        values = {"$REVIEW_RUN_ID": "fresh", "$REVIEWER": "pool-b:engine-b@high", "$IMPLEMENTER": "engine-a",
                  "$REVIEW_REPORT_FILE": str(report), "$REVIEW_EVIDENCE": "review:passed"}
        self.cli(command[1], *(values.get(arg, arg) for arg in command[2:]))
        self.assertIn("action: land now", self.land())

    def test_full_verification_requires_a_new_identified_clean_review_of_the_unchanged_patch(self):
        final = dict(base=self.old, head=self.merge, run_id="original", implementer="engine-a")
        review = dict(base=self.tip, head=self.rebased, ref=self.ref, repo="example", run_id="fresh", role="reviewer",
                      provider="pool-b", model="engine-b", effort="high", dirty=False, result="clean")

        def verify(**changes):
            row = {**review, **changes}
            cap.check_cap_rebase(orch, None, row, final, [final], str(self.checkout))
            return row

        receipt = verify()
        self.assertTrue(cap.cap_rebase_receipt(receipt))
        self.assertEqual(cap.ordinary_rounds([dict(final, cap_decision="land"), receipt]), 0)
        compact = orch._sibling_module("orch_selection_history")._compact(orch, dict(receipt, event="review-round"))
        self.assertTrue(cap.cap_rebase_receipt(dict(compact, cap_decision="land")))
        outcomes = orch._sibling_module("orch_outcomes")
        self.assertEqual(outcomes._implementation_rounds([(0, final), (1, receipt)]), [[final]])
        for change in (dict(run_id="original"), dict(role=None), dict(dirty=True), dict(delta_from=self.head),
                       dict(scope="merge-resolution"), dict(result="findings"), dict(head=self.tip)):
            with self.subTest(change=change), self.assertRaises(ValueError):
                verify(**change)
        with patch.object(cap, "_same_reviewed_patch", return_value=True):
            for change in (dict(base=self.old), dict(head=self.merge)):
                with self.subTest(change=change), self.assertRaises(ValueError):
                    verify(**change)
        with self.assertRaisesRegex(ValueError, "--close-and-redesign"):
            verify(head=self.head)
