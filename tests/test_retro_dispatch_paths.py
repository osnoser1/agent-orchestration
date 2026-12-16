import json

from tests._isolation import isolate_module, run_cli
from tests._orch_test_support import CLI_NOW, ORCH, _OrchCliFixture, _git

setUpModule = isolate_module


class TestRetroDispatchPaths(_OrchCliFixture):
    def policy(self, rules):
        (self.root / "AGENTS.md").write_text(
            f"## Orchestration\n- Repo-name: demo-app\n- Retro lanes: {json.dumps(rules)}\n"
            "- Retro land: make verify-retro\n", encoding="utf-8")
        return ("retro-check", "--repo", "demo-app", "--dispatch", "#21")

    def rejected_dispatch(self, *args):
        result = run_cli(ORCH, *args, "--assets", str(self.assets), "--ledger", str(self.ledger),
                         "--now", CLI_NOW, cwd=self.root, capture_output=True, text=True)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(self.rows(), [])
        return result.stdout

    def changed_repo(self):
        args = self.policy({"sensitive/**": "owner-decision"})
        _git(self.root, "init")
        (self.root / "old.txt").write_text("old")
        _git(self.root, "add", "old.txt")
        _git(self.root, "commit", "-m", "base")
        base = _git(self.root, "rev-parse", "HEAD").strip()
        (self.root / "old.txt").unlink()
        (self.root / "sensitive").mkdir()
        (self.root / "sensitive" / "change.py").write_text("change")
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-m", "change")
        return args, base

    def test_typo_holds(self):
        args, _ = self.changed_repo()
        out = self.rejected_dispatch(*args, "--paths", "orch_escalaton.py")
        self.assertIn("action: fix or remove orch_escalaton.py, then rerun", out)

    def test_deleted_path_at_base_or_explicitly_declared(self):
        args, base = self.changed_repo()
        self.assertIn("lane reviewed-pr", self.cli(*args, "--base", base, "--paths", "old.txt"))
        self.assertIn("lane reviewed-pr", self.cli(*args, "--deleted-path", "old.txt", "--paths", "old.txt"))

    def test_diff_base_derives_owner_lane(self):
        args, base = self.changed_repo()
        self.assertIn("lane owner-decision", self.cli(*args, "--diff-base", base))

    def test_diff_missing_from_explicit_paths_warns(self):
        args, base = self.changed_repo()
        out = self.cli(*args, "--diff-base", base, "--paths", "old.txt", "--deleted-path", "old.txt")
        self.assertIn("warning:", out)
        self.assertIn("sensitive/change.py", out)

    def test_dispatch_non_git_warns_with_manual_route(self):
        args = self.policy({"sensitive/**": "owner-decision"})
        out = self.cli(*args, "--paths", "missing.txt")
        self.assertIn("warning:", out)
        self.assertIn("check --paths by hand", out)

    def test_rename_out_of_sensitive_path_keeps_owner_lane(self):
        args = self.policy({"default": "direct", "sensitive/**": "owner-decision", "docs/**": "direct"})
        _git(self.root, "init")
        (self.root / "sensitive").mkdir()
        (self.root / "docs").mkdir()
        (self.root / "sensitive/s.py").write_text("same content\n")
        _git(self.root, "add", "sensitive/s.py")
        _git(self.root, "commit", "-m", "base")
        base = _git(self.root, "rev-parse", "HEAD").strip()
        _git(self.root, "mv", "sensitive/s.py", "docs/s.py")
        _git(self.root, "commit", "-m", "rename")
        self.assertIn("lane owner-decision", self.cli(*args, "--diff-base", base))

    def test_submodule_change_ignores_local_diff_config(self):
        args = self.policy({"default": "direct", "sensitive/**": "owner-decision"})
        _git(self.root, "init")
        _git(self.root, "commit", "--allow-empty", "-m", "first")
        first = _git(self.root, "rev-parse", "HEAD").strip()
        _git(self.root, "commit", "--allow-empty", "-m", "second")
        second = _git(self.root, "rev-parse", "HEAD").strip()
        _git(self.root, "update-index", "--add", "--cacheinfo", f"160000,{first},sensitive/sub")
        _git(self.root, "commit", "-m", "add gitlink")
        base = _git(self.root, "rev-parse", "HEAD").strip()
        _git(self.root, "update-index", "--cacheinfo", f"160000,{second},sensitive/sub")
        _git(self.root, "commit", "-m", "update gitlink")
        _git(self.root, "config", "diff.ignoreSubmodules", "all")
        self.assertIn("lane owner-decision", self.cli(*args, "--diff-base", base))

    def test_typo_matching_weaker_glob_holds(self):
        args = self.policy({"default": "direct", "skills/**": "reviewed-pr", "skills/x/gate.py": "owner-decision"})
        _git(self.root, "init")
        out = self.rejected_dispatch(*args, "--paths", "skills/x/gaet.py")
        for flag in ("--new-path", "--deleted-path", "--diff-base"):
            self.assertIn(flag, out)

    def test_empty_diff_holds(self):
        args, _ = self.changed_repo()
        out = self.rejected_dispatch(*args, "--diff-base", "HEAD")
        self.assertIn("--paths", out)

    def test_diff_without_git_or_explicit_paths_holds(self):
        args = self.policy({"default": "direct"})
        out = self.rejected_dispatch(*args, "--diff-base", "main")
        self.assertIn("--paths", out)

    def test_dirty_changes_warn_and_contribute_to_lane(self):
        args, base = self.changed_repo()
        (self.root / "sensitive/extra.py").write_text("new")
        out = self.cli(*args, "--diff-base", base)
        self.assertIn("warning:", out)
        self.assertIn("sensitive/extra.py", out)
        self.assertIn("lane owner-decision", out)

    def test_new_path_passes_and_contributes_to_lane(self):
        args = self.policy({"default": "direct", "sensitive/**": "owner-decision"})
        _git(self.root, "init")
        out = self.cli(*args, "--paths", "sensitive/new.py", "--new-path", "sensitive/new.py")
        self.assertIn("lane owner-decision", out)

    def test_diff_and_explicit_paths_use_strictest_union(self):
        args, base = self.changed_repo()
        (self.root / "docs").mkdir()
        (self.root / "docs/a.md").touch()
        out = self.cli(*args, "--diff-base", base, "--paths", "docs/a.md")
        self.assertIn("warning:", out)
        self.assertIn("sensitive/change.py", out)
        self.assertIn("lane owner-decision", out)

    def test_dangling_symlink_is_an_existing_path(self):
        args = self.policy({"default": "direct"})
        _git(self.root, "init")
        (self.root / "broken").symlink_to("missing")
        self.assertIn("lane direct", self.cli(*args, "--paths", "broken"))

    def test_diff_base_warns_when_issue_body_is_ignored(self):
        args, base = self.changed_repo()
        body = self.root / "finding.md"
        body.write_text("## Files\n- ignored.txt\n")
        out = self.cli(*args, "--diff-base", base, "--issue-body", str(body))
        self.assertIn("warning:", out)
        self.assertIn("--issue-body", out)
        self.assertIn("ignored", out)
    def test_new_path_alone_contributes_to_lane(self):
        args = self.policy({"default": "direct", "sensitive/**": "owner-decision"})
        _git(self.root, "init")
        self.assertIn("lane owner-decision", self.cli(*args, "--new-path", "sensitive/new.py"))

    def test_uncommitted_sensitive_path_raises_lane_over_safe_diff(self):
        args = self.policy({"default": "direct", "sensitive/**": "owner-decision"})
        _git(self.root, "init")
        (self.root / "safe.txt").write_text("base")
        _git(self.root, "add", "safe.txt")
        _git(self.root, "commit", "-m", "base")
        base = _git(self.root, "rev-parse", "HEAD").strip()
        (self.root / "safe.txt").write_text("updated")
        _git(self.root, "commit", "-am", "safe change")
        (self.root / "sensitive").mkdir()
        (self.root / "sensitive/new.py").write_text("new")
        out = self.cli(*args, "--diff-base", base)
        self.assertIn("sensitive/new.py", out)
        self.assertIn("lane owner-decision", out)

    def test_bad_diff_base_holds_with_retry(self):
        args, _ = self.changed_repo()
        out = self.rejected_dispatch(*args, "--diff-base", "no-such-ref")
        self.assertIn("--diff-base", out)
        self.assertIn("rerun", out)
    def test_retro_help_keeps_shared_options_visible(self):
        result = run_cli(ORCH, "retro-check", "--help", cwd=self.root, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        for flag in ("--assets", "--plans-dir", "--new-path", "--deleted-path"):
            self.assertIn(flag, result.stdout)
    def test_path_hold_retry_preserves_dispatch_flags(self):
        args = self.policy({"default": "direct"})
        _git(self.root, "init")
        out = self.rejected_dispatch(*args, "--paths", "missing.py", "--closed-issue", "#12", "--full")
        self.assertIn("--closed-issue '#12'", out)
        self.assertIn("--full", out)
        self.assertIn("--new-path missing.py", out)
