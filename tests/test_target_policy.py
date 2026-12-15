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

    def test_remote_default_resolves_without_origin_head(self):
        self.prepare(True)
        self.git("symbolic-ref", "--delete", "refs/remotes/origin/HEAD")
        self.git("branch", "published-target", self.base)
        remote = self.root / "remote.git"
        self.git("clone", "--bare", "--branch", "published-target", str(self.checkout), str(remote))
        self.git("remote", "add", "origin", str(remote))
        self.assertIn("risk promoted to high", self.record("review", self.head, "--risk", "low"))
        self.assertIn("land now", self.land(risk="low"))

    def test_missing_target_stops_before_receipts(self):
        self.prepare(True)
        self.git("symbolic-ref", "--delete", "refs/remotes/origin/HEAD")
        before = self.ledger.read_bytes()
        self.assertIn("fetch", self.record("review", self.head, "--risk", "low", rc=1))
        self.assertIn("fetch", self.cli("select", "--repo-dir", str(self.checkout), "--ref", self.ref,
                      "--role", "reviewer", "--implementer", "engine-a", "--risk", "low", "--complexity", "hard",
                      "--available", "pool-b:engine-b", "--run-id", "pick", *self.range, rc=1))
        self.assertEqual(self.ledger.read_bytes(), before)
