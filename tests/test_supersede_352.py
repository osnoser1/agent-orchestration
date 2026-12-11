"""End-to-end supersession coverage across reviews and rebases."""

import unittest

from tests._isolation import isolate_module
from tests.test_land_receipts import ReceiptFixture

setUpModule = isolate_module


class SupersedeReview(ReceiptFixture, unittest.TestCase):
    def test_same_family_follow_up_full_review_supersedes(self):
        self.policy.write_text("- Repo-name: example\n")
        original = self.head
        self.record("original", original)
        current = self.advance("Update the index")
        self.record("delta", current, "--delta-from", original)
        self.record("late", original, "--finding-class", "security", result="findings")
        self.record("full-follow-up", current, "--finding-class", "follow-up",
                    result="findings", reviewer="pool-a:engine-a@high")
        self.assertIn("action: land now", self.land(risk="low"))

    def test_intermediate_full_review_cannot_supersede_dropped_commit(self):
        original = self.head
        self.record("original", original)
        (self.checkout / "shared.txt").write_text("shared\n")
        self.git("add", "shared.txt")
        self.git("commit", "-qm", "shared")
        current = self.git("rev-parse", "HEAD")
        self.record("delta", current, "--delta-from", original)
        self.record("full-source", current)
        self.scope()
        self.git("reset", "--hard", self.base)
        self.git("commit", "--allow-empty", "-qm", "middle base")
        middle_base = self.git("rev-parse", "HEAD")
        self.git("cherry-pick", current)
        middle = self.git("rev-parse", "HEAD")
        self.cli("scope", "--repo", str(self.checkout), "--base", middle_base, "--ref", self.ref,
                 "--author", "pool-a:engine-a@high", "--author-role", "orchestrator")
        self.record("first-rebase", middle, "--rebase-from", f"{self.base}..{current}", base=middle_base)
        self.record("late", original, "--finding-class", "security", result="findings")
        self.record("full-middle", middle, base=middle_base)
        self.git("reset", "--hard", middle_base)
        self.git("commit", "--allow-empty", "-qm", "final base")
        final_base = self.git("rev-parse", "HEAD")
        self.git("cherry-pick", middle)
        self.git("cherry-pick", original)
        (self.checkout / "extra.txt").write_text("extra\n")
        self.git("add", "extra.txt")
        self.git("commit", "-qm", "extra")
        final = self.git("rev-parse", "HEAD")
        self.range = ["--base", final_base, "--head", final]
        self.cli("scope", "--repo", str(self.checkout), "--base", final_base, "--ref", self.ref,
                 "--author", "pool-a:engine-a@high", "--author-role", "orchestrator")
        self.record("second-rebase", final, "--rebase-from", f"{middle_base}..{middle}", base=final_base)
        held = self.land(rc=3)
        self.assertIn("late", held)
        self.record("full-final", final, base=final_base)
        self.assertIn("action: land now", self.land())

