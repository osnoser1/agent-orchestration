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
        self.pin_review("setup-")

    def pin_review(self, prefix=""):
        self.scope()
        self.review_limit(1)
        self.record(prefix + "initial", self.head, result="findings")
        args = ["--repo-dir", str(self.checkout), "--ref", self.ref]
        self.cli("review-round", "--cap", *args, *self.range)
        self.cli("dispatch-check", "--final-review", *args, "--role", "reviewer",
                 "--expected", "pool-b:engine-b@high", "--worker-run", prefix + "final")
        self.record(prefix + "final", self.head)

    def test_recorded_final_review_must_still_match_target_policy(self):
        for outcome in ("ask", "close-and-redesign"):
            with self.subTest(outcome=outcome):
                self.advance_policy('- Repo-name: example\n- Review-options: {"on_cap":"' + outcome + '"}\n')
                self.assertIn("review-round --cap", self.land(risk="low", rc=3))
        self.assertIn("close or park the PR", self.cli("review-round", "--cap", "--ref", self.ref,
                                                      "--repo-dir", str(self.checkout)))

    def prepare_update(self, run, model="engine-b"):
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
        return dispatch, review, land

    def bind_update(self, *, retry=False, run="run-api", model="engine-b"):
        dispatch, review, land = self.prepare_update(run, model)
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

    def test_return_to_bound_range_cannot_replace_pending_findings(self):
        original = self.head
        _, base, head = self.merge_update(False, scope=False)
        first, review, _ = self.prepare_update("w1")
        self.cli(*first)
        (self.root / review[review.index("--from-report") + 1]).write_text(
            "VERDICT: findings\nFINDINGS: regression-vs-base=1\n")
        self.merge_update(False, scope=False, old_head=original, upstream="b-main-2")
        self.bind_update(run="w2")
        self.git("update-ref", "refs/remotes/origin/main", base)
        self.git("checkout", "-q", "--detach", head)
        self.range = ["--base", base, "--head", head]
        dispatch, review3, land = self.prepare_update("w3")
        for args in (dispatch, [arg for arg in dispatch if arg != "--final-review"]):
            with self.subTest(args=args):
                out = self.cli(*args, rc=3)
                self.assertIn("--worker-run=w1", out)
                self.assertIn("--selection=" + first[first.index("--selection") + 1], out)
        (self.root / review3[review3.index("--from-report") + 1]).write_text("VERDICT: clean\n")
        self.assertIn("dispatch-check", self.cli(*review3, rc=1))
        self.assertNotIn("action: land now", self.cli(*land, rc=3))

    def test_successive_updates_each_bind_their_own_reviewer(self):
        _, base, head = self.merge_update(False, scope=False)
        for run, upstream in (("w1", None), ("w2", "b-main-2")):
            if upstream:
                self.merge_update(False, scope=False, old_head=head, old_base=base, upstream=upstream)
            review, land = self.bind_update(run=run)
            self.assertIn("review complete", self.cli(*review))
            self.assertIn("land now", self.cli(*land))

    def test_legacy_decoded_update_binding_replays_with_the_observed_turn(self):
        decoded, encoded = "run:thread:a:b", "run:thread:a%253Ab"
        self.merge_update(False, scope=False)
        dispatch, review, land = self.prepare_update(encoded)
        observed = self.root / dispatch[dispatch.index("--observed") + 1]
        child = observed.read_text()
        observed.write_text(json.dumps({k: v for k, v in json.loads(child).items() if k != "run"}))
        self.cli(*dispatch, "--worker-run", decoded)
        self.ledger.write_text("".join(json.dumps({k: v for k, v in json.loads(line).items() if k != "exact_run"}) + "\n"
                                       for line in self.ledger.read_text().splitlines()))
        observed.write_text(child)
        self.assertIn(f"recorded turn: {decoded}", self.cli(*dispatch))
        self.assertEqual([row["worker_run"] for row in map(json.loads, self.ledger.read_text().splitlines())
                          if row["event"] == "select" and "worker_run" in row and row.get("base") == self.range[1]], [decoded])
        (self.root / review[review.index("--from-report") + 1]).write_text("VERDICT: clean\n")
        self.assertIn("review complete", self.cli(*review))
        self.assertIn("land now", self.cli(*land))

    def test_legacy_duplicate_binding_cannot_replace_first_turn(self):
        self.merge_update(False, scope=False)
        self.bind_update(run="w1")
        dispatch, review, land = self.prepare_update("w2")
        rows = [json.loads(line) for line in self.ledger.read_text().splitlines()]
        first = next(row for row in rows if row.get("worker_run") == "w1" and row["event"] == "select")
        second = dict(first, worker_run="w2", run_id=dispatch[dispatch.index("--selection") + 1])
        second.pop("idempotency_key", None)
        with self.ledger.open("a") as stream:
            stream.write(json.dumps(second) + "\n")
        (self.root / review[review.index("--from-report") + 1]).write_text("VERDICT: clean\n")
        self.assertIn("select --role reviewer", self.cli(*review, rc=1))
        self.assertNotIn("action: land now", self.cli(*land, rc=3))

    def route(self, *, retry=False, model="engine-b"):
        review, land = self.bind_update(retry=retry, model=model)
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
        self.advance_policy('- Repo-name: example\n- Review-options: {"by_harness":{"t3":{"cross_family_high_risk":true}}}\n', base=self.range[1])
        self.assertIn("independent reviewer", self.cli("--harness", "t3", *args, rc=3))
        self.advance_policy('- Repo-name: example\n- Review-options: {"by_harness":{"t3":{"cross_family_high_risk":false}}}\n', base=self.range[1])
        self.assertIn("dispatch reviewer", self.cli("--harness", "t3", *args))
