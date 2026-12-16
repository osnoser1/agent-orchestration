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

