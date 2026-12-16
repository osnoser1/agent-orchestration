"""Landing must respect the order of overlapping reviews."""

import unittest

from tests._isolation import isolate_module
from tests.test_land_receipts import ReceiptFixture, behaviour

setUpModule = isolate_module


class LaterFindings(ReceiptFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.parent = self.head
        self.advance("Follow-up")

    def finding(self, kind="security", run="late", **kwargs):
        flags = ("--finding-class", kind) if kind else ()
        self.record(run, self.parent, *flags, result="findings", **kwargs)

    def test_later_finding_requires_resolution(self):
        self.record("first", self.head)
        self.finding()
        held = self.land(risk="low", rc=3)
        self.assertIn(f"--base {self.base} --head {self.head} --delta-from {self.parent}", held)
        self.assertIn("--resolves late", held)
        self.record("fixed", self.head, "--delta-from", self.parent, "--resolves", "late")
        self.assertIn("action: land now", self.land(risk="low"))

    def test_newer_full_review_covers_the_finding(self):
        self.record("first", self.head)
        self.finding()
        self.record("second", self.head)
        self.assertIn("action: land now", self.land(risk="low"))

    def test_earlier_finding_stays_covered(self):
        self.finding()
        self.record("first", self.head)
        self.assertIn("action: land now", self.land(risk="low"))

    def test_blocking_classes_and_unclassified_findings(self):
        for kind in ("regression-vs-base", "security", "data-loss", "false-pass", "hang", None):
            with self.subTest(kind=kind):
                self.ref = f"EX-{kind}"
                self.scope()
                self.record(f"first-{kind}", self.head)
                self.finding(kind, run=f"late-{kind}")
                self.assertIn(f"--resolves late-{kind}", self.land(risk="low", rc=3))

    def test_contained_range_with_a_different_base(self):
        middle = self.parent
        self.parent = self.head
        self.advance("Final")
        self.record("first", self.head)
        self.git("update-ref", "refs/remotes/origin/main", middle)
        self.finding(base=middle)
        self.assertIn(f"--base {self.base} --head {self.head}", self.land(risk="low", rc=3))
        self.record("verified", self.parent, base=middle)
        self.git("update-ref", "refs/remotes/origin/main", self.base)
        self.assertIn("action: land now", self.land(risk="low"))

    def test_delta_with_explicit_resolution(self):
        self.record("first", self.head)
        self.finding()
        self.record("verified", self.head, "--delta-from", self.parent, "--resolves", "late")
        self.assertIn("action: land now", self.land(risk="low"))

    def test_unrelated_full_review_cannot_clear_a_finding(self):
        self.review_limit(5)
        self.record("first", self.head)
        self.finding()
        self.git("update-ref", "refs/remotes/origin/main", self.parent)
        self.record("suffix", self.head, base=self.parent)
        self.git("update-ref", "refs/remotes/origin/main", self.base)
        self.assertIn("--resolves late", self.land(risk="low", rc=3))

    def test_follow_up_is_not_a_blocker(self):
        self.record("first", self.head)
        self.finding("follow-up")
        self.assertIn("action: land now", self.land(risk="low"))

    def test_divergent_finding_is_outside_the_landing_range(self):
        self.record("first", self.head)
        self.git("checkout", "-q", "--detach", self.base)
        self.git("commit", "--allow-empty", "-qm", "Different branch")
        other = self.git("rev-parse", "HEAD")
        self.record("other", other, "--finding-class", "security", result="findings")
        self.git("checkout", "-q", "--detach", self.head)
        self.assertIn("action: land now", self.land(risk="low"))


class ContainmentChains(ReceiptFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.review_limit(8)
        self.parent = self.head
        self.advance("Follow-up")
        self.record("first", self.head)

    def finding(self, kind="security"):
        self.record("late", self.parent, "--finding-class", kind, result="findings")

    def held(self):
        output = self.land(risk="low", rc=3)
        self.assertIn("review findings: late on", output)
        return output

    def test_delta_needs_resolution(self):
        self.finding()
        previous = self.head
        self.advance("Third")
        self.record("delta", self.head, "--delta-from", previous)
        self.assertIn(f"--head {self.head} --delta-from {self.parent}", self.held())
        self.record("verified", self.head, "--delta-from", self.parent, "--resolves", "late")
        self.assertIn("action: land now", self.land(risk="low"))

    def rebase(self):
        base, head = behaviour.fixture_rebase(self.checkout, self.env, self.base, self.head)
        self.range = ["--base", base, "--head", head]
        self.cli("scope", "--repo", str(self.checkout), "--base", base, "--ref", self.ref,
                 "--author", "pool-a:engine-a@high", "--author-role", "orchestrator")
        self.record("rebased", head, "--rebase-from", f"{self.base}..{self.head}",
                    "--delta-from", self.git("rev-parse", "HEAD^"), base=base)
        return base, head

    def test_finding_before_rebase(self):
        self.finding()
        base, head = self.rebase()
        self.assertIn(f"--base {base} --head {head}", self.held())
        self.record("verified", head, base=base)
        self.assertIn("action: land now", self.land(risk="low"))

    def test_finding_after_rebase(self):
        self.rebase()
        self.finding()
        self.held()
        self.record("verified", self.head, "--delta-from", self.parent, "--resolves", "late")
        self.assertIn("action: land now", self.land(risk="low"))

    def test_other_before_cap(self):
        self.finding("other")
        self.held()

    def test_configured_follow_up_before_cap(self):
        (self.root / "pools.yaml").write_text("preferences: {review: {block_followups_before_cap: true}}\n")
        self.finding("follow-up")
        self.held()

    def divergent_fix(self, *flags):
        self.finding()
        self.git("checkout", "-q", "--detach", self.parent)
        (self.checkout / "fix.txt").write_text("fix\n")
        self.git("add", "fix.txt")
        self.git("commit", "-qm", "Fix on another branch")
        self.record("other", self.git("rev-parse", "HEAD"), *flags)
        self.git("checkout", "-q", "--detach", self.head)
        self.held()

    def test_divergent_full_review(self):
        self.divergent_fix()

    def test_divergent_resolution(self):
        self.divergent_fix("--delta-from", self.parent, "--resolves", "late")

    def test_descendant_full_review(self):
        self.finding()
        original = self.range
        self.record("other", self.advance("Fix"))
        self.range = original
        self.held()

    def test_missing_history_requires_fetch(self):
        self.finding()
        rows = self.ledger.read_text().splitlines()
        rows = [line.replace(self.base, "a" * 40) if "late" in line else line for line in rows]
        self.ledger.write_text("\n".join(rows) + "\n")
        self.assertIn(f"git -C {self.checkout} fetch --all", self.land(risk="low", rc=3))

    def test_wider_finding_is_outside_target(self):
        original = self.range
        self.record("later", self.advance("More"), "--finding-class", "security", result="findings")
        self.range = original
        self.assertIn("action: land now", self.land(risk="low"))
