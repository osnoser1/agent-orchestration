"""Record review evidence for rewritten branches."""

import json
import shlex
import unittest

from tests._isolation import isolate_module
from tests import test_land_receipts as receipts

setUpModule = isolate_module


class RebaseFix(receipts.ReceiptFixture, unittest.TestCase):
    rebase = receipts.RebaseReview.rebase

    def test_rejected_rebase_suggests_linear_prefix_delta(self):
        old_base, old_head = self.base, self.head
        self.scope()
        self.record("original", old_head)
        self.git("checkout", "-q", "--detach", old_base)
        self.git("commit", "--allow-empty", "-qm", "Updated parent branch")
        self.base = self.git("rev-parse", "HEAD")
        self.git("update-ref", "refs/remotes/origin/main", self.base)
        self.git("cherry-pick", old_head)
        prefix = self.git("rev-parse", "HEAD")
        head = self.advance("Fix after rebase")
        output = self.record("invalid", head, "--rebase-from", f"{old_base}..{old_head}", rc=1)
        self.assertIn(f"--rebase-from {old_base}..{old_head} --delta-from {prefix}", output)
        command = shlex.split(output.split("; record with ", 1)[1])
        report = self.root / "report.txt"
        report.write_text("VERDICT: clean\n")
        values = {"$REVIEW_RUN_ID": "combined", "$REVIEWER": "pool-b:engine-b@high",
                  "$REVIEW_REPORT_FILE": str(report), "$REVIEW_EVIDENCE": "range-diff:reviewed"}
        self.cli(command[1], *(values.get(arg, arg) for arg in command[2:]))
        self.assertIn("action: land now", self.land())

    def test_rebase_fix_uses_committed_scope_and_one_review_round(self):
        old_base, old_head = self.base, self.head
        self.record("original", old_head)
        self.git("checkout", "-q", "--detach", old_base)
        self.git("commit", "--allow-empty", "-qm", "Updated parent branch")
        self.base = self.git("rev-parse", "HEAD")
        self.git("update-ref", "refs/remotes/origin/main", self.base)
        self.git("cherry-pick", old_head)
        rebased = self.git("rev-parse", "HEAD")
        head = self.advance("Fix after rebase")
        historical = self.cli(
            "scope", "--repo", str(self.checkout), "--base", old_base, "--head", old_head,
            "--ref", self.ref, "--author", "pool-a:engine-a@high", "--author-role", "orchestrator",
        )
        self.assertIn(f"{old_base}..{old_head}", historical)
        self.assertEqual(self.git("rev-parse", "HEAD"), head)
        self.record("invalid", head, "--rebase-from", f"{old_base}..{old_head}",
                    "--delta-from", old_head, rc=1)
        action = self.land(rc=3).splitlines()[-1]
        command = shlex.split(action.split("; record with ", 1)[1])
        self.assertIn(f"{old_base}..{old_head}", command)
        self.assertIn(rebased, command)
        report = self.root / "report.txt"
        report.write_text("VERDICT: clean\n")
        values = {"$REVIEW_RUN_ID": "combined", "$REVIEWER": "pool-b:engine-b@high",
                  "$REVIEW_REPORT_FILE": str(report), "$REVIEW_EVIDENCE": "range-diff:reviewed"}
        self.cli(command[1], *(values.get(arg, arg) for arg in command[2:]))
        self.assertIn("action: land now", self.land())

    def test_bad_old_base_action_can_be_followed(self):
        self.scope()
        self.record("original", self.head)
        self.rebase()
        output = receipts.RebaseReview.record(self, "--rebase-from", f"{self.range[1]}..{self.head}", rc=1)
        action = output.splitlines()[-1]
        self.assertIn("is not an ancestor", action)
        command = shlex.split(action.split("; rerun with ", 1)[1])
        self.assertIn(f"{self.base}..{self.head}", command)
        values = {"$REVIEW_RUN_ID": "corrected", "$REVIEWER": "pool-a:engine-a@high",
                  "$REVIEW_RESULT": "clean", "$REVIEW_EVIDENCE": "range-diff:reviewed"}
        self.cli(command[1], *(values.get(arg, arg) for arg in command[2:]))
        self.assertIn("action: land now", self.land())

    def test_linear_branch_does_not_chain_merges_inside_its_target(self):
        self.scope()
        self.record("original", self.head)
        self.git("checkout", "-q", "--detach", self.base)
        self.git("commit", "--allow-empty", "-qm", "Independent target work")
        self.git("merge", "-q", "--no-ff", "-m", "Integrate reviewed branch into target", self.head)
        base = self.git("rev-parse", "HEAD")
        self.base = base
        self.git("update-ref", "refs/remotes/origin/main", self.base)
        head = self.advance("New patch on the updated target")
        out = self.land(rc=3)
        self.assertNotIn("cannot chain merge history", out)
        self.assertIn("review the full range", out)
        self.record("full", head)
        self.assertIn("action: land now", self.land())

    def test_added_file_inside_rebased_prefix_requires_review(self):
        old = f"{self.base}..{self.head}"
        self.scope()
        self.record("original", self.head)
        self.git("checkout", "-q", "--detach", self.base)
        self.git("commit", "--allow-empty", "-qm", "Updated parent branch")
        self.base = self.git("rev-parse", "HEAD")
        self.git("update-ref", "refs/remotes/origin/main", self.base)
        self.git("cherry-pick", self.head)
        prefix = self.git("rev-parse", "HEAD")
        (self.checkout / "added.txt").write_text("unreviewed\n")
        self.git("add", "added.txt")
        self.git("commit", "-qm", "New file")
        added = self.git("rev-parse", "HEAD")
        head = self.advance("Fix after rebase")
        for flags in ((), ("--delta-from", added)):
            with self.subTest(flags=flags):
                out = self.record("invalid", head, "--rebase-from", old, *flags, rc=1)
                self.assertIn("unmatched new commits", out)
        self.record("combined", head, "--rebase-from", old, "--delta-from", prefix)
        self.assertIn("action: land now", self.land())
        rows = self.ledger.read_text().splitlines(keepends=True)
        # Replay an older receipt whose delta covered only the final fix.
        row = json.loads(rows[-1])
        row["delta_from"] = added
        self.ledger.write_text("".join(rows[:-1]) + json.dumps(row) + "\n")
        plan = self.land("--plan")
        self.assertIn("1. orch.py review-round", plan)
        self.assertIn(f"--base {self.base} --head {head}", plan)
        self.assertNotIn("--rebase-from", plan)
        self.assertNotIn("--delta-from", plan)
        self.assertNotIn("action: land now", plan)
        action = self.land(rc=3).splitlines()[-1]
        command = shlex.split(action.split("review the full range and record with ", 1)[1])
        self.assertEqual(command[:2], ["orch.py", "review-round"])
        self.assertNotIn("--rebase-from", command)
        self.assertIn(head, command)
        report = self.root / "report.txt"
        report.write_text("VERDICT: clean\n")
        values = {"$REVIEW_RUN_ID": "full", "$REVIEWER": "pool-b:engine-b@high", "$IMPLEMENTER": "engine-a",
                  "$REVIEW_REPORT_FILE": str(report), "$REVIEW_EVIDENCE": "full:reviewed"}
        self.cli(command[1], *(values.get(arg, arg) for arg in command[2:]))
        self.assertIn("action: land now", self.land())
