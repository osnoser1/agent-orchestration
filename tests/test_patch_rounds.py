"""Review cap accounting across real Git histories."""

import json
import unittest

from tests._isolation import isolate_module
from tests._orch_test_support import orch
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
        self.assertIn("round: 2/3", self.record("repeat", merged, base=base))
        (self.checkout / "extra.txt").write_text("extra\n")
        self.git("add", "extra.txt")
        self.git("commit", "--amend", "--no-edit", "-q")
        self.assertIn("round: 3/3", self.record("extra", self.git("rev-parse", "HEAD"), base=base))
        self.assertEqual(len(set(self.patches())), 3)

    def test_equal_patch_on_a_rewound_base_is_a_new_round(self):
        [(base, merged)] = behaviour.fixture_automatic_merges(self.checkout, self.env, self.base, self.head, 1)
        self.assertIn("round: 1/3", self.record("merged", merged, base=base))
        self.assertIn("round: 2/3", self.record("rewound", self.head, base=self.base))
        first, second = self.patches()
        self.assertEqual(first, second)

    def test_rebase_then_real_delta(self):
        self.scope()
        self.record("start", self.head)
        base, fixed = behaviour.fixture_rebase(self.checkout, self.env, self.base, self.head)
        rebased = self.git("rev-parse", fixed + "^")
        self.cli("scope", "--repo", str(self.checkout), "--base", base, "--head", rebased, "--ref", self.ref,
                 "--author", "pool-a:engine-a@high", "--author-role", "implementer")
        self.assertIn("round: 1/3", self.record("rebased", rebased, "--rebase-from", self.head, base=base))
        self.assertIn("round: 2/3", self.record("fix", fixed, "--delta-from", rebased, base=base))
        first, second, third = self.patches()
        self.assertEqual(first, second)
        self.assertNotEqual(second, third)

    def test_changed_range_diffs_reach_cap_and_full_repeat_is_free(self):
        self.scope()
        self.record("start", self.head)
        old = f"{self.base}..{self.head}"
        for i in (1, 2):
            base, _ = behaviour.fixture_rebase(self.checkout, self.env, self.base, self.head,
                                                separate_fix=False, suffix=str(i))
            (self.checkout / "index.txt").write_text(f"after\nattempt {i}\n")
            self.git("commit", "-qam", f"attempt {i}", "--amend")
            head = self.git("rev-parse", "HEAD")
            self.cli("scope", "--repo", str(self.checkout), "--base", base, "--ref", self.ref,
                     "--author", "pool-a:engine-a@high", "--author-role", "implementer")
            out = self.record(f"comparison-{i}", head, "--rebase-from", old, "--finding-class", "security",
                              result="findings", base=base)
            self.assertIn(f"round: {i + 1}/3", out)
            if i == 1:
                self.assertIn("round: 2/3", self.record("repeat", head, base=base))
        self.assertIn("review-round --cap", out)
        self.assertIn("review-round --cap", self.record("extra", head, base=base, rc=1))

    def test_reverting_a_fix_consumes_another_round(self):
        self.scope()
        original = (self.checkout / "index.txt").read_text().rstrip("\n")
        for i, content in enumerate((None, "fix attempt B", original), 1):
            head = self.head if content is None else self.advance(content)
            out = self.record(f"attempt-{i}", head, "--finding-class", "security", result="findings")
            self.assertIn(f"round: {i}/3", out)
        self.assertEqual(self.patches()[0], self.patches()[2])
        self.assertIn("review-round --cap", out)
        self.assertIn("review-round --cap", self.record("extra", self.advance("fix attempt B"), rc=1))

    def check_merge_regression(self, mode):
        self.configure_target(f'- Repo-name: example\n- Review-options: {{"round_counting": "{mode}"}}\n')
        self.scope()
        self.record("original", self.head)
        base, head = behaviour.fixture_merge(self.checkout, self.env, self.base, self.head)
        self.range = ["--base", base, "--head", head]
        self.cli("scope", "--repo", str(self.checkout), "--base", base, "--ref", self.ref,
                 "--author", "pool-a:engine-a@high", "--author-role", "implementer")
        source = ("--merge-from", f"{self.base}..{self.head}")
        out = self.record("resolution", head, *source, "--finding-class", "follow-up",
                          base=base, result="regression")
        self.record("reroll", head, *source, base=base)
        self.assertIn("stop-and-redesign", out)
        self.assertIn("hold landing", self.land(risk="low", rc=3))

    def test_merge_regression_blocks_in_patch_mode(self):
        self.check_merge_regression("patch")

    def test_merge_regression_blocks_in_review_mode(self):
        self.check_merge_regression("review")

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

    def moving_target(self, choice):
        path = self.checkout / "index.txt"
        lines = [f"line {n}\n" for n in range(10)]
        self.base = self.advance("".join(lines).rstrip())
        self.git("update-ref", "refs/remotes/origin/main", self.base)
        heads = {}
        for ref, edit in (("PR-7", "A"), ("example#7", "B")):
            self.ref = ref
            self.git("checkout", "-q", "--detach", self.base)
            lines[5] = edit + "\n"
            heads[edit] = self.advance("".join(lines).rstrip())
            self.record(edit, heads[edit], "--finding-class", "security", result="findings")
        self.git("checkout", "-q", "--detach", self.base)
        path.write_text(path.read_text().replace("line 3", "updated context"))
        self.git("commit", "-qam", "move target")
        self.base = self.git("rev-parse", "HEAD")
        self.git("update-ref", "refs/remotes/origin/main", self.base)
        self.git("cherry-pick", heads[choice])
        self.ref = "PR-7"
        self.scope()
        return self.record("rebased", self.git("rev-parse", "HEAD"), "--finding-class", "security",
                           result="findings")

    def test_alternating_ref_spellings_cannot_hide_reverted_patch(self):
        out = self.moving_target("A")
        self.assertIn("round: 3/3", out)
        self.assertIn("review-round --cap", out)

    def test_clean_rebase_uses_immediate_predecessor_across_ref_spellings(self):
        out = self.moving_target("B")
        self.assertIn("round: 2/3", out)
        _, previous, current = self.patches()
        self.assertNotEqual(previous, current)
        rows = [row for row in map(json.loads, self.ledger.read_text().splitlines())
                if row["event"] == "review-round"]
        self.assertEqual(rows[-1]["preserved_from"], previous)
        cap = orch._sibling_module("orch_review_cap")
        self.assertEqual(cap.ordinary_rounds([rows[0], rows[-1]]), 2)
