"""End-to-end supersession coverage across reviews and rebases."""

import unittest

from tests._isolation import isolate_module
from tests.test_land_receipts import ReceiptFixture

setUpModule = isolate_module


class SupersedeReview(ReceiptFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.review_limit(12)

    def test_late_predecessor_finding_requires_resolution_after_delta(self):
        self.git("update-ref", "refs/remotes/origin/main", self.base)
        self.git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        original = self.head
        self.record("original", original)
        current = self.advance("Update the index")
        self.record("full-current", current)
        self.record("late", original, "--finding-class", "security", result="findings")
        self.record("delta", current, "--delta-from", original)
        for risk in ("low", "medium", "high"):
            for explicit_base in (False, True):
                with self.subTest(risk=risk, explicit_base=explicit_base):
                    args = ("--base", self.base) if explicit_base else ()
                    held = self.cli("land-check", "--repo", str(self.checkout), "--ref", self.ref,
                                    "--risk", risk, *args, rc=3)
                    self.assertIn("hold landing", held)
                    self.assertIn("late", held)
        pending = self.ledger.read_bytes()
        self.record("resolved", current, "--delta-from", original, "--resolves", "late")
        self.assert_lands_all_risks()
        self.ledger.write_bytes(pending)
        self.record("full-after-finding", current)
        self.assert_lands_all_risks()

    def test_late_finding_survives_incomplete_delta_before_full_review(self):
        self.git("update-ref", "refs/remotes/origin/main", self.base)
        self.git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        original = self.head
        self.record("h0-full", original)
        self.record("early", original, "--finding-class", "security", result="findings")
        middle = self.advance("First update")
        self.record("h1-delta", middle, "--delta-from", original)
        current = self.advance("Second update")
        self.record("h2-full", current)
        self.record("late", original, "--finding-class", "security", result="findings")
        self.record("h2-delta", current, "--delta-from", middle)
        for risk in ("low", "medium", "high"):
            for explicit_base in (False, True):
                with self.subTest(risk=risk, explicit_base=explicit_base):
                    args = ("--base", self.base) if explicit_base else ()
                    held = self.cli("land-check", "--repo", str(self.checkout), "--ref", self.ref,
                                    "--risk", risk, *args, rc=3)
                    self.assertIn("hold landing", held)
                    self.assertIn("late", held)
        pending = self.ledger.read_bytes()
        self.record("resolved", current, "--delta-from", middle, "--resolves", "late")
        self.assert_lands_all_risks()
        self.ledger.write_bytes(pending)
        self.record("later-full", current)
        self.assert_lands_all_risks()

    def test_same_family_follow_up_full_review_requires_disposition_at_limit(self):
        self.review_limit(4)
        self.configure_target("- Repo-name: example\n")
        original = self.head
        self.record("original", original)
        current = self.advance("Update the index")
        self.record("delta", current, "--delta-from", original)
        self.record("late", original, "--finding-class", "security", result="findings")
        self.record("full-follow-up", current, "--finding-class", "follow-up",
                    result="findings", reviewer="pool-a:engine-z@high")
        self.assertIn("review-round --cap", self.land(risk="low", rc=3))

    def assert_lands_all_risks(self):
        for risk in ("low", "medium", "high"):
            with self.subTest(risk=risk):
                self.assertIn("action: land now", self.land(risk=risk))

    def test_current_full_review_after_squash_supersedes(self):
        original = self.head
        self.record("original", original)
        current = self.advance("Update the index")
        self.record("delta", current, "--delta-from", original)
        self.record("late", original, "--finding-class", "security", result="findings")
        self.git("reset", "--soft", self.base)
        self.git("commit", "-qm", "squashed change")
        squashed = self.git("rev-parse", "HEAD")
        self.head = squashed
        self.range = ["--base", self.base, "--head", squashed]
        self.scope()
        self.record("full-squashed", squashed)
        self.assert_lands_all_risks()

    def test_patch_equivalent_full_review_after_rewritten_rebase_supersedes(self):
        original = self.head
        self.record("original", original)
        current = self.advance("Update the index")
        self.record("delta", current, "--delta-from", original)
        self.record("late", original, "--finding-class", "security", result="findings")
        self.git("reset", "--hard", self.base)
        self.git("commit", "--allow-empty", "-qm", "new base")
        new_base = self.git("rev-parse", "HEAD")
        self.git("update-ref", "refs/remotes/origin/main", new_base)
        (self.checkout / "index.txt").write_text("Update the index\n")
        self.git("commit", "-qam", "rewritten patch")
        rewritten = self.git("rev-parse", "HEAD")
        self.record("full-rewritten", rewritten, base=new_base)
        self.git("reset", "--hard", new_base)
        self.git("commit", "--allow-empty", "-qm", "later base")
        final_base = self.git("rev-parse", "HEAD")
        self.git("update-ref", "refs/remotes/origin/main", final_base)
        self.git("cherry-pick", rewritten)
        final = self.git("rev-parse", "HEAD")
        self.range = ["--base", final_base, "--head", final]
        self.cli("scope", "--repo", str(self.checkout), "--base", final_base, "--ref", self.ref,
                 "--author", "pool-a:engine-a@high", "--author-role", "orchestrator")
        self.assert_lands_all_risks()

    def test_current_full_review_supersedes_finding_on_merge_range(self):
        self.git("checkout", "-qb", "side")
        (self.checkout / "side.txt").write_text("side\n")
        self.git("add", "side.txt")
        self.git("commit", "-qm", "side change")
        side = self.git("rev-parse", "HEAD")
        self.git("checkout", "-q", "-")
        self.git("merge", "--no-ff", "-qm", "merge side", side)
        original = self.git("rev-parse", "HEAD")
        self.head = original
        self.range = ["--base", self.base, "--head", original]
        self.record("original", original)
        current = self.advance("Update the index")
        self.record("delta", current, "--delta-from", original)
        self.record("late", original, "--finding-class", "security", result="findings")
        self.record("full-current", current)
        self.assert_lands_all_risks()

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
        self.git("update-ref", "refs/remotes/origin/main", middle_base)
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
        self.git("update-ref", "refs/remotes/origin/main", final_base)
        self.git("cherry-pick", middle)
        prefix = self.git("rev-parse", "HEAD")
        self.git("cherry-pick", original)
        (self.checkout / "extra.txt").write_text("extra\n")
        self.git("add", "extra.txt")
        self.git("commit", "-qm", "extra")
        final = self.git("rev-parse", "HEAD")
        self.range = ["--base", final_base, "--head", final]
        self.cli("scope", "--repo", str(self.checkout), "--base", final_base, "--ref", self.ref,
                 "--author", "pool-a:engine-a@high", "--author-role", "orchestrator")
        self.record("second-rebase", final, "--rebase-from", f"{middle_base}..{middle}",
                    "--delta-from", prefix, base=final_base)
        held = self.land(rc=3)
        self.assertIn("late", held)
        self.record("full-final", final, base=final_base)
        self.assertIn("action: land now", self.land())

