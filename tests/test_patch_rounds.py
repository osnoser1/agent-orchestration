"""Review cap accounting across real Git histories."""

import json
import unittest

from tests._isolation import isolate_module
from tests.test_behaviour import behaviour
from tests.test_land_receipts import ReceiptFixture

setUpModule = isolate_module


class PatchRounds(ReceiptFixture, unittest.TestCase):
    def patches(self):
        return [row["patch_id"] for row in map(json.loads, self.ledger.read_text().splitlines())
                if row["event"] == "review-round"]

    def test_whitespace_and_repeated_delta(self):
        self.record("start", self.head)
        prior = self.head
        self.advance((self.checkout / "index.txt").read_text().strip() + " ")
        self.assertIn("round: 2/3", self.record("space", self.head, "--delta-from", prior))
        previous = self.head
        self.git("commit", "--allow-empty", "-qm", "metadata")
        head = self.git("rev-parse", "HEAD")
        self.assertIn("round: 2/3", self.record("empty", head, "--delta-from", previous))
        first, second, third = self.patches()
        self.assertNotEqual(first, second)
        self.assertEqual(second, third)

    def test_merge_excludes_target_but_counts_leading_commit_and_hidden_edit(self):
        self.record("start", self.head)
        self.advance("new work")
        [(base, merged)] = behaviour.fixture_automatic_merges(self.checkout, self.env, self.base, self.head, 1)
        self.assertIn("round: 2/3", self.record("merged", merged, base=base))
        self.assertIn("round: 2/3", self.record("repeat", self.head))
        (self.checkout / "extra.txt").write_text("extra\n")
        self.git("add", "extra.txt")
        self.git("commit", "--amend", "--no-edit", "-q")
        self.assertIn("round: 3/3", self.record("extra", self.git("rev-parse", "HEAD"), base=base))
        self.assertEqual(len(set(self.patches())), 3)

    def test_rebase_then_real_delta(self):
        self.scope()
        self.record("start", self.head)
        base, fixed = behaviour.fixture_rebase(self.checkout, self.env, self.base, self.head)
        rebased = self.git("rev-parse", fixed + "^")
        self.assertIn("round: 1/3", self.record("rebased", rebased, base=base))
        self.assertIn("round: 2/3", self.record("fix", fixed, "--delta-from", rebased, base=base))
        first, second, third = self.patches()
        self.assertEqual(first, second)
        self.assertNotEqual(second, third)

    def test_range_diff_alone_and_new_work_after_rebase(self):
        self.scope()
        self.record("start", self.head)
        base, rebased = behaviour.fixture_rebase(self.checkout, self.env, self.base, self.head, separate_fix=False)
        self.cli("scope", "--repo", str(self.checkout), "--base", base, "--ref", self.ref,
                 "--author", "pool-a:engine-a@high", "--author-role", "implementer")
        out = self.record("comparison", rebased, "--rebase-from", self.head, base=base)
        self.assertIn("round: 1/3", out)
        self.assertIn("round: 1/3", self.record("repeat", rebased, base=base))
        self.base = base
        self.assertIn("round: 2/3", self.record("new", self.advance("new fix"), "--delta-from", rebased))

    def test_legacy_rows_count_and_repeated_evidence_does_not_trigger_cap(self):
        self.scope()
        self.record("legacy", self.head)
        rows = list(map(json.loads, self.ledger.read_text().splitlines()))
        rows[-1].pop("patch_id")
        self.ledger.write_text("".join(json.dumps(row) + "\n" for row in rows))
        for run in ("again", "repeat", "last"):
            self.assertIn("round: 2/3", self.record(run, self.head))
        self.assertIn("not been reached (2/3)", self.cli(
            "review-round", "--cap", "--repo-dir", str(self.checkout), "--ref", self.ref, rc=3))
        self.assertIn("dispatch reviewer", self.cli(
            "select", "--repo", "example", "--repo-dir", str(self.checkout), "--ref", self.ref,
            "--role", "reviewer", "--implementer", "engine-a", "--risk", "low", "--complexity", "standard",
            "--available", "pool-a:engine-a,pool-b:engine-b"))
        self.assertIn("action: land now", self.land())

    def test_changed_design_still_stops(self):
        self.record("initial", self.head)
        self.assertIn("stop-and-redesign", self.record("design", self.advance("new design"), result="design-gap"))

    def test_repeating_a_patch_cannot_use_cap_only_resolution_rules(self):
        self.record("review", self.head)
        self.record("finding", self.head, "--finding-class", "other", result="findings")
        out = self.record("repeat", self.head, "--finding-class", "other", "--resolves", "finding",
                          result="findings", rc=1)
        self.assertIn("needs a clean or non-blocking result", out)

    def test_invalid_counting_setting_names_the_key(self):
        (self.root / "pools.yaml").write_text("preferences: {review: {round_counting: sometimes}}\n")
        self.assertIn("review.round_counting", self.cli("check", rc=1))
