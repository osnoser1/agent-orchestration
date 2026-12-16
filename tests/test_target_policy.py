"""Risk belongs to the target policy across the review lifecycle."""

import json
import unittest

from tests._isolation import isolate_module
from tests.test_land_receipts import ReceiptFixture, behaviour

setUpModule = isolate_module


class TargetPolicy(ReceiptFixture, unittest.TestCase):
    def prepare(self, high):
        self.git("checkout", "--detach", self.base)
        policy = self.policy.read_text()
        low = policy.replace("index.txt", "other.txt")
        self.policy.write_text(policy if high else low)
        self.git("add", ".agents")
        self.git("commit", "--allow-empty", "-m", "Target policy")
        self.base = self.git("rev-parse", "HEAD")
        behaviour.fixture_target(self.checkout, self.env, self.base)
        self.policy.write_text(low if high else policy)
        self.advance("Reviewed change")

    def select(self, high, span=slice(None)):
        self.prepare(high)
        output = self.cli("select", "--role", "reviewer", "--repo-dir", str(self.checkout), "--ref", self.ref,
                          "--run-id", "pick", "--implementer", "engine-a", "--available", "pool-b:engine-b",
                          "--complexity", "hard", "--risk", "low", *self.range[span])
        rows = [json.loads(line) for line in self.ledger.read_text().splitlines()]
        receipt = next(row for row in rows if row["event"] == "select-receipt")
        self.assertEqual(receipt["risk"], "high" if high else "low")
        self.assertEqual("risk promoted to high" in output, high)

    def test_select_removed(self):
        self.select(True)

    def test_select_defaults_to_checkout_head(self):
        self.select(True, slice(2))

    def test_select_infers_base_from_target(self):
        self.select(True, slice(2, None))

    def test_select_added(self):
        self.select(False)

    def test_record_removed(self):
        self.prepare(True)
        self.assertIn("risk promoted to high", self.record("review", self.head, "--risk", "low"))

    def test_advanced_tip_classifies_an_older_review_range(self):
        self.prepare(False)
        self.advance_policy("- Repo-name: example\n- High risk: other.txt\n")
        self.assertNotIn("risk promoted to high", self.record("review", self.head, "--risk", "low"))
        self.advance_policy("- Repo-name: example\n- High risk: index.txt\n")
        self.assertIn("risk promoted to high", self.record("later", self.head, "--risk", "low"))
        rows = [json.loads(line) for line in self.ledger.read_text().splitlines()]
        self.assertEqual([row["risk"] for row in rows if row["event"] == "review-round"], ["low", "high"])

    def test_record_added(self):
        self.prepare(False)
        self.assertNotIn("risk promoted to high", self.record("review", self.head, "--risk", "low"))

    def test_promoted_selection_requires_another_family_under_scoped_policy(self):
        self.prepare(True)
        self.advance_policy('- Repo-name: example\n- High risk: index.txt\n'
                            '- Review-options: {"by_harness":{"t3":{"cross_family_high_risk":true}}}\n')
        output = self.cli("--harness", "t3", "select", "--role", "reviewer", "--repo-dir", str(self.checkout),
                          "--ref", self.ref, "--run-id", "pick", "--implementer", "engine-a", "--risk", "low",
                          "--complexity", "hard", "--available", "pool-c:engine-z", *self.range, rc=3)
        self.assertIn("independent reviewer", output)
        self.assertNotIn("select-receipt", self.ledger.read_text())

    def test_cap_outside_the_named_checkout_holds_for_its_policy(self):
        """A cap decided outside the named checkout reads that checkout's policy, never skill defaults."""
        self.configure_target('- Repo-name: example\n- Review-options: {"on_cap": "close-and-redesign"}\n')
        self.review_limit(1)
        self.record("r1", self.head, "--finding-class", "regression-vs-base", result="findings")
        before = self.ledger.read_bytes()
        cap = ("review-round", "--cap", "--ref", self.ref, "--repo-name", "example")
        named = '--repo-dir "$REPO_DIR" with a checkout of example as $REPO_DIR'
        self.assertIn(named, self.cli(*cap, rc=1))
        self.assertEqual(self.ledger.read_bytes(), before)
        self.assertIn(named, self.cli("dispatch-check", "--ref", self.ref, "--repo-name", "example",
                                      "--expected", "pool-a:engine-a@high", rc=3))
        self.assertIn("close or park the PR", self.cli(*cap, "--repo-dir", str(self.checkout)))

    def test_unpinned_cap_uses_target_even_inside_checkout(self):
        self.configure_target('- Repo-name: example\n- Review-options: {"max_rounds":1,"on_cap":"close-and-redesign"}\n')
        self.policy.write_text('- Repo-name: example\n- Review-options: {"max_rounds":2,"on_cap":"final-review"}\n')
        self.advance("Change candidate policy")
        self.record("r1", self.head, "--finding-class", "regression-vs-base", result="findings")
        self.root = self.checkout
        for flags in ((), ("--repo-dir", str(self.checkout))):
            with self.subTest(flags=flags):
                self.assertIn("close or park the PR", self.cli("review-round", "--cap", "--ref", self.ref, *flags))

    def test_upstream_target_drives_selection_recording_and_landing(self):
        self.policy.write_text('- Repo-name: example\n- High risk: index.txt\n'
                               '- Review-options: {"by_harness":{"t3":{"cross_family_high_risk":true}}}\n')
        self.prepare(True)
        self.git("remote", "add", "origin", str(self.root / "remote.git"))
        self.git("remote", "rename", "origin", "upstream")
        with self.subTest(command="select"):
            self.assertIn("independent reviewer", self.cli("--harness", "t3", *self.select_args("--available", "pool-c:engine-z"), rc=3))
        with self.subTest(command="review-round"):
            self.assertIn("risk promoted", self.record("r1", self.head, "--risk", "low"))
        self.assertIn("land now", self.land(risk="low"))

    def test_unavailable_upstream_names_the_configured_remote(self):
        self.prepare(True)
        self.drop_target(remote=self.root / "absent.git")
        self.git("remote", "rename", "origin", "upstream")
        self.assertIn("git fetch upstream && git remote set-head upstream --auto", self.land(rc=3))
        self.assertIn("fetch upstream", self.cli(*self.select_args(), rc=1))
        self.assertIn("fetch upstream", self.record("r1", self.head, rc=1))

    def select_args(self, *extra):
        return ("select", "--role", "reviewer", "--repo-dir", str(self.checkout), "--ref", self.ref, "--run-id", "pick",
                "--implementer", "engine-a", "--available", "pool-b:engine-b", "--complexity", "hard", "--risk", "low",
                *self.range, *extra)

    def drop_target(self, *, remote=None, keep_branch=False):
        self.git("symbolic-ref", "--delete", "refs/remotes/origin/HEAD")
        if not keep_branch:
            self.git("update-ref", "-d", "refs/remotes/origin/main")
        if remote:
            self.git("remote", "add", "origin", str(remote))

    def test_fetched_target_branch_resolves_without_origin_head(self):
        """CI checkouts fetch origin/main without origin/HEAD."""
        self.prepare(True)
        self.drop_target(remote=self.root / "absent.git", keep_branch=True)
        self.assertIn("risk promoted to high", self.cli(*self.select_args()))
        self.assertIn("risk promoted to high", self.record("review", self.head, "--risk", "low"))

    def test_remote_default_resolves_without_fetched_refs(self):
        self.prepare(True)
        self.git("branch", "published-target", self.base)
        remote = self.root / "remote.git"
        self.git("clone", "--bare", "--branch", "published-target", str(self.checkout), str(remote))
        self.drop_target(remote=remote)
        self.assertIn("risk promoted to high", self.record("review", self.head, "--risk", "low"))
        self.assertIn("land now", self.land(risk="low"))

    def test_missing_target_stops_before_receipts(self):
        self.prepare(True)
        self.drop_target(remote=self.root / "absent.git")
        before = self.ledger.read_bytes()
        git = f"git -C {self.checkout}"
        expected = f"cannot verify target policy; run {git} fetch origin and {git} remote set-head origin --auto"
        self.assertIn(expected, self.record("review", self.head, "--risk", "low", rc=1))
        self.assertIn(expected, self.cli(*self.select_args(), rc=1))
        self.assertEqual(self.ledger.read_bytes(), before)

    def test_checkout_without_remote_keeps_its_own_policy(self):
        self.prepare(True)
        self.drop_target()
        self.assertNotIn("risk promoted", self.cli(*self.select_args()))
        self.assertNotIn("risk promoted", self.record("review", self.head, "--risk", "low"))
        self.assertIn('with a checkout of', self.cli("review-round", "--cap", "--ref", self.ref,
                                                   "--repo-dir", str(self.checkout), rc=1))

    def stack(self):
        """Stack a child that drops the High risk rule its parent branch adds."""
        self.prepare(False)
        parent = self.head
        self.git("update-ref", "refs/remotes/origin/parent", parent)
        self.policy.write_text(self.policy.read_text().replace("index.txt", "other.txt"))
        self.base = parent
        self.advance("Child change")
        return parent

    def test_stacked_child_reads_its_parent_branch(self):
        self.stack()
        self.assertIn("risk promoted to high", self.cli(*self.select_args()))
        self.assertIn("risk promoted to high", self.record("child", self.head, "--risk", "low"))

    def test_forge_state_names_the_stacked_target(self):
        parent = self.stack()
        self.git("update-ref", "-d", "refs/remotes/origin/parent")
        self.git("remote", "add", "origin", str(self.root / "remote.git"))
        with self.subTest(source="unverified parent"):
            self.assertIn("fetch", self.cli(*self.select_args(), rc=1))
        state = self.root / "forge.json"
        state.write_text(json.dumps(dict(target=self.ref, head=self.head, base=parent, base_ref="parent", checks=[])))
        flags = ("--forge-state", str(state))
        with self.subTest(source="verified parent"):
            self.assertIn("risk promoted", self.cli(*self.select_args(*flags)))
        self.assertIn("risk promoted", self.record("forge", self.head, "--risk", "low", *flags))

    def test_unavailable_forge_base_stops_before_receipts(self):
        self.stack()
        self.git("remote", "add", "origin", str(self.root / "remote.git"))
        state = self.root / "forge.json"
        state.write_text(json.dumps(dict(target=self.ref, head=self.head, base="f" * 40, base_ref="parent", checks=[])))
        flags = ("--forge-state", str(state))
        before = self.ledger.read_bytes()
        with self.subTest(command="select"):
            self.assertIn("fetch origin", self.cli(*self.select_args(*flags), rc=1))
        with self.subTest(command="review-round"):
            self.assertIn("fetch origin", self.record("r1", self.head, *flags, rc=1))
        self.assertEqual(before, self.ledger.read_bytes())
