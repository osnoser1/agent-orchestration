import subprocess
import tempfile
from pathlib import Path
import unittest

from tests._isolation import isolate_module, run_cli
from tests.test_gate_telemetry import END, ORCH, START, GateTelemetryFixture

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
        git("remote", "remove", "origin")
        git("remote", "add", "upstream", "https://example.invalid/repo.git")
        git("update-ref", "refs/remotes/upstream/main", "HEAD")
        git("symbolic-ref", "refs/remotes/upstream/HEAD", "refs/remotes/upstream/main")
        out = self.cli("prod-check", "--target", "prod.example", "--landed", rc=3)
        self.assertIn("upstream", out)
        self.assertIn("--remote <name>", out)
        self.cli("prod-check", "--target", "prod.example", "--landed", "--remote", "upstream")

    def test_origin_without_default_does_not_fall_back_to_another_remote(self):
        def git(*args):
            return subprocess.run(["git", *args], cwd=self.root, check=True, capture_output=True, text=True).stdout.strip()
        git("symbolic-ref", "--delete", "refs/remotes/origin/HEAD")
        git("remote", "add", "upstream", "https://example.invalid/repo.git")
        git("update-ref", "refs/remotes/upstream/main", "HEAD")
        git("symbolic-ref", "refs/remotes/upstream/HEAD", "refs/remotes/upstream/main")
        self.cli("prod-check", "--target", "prod.example", "--landed", rc=3)
        self.cli("prod-check", "--target", "prod.example", "--landed", "--remote", "upstream")

    def test_single_branch_recovery_fetches_default_ref(self):
        def git(*args, cwd=None):
            return subprocess.run(["git", *args], cwd=cwd or self.root, check=True, capture_output=True, text=True).stdout.strip()
        canonical = git("rev-parse", "HEAD")
        default = git("branch", "--show-current")
        git("checkout", "-qb", "topic")
        git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "--allow-empty", "-qm", "topic")
        git("checkout", "-q", default)
        remote = self.root / "remote.git"
        checkout = self.root / "single"
        git("clone", "-q", "--bare", str(self.root), str(remote))
        git("clone", "-q", "--single-branch", "-b", "topic", remote.as_uri(), str(checkout))
        (checkout / "AGENTS.md").write_text("## Orchestration\n- Prod: prod.example\n")
        args = ("prod-check", "--repo", str(checkout), "--target", "prod.example", "--landed", "--revision", canonical)
        self.assertIn("git remote set-branches --add origin", self.cli(*args, rc=3))
        git("remote", "set-branches", "--add", "origin", "*", cwd=checkout)
        git("fetch", "-q", "origin", cwd=checkout)
        git("remote", "set-head", "origin", "--auto", cwd=checkout)
        self.cli(*args)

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
        self.assertIn("git remote add", out)

    def test_fork_is_not_inferred_when_only_fork_has_remote_head(self):
        def git(*args, cwd=None):
            return subprocess.run(["git", *args], cwd=cwd or self.root, check=True, capture_output=True, text=True).stdout.strip()
        canonical = self.root / "canonical.git"
        fork = self.root / "fork.git"
        checkout = self.root / "fork-checkout"
        git("clone", "-q", "--bare", str(self.root), str(canonical))
        git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "--allow-empty", "-qm", "fork-only")
        git("clone", "-q", "--bare", str(self.root), str(fork))
        git("clone", "-q", "-o", "fork", str(fork), str(checkout))
        git("remote", "add", "upstream", str(canonical), cwd=checkout)
        (checkout / "AGENTS.md").write_text("## Orchestration\n- Prod: prod.example\n")
        args = ("prod-check", "--repo", str(checkout), "--target", "prod.example", "--landed")
        out = self.cli(*args, rc=3)
        self.assertIn("fork", out)
        self.assertIn("upstream", out)
        self.assertIn("--remote <name>", out)

    def test_fork_only_commit_is_not_landed_on_origin(self):
        def git(*args):
            return subprocess.run(["git", *args], cwd=self.root, check=True, capture_output=True, text=True).stdout.strip()
        git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "--allow-empty", "-qm", "fork-only")
        fork = self.root / "fork.git"
        git("clone", "--bare", "-q", str(self.root), str(fork))
        git("remote", "add", "contrib", str(fork))
        git("fetch", "-q", "contrib")
        git("symbolic-ref", "refs/remotes/contrib/HEAD", "refs/remotes/contrib/" + git("branch", "--show-current"))
        self.cli("prod-check", "--target", "prod.example", "--landed", rc=3)
        self.cli("prod-check", "--target", "prod.example", "--landed", "--remote", "contrib")

    def test_fork_origin_and_canonical_upstream_require_explicit_target(self):
        def git(*args):
            return subprocess.run(["git", *args], cwd=self.root, check=True, capture_output=True, text=True).stdout.strip()
        git("remote", "add", "upstream", "https://example.invalid/canonical.git")
        git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "--allow-empty", "-qm", "canonical")
        canonical = git("rev-parse", "HEAD")
        git("update-ref", "refs/remotes/upstream/main", canonical)
        git("symbolic-ref", "refs/remotes/upstream/HEAD", "refs/remotes/upstream/main")
        self.cli("prod-check", "--target", "prod.example", "--landed", rc=3)
        self.cli("prod-check", "--target", "prod.example", "--landed", "--remote", "upstream")
        self.assets.write_text("preferences: {prod_remote: upstream}\n")
        self.cli("prod-check", "--target", "prod.example", "--landed")
        self.cli("prod-check", "--target", "prod.example", "--landed", "--remote", "origin", rc=3)
        git("checkout", "-q", "--detach", "HEAD^")
        git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "--allow-empty", "-qm", "fork")
        git("update-ref", "refs/remotes/origin/main", "HEAD")
        self.cli("prod-check", "--target", "prod.example", "--landed", "--remote", "origin")
        self.cli("prod-check", "--target", "prod.example", "--landed", "--remote", "upstream", rc=3)
        self.cli("prod-check", "--target", "prod.example", "--landed", "--remote", "upstream", "--revision", canonical)

    def test_remote_precedence_and_source(self):
        args = ("prod-check", "--target", "prod.example", "--landed")
        policy = self.root / "AGENTS.md"
        self.assertIn("remote: origin (source: default)", self.cli(*args))
        self.assets.write_text("preferences: {prod_remote: global-missing}\n")
        out = self.cli(*args, rc=3)
        self.assertIn("remote: global-missing (source: preferences.prod_remote)", out)
        self.assertIn("action:", out)
        with policy.open("a") as handle:
            handle.write("- Prod-remote: repo-missing\n")
        out = self.cli(*args, rc=3)
        self.assertIn("remote: repo-missing (source: Prod-remote)", out)
        self.assertIn("git remote -v", out)
        self.assertIn("remote: origin (source: --remote)", self.cli(*args, "--remote", "origin"))

    def test_invalid_repo_remote_is_rejected_by_policy_check(self):
        with (self.root / "AGENTS.md").open("a") as handle:
            handle.write("- Prod-remote: bad remote\n")
        result = run_cli(ORCH, "policy", "--check", "--repo-dir", self.root, cwd=self.root, capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        out = result.stdout
        self.assertIn("Prod-remote", out)
        self.assertIn("bad remote", out)
        self.assertIn("action:", out)

    def test_invalid_explicit_or_configured_remote_holds(self):
        args = ("prod-check", "--target", "prod.example", "--landed")
        self.cli(*args, "--remote", "", rc=3)
        self.assets.write_text("preferences: {prod_remote: missing}\n")
        self.cli(*args, rc=3)
        self.cli(*args, "--remote", "origin")

    def test_ambiguous_remotes_without_origin_hold(self):
        def git(*args):
            return subprocess.run(["git", *args], cwd=self.root, check=True, capture_output=True, text=True).stdout.strip()
        git("remote", "remove", "origin")
        for remote in ("upstream", "contrib"):
            git("remote", "add", remote, "https://example.invalid/repo.git")
            git("update-ref", f"refs/remotes/{remote}/main", "HEAD")
            git("symbolic-ref", f"refs/remotes/{remote}/HEAD", f"refs/remotes/{remote}/main")
        self.assertIn("--remote", self.cli("prod-check", "--target", "prod.example", "--landed", rc=3))

    def test_missing_default_ref_names_single_branch_recovery(self):
        subprocess.run(["git", "symbolic-ref", "--delete", "refs/remotes/origin/HEAD"], cwd=self.root, check=True)
        out = self.cli("prod-check", "--target", "prod.example", "--landed", rc=3)
        self.assertIn("git remote set-head origin --auto", out)
        self.assertNotIn("set-branches", out)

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
