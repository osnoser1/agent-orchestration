"""Post-cap review routes for target branch updates."""

import json
import shlex
import subprocess
import unittest

from tests._isolation import isolate_module
from tests.test_land_receipts import ReceiptFixture, behaviour

setUpModule = isolate_module


class CapMerge(ReceiptFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.pin_final_review()

    def pin_final_review(self):
        self.old = self.base, self.head
        self.ledger.write_text("".join(json.dumps(row) + "\n" for row in (
            dict(event="review-cap", repo="example", ref=self.ref, decision="final-review", worker_run="final",
                 base=self.base, head=self.head),
        )))
        self.scope()
        self.record("final", self.head)

    def update(self, base, head):
        self.base, self.head = base, head
        self.range = ["--base", base, "--head", head]
        behaviour.fixture_target(self.checkout, self.env, base)
        self.scope()

    def merge(self):
        return behaviour.fixture_automatic_merges(self.checkout, self.env, *self.old, 1)[0]

    def select(self, *args, rc=0):
        return self.cli("select", "--role", "reviewer", "--repo-dir", str(self.checkout), "--ref", self.ref,
                        "--implementer", "engine-a", "--available", "pool-a:engine-a,pool-b:engine-b",
                        "--risk", "high", "--complexity", "standard", *args, rc=rc)

    def test_merge_resolution_receipt_clears_cap(self):
        self.update(*self.merge())
        self.assertEqual(self.git("show", "--remerge-diff", "--format=", self.head), "")
        action = self.land(rc=3)
        self.assertIn("--merge-from " + "..".join(self.old), action)
        self.assertIn("select --final-review", action)
        self.assertIn("--merge-from", self.cli("review-round", "--cap", "--repo-dir", str(self.checkout),
                                              "--ref", self.ref, *self.range, rc=3))
        self.select(rc=3)
        selected = self.select("--final-review", "--run-id", "update-selection", *self.range)
        dispatch = shlex.split(selected.split("bind its run with orch.py ", 1)[1])
        self.assertEqual(dispatch[dispatch.index("--base") + 1], self.base)
        self.assertEqual(dispatch[dispatch.index("--head") + 1], self.head)
        self.cli("dispatch-check", "--final-review", "--repo-dir", str(self.checkout), "--ref", self.ref,
                 "--role", "reviewer", "--expected", "pool-b:engine-b@high", "--worker-run", "merge-review", *self.range)
        self.assertIn("--merge-from", self.record("wrong-scope", self.head, "--rebase-from", "..".join(self.old), rc=1))
        self.assertIn("review complete", self.record("merge-review", self.head, "--merge-from", "..".join(self.old)))
        self.assertIn("land now", self.land())
        self.git("commit", "--allow-empty", "-m", "Advance beyond the reviewed merge")
        self.update(self.base, self.git("rev-parse", "HEAD"))
        self.land(rc=3)

    def test_second_target_merge_uses_the_reviewed_merge_as_source(self):
        first, second = behaviour.fixture_automatic_merges(self.checkout, self.env, *self.old, 2)
        self.git("checkout", "--detach", first[1])
        self.update(*first)
        self.record("first", self.head, "--merge-from", "..".join(self.old))
        self.assertIn("land now", self.land())
        self.git("checkout", "--detach", second[1])
        self.update(*second)
        for chaining in ("true", "false"):
            with self.subTest(chaining=chaining):
                self.policy.write_text(f'- Repo-name: example\n- Review-options: {{"chain_automatic_merges":{chaining}}}\n')
                action = self.land(rc=3)
                self.assertIn("--merge-from " + "..".join(first), action)
                self.assertNotIn("--rebase-from", action)
        self.record("second", self.head, "--merge-from", "..".join(first))
        self.assertIn("land now", self.land())

    def test_nonqualifying_receipt_allows_another_reviewer(self):
        self.ledger.write_text("")
        self.record("initial", self.head, result="findings")
        self.review_limit(1)
        self.cli("review-round", "--cap", "--repo-dir", str(self.checkout), "--ref", self.ref, *self.range)
        self.cli("dispatch-check", "--final-review", "--repo-dir", str(self.checkout), "--ref", self.ref,
                 "--role", "reviewer", "--expected", "pool-b:engine-b@high", "--worker-run", "final")
        self.scope()
        self.record("final", self.head)
        self.update(*self.merge())
        source = ("--merge-from", "..".join(self.old))
        self.record("same-family", self.head, *source, reviewer="pool-a:engine-a-review@high")
        self.land(rc=3)
        self.assertIn("dispatch reviewer pool-b/engine-b", self.select("--final-review", *self.range))
        self.record("cross-family", self.head, *source)
        self.assertIn("land now", self.land())

    def test_rebase_update_can_select_a_reviewer(self):
        tip, _ = self.merge()
        self.git("checkout", "--detach", self.old[1])
        self.git("rebase", "--onto", tip, self.old[0])
        self.update(tip, self.git("rev-parse", "HEAD"))
        self.assertIn("select --final-review", self.land(rc=3))
        self.select("--final-review", *self.range)

    def test_conflicted_merge_that_changes_the_patch_holds(self):
        self.update(*behaviour.fixture_merge(self.checkout, self.env, *self.old))
        self.assertTrue(self.git("show", "--remerge-diff", "--format=", self.head))
        self.assertIn("--close-and-redesign", self.land(rc=3))
        self.select("--final-review", *self.range, rc=3)
        self.assertIn("--close-and-redesign",
                      self.record("conflicted", self.head, "--merge-from", "..".join(self.old), rc=1))

    def merge_with_manual_resolution(self):
        self.git("checkout", "--detach", self.old[0])
        path = self.checkout / "long.txt"
        original = "".join(f"line {index}\n" for index in range(20))
        path.write_text(original)
        (self.checkout / ".gitattributes").write_text("long.txt -merge\n")
        self.git("add", "long.txt", ".gitattributes")
        self.git("commit", "-m", "Require manual merges of long.txt")
        self.base = self.git("rev-parse", "HEAD")
        changed = original.replace("line 0", "feature line")
        path.write_text(changed)
        self.git("commit", "-am", "Feature")
        self.head = self.git("rev-parse", "HEAD")
        self.pin_final_review()

        self.git("checkout", "--detach", self.base)
        path.write_text(original + "upstream line\n")
        self.git("commit", "-am", "Target update")
        tip = self.git("rev-parse", "HEAD")
        self.git("checkout", "--detach", self.head)
        with self.assertRaises(subprocess.CalledProcessError) as conflict:
            self.git("merge", "--no-ff", "-m", "Merge the target", tip)
        self.assertEqual(conflict.exception.returncode, 1)
        path.write_text(changed + "upstream line\n")
        self.git("add", "long.txt")
        self.git("commit", "--no-edit")
        self.update(tip, self.git("rev-parse", "HEAD"))
        self.assertTrue(self.git("show", "--remerge-diff", "--format=", self.head))

    def test_conflict_with_unchanged_patch_still_needs_a_clean_resolution_review(self):
        self.merge_with_manual_resolution()
        self.assertIn("review the merge resolution", self.land(rc=3))
        merge_from = ("--merge-from", "..".join(self.old))
        self.assertIn("requires a clean result", self.record("findings", self.head, *merge_from, result="findings", rc=1))
        self.land(rc=3)
        self.record("reviewed-resolution", self.head, *merge_from)
        self.assertIn("land now", self.land())

    def test_manual_resolution_requires_an_eligible_reviewer_with_either_chain_policy(self):
        self.merge_with_manual_resolution()
        source = "..".join(self.old)

        def set_chaining(enabled):
            options = {"cross_family_high_risk": True, "chain_automatic_merges": enabled}
            self.policy.write_text(f"- Repo-name: example\n- Review-options: {json.dumps(options)}\n")

        for run, reviewer in (("author", "engine-a"), ("same-family", "engine-a-review")):
            set_chaining(False)
            self.record(run, self.head, "--merge-from", source, reviewer=f"pool-a:{reviewer}@high")
            for chaining in (False, True):
                with self.subTest(reviewer=reviewer, chaining=chaining):
                    set_chaining(chaining)
                    action = self.land(rc=3)
                    self.assertIn("select --final-review", action)
                    self.assertIn(f"--base {self.base} --head {self.head}", action)
                    self.assertIn("--merge-from " + source, action)
        set_chaining(False)
        self.record("eligible", self.head, "--merge-from", source)
        self.assertIn("land now", self.land())
        self.record("later", self.head, "--merge-from", source, reviewer="pool-a:engine-a-review@high")
        self.assertIn("land now", self.land())
        set_chaining(True)
        self.assertIn("land now", self.land())

    def test_later_automatic_merge_cannot_hide_an_unreviewed_resolution(self):
        self.merge_with_manual_resolution()
        self.policy.write_text('- Repo-name: example\n- Review-options: {"cross_family_high_risk":true,'
                               '"chain_automatic_merges":false}\n')
        self.record("author", self.head, "--merge-from", "..".join(self.old), reviewer="pool-a:engine-a@high")
        manual = self.base, self.head
        self.update(*behaviour.fixture_automatic_merges(self.checkout, self.env, *manual, 1)[0])
        self.record("second", self.head, "--merge-from", "..".join(manual))
        action = self.land(rc=3)
        self.assertIn(f"--base {manual[0]} --head {manual[1]}", action)
        self.assertIn("--merge-from " + "..".join(self.old), action)

    def test_merge_with_extra_changes_requires_redesign(self):
        tip, _ = self.merge()
        (self.checkout / "extra.txt").write_text("Change introduced by the merge\n")
        self.git("add", "extra.txt")
        self.git("commit", "--amend", "--no-edit")
        self.update(tip, self.git("rev-parse", "HEAD"))
        self.assertIn("--close-and-redesign", self.land(rc=3))
        self.assertIn("--close-and-redesign",
                      self.record("changed-patch", self.head, "--merge-from", "..".join(self.old), rc=1))

    def test_clean_merge_of_another_branch_cannot_supply_target_evidence(self):
        _, merge = self.merge()
        self.git("checkout", "--detach", self.old[0])
        (self.checkout / "target.txt").write_text("Target-only change\n")
        self.git("add", "target.txt")
        self.git("commit", "-m", "Advance the actual target")
        target = self.git("rev-parse", "HEAD")
        self.git("checkout", "--detach", merge)
        self.update(target, merge)
        self.assertNotIn("--merge-from", self.land(rc=3))
        self.assertIn(f"is not reachable from {target}",
                      self.record("wrong-target", merge, "--merge-from", "..".join(self.old), rc=1))
