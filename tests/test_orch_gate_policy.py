import subprocess
import unittest

from tests._isolation import isolate_module
from tests.test_gate_telemetry import END, START, GateTelemetryFixture

setUpModule = isolate_module


class TestGatePolicy(GateTelemetryFixture, unittest.TestCase):
    def test_landed_requires_verifiable_revision(self):
        subprocess.run(["git", "symbolic-ref", "--delete", "refs/remotes/origin/HEAD"], cwd=self.root, check=True)
        out = self.cli("prod-check", "--target", "prod.example", "--landed", rc=3)
        self.assertIn("action:", out)

    def test_landed_revision_must_be_reachable_from_fetched_default(self):
        def git(*args):
            return subprocess.run(["git", *args], cwd=self.root, check=True, capture_output=True, text=True).stdout.strip()

        base = git("rev-parse", "HEAD")
        git("update-ref", "refs/remotes/origin/main", base)
        git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "--allow-empty", "-qm", "unlanded")
        self.cli("prod-check", "--target", "prod.example", "--landed", rc=3)
        self.cli("prod-check", "--target", "prod.example", "--landed", "--revision", base)
        git("symbolic-ref", "--delete", "refs/remotes/origin/HEAD")
        self.cli("prod-check", "--target", "prod.example", "--landed", "--revision", base, rc=3)

    def test_duplicate_conversations_field_still_holds(self):
        with (self.root / "AGENTS.md").open("a") as policy:
            policy.write("- Conversations: allow\n- Conversations: allow\n")
        self.assets.write_text("preferences: {new_conversations: allow}\n")

        out = self.cli("surface", "--phases", "9", rc=3)
        self.assertIn("ask the owner to authorize a new orchestrator conversation", out)

    def test_observation_window_ends_at_its_timestamp(self):
        command = ("prod-check", "--target", "prod.example", "--landed", "--observation-until", END)
        self.assertIn("observe until", self.cli(*command, now=START, rc=3))
        self.assertIn("delegate with production scope", self.cli(*command, now=END))
        self.assertEqual(self.gate_reasons("prod-check"), ["observation-window", "resolved-changed"])

    def test_window_approval_resolves_as_override(self):
        command = ("prod-check", "--target", "prod.example", "--landed", "--observation-until", END)
        self.cli(*command, rc=3)
        self.cli(*command, "--window-approved")

        self.assertEqual(self.gate_reasons("prod-check"), ["observation-window", "resolved-override"])

    def test_change_approval_resolves_as_override(self):
        with (self.root / "AGENTS.md").open("a") as policy:
            policy.write("- Prod-changes: ask\n")
        command = ("prod-check", "--target", "prod.example", "--landed")
        self.cli(*command, rc=3)
        self.cli(*command, "--change-approved", now=END)

        self.assertEqual(self.gate_reasons("prod-check"), ["prod-approval", "resolved-override"])
