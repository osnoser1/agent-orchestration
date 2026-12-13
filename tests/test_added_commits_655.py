"""A range-diff header does not show the contents of a new commit."""

import json
import shlex
import unittest

from tests import test_land_receipts as receipts
from tests._isolation import isolate_module

setUpModule = isolate_module


class AddedCommits(receipts.ReceiptFixture, unittest.TestCase):
    def test_added_file_inside_rebased_prefix_requires_review(self):
        old = f"{self.base}..{self.head}"
        self.scope()
        self.record("original", self.head)
        self.git("checkout", "-q", "--detach", self.base)
        self.git("commit", "--allow-empty", "-qm", "Updated parent branch")
        self.base = self.git("rev-parse", "HEAD")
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
