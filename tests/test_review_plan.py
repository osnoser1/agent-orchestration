"""Replay advisory review plans through the landing verifier."""

from pathlib import Path
import unittest

from tests._isolation import isolate_module
from tests.test_land_receipts import ReceiptFixture

setUpModule = isolate_module


class ReviewPlan(ReceiptFixture, unittest.TestCase):
    def test_delta_plan_does_not_write_and_its_recording_clears_the_hold(self):
        original = self.head
        self.scope()
        self.record("finding", original, "--finding-class", "security", result="findings")
        current = self.advance("Fix the finding")
        before = self.ledger.read_bytes()
        files = set(self.root.iterdir())

        plan = self.land("--plan")
        self.assertIn(f"--delta-from {original}", plan)
        self.assertIn("--resolves finding", plan)
        self.assertNotIn("action: land now", plan)
        self.assertEqual(self.ledger.read_bytes(), before)
        self.assertEqual(set(self.root.iterdir()), files)
        self.assertNotIn("review plan:", self.land(rc=3))

        self.record("fix", current, "--delta-from", original, "--resolves", "finding")
        self.assertIn("action: run orch.py land-check", self.land("--plan"))
        self.assertIn("action: land now", self.land())

    def test_inline_advisory_keeps_the_same_landing_hold(self):
        self.scope()
        self.record("original", self.head)
        self.advance("Change")
        hold = self.land(rc=3).splitlines()[-1]
        Path(self.env["AGENT_ORCHESTRATION_ASSETS"]).write_text(
            "preferences: {review: {chain_plan: advisory}}\n", encoding="utf-8")
        result = self.land(rc=3)
        self.assertIn("review plan:", result)
        self.assertEqual(result.splitlines()[-1], hold)

    def test_dirty_checkout_requires_a_clean_review_tree(self):
        self.scope()
        self.record("original", self.head)
        (self.checkout / "index.txt").write_text("uncommitted change\n", encoding="utf-8")
        plan = self.land("--plan")
        self.assertIn("clean checkout", plan)
        self.assertNotIn("action: run orch.py land-check", plan)

    def test_resolved_intermediate_finding_is_not_reopened(self):
        self.review_limit(12)
        original = self.head
        self.scope()
        self.record("original", original)
        intermediate = self.advance("Intermediate")
        self.record("finding", intermediate, "--finding-class", "security", result="findings")
        fixed = self.advance("Resolved")
        self.record("fix", fixed, "--delta-from", intermediate, "--resolves", "finding")
        current = self.advance("Follow-up")
        pending = self.land("--plan")
        self.assertIn(f"--delta-from {fixed}", pending)
        self.assertNotIn("--resolves", pending)
        self.record("wide", current, "--delta-from", original)

        plan = self.land("--plan")
        self.assertNotIn("--resolves", plan)
        self.assertIn("action: run orch.py land-check", plan)
        self.assertIn("action: land now", self.land())

    def test_mode_only_and_submodule_changes_require_a_delta(self):
        self.review_limit(12)
        self.policy.write_text(
            self.policy.read_text().replace('{"cross_family_high_risk": true}',
                                            '{"cross_family_high_risk": true, "text_only_paths": ["index.txt", "module"]}'),
            encoding="utf-8",
        )
        original = prior = self.head
        self.scope()
        self.record("original", original)
        for kind, git_args in (
            ("mode", ("update-index", "--chmod=+x", "index.txt")),
            ("gitlink", ("update-index", "--add", "--cacheinfo", f"160000,{original},module")),
            ("gitlink-update", ("update-index", "--cacheinfo", f"160000,{self.base},module")),
        ):
            with self.subTest(kind=kind):
                self.git(*git_args)
                self.git("commit", "-qm", kind)
                self.head = self.git("rev-parse", "HEAD")
                self.range = ["--base", self.base, "--head", self.head]
                # Check the committed tree, including the intentional executable bit.
                self.git("checkout-index", "-f", "index.txt")
                (self.checkout / "module").mkdir(exist_ok=True)
                self.scope()
                self.assertIn(f"--delta-from {prior}", self.land("--plan"))
                self.assertIn("action: hold landing", self.land(rc=3))
                self.record(kind, self.head, "--delta-from", prior)
                self.assertIn("action: land now", self.land())
                prior = self.head

    def test_stale_target_gets_an_update_and_a_fresh_plan(self):
        from tests.test_behaviour import behaviour

        self.scope()
        self.record("original", self.head)
        [(tip, _)] = behaviour.fixture_automatic_merges(self.checkout, self.env, self.base, self.head, 1)
        self.git("checkout", "-q", "--detach", self.head)
        behaviour.fixture_target(self.checkout, self.env, tip)
        plan = self.land("--plan")
        self.assertIn(f"merge --no-edit --no-ff {tip}", plan)
        retry = next(line for line in plan.splitlines() if line.startswith("2. "))
        self.assertIn("land-check --plan", retry)
        self.assertNotIn("--head", retry)
        self.assertIn("action: hold landing", self.land(rc=3))
        self.git("merge", "--no-edit", "--no-ff", tip)
        self.range = []
        self.assertIn("action: run orch.py land-check", self.land("--plan"))
        self.assertIn("action: land now", self.land())

    def test_canonical_and_short_labels_stay_in_separate_scopes(self):
        import json

        self.git("remote", "add", "origin", "https://github.com/team/example")
        self.ref = "github.com/team/example#7"
        self.scope()
        self.record("canonical-review", self.head)
        self.ref = "PR-7"
        plan = self.land("--plan")
        self.assertIn("matching range recorded under github.com/team/example#7", plan)
        self.assertIn("--ref 'github.com/team/example#7' --target 'github.com/team/example#7' --adapter github", plan)

        self.record("legacy-review", self.head, "--finding-class", "security", result="findings")
        self.ref = "github.com/team/example#7"
        forge = self.root / "state.json"
        forge.write_text(json.dumps(dict(repo="github.com/team/example", target=self.ref, base=self.base,
                                         base_ref="main", head=self.head)), encoding="utf-8")
        receipt = self.root / "receipt.json"
        self.range = []
        plan = self.land("--plan", "--target", self.ref, "--forge-state", str(forge),
                         "--write-receipt", str(receipt), risk="low")
        self.assertIn("action: run orch.py land-check", plan)
        self.assertNotIn("legacy-review", plan)
        self.assertFalse(receipt.exists())
        self.land("--target", self.ref, "--forge-state", str(forge), "--write-receipt", str(receipt), risk="low")
        self.assertTrue(receipt.exists())

    def test_post_merge_fix_keeps_order_and_requires_a_resolution_review(self):
        from tests import test_merge_update_226

        self.review_limit(12)
        old_base, old_head = self.base, self.head
        self.scope()
        self.record("finding", old_head, "--finding-class", "security", result="findings")
        _, self.base, merge = test_merge_update_226.MergeUpdate.merge_update(self, False, evil=True)
        fixed = self.advance("Fix after merge")
        self.assertIn("action: hold landing", self.land(rc=3))

        plan = self.land("--plan")
        merge_command, fix_command = (line for line in plan.splitlines() if " orch.py review-round " in line)
        self.assertIn(f"--head {merge} --merge-from {old_base}..{old_head}", merge_command)
        self.assertNotIn("--resolves", merge_command)
        self.assertIn(f"--head {fixed} --delta-from {merge}", fix_command)
        self.assertIn("--resolves finding", fix_command)
        self.record("resolution", merge, "--merge-from", f"{old_base}..{old_head}")
        self.assertIn("--resolves finding", self.land("--plan"))
        self.record("fix", fixed, "--delta-from", merge, "--resolves", "finding")
        self.assertIn("action: land now", self.land())

    def test_rebase_plans_scope_then_exact_range_diff(self):
        from tests.test_behaviour import behaviour

        self.scope()
        self.record("original", self.head)
        old = f"{self.base}..{self.head}"
        base, head = behaviour.fixture_rebase(self.checkout, self.env, self.base, self.head, separate_fix=False)
        self.range = ["--base", base, "--head", head]
        plan = self.land("--plan")
        self.assertIn("1. orch.py scope", plan)
        self.assertIn(f"--base {base} --head {head}", plan)
        self.assertIn("2. orch.py land-check --plan", plan)

        self.cli("scope", "--repo", str(self.checkout), "--base", base, "--ref", self.ref,
                 "--author", "pool-a:engine-a@high", "--author-role", "implementer")
        self.assertIn(f"--rebase-from {old}", self.land("--plan"))
        self.assertIn("action: hold landing", self.land(rc=3))
        self.record("rebased", head, "--rebase-from", old, base=base)
        self.assertIn("action: land now", self.land())

    def test_full_plan_is_read_only_and_rejects_landing_operations(self):
        self.scope()
        before = self.ledger.read_bytes()
        plan = self.land("--plan")
        self.assertIn(f"--base {self.base} --head {self.head}", plan)
        self.assertNotIn("--delta-from", plan)
        self.assertNotIn("action: land now", plan)
        self.assertIn("preflight arguments", self.land("--plan", "--operation", "merge", rc=1))
        self.assertEqual(before, self.ledger.read_bytes())

    def test_equivalent_rebase_carries_review_across_merges_in_target_history(self):
        old_base, old_head = self.base, self.head
        self.scope()
        self.record("original", old_head)
        self.git("checkout", "-q", "--detach", old_base)
        self.git("commit", "--allow-empty", "-qm", "Side branch")
        side = self.git("rev-parse", "HEAD")
        self.git("checkout", "-q", "--detach", old_base)
        self.git("commit", "--allow-empty", "-qm", "Target update")
        self.git("merge", "-q", "--no-ff", "-m", "Merge side into target", side)
        self.base = self.git("rev-parse", "HEAD")
        self.git("update-ref", "refs/remotes/origin/main", self.base)
        self.git("cherry-pick", old_head)
        self.head = self.git("rev-parse", "HEAD")
        self.range = ["--base", self.base, "--head", self.head]
        self.scope()

        plan = self.land("--plan")
        self.assertIn("equivalent patch", plan)
        self.assertIn("action: run orch.py land-check", plan)
        self.assertNotIn("orch.py review-round", plan)
        self.assertIn("action: land now", self.land())

    def test_rebase_and_linear_fix_are_recorded_with_one_planned_round(self):
        import shlex

        old_head = self.head
        old = f"{self.base}..{old_head}"
        self.scope()
        self.record("original", old_head)
        self.git("checkout", "-q", "--detach", self.base)
        self.git("commit", "--allow-empty", "-qm", "Target update")
        self.base = self.git("rev-parse", "HEAD")
        self.git("update-ref", "refs/remotes/origin/main", self.base)
        self.git("cherry-pick", old_head)
        rebased = self.git("rev-parse", "HEAD")
        self.advance("Fix on top of the rebase")
        self.assertIn("action: hold landing", self.land(rc=3))

        plan = self.land("--plan")
        self.assertIn(f"git -C {self.checkout} diff {rebased} {self.head}", plan)
        (step,) = (line.split(". ", 1)[1] for line in plan.splitlines() if " orch.py review-round " in line)
        self.assertIn(f"--rebase-from {old} --delta-from {rebased}", step)
        self.assertIn('--from-report "$REVIEW_REPORT_FILE"', step)
        report = self.root / "review.txt"
        report.write_text("VERDICT: clean\n", encoding="utf-8")
        values = {"$REVIEW_RUN_ID": "combined", "$REVIEWER": "pool-b:engine-b@high",
                  "$REVIEW_REPORT_FILE": str(report), "$REVIEW_EVIDENCE": "range-diff:reviewed"}
        command = shlex.split(step)
        self.cli(command[1], *(values.get(arg, arg) for arg in command[2:]))
        self.assertIn("action: run orch.py land-check", self.land("--plan"))
        self.assertIn("action: land now", self.land())
