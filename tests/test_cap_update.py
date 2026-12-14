"""Follow the exact post-cap review route against disposable Git histories."""

import json
import shlex
import unittest

from tests._isolation import isolate_module
from tests.test_land_receipts import ReceiptFixture
from tests import test_merge_update_226

setUpModule = isolate_module


class CapUpdate(ReceiptFixture, unittest.TestCase):
    merge_update = test_merge_update_226.MergeUpdate.merge_update

    def setUp(self):
        super().setUp()
        self.scope()
        self.review_limit(1)
        self.record("initial", self.head, result="findings")
        args = ["--repo-dir", str(self.checkout), "--ref", self.ref]
        self.cli("review-round", "--cap", *args, *self.range)
        self.cli("dispatch-check", "--final-review", *args, "--role", "reviewer",
                 "--expected", "pool-b:engine-b@high", "--worker-run", "final")
        self.record("final", self.head)

    def route(self):
        action = self.land("--available", "pool-a:engine-a,pool-b:engine-b", rc=3).splitlines()[-1]
        commands = [shlex.split(part.removeprefix("run orch.py ")) for part in action.split("; ")
                    if part.startswith("run orch.py ")]
        self.assertEqual([cmd[0] for cmd in commands], ["select", "dispatch-check", "review-round", "land-check"], action)
        for cmd in commands:
            self.assertEqual(cmd[cmd.index("--base") + 1], self.range[1])
            self.assertEqual(cmd[cmd.index("--head") + 1], self.range[3])
        select, dispatch, review, land = commands
        self.assertIn("dispatch reviewer pool-b", self.cli(*select))
        observation = dict(run="run-api", provider="pool-b", model="engine-b", effort="high", service_tier="default")
        (self.root / dispatch[dispatch.index("--observed") + 1]).write_text(json.dumps(observation))
        self.cli(*dispatch)
        (self.root / review[review.index("--from-report") + 1]).write_text("VERDICT: clean\n")
        self.assertIn("review complete", self.cli(*review))
        decision = self.cli(*land)
        self.assertIn("land now", decision)
        self.assertNotIn("exceed cap", decision)
        self.assertNotIn("chained merge", decision)

    def test_automatic_merge_and_moved_head(self):
        self.merge_update(False, scope=False)
        self.route()
        self.git("commit", "--allow-empty", "-m", "later")
        self.range[-1] = self.git("rev-parse", "HEAD")
        self.land(rc=3)

    def test_two_manual_merges_and_wrong_ref(self):
        _, base, first = self.merge_update(True)
        _, _, second = self.merge_update(True, old_base=base, old_head=first, upstream="c-main")
        for merge in (first, second):
            self.assertTrue(self.git("show", "--remerge-diff", "--format=", merge))
        self.route()
        rows = [json.loads(line) for line in self.ledger.read_text().splitlines()]
        for row in rows:
            if row.get("run_id") == "run-api":
                row["ref"] = "EX-8"
        self.ledger.write_text("".join(json.dumps(row) + "\n" for row in rows))
        self.land(rc=3)

    def test_partial_receipt_cannot_hide_ineligible_manual_review(self):
        _, base, first = self.merge_update(True)
        self.record("unselected", first, base=base, rc=1)
        _, tip, second = self.merge_update(False, old_base=base, old_head=first)
        before = self.ledger.read_text()
        final = next(row for row in map(json.loads, before.splitlines()) if row.get("cap_decision") == "land")
        for enabled in (True, False):
            self.policy.write_text('- Repo-name: example\n- Review-options: {"cross_family_high_risk":true,'
                                   '"chain_automatic_merges":' + json.dumps(enabled) + '}\n')
            for model in ("engine-a", "engine-a-review"):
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
        out = self.cli(*args, "pool-a:engine-a,pool-b:engine-b,pool-a:engine-a-review")
        self.assertIn("dispatch reviewer pool-a/engine-a-review", out)

    def test_selected_same_family_cannot_pass_when_policy_requires_cross_family(self):
        self.merge_update(False)
        args = ["select", "--role", "reviewer", "--repo-dir", str(self.checkout), "--ref", self.ref,
                *self.range, "--risk", "high", "--complexity", "hard", "--implementer", "engine-a",
                "--available", "pool-a:engine-a-review"]
        self.policy.write_text('- Repo-name: example\n- Review-options: {"by_harness":{"t3":{"cross_family_high_risk":true}}}\n')
        self.assertIn("independent reviewer", self.cli("--harness", "t3", *args, rc=3))
