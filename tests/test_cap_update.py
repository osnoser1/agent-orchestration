"""Follow the exact post-cap review route against disposable Git histories."""

import json
from pathlib import Path
import shlex
import subprocess
import unittest
from unittest import mock

from tests._isolation import isolate_module
from tests._orch_test_support import orch
from tests.test_land_receipts import INPUTS, ReceiptFixture
from tests import test_merge_update_226

setUpModule = isolate_module


class CleanUpdate(unittest.TestCase):
    def test_merge_tree_error_rejects_even_a_matching_tree(self):
        update = orch._sibling_module("orch_cap_update")
        final = {"base": "a" * 40, "head": "b" * 40}
        tree = "c" * 40
        for rc in (1, 128, 129):
            with self.subTest(rc=rc), mock.patch.object(orch, "_git", side_effect=[(rc, tree), (0, tree)]):
                self.assertFalse(update._matches_clean_update(orch, ".", final, "d" * 40, "e" * 40))


class ReviewSelection(ReceiptFixture, unittest.TestCase):
    def test_unpinned_reviewer_can_record_range(self):
        args = ["--repo-dir", str(self.checkout), "--ref", self.ref]
        self.scope()
        self.cli("select", "--role", "reviewer", *args, "--run-id", "pick", "--implementer", "engine-a",
                 "--complexity", "hard", "--risk", "high", "--available", "pool-b:engine-b")
        observation = dict(run="worker", provider="pool-b", model="engine-b", effort="high", service_tier="default")
        (self.root / "observed.json").write_text(json.dumps(observation))
        self.cli("dispatch-check", *args, "--selection", "pick", "--observed", "observed.json")
        self.cli("review-round", *args, *self.range, "--selection", "pick", "--implementer", "engine-a",
                 "--result", "clean", "--evidence", "tests:passed")
        self.assertIn("run worker", self.land())


class CapUpdate(ReceiptFixture, unittest.TestCase):
    merge_update = test_merge_update_226.MergeUpdate.merge_update

    def setUp(self):
        super().setUp()
        self.git("checkout", "--detach", self.base)
        self.long = self.checkout / "long.txt"
        self.long.write_text("".join(f"line {i}\n" for i in range(20)))
        (self.checkout / ".gitattributes").write_text("long.txt -merge\n")
        self.git("add", "long.txt", ".gitattributes")
        self.git("commit", "-m", "Require manual resolution")
        self.base = self.git("rev-parse", "HEAD")
        self.git("update-ref", "refs/remotes/origin/main", self.base)
        self.git("checkout", self.head, "--", "index.txt")
        self.git("commit", "-m", "Index change")
        self.first_commit = self.git("rev-parse", "HEAD")
        self.long.write_text(self.long.read_text().replace("line 0", "feature line"))
        self.git("commit", "-am", "Feature")
        self.head = self.git("rev-parse", "HEAD")
        self.range = ["--base", self.base, "--head", self.head]
        self.pin_review()

    def pin_review(self, *, pending=False):
        self.scope()
        self.review_limit(1)
        self.record("initial", self.head, result="findings")
        args = ["--repo-dir", str(self.checkout), "--ref", self.ref]
        self.cli("review-round", "--cap", *args, *self.range)
        if pending:
            return
        self.cli("dispatch-check", "--final-review", *args, "--role", "reviewer",
                 "--expected", "pool-b:engine-b@high", "--worker-run", "final")
        self.record("final", self.head)

    def pending_fix(self, policy="once", *, bound=None):
        self.ref = "EX-800"
        self.pin_review(pending=True)
        self.post_cap_policy(policy)
        if bound:
            self.bind_pinned(bound)
        self.pinned = self.head
        self.advance("fix the finding")

    def post_cap_policy(self, value):
        extra = f", post_cap_fix_review: {value}" if value else ""
        Path(self.env["AGENT_ORCHESTRATION_ASSETS"]).write_text(f"preferences: {{review: {{max_rounds: 1{extra}}}}}\n")

    def bind_pinned(self, run):
        return self.cli("dispatch-check", "--final-review", "--repo-dir", str(self.checkout), "--ref", self.ref,
                        "--role", "reviewer", "--expected", "pool-b:engine-b@high", "--worker-run", run)

    def cap(self, *options, rc=0):
        return self.cli("review-round", "--cap", "--repo-dir", str(self.checkout), "--ref", self.ref, *options, rc=rc)

    def land_from_checkout(self, rc=0):
        return self.cli("land-check", "--repo", str(self.checkout), "--ref", self.ref, "--risk", "high", rc=rc)

    def fix_chain(self, offers="pool-a:engine-a,pool-b:engine-b"):
        action = self.land("--available", offers, rc=3).splitlines()[-1]
        return [shlex.split(part.removeprefix("run orch.py ")) for part in action.split("; ")
                if part.startswith("run orch.py ")]

    def observe(self, dispatch, run):
        observation = dict(run=run, provider="pool-b", model="engine-b", effort="high", service_tier="default")
        (self.root / dispatch[dispatch.index("--observed") + 1]).write_text(json.dumps(observation))

    def bound_record(self, action):
        self.assertNotIn("select --role reviewer", action)
        return shlex.split(action.split("run orch.py ", 1)[1].split("; run orch.py land-check")[0])

    def rebase_onto_new_main(self, name):
        old_base, old_head = self.base, self.head
        self.git("checkout", "--quiet", "--detach", old_base)
        (self.checkout / name).write_text("upstream\n")
        self.git("add", name)
        self.git("commit", "-qm", name)
        self.base = self.git("rev-parse", "HEAD")
        self.git("update-ref", "refs/remotes/origin/main", self.base)
        self.git("cherry-pick", f"{old_base}..{old_head}")
        self.head = self.git("rev-parse", "HEAD")
        self.range = ["--base", self.base, "--head", self.head]
        self.scope()

    def test_first_final_on_fix_lands_once(self):
        self.pending_fix()
        review, land = self.bind_update()
        self.assertIn("orch.py land-check", self.cli(*review))
        landed = self.cli(*land)
        self.assertIn("land now", landed)
        self.assertNotIn("--close-and-redesign", landed)
        self.advance("second change")
        replay = self.cli(*land, rc=3).splitlines()[-1]
        self.assertIn("checkout is at another PR head", replay)
        self.assertNotIn("--close-and-redesign", replay)
        self.assertIn("--close-and-redesign", self.land(rc=3))
        self.assertIn("--close-and-redesign", self.record("another", self.head, rc=1))
        self.assertIn("--close-and-redesign", self.cap(*self.range, rc=3))

    def test_target_update_after_fix_review_redesigns(self):
        self.pending_fix()
        review, land = self.bind_update()
        self.cli(*review)
        self.rebase_onto_new_main("upstream-after-fix.txt")
        self.assertIn("--close-and-redesign", self.land("--available", "pool-a:engine-a,pool-b:engine-b", rc=3))

    def test_stale_bound_worker_cannot_consume_fix_review(self):
        self.pending_fix(bound="old-worker")
        before = self.ledger.read_text()
        self.assertIn("select --role reviewer", self.record("old-worker", self.head, rc=1))
        self.assertEqual(self.ledger.read_text(), before)
        review, land = self.bind_update()
        before = self.ledger.read_text()
        self.assertIn("reviewer run run-api is bound", self.record("old-worker", self.pinned, rc=1))
        self.assertEqual(self.ledger.read_text(), before)
        self.assertIn("reviewer run run-api is bound", self.cap())
        self.cli(*review)
        self.assertIn("land now", self.cli(*land))

    def test_fix_findings_are_terminal(self):
        self.pending_fix()
        review, land = self.bind_update()
        (self.root / review[review.index("--from-report") + 1]).write_text(
            "VERDICT: findings\nFINDINGS: regression-vs-base=1\n")
        self.assertIn("close or park the PR", self.cli(*review))
        self.assertIn("--close-and-redesign", self.cli(*land, rc=3))
        self.assertIn("review-round --cap", self.record("retry", self.head, rc=1))

    def test_fix_requires_full_current_range(self):
        old = self.head
        self.pending_fix()
        review, _ = self.bind_update()
        self.assertIn("recover the full range with orch.py land-check",
                      self.record("run-api", self.head, base=self.first_commit, rc=1))
        for flag, value in (("--head", old), ("--base", self.first_commit), ("--delta-from", old)):
            with self.subTest(flag=flag):
                wrong = review.copy()
                if flag in wrong:
                    wrong[wrong.index(flag) + 1] = value
                else:
                    wrong.extend([flag, value])
                self.assertIn("orch.py", self.cli(*wrong, rc=1))
                hold = self.land(rc=3).splitlines()[-1]
                self.assertIn("reviewer run run-api is bound", hold)
                self.assertNotIn("--close-and-redesign", hold)

    def test_fix_rejects_implementer_run(self):
        self.pending_fix()
        with self.ledger.open("a") as stream:
            print(json.dumps(dict(event="complete", repo="example", ref=self.ref, role="implementer",
                                  run_id="run-api", model="engine-a")), file=stream)
        review, _ = self.bind_update()
        self.assertIn("select --role reviewer", self.cli(*review, rc=1))

    def test_fix_rejects_the_implementer_family(self):
        self.pending_fix()
        select = self.fix_chain("pool-a:engine-a")[0]
        self.assertIn("independent reviewer", self.cli(*select, rc=3))
        self.bind_update()
        before = self.ledger.read_text()
        self.assertIn("select --role reviewer", self.record("run-api", self.head, reviewer="pool-a:engine-a@high", rc=1))
        self.assertEqual(self.ledger.read_text(), before)

    def test_second_reviewer_cannot_replace_a_bound_fix_review(self):
        self.pending_fix()
        first = self.fix_chain()
        self.cli(*first[0])
        second = self.fix_chain()
        self.assertNotEqual(first[0], second[0])
        self.cli(*second[0])
        self.observe(first[1], "w1")
        self.assertIn("dispatch verified", self.cli(*first[1]))
        self.observe(second[1], "w2")
        self.assertIn("reviewer run w1 is bound", self.cli(*second[1], rc=3))
        retry = first[0].copy()
        retry[retry.index("--run-id") + 1] = "another-selection"
        self.assertIn("reviewer run w1 is bound", self.cli(*retry, rc=3))
        record = self.bound_record(self.land("--available", "pool-a:engine-a,pool-b:engine-b", rc=3).splitlines()[-1])
        self.assertIn("w1", record)
        (self.root / second[2][second[2].index("--from-report") + 1]).write_text("VERDICT: clean\n")
        self.assertIn("orch.py", self.cli(*second[2], rc=1))
        (self.root / record[record.index("--from-report") + 1]).write_text(
            "VERDICT: findings\nFINDINGS: regression-vs-base=1\n")
        self.assertIn("close or park the PR", self.cli(*record))
        self.assertIn("--close-and-redesign", self.land(rc=3))
        before = self.ledger.read_text()
        self.cli(*second[2], rc=1)
        self.assertIn("review-round --cap", self.cli(*second[1], rc=3))
        self.assertEqual(self.ledger.read_text(), before)

    def test_returning_head_keeps_the_first_fix_reviewer(self):
        self.pending_fix()
        first, _ = self.bind_update(run="w1")
        (self.root / first[first.index("--from-report") + 1]).write_text(
            "VERDICT: findings\nFINDINGS: regression-vs-base=1\n")
        returned = self.head
        self.advance("temporary change")
        self.bind_update(run="w2")
        self.git("checkout", "--quiet", "--detach", returned)
        self.head, self.range[-1] = returned, returned
        hold = self.land("--available", "pool-a:engine-a,pool-b:engine-b", rc=3).splitlines()[-1]
        self.assertIn("reviewer run w1 is bound", hold)
        self.assertIn("--run-id w1", hold)
        self.assertIn("reviewer run w1 is bound", self.cap(*self.range, rc=3))
        before = self.ledger.read_text()
        replacement = self.cli("select", "--final-review", "--role", "reviewer", "--repo-dir", str(self.checkout),
                               "--ref", self.ref, *self.range, "--run-id", "w3-selection", "--implementer", "engine-a",
                               "--complexity", "hard", "--risk", "high",
                               "--available", "pool-a:engine-a,pool-b:engine-b", rc=3)
        self.assertIn("reviewer run w1 is bound", replacement)
        self.assertIn("reviewer run w1 is bound", self.record("w3", self.head, rc=1))
        self.assertEqual(self.ledger.read_text(), before)
        self.assertIn("close or park the PR", self.cli(*first))
        self.assertIn("--close-and-redesign", self.land(rc=3))

    def assert_equivalent_binding_reviews_the_pinned_range(self, binding_policy):
        self.ref = "EX-800"
        self.pin_review(pending=True)
        self.post_cap_policy(binding_policy)
        pinned_base, pinned_head = self.base, self.head
        self.rebase_onto_new_main("upstream.txt")
        args = ["--repo-dir", str(self.checkout), "--ref", self.ref, *self.range]
        self.cli("select", "--final-review", "--role", "reviewer", *args, "--run-id", "pick", "--implementer", "engine-a",
                 "--complexity", "hard", "--risk", "high", "--available", "pool-a:engine-a,pool-b:engine-b")
        self.observe(["--observed", "pick.json"], "run-api")
        self.cli("dispatch-check", "--final-review", *args, "--selection", "pick", "--observed", "pick.json")
        self.post_cap_policy("once")
        brief = self.cap()
        self.assertIn(f"review range: {pinned_base}..{pinned_head} (full)", brief)
        self.assertIn(f"--base {pinned_base} --head {pinned_head} --run-id run-api", brief)
        self.assertIn(f"--base {pinned_base} --head {pinned_head}", self.record("run-api", self.head, rc=1))
        self.assertIn("review cap: EX-800: land", self.record("run-api", pinned_head, base=pinned_base))

    def test_equivalent_range_binding_reviews_the_pinned_range(self):
        self.assert_equivalent_binding_reviews_the_pinned_range("once")

    def test_existing_equivalent_range_binding_reviews_the_pinned_range(self):
        self.assert_equivalent_binding_reviews_the_pinned_range(None)

    def assert_pinned_route_off_the_pr(self, policy):
        self.ref = "EX-800"
        self.pin_review(pending=True)
        self.post_cap_policy(policy)
        self.bind_pinned("final")
        self.git("checkout", "--quiet", "--detach", self.base)
        brief = self.cap()
        self.assertIn(f"review range: {self.base}..{self.head} (full)", brief)
        self.assertIn("--run-id final", brief)
        self.assertNotIn("--close-and-redesign", self.land_from_checkout(rc=3))
        self.assertIn("review cap: EX-800: land", self.record("final", self.head))
        self.assertIn("orch.py land-check", self.cap())
        self.assertNotIn("--close-and-redesign", self.land_from_checkout(rc=3))
        self.assertIn("land now", self.land())

    def test_checkout_off_the_pr_keeps_the_pinned_route(self):
        self.assert_pinned_route_off_the_pr("once")

    def test_checkout_off_the_pr_keeps_the_pinned_route_without_fix_reviews(self):
        self.assert_pinned_route_off_the_pr(None)

    def test_fix_route_uses_the_explicit_head_off_the_pr(self):
        self.pending_fix()
        self.git("checkout", "--quiet", "--detach", self.base)
        self.assertIn('--head "$PR_HEAD"', self.land_from_checkout(rc=3).splitlines()[-1])
        review, land = self.bind_update()
        self.git("checkout", "--quiet", "--detach", self.pinned)
        self.assertIn("checkout is at another PR head", self.cli(*review, rc=1))
        self.git("checkout", "--quiet", "--detach", self.base)
        self.cli(*review)
        self.assertIn("land now", self.cli(*land))

    def assert_preserved_rebases_keep_the_pinned_route(self, policy):
        self.ref = "EX-800"
        self.pin_review(pending=True)
        self.post_cap_policy(policy)
        self.bind_pinned("final")
        pinned_base, pinned_head = self.base, self.head
        self.rebase_onto_new_main("upstream-1.txt")
        hold = self.land("--available", "pool-a:engine-a,pool-b:engine-b", rc=3).splitlines()[-1]
        self.assertIn("review-round --cap", hold)
        self.assertNotIn("--close-and-redesign", hold)
        self.assertIn(f"review range: {pinned_base}..{pinned_head} (full)", self.cap())
        self.assertIn("review cap: EX-800: land", self.record("final", pinned_head, base=pinned_base))
        self.route()
        self.rebase_onto_new_main("upstream-2.txt")
        self.route(run="run-api-2")

    def test_preserved_rebases_keep_the_pinned_route(self):
        self.assert_preserved_rebases_keep_the_pinned_route("once")

    def test_preserved_rebase_keeps_the_pinned_route_without_fix_reviews(self):
        self.assert_preserved_rebases_keep_the_pinned_route(None)

    def assert_fix_review_disabled(self):
        hold = self.land("--available", "pool-a:engine-a,pool-b:engine-b", rc=3).splitlines()[-1]
        self.assertIn("review-round --cap", hold)
        self.assertNotIn("--close-and-redesign", hold)
        self.assertIn(f"review range: {self.base}..{self.pinned} (full)", self.cap(*self.range))
        self.bind_pinned("final")
        self.assertIn("review cap: EX-800: land", self.record("final", self.pinned))
        self.assertIn("PR patch changed after the cap (index.txt)", self.land(rc=3))

    def test_fix_review_disabled(self):
        self.pending_fix("never")
        self.assert_fix_review_disabled()

    def test_fix_review_disabled_by_default(self):
        self.pending_fix(None)
        self.assert_fix_review_disabled()

    def test_default_keeps_a_bound_fix_range_on_the_pinned_route(self):
        self.pending_fix(None)
        args = ["--repo-dir", str(self.checkout), "--ref", self.ref, *self.range]
        self.cli("select", "--final-review", "--role", "reviewer", *args, "--run-id", "pick", "--implementer", "engine-a",
                 "--complexity", "hard", "--risk", "high", "--available", "pool-a:engine-a,pool-b:engine-b")
        self.observe(["--observed", "pick.json"], "run-api")
        self.cli("dispatch-check", "--final-review", *args, "--selection", "pick", "--observed", "pick.json")
        (self.root / "pick.md").write_text("VERDICT: clean\n")
        before = self.ledger.read_text()
        recorded = self.cli("review-round", *args, "--selection", "pick", "--implementer", "engine-a",
                            "--from-report", "pick.md", "--evidence", "tests:passed", rc=1)
        self.assertIn("full review of the pinned range with orch.py review-round", recorded)
        self.assertNotIn("is bound to", recorded)
        self.assertEqual(self.ledger.read_text(), before)
        brief = self.cap()
        self.assertIn(f"review range: {self.base}..{self.pinned} (full)", brief)
        self.assertNotIn("is bound to", brief)

    def test_repo_policy_disables_fix_review(self):
        self.pending_fix()
        self.policy.write_text(self.policy.read_text().replace(
            '"cross_family_high_risk": true}', '"cross_family_high_risk": true, "post_cap_fix_review": "never"}'))
        self.assert_fix_review_disabled()

    def test_repo_policy_enables_fix_review(self):
        self.pending_fix(None)
        self.policy.write_text(self.policy.read_text().replace(
            '"cross_family_high_risk": true}', '"cross_family_high_risk": true, "post_cap_fix_review": "once"}'))
        review, land = self.bind_update()
        self.cli(*review)
        self.assertIn("land now", self.cli(*land))

    def bind_update(self, *, retry=False, run="run-api", model="engine-b"):
        action = self.land("--available", f"pool-a:engine-a,pool-b:{model}", rc=3).splitlines()[-1]
        commands = [shlex.split(part.removeprefix("run orch.py ")) for part in action.split("; ")
                    if part.startswith("run orch.py ")]
        self.assertEqual([cmd[0] for cmd in commands], ["select", "dispatch-check", "review-round", "land-check"], action)
        for cmd in commands:
            self.assertEqual(cmd[cmd.index("--base") + 1], self.range[1])
            self.assertEqual(cmd[cmd.index("--head") + 1], self.range[3])
        select, dispatch, review, land = commands
        self.assertIn("dispatch reviewer pool-b", self.cli(*select))
        observation = dict(run=run, provider="pool-b", model=model, effort="high", service_tier="default")
        (self.root / dispatch[dispatch.index("--observed") + 1]).write_text(json.dumps(observation))
        if retry:
            wrong = dispatch.copy()
            wrong[wrong.index("--base") + 1] = self.base
            out = self.cli(*wrong, rc=1)
            retry_dispatch = shlex.split(out.split("action: run orch.py ")[1])
            self.assertEqual(retry_dispatch[retry_dispatch.index("--base") + 1], self.range[1])
            unbound = self.cli(*review, rc=1)
            self.assertIn("then run orch.py review-round", unbound)
            self.assertEqual(shlex.split(unbound.split("action: run orch.py ")[1].split(", then run")[0]), retry_dispatch)
            dispatch = retry_dispatch
        self.cli(*dispatch)
        (self.root / review[review.index("--from-report") + 1]).write_text("VERDICT: clean\n")
        if retry:
            wrong = review.copy()
            wrong[wrong.index("--base") + 1] = self.base
            self.assertIn("then run orch.py review-round", self.cli(*wrong, rc=1))
        return review, land

    def route(self, *, retry=False, model="engine-b", run="run-api"):
        review, land = self.bind_update(retry=retry, model=model, run=run)
        self.assertIn("review complete", self.cli(*review))
        decision = self.cli(*land)
        self.assertIn("land now", decision)
        self.assertNotIn("exceed cap", decision)
        self.assertNotIn("chained merge", decision)

    def test_vendor_qualified_selection_can_review_and_land(self):
        self.prepare_vendor_qualified_update()
        self.route(model="vendor/engine-b")

    def prepare_vendor_qualified_update(self):
        assets = Path(self.env["AGENT_ORCHESTRATION_ASSETS"])
        assets.write_text(assets.read_text() + (INPUTS / "pools.yaml").read_text())
        self.merge_update(False, scope=False)

    def test_legacy_vendor_qualified_scope_author_matches_review_implementer(self):
        _, _, merged = self.merge_update(False)
        rows = [json.loads(line) for line in self.ledger.read_text().splitlines()]
        scope = next(row for row in rows if row["event"] == "implementation" and row["head"] == merged)
        scope["model"] = "vendor/engine-a"
        self.ledger.write_text("".join(json.dumps(row) + "\n" for row in rows))
        self.route()

    def test_vendor_qualified_binding_rejects_other_or_unresolved_models(self):
        self.prepare_vendor_qualified_update()
        review, land = self.bind_update(model="vendor/engine-b")
        rows = [json.loads(line) for line in self.ledger.read_text().splitlines()]
        binding = next(row for row in rows if row["event"] == "select" and row.get("worker_run") == "run-api")
        assets = Path(self.env["AGENT_ORCHESTRATION_ASSETS"])
        assets.with_name("catalog.local.yaml").write_text("models: [{id: other/engine-b, family: family-b}]\n")
        for model in ("other/engine-b", "vendor/unknown-engine", "vendor/engine-a"):
            with self.subTest(model=model):
                binding["model"] = model
                self.ledger.write_text("".join(json.dumps(row) + "\n" for row in rows))
                self.assertIn("select --role reviewer", self.cli(*review, rc=1))
                self.assertIn("hold landing", self.cli(*land, rc=3))

    def mixed_refs(self, first, second):
        self.git("remote", "add", "origin", "https://github.com/org/example.git")
        self.ref = first
        self.pin_review()
        self.ref = second
        self.merge_update(False, scope=False)
        self.route()

    def test_short_final_canonical_update(self):
        self.mixed_refs("PR-756", "github.com/org/example#756")

    def test_canonical_final_short_update(self):
        self.mixed_refs("github.com/org/example#756", "PR-756")

    def test_implementer_run_cannot_review_under_a_different_alias(self):
        self.git("remote", "add", "origin", "https://github.com/org/example.git")
        self.ref = "PR-756"
        self.pin_review()
        self.ref = "github.com/org/example#756"
        self.merge_update(False, scope=False)
        author = dict(event="complete", repo="example", ref="PR-756", role="implementer",
                      run_id="impl-dup", model="engine-a")
        with self.ledger.open("a") as stream:
            print(json.dumps(author), file=stream)
        review, land = self.bind_update(run="impl-dup")
        self.assertIn("select --role reviewer", self.cli(*review, rc=1))
        self.assertIn("select --role reviewer", self.cli(*land, rc=3))

    def test_late_implementer_receipt_invalidates_review_across_aliases(self):
        self.mixed_refs("PR-756", "github.com/org/example#756")
        with self.ledger.open("a") as stream:
            print(json.dumps(dict(event="complete", repo="example", ref="PR-756", role="implementer",
                                  run_id="run-api", model="engine-a")), file=stream)
        self.assertIn("select --role reviewer", self.land(rc=3))

    def test_adjacent_upstream_edit(self):
        self.git("checkout", "--detach", self.base)
        self.long.write_text(self.long.read_text().replace("line 2\n", "updated\n"))
        self.git("commit", "-am", "Change nearby context")
        tip = self.git("rev-parse", "HEAD")
        self.git("update-ref", "refs/remotes/origin/main", tip)
        self.git("checkout", "--detach", self.head)
        (self.checkout / ".git/info").mkdir(exist_ok=True)
        (self.checkout / ".git/info/attributes").write_text("long.txt merge\n")
        self.git("merge", "--no-edit", tip)
        self.assertFalse(self.git("show", "--remerge-diff", "--format=", "HEAD"))
        self.range = ["--base", tip, "--head", self.git("rev-parse", "HEAD")]
        self.route()

    def test_retry_dispatch_uses_pinned_range(self):
        self.merge_update(False, scope=False)
        self.route(retry=True)

    def test_automatic_merge_and_moved_head(self):
        self.merge_update(False, scope=False)
        self.route()
        self.git("commit", "--allow-empty", "-m", "later")
        self.range[-1] = self.git("rev-parse", "HEAD")
        self.land(rc=3)

    def manual_merge(self):
        _, base, _, head = self.range
        self.git("checkout", "--detach", base)
        upstream = self.long.read_text() + "upstream line\n"
        self.long.write_text(upstream)
        self.git("commit", "-am", "Target update")
        tip = self.git("rev-parse", "HEAD")
        self.git("update-ref", "refs/remotes/origin/main", tip)
        self.git("checkout", "--detach", head)
        with self.assertRaises(subprocess.CalledProcessError) as conflict:
            self.git("merge", "--no-ff", "-m", "Merge target", tip)
        self.assertEqual(conflict.exception.returncode, 1)
        self.long.write_text(upstream.replace("line 0", "feature line"))
        self.git("add", "long.txt")
        self.git("commit", "--no-edit")
        merged = self.git("rev-parse", "HEAD")
        self.range = ["--base", tip, "--head", merged]
        return tip, merged

    def assert_redesign(self, path):
        for out in (self.land(rc=3), self.cli("review-round", "--cap", "--repo-dir", str(self.checkout),
                                              "--ref", self.ref, *self.range, rc=3)):
            action = out.splitlines()[-1]
            self.assertIn("PR patch changed after the cap", action)
            self.assertIn(path, action)
            if path != "long.txt":
                self.assertNotIn("long.txt", action)
            self.assertIn("--close-and-redesign", action)

    def relocated_patch(self, original, reviewed, relocated, *, merge=False):
        self.git("checkout", "--detach", self.base)
        path = self.checkout / "feature.py"
        path.write_text(original)
        self.git("add", path.name)
        self.git("commit", "-m", "Feature baseline")
        self.base = self.git("rev-parse", "HEAD")
        self.git("update-ref", "refs/remotes/origin/main", self.base)
        path.write_text(reviewed)
        self.git("commit", "-am", "Reviewed edit")
        self.head = self.git("rev-parse", "HEAD")
        self.range = ["--base", self.base, "--head", self.head]
        self.ref = "PR-87"
        self.pin_review()
        _, tip, _ = self.merge_update(False, scope=False)
        if not merge:
            self.git("rebase", "--onto", tip, self.base, self.head)
        path.write_text(relocated)
        self.git("commit", "--amend", "--no-edit", "-a")
        self.range[-1] = self.git("rev-parse", "HEAD")
        self.assert_redesign(path.name)

    def test_merge_moves_insertion_between_functions(self):
        original = "def helper():\n    pass\n\ndef is_ready():\n    pass\n"
        self.relocated_patch(original, original.replace("    pass", "    return True\n    pass", 1),
                             original.replace("def is_ready():", "def is_ready():\n    return True"), merge=True)

    def test_rebase_moves_replacement_between_functions(self):
        original = "def helper():\n    return False\n\ndef is_ready():\n    return False\n"
        self.relocated_patch(original, original.replace("False", "True", 1),
                             original.removesuffix("False\n") + "True\n")

    def test_rebase_moves_call_before_guard(self):
        start = "def publish(user):\n"
        guard = "    if not user.is_admin:\n        return\n"
        call = "    save()\n"
        self.relocated_patch(start + guard, start + guard + call, start + call + guard)

    def test_new_commit_then_merge(self):
        (self.checkout / "new-feature.txt").write_text("extra work\n")
        self.git("add", "new-feature.txt")
        self.git("commit", "-m", "New work")
        self.merge_update(False, old_head=self.git("rev-parse", "HEAD"))
        self.assert_redesign("new-feature.txt")

    def test_extra_file_inside_merge(self):
        self.merge_update(False, evil=True)
        self.assert_redesign("review-check.txt")

    def test_empty_file_inside_merge(self):
        self.merge_update(False, scope=False)
        (self.checkout / "empty").touch()
        self.git("add", "empty")
        self.git("commit", "--amend", "--no-edit")
        self.range[-1] = self.git("rev-parse", "HEAD")
        self.assert_redesign("empty")

    def test_whitespace_and_revert_after_rebase(self):
        _, tip, _ = self.merge_update(False, scope=False)
        self.git("rebase", "--onto", tip, self.base, self.head)
        for replacement in ("feature line ", "line 0"):
            self.long.write_text(self.git("show", self.head + ":long.txt").replace("feature line", replacement) + "\n")
            self.git("commit", "--amend", "--allow-empty", "-am", "Edit feature")
            self.range[-1] = self.git("rev-parse", "HEAD")
            self.assert_redesign("long.txt")

    def test_conflict_changes_patch(self):
        self.merge_update(True)
        self.assert_redesign("index.txt")

    def scope_merge(self, base, merge, *, author="pool-a:engine-a@high", ref=None):
        self.cli("scope", "--repo", str(self.checkout), "--base", base, "--head", merge, "--ref", ref or self.ref,
                 "--author", author, "--author-role", "orchestrator")

    def assert_missing_scope(self, base, merge):
        command = (f'orch.py scope --repo {self.checkout} --base {base} --head {merge} --ref {self.ref}'
                   f' --catalog {self.catalog} --author "$AUTHOR" --author-role "$AUTHOR_ROLE"')
        action = self.land(rc=3).splitlines()[-1]
        self.assertIn("run " + command, action)
        self.assertNotIn("select --role reviewer", action)
        common = ["--repo-dir", str(self.checkout), "--ref", self.ref, *self.range]
        self.assertIn(command, self.cli("review-round", "--cap", *common, rc=3))
        self.assertIn(command, self.cli("select", "--role", "reviewer", *common, "--risk", "high",
                                       "--complexity", "hard", "--implementer", "engine-a",
                                       "--available", "pool-b:engine-b", rc=3))
        self.assertIn(command, self.record("unscoped", self.range[3], base=self.range[1], rc=1))
        return shlex.split(action.split("run orch.py ", 1)[1])

    def test_missing_final_merge_scope_blocks_even_a_bound_review(self):
        base, merge = self.manual_merge()
        retry = self.assert_missing_scope(base, merge)
        values = {"$AUTHOR": "pool-a:engine-a@high", "$AUTHOR_ROLE": "orchestrator"}
        self.cli(*(values.get(arg, arg) for arg in retry))
        self.route()
        rows = [json.loads(line) for line in self.ledger.read_text().splitlines()]
        self.ledger.write_text("".join(json.dumps(row) + "\n" for row in rows
                                       if row["event"] != "implementation" or row["head"] != merge))
        self.assertIn(f"scope --repo {self.checkout} --base {base} --head {merge}", self.land(rc=3))

    def test_missing_intermediate_merge_scope_blocks_automatic_successor(self):
        base, first = self.manual_merge()
        self.merge_update(False, old_base=base, old_head=first, scope=False)
        self.scope_merge(base, first, ref="EX-8")
        self.scope_merge(self.base, first)
        self.assert_missing_scope(base, first)
        self.scope_merge(base, first, author="pool-b:engine-b@high")
        self.assert_no_reviewer()

    def test_two_manual_merges_and_wrong_ref(self):
        base, first = self.manual_merge()
        tip, second = self.manual_merge()
        for parent, merge in ((base, first), (tip, second)):
            self.scope_merge(parent, merge)
            self.assertTrue(self.git("show", "--remerge-diff", "--format=", merge))
        self.route()
        rows = [json.loads(line) for line in self.ledger.read_text().splitlines()]
        for row in rows:
            if row.get("run_id") == "run-api":
                row["ref"] = "EX-8"
        self.ledger.write_text("".join(json.dumps(row) + "\n" for row in rows))
        self.land(rc=3)

    def test_partial_range_cannot_be_recorded_as_full(self):
        base, first = self.manual_merge()
        _, _, second = self.merge_update(False, old_base=base, old_head=first, scope=False)
        before = self.ledger.read_text()
        out = self.record("partial", second, base=first, rc=1)
        self.assertIn("recover the full range with orch.py land-check", out)
        self.assertEqual(self.ledger.read_text(), before)

    def test_partial_receipt_cannot_hide_ineligible_manual_review(self):
        base, first = self.manual_merge()
        self.scope_merge(base, first)
        self.record("unselected", first, base=base, rc=1)
        _, tip, second = self.merge_update(False, old_base=base, old_head=first)
        before = self.ledger.read_text()
        final = next(row for row in map(json.loads, before.splitlines()) if row.get("cap_decision") == "land")
        for enabled in (True, False):
            self.policy.write_text('- Repo-name: example\n- Review-options: {"cross_family_high_risk":true,'
                                   '"chain_automatic_merges":' + json.dumps(enabled) + '}\n')
            for model in ("engine-a", "engine-z"):
                manual = dict(final, base=base, head=first, model=model, provider="pool-a", family="family-a",
                              relation="same-family", run_id="manual", full_rebase=True)
                partial = dict(final, base=tip, head=second, old_base=base, old_head=first,
                               scope="merge-resolution", run_id="partial")
                self.ledger.write_text(before + json.dumps(manual) + "\n" + json.dumps(partial) + "\n")
                self.assertIn("select --role reviewer", self.land(rc=3))

    def test_scope_author_and_original_implementer_are_excluded(self):
        _, base, head = self.merge_update(False, scope=False)
        self.cli("scope", "--repo", str(self.checkout), "--base", base, "--ref", self.ref,
                 "--author", "pool-b:engine-b@high", "--author-role", "orchestrator")
        args = ["select", "--role", "reviewer", "--repo-dir", str(self.checkout), "--ref", self.ref,
                "--base", base, "--head", head, "--risk", "high", "--complexity", "hard",
                "--implementer", "engine-b", "--available"]
        self.assertIn("independent reviewer", self.cli(*args, "pool-a:engine-a,pool-b:engine-b", rc=3))
        offers = "pool-a:engine-a,pool-b:engine-b,pool-a:engine-z"
        self.assertIn("independent reviewer", self.cli(*args, offers, rc=3))
        self.assertIn("independent reviewer", self.cli(*args, "pool-a:engine-z", rc=3))

    def intermediate_author(self, ref):
        base, first = self.manual_merge()
        self.scope_merge(base, first, author="pool-b:engine-b@high", ref=ref)
        self.merge_update(False, old_base=base, old_head=first, scope=False)
        self.assert_no_reviewer()

    def test_intermediate_resolution_author_cannot_review_later_merge(self):
        self.intermediate_author(self.ref)

    def test_short_pr_scope_excludes_author_on_canonical_ref(self):
        self.git("remote", "add", "origin", "https://github.com/org/example.git")
        self.ref = "github.com/org/example#781"
        self.pin_review()
        self.intermediate_author("PR-781")

    def test_cleaned_scope_excludes_author_on_raw_pr_url(self):
        self.ref = "https://github.com/Org/Example/pull/781"
        self.pin_review()
        self.intermediate_author(self.ref)

    def test_rebase_keeps_subrange_author_even_when_commits_are_rewritten(self):
        self.cli("scope", "--repo", str(self.checkout), "--base", self.base, "--head", self.first_commit,
                 "--ref", self.ref, "--author", "pool-b:engine-b@high", "--author-role", "implementer")
        self.git("checkout", "--detach", self.base)
        (self.checkout / "upstream").write_text("target update")
        self.git("add", "upstream")
        self.git("commit", "-m", "Target update")
        tip = self.git("rev-parse", "HEAD")
        self.git("update-ref", "refs/remotes/origin/main", tip)
        self.git("rebase", "--onto", tip, self.base, self.head)
        rebased = self.git("rev-parse", "HEAD")
        self.range = ["--base", tip, "--head", rebased]
        self.assertNotIn(self.first_commit, self.git("rev-list", f"{tip}..{rebased}"))
        self.assert_no_reviewer()
        rows = self.ledger.read_text().splitlines(keepends=True)
        receipt = next(line for line in rows if json.loads(line).get("head") == self.first_commit)
        self.ledger.write_text("".join(line for line in rows if line != receipt))
        self.route()
        with self.ledger.open("a") as stream:
            stream.write(receipt)
        self.assertIn("select --role reviewer", self.land(rc=3))

    def assert_no_reviewer(self):
        args = ["select", "--role", "reviewer", "--repo-dir", str(self.checkout), "--ref", self.ref,
                *self.range, "--risk", "high", "--complexity", "hard", "--implementer", "engine-a",
                "--available", "pool-a:engine-a,pool-b:engine-b,pool-a:engine-z"]
        self.assertIn("independent reviewer", self.cli(*args, rc=3))

    def test_ledger_author_invalidates_existing_review(self):
        self.merge_update(False, scope=False)
        self.route()
        with self.ledger.open("a") as stream:
            print(json.dumps(dict(event="complete", role="implementer", repo="example", ref=self.ref,
                                  checkout_head=self.head, run_id="other", model="vendor/engine-b")), file=stream)
        self.assert_no_reviewer()
        self.land(rc=3)

    def test_selected_same_family_cannot_pass_when_policy_requires_cross_family(self):
        self.merge_update(False)
        args = ["select", "--role", "reviewer", "--repo-dir", str(self.checkout), "--ref", self.ref,
                *self.range, "--risk", "high", "--complexity", "hard", "--implementer", "engine-a",
                "--available", "pool-a:engine-z"]
        self.policy.write_text('- Repo-name: example\n- Review-options: {"by_harness":{"t3":{"cross_family_high_risk":true}}}\n')
        self.assertIn("independent reviewer", self.cli("--harness", "t3", *args, rc=3))
        self.policy.write_text('- Repo-name: example\n- Review-options: {"by_harness":{"t3":{"cross_family_high_risk":false}}}\n')
        self.assertIn("dispatch reviewer", self.cli("--harness", "t3", *args))
