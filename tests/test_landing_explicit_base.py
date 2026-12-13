"""Validate explicit review bases against the fetched target."""

import unittest

from tests._isolation import isolate_module
from tests.test_land_receipts import ReceiptFixture

setUpModule = isolate_module


class ExplicitLandingBase(ReceiptFixture, unittest.TestCase):
    def test_explicit_base_ahead_holds_until_the_target_is_fetched(self):
        self.base = self.head
        current = self.advance("Follow-up")
        self.record("follow-up", current)
        held = self.land(risk="low", rc=3)
        self.assertIn("ancestor of the fetched tip", held)
        retry = held.split("; run ")[-1].strip()
        self.assertEqual(retry, f"orch.py land-check --ref {self.ref} --risk low --repo {self.checkout} "
                                f"--head {current} --catalog {self.catalog}")
        self.git("update-ref", "refs/remotes/origin/main", self.base)
        self.assertIn("action: land now", self.land(risk="low"))

    def test_divergent_explicit_base_holds_even_with_an_exact_review(self):
        self.git("checkout", "-q", "--detach", self.base)
        self.git("commit", "--allow-empty", "-qm", "Divergent target")
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        self.git("checkout", "-q", "--detach", self.head)
        self.base = self.head
        current = self.advance("Follow-up")
        self.record("review", current)
        self.assertIn("ancestor of the fetched tip", self.land(rc=3))
