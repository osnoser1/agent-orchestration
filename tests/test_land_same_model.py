"""Fresh-context review evidence across model and repository identities."""

from pathlib import Path
import unittest

from tests._isolation import isolate_module
from tests.test_land_receipts import INPUTS, ReceiptFixture

setUpModule = isolate_module


class SameModelReview(ReceiptFixture, unittest.TestCase):
    def test_repo_requirement_accepts_same_family_when_only_author_family_is_exposed(self):
        self.scope()
        self.review("same", "pool-a", "engine-a-review")
        for assets in ("version: 1\n", "preferences: {review: {cross_family_high_risk: false}}\n"):
            with self.subTest(assets=assets):
                Path(self.env["AGENT_ORCHESTRATION_ASSETS"]).write_text(assets)
                self.assertIn("review receipt: same-family", self.land("--available", "pool-a:engine-a-review"))

    def test_no_discovery_reports_same_family_relation(self):
        self.policy.write_text("- Repo-name: example\n- High risk: index.txt\n")
        Path(self.env["AGENT_ORCHESTRATION_ASSETS"]).write_text((INPUTS / "receipts.yaml").read_text())
        self.scope()
        self.review("same", "pool-c", "engine-a")
        self.assertIn("review receipt: same-family family-a -> family-a", self.land())

    def test_same_model_fresh_runs_are_independent_but_implementer_run_is_not(self):
        self.policy.write_text("- Repo-name: example\n- High risk: index.txt\n")
        Path(self.env["AGENT_ORCHESTRATION_ASSETS"]).write_text((INPUTS / "receipts.yaml").read_text())
        self.scope()
        initial = self.ledger.read_text()
        for run, reviewer in (("other-pool", "pool-c:engine-a@high"),
                              ("other-effort", "pool-a:engine-a@medium"),
                              ("same-setting", "pool-a:engine-a@high")):
            with self.subTest(reviewer=reviewer):
                self.ledger.write_text(initial)
                self.record(run, self.head, reviewer=reviewer)
                self.assertIn("review receipt: same-family", self.land("--available", "pool-a:engine-a,pool-b:engine-b"))

    def test_implementer_run_cannot_be_a_fresh_review(self):
        self.policy.write_text("- Repo-name: example\n- High risk: index.txt\n")
        Path(self.env["AGENT_ORCHESTRATION_ASSETS"]).write_text((INPUTS / "receipts.yaml").read_text())
        self.scope()
        initial = self.ledger.read_text()
        for repo_args in ((), ("--repo", "alternate")):
            with self.subTest(repo_args=repo_args):
                self.ledger.write_text(initial)
                self.cli("log", "--outcome", "incomplete", "--role", "implementer", "--run-id", "worker",
                         "--effective", "pool-a:engine-a@high", "--provider", "pool-a", "--model", "engine-a",
                         "--effort", "high", "--complexity", "standard", "--risk", "high", "--ref", self.ref,
                         "--repo-dir", str(self.checkout), *repo_args)
                self.record("worker", self.head, reviewer="pool-a:engine-a@high")
                self.assertIn("hold landing", self.land("--available", "pool-a:engine-a,pool-b:engine-b", rc=3))

