import subprocess
import tempfile
from pathlib import Path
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

    def test_landed_uses_non_origin_remote_default(self):
        def git(*args):
            return subprocess.run(["git", *args], cwd=self.root, check=True, capture_output=True, text=True).stdout.strip()
        git("symbolic-ref", "--delete", "refs/remotes/origin/HEAD")
        git("remote", "add", "upstream", "https://example.invalid/repo.git")
        git("update-ref", "refs/remotes/upstream/main", "HEAD")
        git("symbolic-ref", "refs/remotes/upstream/HEAD", "refs/remotes/upstream/main")
        self.cli("prod-check", "--target", "prod.example", "--landed")

    def test_missing_revision_action_mentions_landed_commit(self):
        out = self.cli("prod-check", "--target", "prod.example", "--landed", "--revision", "a" * 40, rc=3)
        self.assertIn("commit that landed", out)

    def test_shallow_checkout_action_explains_how_to_deepen(self):
        shallow = self.root / "shallow"
        git = lambda *args: subprocess.run(["git", *args], cwd=self.root, check=True, capture_output=True, text=True).stdout.strip()
        base = git("rev-parse", "HEAD")
        git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "--allow-empty", "-qm", "new")
        git("clone", "-q", "--depth=1", self.root.as_uri(), str(shallow))
        (shallow / "AGENTS.md").write_text("## Orchestration\n- Prod: prod.example\n")
        out = self.cli("prod-check", "--repo", str(shallow), "--target", "prod.example", "--landed", "--revision", base, rc=3)
        self.assertIn("git fetch --unshallow", out)

    def test_missing_git_or_remote_names_the_missing_piece(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        checkout = Path(folder.name)
        (checkout / "AGENTS.md").write_text("## Orchestration\n- Prod: prod.example\n")
        out = self.cli("prod-check", "--repo", str(checkout), "--target", "prod.example", "--landed", rc=3)
        self.assertIn("Git checkout", out)
        subprocess.run(["git", "remote", "remove", "origin"], cwd=self.root, check=True, capture_output=True)
        out = self.cli("prod-check", "--target", "prod.example", "--landed", rc=3)
        self.assertIn("add a Git remote", out)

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
