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
        self.git("commit", "-m", "Target policy")
        self.base = self.git("rev-parse", "HEAD")
        behaviour.fixture_target(self.checkout, self.env, self.base)
        self.policy.write_text(low if high else policy)
        self.advance("Reviewed change")

    def select(self, high):
        self.prepare(high)
        output = self.cli("select", "--role", "reviewer", "--repo-dir", str(self.checkout), "--ref", self.ref,
                          "--run-id", "pick", "--implementer", "engine-a", "--available", "pool-b:engine-b",
                          "--complexity", "hard", "--risk", "low", *self.range)
        rows = [json.loads(line) for line in self.ledger.read_text().splitlines()]
        receipt = next(row for row in rows if row["event"] == "select-receipt")
        self.assertEqual(receipt["risk"], "high" if high else "low")
        self.assertEqual("risk promoted to high" in output, high)

    def test_select_removed(self):
        self.select(True)

    def test_select_added(self):
        self.select(False)

    def test_record_removed(self):
        self.prepare(True)
        self.assertIn("risk promoted to high", self.record("review", self.head))

    def test_record_added(self):
        self.prepare(False)
        self.assertNotIn("risk promoted to high", self.record("review", self.head))
