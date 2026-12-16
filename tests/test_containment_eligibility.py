"""Only eligible evidence can retire a contained finding."""

import shlex
import shutil
import subprocess
import unittest

from tests._isolation import isolate_module
from tests.test_land_receipts import ReceiptFixture, behaviour

setUpModule = isolate_module


class ContainedReviewEligibility(ReceiptFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.review_limit(10)
        self.parent = self.head
        self.advance("Follow-up")

    def finding(self, head=None, base=None):
        self.record("late", head or self.parent, "--finding-class", "security", result="findings", base=base)

    def check_reviewer(self, reviewed, *flags):
        self.record("first", self.head)
        self.finding()
        self.record("ineligible", reviewed, *flags, reviewer="pool-c:engine-z@high")
        self.assertIn("review findings: late on", self.land(rc=3))
        self.record("eligible", reviewed, *flags)
        self.assertIn("action: land now", self.land())

    def test_delta_to_landing_head(self):
        self.check_reviewer(self.head, "--delta-from", self.parent, "--resolves", "late")

    def test_delta_to_intermediate_head(self):
        middle = self.head
        self.advance("Final")
        self.check_reviewer(middle, "--delta-from", self.parent, "--resolves", "late")

    def test_full_review_of_parent(self):
        self.check_reviewer(self.parent)

    def test_full_review_of_landing_head(self):
        self.check_reviewer(self.head)

    def test_full_review_of_intermediate_head(self):
        middle = self.head
        self.advance("Final")
        self.check_reviewer(middle)

    def test_optional_same_family_review(self):
        self.head = self.parent
        self.configure_target("- Repo-name: example\n")
        self.parent = self.head
        self.advance("Follow-up")
        self.record("first", self.head)
        self.finding()
        self.record("verified", self.head, "--delta-from", self.parent, "--resolves", "late",
                    reviewer="pool-c:engine-z@high")
        self.assertIn("action: land now", self.land(risk="low"))

    def rebase_finding(self, *, before, extend=False, equivalent=False):
        self.record("first", self.head)
        if equivalent:
            self.git("commit", "--amend", "-qm", "Same patch, new message")
            self.head = self.git("rev-parse", "HEAD")
            self.scope()
        base, head = behaviour.fixture_rebase(self.checkout, self.env, self.base, self.head)
        parent = self.git("rev-parse", "HEAD~2")
        if before:
            self.finding(parent, base)
        self.cli("scope", "--repo", str(self.checkout), "--base", base, "--ref", self.ref,
                 "--author", "pool-a:engine-a@high", "--author-role", "orchestrator")
        self.record("rebased", head, "--rebase-from", f"{self.base}..{self.head}",
                    "--delta-from", self.git("rev-parse", "HEAD^"), base=base)
        self.base, self.head = base, head
        self.range = ["--base", base, "--head", head]
        if not before:
            self.finding(parent, base)
        if extend:
            self.advance("Final")
            self.record("delta", self.head, "--delta-from", head)
        held = self.land(risk="low", rc=3)
        self.assertIn(f"--head {self.head} --delta-from {parent}", held)
        self.record("verified", self.head, "--delta-from", parent, "--resolves", "late")
        self.assertIn("action: land now", self.land(risk="low"))

    def test_new_range_before_rebase_receipt(self):
        self.rebase_finding(before=True)

    def test_new_range_before_rebase_and_delta(self):
        self.rebase_finding(before=True, extend=True)

    def test_new_range_before_rebase_with_equivalent_source(self):
        self.rebase_finding(before=True, equivalent=True)

    def test_new_range_after_rebase_receipt(self):
        self.rebase_finding(before=False)

    def test_unpublished_commit_can_be_superseded_after_fetch(self):
        self.record("first", self.head)
        other = self.root / "other"
        subprocess.run(["git", "clone", "-q", "--no-local", str(self.checkout), str(other)],
                       env=self.env, check=True)
        (other / ".agents").mkdir(exist_ok=True)
        shutil.copy(self.policy, other / ".agents/orchestration.md")
        checkout, self.checkout = self.checkout, other
        try:
            self.git("checkout", "-q", "--detach", self.parent)
            self.git("commit", "--allow-empty", "-qm", "Unpublished")
            self.finding(self.git("rev-parse", "HEAD"))
        finally:
            self.checkout = checkout
        self.assertIn("fetch --all", self.land(risk="low", rc=3))
        self.git("fetch", "--all")
        held = self.land(risk="low", rc=3)
        self.assertIn("orch.py review-round", held)
        args = shlex.split(held.split("orch.py review-round ")[-1])
        self.assertNotIn("--delta-from", args)
        report = self.root / "review.txt"
        report.write_text("VERDICT: clean\n")
        values = {"$REVIEW_RUN_ID": "verified", "$REVIEW_EVIDENCE": "checks:green",
                  "$REVIEW_REPORT_FILE": str(report), "$REVIEWER": "pool-b:engine-b@high",
                  "$IMPLEMENTER": "engine-a"}
        self.cli("review-round", *(values.get(arg, arg) for arg in args))
        self.assertIn("action: land now", self.land(risk="low"))
