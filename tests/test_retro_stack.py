"""CLI regressions for durable orchestration state and the retro workflow."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ORCH = Path(__file__).resolve().parents[1] / "skills/agent-orchestration/scripts/orch.py"
NOW = "2026-11-20T21:00:00Z"


class RetroWorkspace(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.assets = self.root / "assets.yaml"
        self.ledger = self.root / "ledger.jsonl"
        self.plans = self.root / "plans"
        self.plans.mkdir()

    def orch(self, *args, cwd=None, now=NOW):
        clock = [] if args[0] == "ledger-check" else ["--now", now]
        p = subprocess.run([sys.executable, str(ORCH), *map(str, args), "--assets", str(self.assets), *clock],
                           cwd=cwd or self.root, capture_output=True, text=True, check=False)
        return p.returncode, p.stdout + p.stderr

    def git(self, *args, cwd=None):
        subprocess.run(["git", *args], cwd=cwd or self.root, capture_output=True, text=True, check=True)

    def rows(self):
        return [json.loads(line) for line in self.ledger.read_text(encoding="utf-8").splitlines()]


class LedgerAndSupervisionTests(RetroWorkspace):
    SELECT = ("log", "--event", "select", "--ref", "PR-4", "--complexity", "standard", "--risk", "low",
              "--provider", "pool-a", "--model", "example", "--effort", "medium")

    def snapshot(self, entries, **fields):
        path = self.plans / "work.threads.json"
        path.write_text(json.dumps(dict(repo="example", threads=entries, **fields)), encoding="utf-8")
        return path

    def test_remote_identity_and_completion_rederivation(self):
        self.git("init", "-q")
        self.git("remote", "add", "origin", "git@example.invalid:team/example-app.git")
        self.ledger.write_text(json.dumps(dict(event="select", repo="t3-abc123", ref="PR-4", complexity="hard",
                                               risk="low", provider="pool-a", model="example", effort="high")) + "\n")
        rc, out = self.orch("log", "--event", "complete", "--ref", "PR-4", "--outcome", "ok")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.rows()[-1]["repo"], "example-app")

    def test_common_git_dir_and_policy_work_without_origin(self):
        repo = self.root / "example"
        repo.mkdir()
        tmp = self.root / "wt-123"
        self.git("init", "-q", cwd=repo)
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "-c", "commit.gpgsign=false",
                 "-c", "core.hooksPath=/dev/null", "commit", "--allow-empty", "-m", "base", cwd=repo)
        self.git("worktree", "add", "--detach", tmp, cwd=repo)
        self.assertEqual(self.orch(*self.SELECT, cwd=tmp)[0], 0)
        self.assertEqual(self.rows()[-1]["repo"], "example")
        (tmp / ".agents").mkdir()
        (tmp / ".agents/orchestration.md").write_text("- Repo-name: shared-app\n", encoding="utf-8")
        self.assertEqual(self.orch(*self.SELECT, cwd=tmp)[0], 0)
        self.assertEqual(self.rows()[-1]["repo"], "shared-app")

    def test_suspicious_checkout_requires_explicit_name(self):
        tree = self.root / "t3-example"
        tree.mkdir()
        self.git("init", "-q", cwd=tree)
        rc, out = self.orch(*self.SELECT, cwd=tree)
        self.assertEqual(rc, 1, out)
        self.assertFalse(self.ledger.exists())
        self.assertEqual(self.orch(*self.SELECT, "--repo", "example", cwd=tree)[0], 0)

    def test_ledger_audit_and_alias_migration_are_idempotent(self):
        self.assets.write_text("preferences:\n  ledger:\n    repo_aliases: {wt-demo: example}\n", encoding="utf-8")
        self.snapshot([dict(id="worker", ref="PR-8", role="reviewer", state="completed")])
        self.ledger.write_text('{"event":"select","repo":"wt-demo","ref":"PR-4"}\ninvalid line\n', encoding="utf-8")
        rc, out = self.orch("ledger-check")
        self.assertEqual(rc, 0, out)
        self.assertIn("suspicious repo wt-demo", out)
        self.assertIn("select without complete for example/PR-4", out)
        self.assertIn("delegation PR-8 (reviewer) has no select", out)
        self.assertIn("action: backfill 3 ledger gap(s)", out)
        self.assertIn("action: backfill", self.orch("retro-check", "--repo", "example")[1])
        self.assertIn("migrated: 1 row(s)", self.orch("ledger-check", "--migrate")[1])
        self.assertIn("migrated: 0 row(s)", self.orch("ledger-check", "--migrate")[1])
        self.assertTrue(self.ledger.read_text().endswith("invalid line\n"))

    def test_tick_wakes_on_crossing_and_board_publishes_thread_without_markdown(self):
        snapshot = self.plans / "work.threads.json"
        snapshot.write_text(json.dumps({"repo": "example", "updated_at": "2026-11-19T10:00:00Z", "threads": [
            {"id": "worker-1", "ref": "PR-4", "role": "implementer", "state": "running", "progress_at": "2026-11-19T10:00:00Z"}
        ]}), encoding="utf-8")
        rc, out = self.orch("tick", snapshot)
        self.assertEqual(rc, 0, out)
        self.assertIn("worker-1", out)
        self.assertIn("no progress", out)
        self.assertTrue(self.orch("tick", snapshot, now="2026-11-20T21:30:00Z")[1].endswith("action: none\n"))
        target = self.root / "board.json"
        rc, out = self.orch("board", "--publish", target)
        self.assertEqual(rc, 0, out)
        board = json.loads(target.read_text(encoding="utf-8"))
        self.assertEqual(board["plans"][0]["threads"][0]["id"], "worker-1")
        self.assertEqual(board["stale_plans"], ["work"])

    def test_tick_policy_signal_limits_and_stop_rules(self):
        self.assets.write_text('preferences:\n  tick:\n    max_quiet_ticks: 9\n    signals: {memory: ["false"]}\n', encoding="utf-8")
        (self.root / ".agents").mkdir()
        (self.root / ".agents/orchestration.md").write_text(
            '- Tick: {"signals":["memory"],"interval_minutes":5,"max_quiet_ticks":2,"pr_hold_hours":1}\n'
            '- Review-options: {"max_rounds":1}\n', encoding="utf-8")
        thread = dict(id="lead", ref="PR-4", role="orchestrator", state="quota", run_id="one",
                      review_rounds=2, held_at="2026-11-20T19:00:00Z")
        path = self.snapshot([thread])
        rc, out = self.orch("tick", path)
        self.assertEqual(rc, 0, out)
        self.assertIn("action: wake orchestrator for 4", out)
        self.assertTrue(self.orch("tick", path, now="2026-11-20T21:05:00Z")[1].endswith("action: none\n"))
        self.assertIn("quiet tick limit reached", self.orch("tick", path, now="2026-11-20T21:10:00Z")[1])
        self.snapshot([{**thread, "state": "closed"}])
        self.assertIn("all items closed", self.orch("tick", path, now="2026-11-20T21:11:00Z")[1])

    def test_board_publish_failure_preserves_previous_document(self):
        target = self.root / "board.json"
        target.write_text('{"previous": true}\n', encoding="utf-8")
        (self.plans / "broken.threads.json").write_text("{invalid", encoding="utf-8")
        rc, out = self.orch("board", "--publish", target)
        self.assertEqual(rc, 1, out)
        self.assertEqual(json.loads(target.read_text()), {"previous": True})
