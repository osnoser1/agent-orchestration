"""CLI regressions for durable orchestration state and the retro workflow."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
from tests._isolation import isolate_module, run_cli  # noqa: E402

setUpModule = isolate_module


ORCH = REPO_ROOT / "skills/agent-orchestration/scripts/orch.py"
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
        clock = () if args[0] == "policy" else ("--now", now)
        p = run_cli(ORCH, *map(str, args), "--assets", str(self.assets), *clock,
                    cwd=cwd or self.root, capture_output=True, text=True, check=False)
        return p.returncode, p.stdout + p.stderr

    def assert_unknown_target(self, *args):
        rc, out = self.orch(*args)
        self.assertEqual(rc, 3, out)
        self.assertIn("determine the target tip", out)

    def git(self, *args, cwd=None):
        return subprocess.run(["git", *args], cwd=cwd or self.root, capture_output=True, text=True, check=True,
                              env={**os.environ, "GIT_AUTHOR_DATE": NOW, "GIT_COMMITTER_DATE": NOW}).stdout.strip()

    def rows(self):
        return [json.loads(line) for line in self.ledger.read_text(encoding="utf-8").splitlines()]


class LedgerAndSupervisionTests(RetroWorkspace):
    SELECT = ("log", "--event", "select", "--ref", "PR-4", "--complexity", "standard", "--risk", "low",
              "--provider", "pool-a", "--model", "example", "--effort", "medium")

    def test_context_refresh_resolves_threshold_and_checks_the_boundary(self):
        def refresh(tokens):
            rc, out = self.orch("policy", "--context-tokens", tokens)
            self.assertEqual(rc, 0, out)
            return out.splitlines()[-1]

        disabled = "action: keep context (token threshold disabled; refresh on harness signals)"
        unknown = "action: keep context (unknown window; pass --context-window or refresh on harness signals)"
        self.assertEqual(refresh(900000), unknown)
        self.assets.write_text("preferences: {context: {refresh_tokens: null}}\n", encoding="utf-8")
        self.assertEqual(refresh(900000), disabled)
        self.assets.write_text("preferences: {context: {refresh_tokens: 200000}}\n", encoding="utf-8")
        self.assertEqual(refresh(200000), "action: refresh context (reached 200000 input tokens)")
        policy = self.root / ".agents" / "orchestration.md"
        policy.parent.mkdir()
        policy.write_text('- Context: {"refresh_tokens": 220000}\n', encoding="utf-8")
        self.assertEqual(refresh(200000), "action: keep context (below 220000 input tokens)")
        self.assertEqual(refresh(220000), "action: refresh context (reached 220000 input tokens)")
        policy.write_text('- Context: {"refresh_tokens": 0}\n', encoding="utf-8")
        self.assertEqual(self.orch("policy", "--check")[0], 1)
        self.assertEqual(refresh(200000), "action: refresh context (reached 200000 input tokens)")
        self.assets.write_text("preferences: {context: {refresh_tokens: true}}\n", encoding="utf-8")
        rc, out = self.orch("check")
        self.assertEqual(rc, 1)
        self.assertIn("assets preferences.context.refresh_tokens: expected positive integer", out)
        self.assertEqual(refresh(900000), unknown)
        self.assertEqual(self.orch("policy", "--context-tokens", -1)[0], 1)

    def test_rotation_preserves_history_row_numbers_and_alias_migration(self):
        def audit():
            rc, output = self.orch("ledger-check", "--plans-dir", self.plans, "--migrate")
            self.assertEqual(rc, 0, output)
            return output

        first = {"event": "friction", "ref": "first", "repo": "old", "severity": "P3", "category": "unknown",
                 "ts": NOW, "note": "first note"}
        self.ledger.write_text("invalid row\n" + json.dumps(first) + "\n", encoding="utf-8")
        self.assertNotIn("rotated:", audit())
        self.assertTrue(self.ledger.exists())
        self.assets.write_text("preferences:\n  ledger:\n    rotate_bytes: 1\n", encoding="utf-8")
        self.assertIn("rotated:", audit())
        self.assertFalse(self.ledger.exists())
        self.assertNotIn("rotated:", audit())
        second = {**first, "ref": "second", "note": "second note"}
        self.ledger.write_text(json.dumps(second) + "\n", encoding="utf-8")
        self.assets.write_text("preferences:\n  ledger:\n    rotate_bytes: 1\n    repo_aliases: {old: example}\n",
                               encoding="utf-8")
        self.assertIn("migrated: 2 row(s)", audit())
        self.assertEqual(len(list(self.root.glob("ledger.jsonl.archive-*"))), 2)
        rc, output = self.orch("retro-check", "--repo", "example", "--full")
        self.assertEqual(rc, 0, output)
        self.assertIn("row 2:", output)
        self.assertIn("row 3:", output)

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
        tree = self.root / "t3-abc123"
        tree.mkdir()
        self.git("init", "-q", cwd=tree)
        rc, out = self.orch(*self.SELECT, cwd=tree)
        self.assertEqual(rc, 1, out)
        self.assertFalse(self.ledger.exists())
        self.assertEqual(self.orch(*self.SELECT, "--repo", "example", cwd=tree)[0], 0)

    def test_explicit_repo_and_policy_names_override_worktree_heuristics(self):
        tree = self.root / "wt-tools"
        tree.mkdir()
        self.git("init", "-q", cwd=tree)
        for name in (".github", "site-20261202", "wt-tools"):
            with self.subTest(repo=name):
                rc, out = self.orch(*self.SELECT, "--repo", name, cwd=tree)
                self.assertEqual(rc, 0, out)
                self.assertEqual(self.rows()[-1]["repo"], name)
        self.assertEqual(self.orch(*self.SELECT, cwd=tree)[0], 1)
        policy = tree / ".agents/orchestration.md"
        policy.parent.mkdir()
        policy.write_text("- Repo-name: .github\n")
        rc, out = self.orch("policy", cwd=tree)
        self.assertEqual(rc, 0, out)
        rc, out = self.orch("log", "--event", "complete", "--ref", "PR-4", "--outcome", "ok", cwd=tree)
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.rows()[-1]["repo"], ".github")
        self.assertEqual(self.rows()[-1]["provider"], "pool-a")
        rc, out = self.orch("review-round", "--repo", ".github", "--ref", "PR-4", "--run-id", "review-1",
                            "--result", "clean", cwd=tree)
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.rows()[-1]["repo"], ".github")
        policy.unlink()
        self.assets.write_text("preferences: {ledger: {repo_aliases: {wt-tools: wt-tools}}}\n")
        rc, out = self.orch("check")
        self.assertEqual(rc, 0, out)
        rc, out = self.orch(*self.SELECT, cwd=tree)
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.rows()[-1]["repo"], "wt-tools")

    def test_logs_use_target_checkout_and_legacy_fields_require_an_alias(self):
        caller = self.root / "caller"
        tree = self.root / "wt-linked"
        caller.mkdir()
        tree.mkdir()
        self.git("init", "-q", cwd=tree)
        self.git("remote", "add", "origin", "https://example.invalid/team/example.git", cwd=tree)
        nested = tree / "src"
        nested.mkdir()
        self.ledger.write_text(json.dumps(dict(event="select", repo="wt-previous", ref="PR-4", provider="pool-a")) + "\n")
        complete = ("log", "--event", "complete", "--ref", "PR-4", "--outcome", "ok", "--repo-dir", nested)
        rc, out = self.orch(*complete, cwd=caller)
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.rows()[-1]["repo"], "example")
        self.assertTrue(self.rows()[-1]["select_missing"])
        self.assertNotIn("provider", self.rows()[-1])
        self.assets.write_text("preferences: {ledger: {repo_aliases: {wt-previous: example}}}\n")
        self.assertEqual(self.orch(*complete, cwd=caller)[0], 0)
        self.assertEqual(self.rows()[-1]["provider"], "pool-a")
        friction = ("log", "--event", "friction", "--ref", "PR-4", "--note", "dispatch failed", "--repo-dir", nested)
        self.assertEqual(self.orch(*friction, cwd=caller)[0], 0)
        self.assertEqual(self.rows()[-1]["repo"], "example")
        self.git("remote", "remove", "origin", cwd=tree)
        rc, out = self.orch(*friction, cwd=caller)
        self.assertEqual(rc, 0, out)
        self.assertIn("note: set Repo-name or pass --repo with the canonical repo name", out)
        self.assertEqual((self.rows()[-1]["repo"], self.rows()[-1]["note"]), ("unknown", "dispatch failed"))
        self.assertEqual(self.orch(*friction[:-1], tree / "missing", cwd=caller)[0], 0)
        self.assertEqual(self.rows()[-1]["repo"], "unknown")
        self.assertEqual(self.orch(*friction[:-1], tree / "missing", "--repo", ".github", cwd=caller)[0], 0)
        self.assertEqual(self.rows()[-1]["repo"], ".github")
        self.assertIn("row(s) with suspicious repo", self.orch("ledger-check")[1])
        rc, out = self.orch(*complete, cwd=caller)
        self.assertEqual(rc, 1, out)
        self.assertIn("pass --repo <canonical name>", out.splitlines()[-1])

    def test_escalate_resolves_repo_before_printing_its_decision(self):
        tree = self.root / "wt-tools"
        tree.mkdir()
        self.git("init", "-q", cwd=tree)
        args = ("escalate", "--role", "implementer", "--ref", "PR-4", "--current", "pool-a:gpt-6-2-sol@medium",
                "--cause", "rework", "--complexity", "standard", "--risk", "low", "--available", "pool-a:gpt-6-2-sol")
        rc, out = self.orch(*args, cwd=tree)
        self.assertEqual(rc, 1, out)
        self.assertNotIn("escalate: implementer", out)
        self.assertFalse(self.ledger.exists())
        rc, out = self.orch(*args, "--dry-run", cwd=tree)
        self.assertEqual(rc, 0, out)
        self.assertIn("note: dry run", out)
        policy = tree / ".agents/orchestration.md"
        policy.parent.mkdir()
        policy.write_text("- Repo-name: .github\n")
        rc, out = self.orch(*args, cwd=tree)
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.rows()[-1]["repo"], ".github")

    def test_top_level_identity_accepts_t3_names_and_hidden_git_directories(self):
        self.git("init", "-q")
        self.git("remote", "add", "origin", "https://example.invalid/team/t3-widget.git")
        rc, out = self.orch(*self.SELECT)
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.rows()[-1]["repo"], "t3-widget")
        linked = self.root / "bare-app"
        linked.mkdir()
        self.git("init", "--bare", "-q", ".bare", cwd=linked)
        (linked / ".git").write_text("gitdir: .bare\n")
        self.assertEqual(self.orch(*self.SELECT, cwd=linked)[0], 0)
        self.assertEqual(self.rows()[-1]["repo"], "bare-app")

    def test_ledger_audit_and_alias_migration_are_idempotent(self):
        self.assets.write_text("preferences:\n  ledger:\n    repo_aliases: {wt-demo: example}\n", encoding="utf-8")
        self.snapshot([dict(id="worker", ref="PR-8", role="reviewer", state="completed")])
        self.ledger.write_text('{"event":"select","repo":"wt-demo","ref":"PR-4"}\ninvalid line\n', encoding="utf-8")
        rc, out = self.orch("ledger-check")
        self.assertEqual(rc, 0, out)
        self.assertIn("1 row(s) with suspicious repo", out)
        self.assertIn("1 select(s) without complete\n  row 1: example/PR-4", out)
        self.assertIn("1 delegation(s) without a select\n  work: PR-8 (reviewer)", out)
        self.assertIn("action: backfill 3 ledger gap(s)", out)
        retro = self.orch("retro-check", "--repo", "example")[1]
        self.assertIn("action: backfill 3 ledger gap(s)", retro)
        self.assertIn("no retro for example yet", retro)
        self.assertIn("migrated: 1 row(s)", self.orch("ledger-check", "--migrate")[1])
        self.assertIn("migrated: 0 row(s)", self.orch("ledger-check", "--migrate")[1])
        self.assertTrue(self.ledger.read_text().endswith("invalid line\n"))

    def test_ledger_audit_treats_queued_threads_as_active(self):
        self.ledger.write_text('{"event":"select","repo":"example","ref":"PR-4"}\n', encoding="utf-8")
        thread = dict(id="worker", ref="PR-4", role="implementer", state="queued")
        self.snapshot([thread])
        rc, out = self.orch("ledger-check", "--repo", "example")
        self.assertEqual(rc, 0, out)
        self.assertEqual(out.splitlines()[-1], "ok: no ledger gaps found")
        self.snapshot([{**thread, "state": "completed"}])
        self.assertIn("1 select(s) without complete", self.orch("ledger-check", "--repo", "example")[1])

    def test_audit_sees_unlogged_active_dispatches_and_ignores_undispatched_queue(self):
        worker = dict(id="worker", ref="PR-4", role="implementer", state="running", progress_at=NOW)
        queued = dict(worker, id="queued", ref="PR-5", state="queued")
        self.snapshot([worker, queued])
        rc, out = self.orch("ledger-check", "--repo", "example")
        self.assertEqual(rc, 0, out)
        self.assertIn("1 delegation(s) without a select\n  work: PR-4 (implementer)", out)
        self.assertNotIn("PR-5", out)
        self.assertIn("action: backfill 1 ledger gap(s)", out)

    def test_daily_drop_compares_the_same_local_cutoff_and_validates_thresholds(self):
        def rows(day, count, hour, event):
            return [dict(ts=f"{day}T{hour}:00:00-05:00", repo="example", event=event)] * count

        entries = rows("2026-11-19", 20, "15", "friction") + rows("2026-11-19", 40, "22", "friction")
        entries += rows("2026-11-20", 5, "15", "friction") + rows("2026-11-20", 8, "15", "dispatch")
        self.ledger.write_text("".join(json.dumps(e) + "\n" for e in entries))
        self.assets.write_text("preferences: {ledger: {daily_timezone: America/Bogota}}\n")
        rc, out = self.orch("ledger-check", "--repo", "example")
        self.assertEqual(rc, 0, out)
        self.assertIn("daily friction drop for example: 20 -> 5", out)
        self.assertNotIn("daily total drop", out)
        (self.root / ".agents").mkdir()
        (self.root / ".agents/orchestration.md").write_text('- Ledger: {"daily_min_ratio":0.2}\n')
        self.assertNotIn("daily friction drop", self.orch("ledger-check", "--repo-dir", self.root)[1])
        self.assertIn("daily total drop for example: 60 -> 13", self.orch("ledger-check", now="2026-11-21T04:00:00Z")[1])

    def test_retro_reports_daily_drop_with_its_backfill_action(self):
        self.assets.write_text("preferences: {ledger: {daily_timezone: UTC, daily_min_baseline_rows: 2}}\n")
        rows = [dict(repo="example", ts="2026-11-19T19:00:00Z", event="friction"),
                dict(repo="example", ts="2026-11-19T20:00:00Z", event="friction"),
                dict(repo="example", ts="2026-11-19T20:30:00Z", event="retro")]
        self.ledger.write_text("".join(json.dumps(row) + "\n" for row in rows))
        rc, out = self.orch("retro-check", "--repo", "example")
        self.assertEqual(rc, 0, out)
        self.assertIn("daily total drop for example: 3 -> 0", out)
        self.assertIn("daily friction drop for example: 2 -> 0", out)
        self.assertTrue(out.splitlines()[-1].startswith("action: investigate 2 daily ledger drop(s)"), out)

    def test_retro_reports_current_ledger_gaps_and_preserves_due_decision(self):
        self.snapshot([dict(id="active", ref="PR-5", role="implementer", state="running")])
        (self.plans / "foreign.threads.json").write_text('{"repo":"other","threads":null}')
        (self.plans / "unknown.threads.json").write_text("{broken")
        (self.plans / "matching.threads.json").write_text('{"repo":"example","threads":null}')
        entries = [
            dict(event="select", repo="example"),
            dict(event="retro", repo="example", ts="2026-11-20T19:00:00Z"),
            dict(event="select", repo="example", ref="PR-5"),
            dict(event="select", repo="example"), dict(event="select", repo="example"),
            dict(event="select", repo="wt-unknown", ref="PR-5"),
            dict(event="friction", repo="example", ref="PR-7", severity="P0", category="no-ops"),
        ]
        self.ledger.write_text("".join(json.dumps(e) + "\n" for e in entries))
        rc, out = self.orch("retro-check", "--repo", "example")
        self.assertEqual(rc, 0, out)
        self.assertIn("2 select(s) without item ref", out)
        self.assertIn("1 row(s) with unaliased suspicious repo", out)
        self.assertNotIn("PR-5", out)
        self.assertNotIn("foreign", out)
        self.assertNotIn("\n  unknown\n", out)
        self.assertIn("1 unreadable thread snapshot(s)\n  matching", out)
        self.assertIn("friction: 1 new row(s)", out)
        self.assertTrue(out.splitlines()[-1].startswith("action: run retro"), out)

    def test_friction_infers_repo_and_defaults_for_missing_fields(self):
        self.git("init", "-q")
        self.git("remote", "add", "origin", "https://example.invalid/team/example.git")
        args = ("log", "--event", "friction", "--ref", "PR-3", "--note", "dispatch failed")
        rc, out = self.orch(*args)
        self.assertEqual(rc, 0, out)
        self.assertIn("note: used friction defaults", out)
        self.assertEqual([(r["repo"], r["category"], r["severity"]) for r in self.rows()], [("example", "unknown", "P3")])
        self.assets.write_text("preferences: {ledger: {friction_default_category: no-ops, friction_default_severity: P2}}\n")
        (self.root / ".agents").mkdir()
        (self.root / ".agents/orchestration.md").write_text('- Ledger: {"friction_default_severity":"P1"}\n')
        rc, out = self.orch(*args)
        self.assertEqual(rc, 0, out)
        self.assertEqual((self.rows()[-1]["category"], self.rows()[-1]["severity"]), ("no-ops", "P1"))
        rc, out = self.orch(*args, "--repo", "other")
        self.assertEqual(rc, 0, out)
        self.assertEqual((self.rows()[-1]["repo"], self.rows()[-1]["severity"]), ("other", "P2"))

    def test_failure_records_one_friction_per_item_and_error(self):
        self.git("init", "-q")
        self.git("remote", "add", "origin", "https://example.invalid/team/example.git")
        error = "unknown error with token=sensitive-value"
        for ref, problem in (("PR-7", error), ("PR-7", error), ("PR-8", error), ("PR-7", "different error")):
            rc, out = self.orch("failure", problem, "--ref", ref, "--role", "implementer")
            self.assertEqual(rc, 0, out)
            self.assertTrue(out.endswith("action: retry once\n"), out)
        self.assertNotIn("sensitive-value", self.ledger.read_text())
        self.assertEqual(self.rows()[0]["error_excerpt"], "unknown error with <redacted>")
        self.assertEqual([(r["repo"], r["ref"], r["event"]) for r in self.rows()],
                         [("example", "PR-7", "friction"), ("example", "PR-8", "friction"), ("example", "PR-7", "friction")])
        self.assertEqual(self.rows()[0]["error_hash"], self.rows()[1]["error_hash"])
        self.assertNotEqual(self.rows()[0]["error_hash"], self.rows()[2]["error_hash"])

    def test_complete_without_select_is_auditable_for_each_role(self):
        for role in ((), ("--role", "reviewer")):
            rc, out = self.orch("log", "--event", "complete", "--outcome", "failed", "--ref", "PR-3", "--repo", "example", *role)
            self.assertEqual(rc, 0, out)
        self.assertEqual([(r["role"], r["select_missing"]) for r in self.rows()], [("unknown", True), ("reviewer", True)])
        self.assertIn("ledger: 2 complete(s) without a select", self.orch("ledger-check", "--repo", "example")[1])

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

    def test_tick_reports_actual_age_once_per_progress_episode_and_obeys_work_bounds(self):
        self.assets.write_text('preferences: {tick: {stall_minutes_by_work_type: {verification: 90, reviewer: 30}}}\n')
        (self.root / ".agents").mkdir()
        (self.root / ".agents/orchestration.md").write_text('- Tick: {"stall_minutes_by_work_type":{"verification":120}}\n')
        worker = dict(id="worker", ref="PR-4", role="implementer", state="running",
                      work_type="verification", progress_at="2026-11-20T19:30:00Z", run_id="run-1")
        reviewer = dict(id="reviewer", ref="PR-5", role="reviewer", state="idle", progress_at="2026-11-20T20:20:00Z")
        snapshot = self.snapshot([worker, reviewer])
        rc, out = self.orch("tick", snapshot)
        self.assertEqual(rc, 0, out)
        self.assertIn("reviewer: no progress for 40 min", out)
        self.assertIn("reviewer limit 30 min", out)
        self.assertIn("last progress 2026-11-20T20:20:00+00:00", out)
        self.assertNotIn("worker:", out)
        self.assertIn("confirm stop before any replacement", out)
        self.assertIn("action: none", self.orch("tick", snapshot)[1])
        out = self.orch("tick", snapshot, now="2026-11-20T21:30:00Z")[1]
        self.assertIn("worker: no progress for 120 min", out)
        self.assertIn("verification limit 120 min", out)
        self.snapshot([dict(worker, progress_at="2026-11-20T21:10:00Z", run_id="run-2"), reviewer])
        out = self.orch("tick", snapshot, now="2026-11-20T23:30:00Z")[1]
        self.assertEqual(out.count("no progress"), 1, out)
        self.assertIn("worker: no progress for 140 min", out)

    def test_tick_excludes_waits_notifying_children_and_idle_threads_without_work(self):
        stale = "2026-11-20T14:00:00Z"
        thread = dict(id="command", ref="PR-4", role="implementer", state="running", progress_at=stale, run_id="start")
        idle = dict(thread, id="idle", state="idle", pending_work=False)
        notifying = dict(thread, id="notify", notifies=True)
        others = [dict(thread, id="approval", state="idle", wait_kind="approval"),
                  dict(thread, id="reset", state="waiting", wait_kind="provider-reset"), idle, notifying]
        snapshot = self.snapshot([dict(thread, wait_kind="command"), *others])
        rc, out = self.orch("tick", snapshot)
        self.assertEqual((rc, out), (0, "action: none\n"))
        self.snapshot([dict(thread, run_id="resumed"), *others])
        self.assertEqual(self.orch("tick", snapshot, now="2026-11-20T21:01:00Z")[1], "action: none\n")
        out = self.orch("tick", snapshot, now="2026-11-20T22:01:00Z")[1]
        self.assertIn("command: no progress for 60 min", out)
        self.assertEqual(out.count("no progress"), 1, out)

    def test_tick_stall_clock_compares_snapshot_run_ids_verbatim(self):
        thread = dict(id="command", ref="PR-4", role="implementer", state="running", progress_at="2026-11-20T14:00:00Z")
        for run in ("resumed", "", "has space", "run:" + "a" * 207):
            with self.subTest(run=run[:12]):
                (self.plans / "work.tick.json").unlink(missing_ok=True)
                snapshot = self.snapshot([dict(thread, run_id=run, wait_kind="command")])
                self.assertEqual(self.orch("tick", snapshot), (0, "action: none\n"))
                self.snapshot([dict(thread, run_id=run)])
                self.assertEqual(self.orch("tick", snapshot, now="2026-11-20T21:01:00Z")[1], "action: none\n")
                self.assertIn("command: no progress for 60 min", self.orch("tick", snapshot, now="2026-11-20T22:01:00Z")[1])

    def test_tick_reports_stale_waiting_without_a_known_wait(self):
        path = self.snapshot([dict(id="worker", ref="PR-4", role="implementer", state="waiting",
                                   progress_at="2026-11-20T19:45:00Z")])
        rc, out = self.orch("tick", path)
        self.assertEqual(rc, 0, out)
        self.assertIn("worker: no progress for 75 min", out)
        self.assertIn("last progress 2026-11-20T19:45:00+00:00; implementer limit 60 min", out)
        self.assertEqual(self.orch("tick", path), (0, "action: none\n"))

    def test_tick_progress_does_not_depend_on_provider_inventory_or_usage(self):
        thread = dict(id="worker", ref="PR-4", role="implementer", state="running", progress_at="2026-11-20T20:50:00Z")
        snapshot = self.snapshot([thread])
        for providers in ("", "providers: [{id: pool-a, backend: claude}]\n",
                          "providers: [{id: pool-a, backend: claude}, {id: pool-b, backend: claude}]\n"):
            with self.subTest(providers=providers):
                self.assets.write_text(providers + "preferences: {tick: {stall_minutes: 10}}\n")
                (self.plans / "work.tick.json").unlink(missing_ok=True)
                rc, out = self.orch("tick", snapshot)
                self.assertEqual(rc, 0, out)
                self.assertIn("worker: no progress for 10 min", out)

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
        self.assertEqual(out.count("crossing: "), 4, out)
        self.assertIn("action: recover orchestrator quota", out)
        self.assertTrue(self.orch("tick", path, now="2026-11-20T21:05:00Z")[1].endswith("action: none\n"))
        self.assertIn("quiet tick limit reached", self.orch("tick", path, now="2026-11-20T21:10:00Z")[1])
        self.snapshot([{**thread, "state": "closed"}])
        self.assertIn("all items closed", self.orch("tick", path, now="2026-11-20T21:11:00Z")[1])
        self.assertFalse((self.plans / "work.tick.json.lock").exists())

    def test_tick_reacts_inside_the_interval_and_deduplicates_quiet_credit(self):
        self.assets.write_text("preferences: {tick: {max_quiet_ticks: 2}}\n")
        thread = dict(id="lead", ref="PR-4", role="orchestrator", state="running")
        snapshot = self.snapshot([thread])
        self.assertIn("action: none", self.orch("tick", snapshot, now="2026-11-20T21:00:02Z")[1])
        self.assertIn("action: none", self.orch("tick", snapshot, now="2026-11-20T21:10:00Z")[1])
        self.assertIn("quiet tick limit reached", self.orch("tick", snapshot, now="2026-11-20T21:29:59Z")[1])
        self.snapshot([dict(thread, state="quota", run_id="stop-1")])
        rc, out = self.orch("tick", snapshot, now="2026-11-20T21:30:02Z")
        self.assertEqual(rc, 0, out)
        self.assertIn("action: recover orchestrator quota", out)
        self.assertIn("exhaust --self (references/orchestrator.md#quota-recovery-from-a-tick)", out)
        self.snapshot([thread])
        self.assertIn("action: none", self.orch("tick", snapshot, now="2026-11-20T21:30:05Z")[1])
        self.snapshot([dict(thread, role="reviewer", state="quota", run_id="stop-2")])
        self.assertIn("action: wake orchestrator for 1", self.orch("tick", snapshot, now="2026-11-20T21:30:08Z")[1])
        missing = self.plans / "missing.threads.json"
        self.assertEqual(self.orch("tick", missing)[0], 1)
        self.assertFalse((self.plans / "missing.tick.json.lock").exists())

    def test_check_validates_all_supervision_settings(self):
        self.assets.write_text('''preferences:
  ledger: {repo_aliases: invalid, daily_timezone: invalid, daily_min_ratio: 1.5, daily_min_baseline_rows: 0}
  tick: {interval_minutes: -5, stall_minutes: zero, stall_minutes_by_work_type: {verification: 0}, max_quiet_ticks: 0, pr_hold_hours: -1, jitter_seconds: -1, signal_timeout_seconds: false, signals: {ram: [check-ram, --max-gb, 32]}}
  board: {stale_hours: -3, language: '123 bad!'}
  review: {max_rounds: 0}
''')
        rc, out = self.orch("check", "--full")
        self.assertEqual(rc, 1, out)
        for key in ("ledger.repo_aliases", "ledger.daily_timezone", "ledger.daily_min_ratio", "ledger.daily_min_baseline_rows",
                    "tick.interval_minutes", "tick.jitter_seconds", "tick.stall_minutes", "tick.stall_minutes_by_work_type", "tick.max_quiet_ticks",
                    "tick.pr_hold_hours", "tick.signal_timeout_seconds", "tick.signals", "board.stale_hours", "board.language", "review.max_rounds"):
            self.assertIn("preferences." + key, out)
        self.assets.write_bytes(b"\xff")
        rc, out = self.orch("board")
        self.assertEqual(rc, 1, out)
        self.assertTrue(out.splitlines()[-1].startswith("error: 1 problem(s); action:"), out)

    def test_board_publish_failure_preserves_previous_document(self):
        target = self.root / "board.json"
        target.write_text('{"previous": true}\n', encoding="utf-8")
        (self.plans / "broken.threads.json").write_text("{invalid", encoding="utf-8")
        rc, out = self.orch("board", "--publish", target)
        self.assertEqual(rc, 1, out)
        self.assertEqual(json.loads(target.read_text()), {"previous": True})

    def test_board_loads_checkout_policy_and_text_identifies_stale_plans(self):
        self.assets.write_text("preferences: {board: {language: es}}\n")
        (self.root / ".agents").mkdir()
        (self.root / ".agents/orchestration.md").write_text('- Board: {"language":"pt","stale_hours":1}\n')
        snapshot = self.snapshot([dict(id="lead", ref="PR-4", role="orchestrator", state="running")], updated_at="2026-11-20T18:00:00Z")
        self.assertEqual(json.loads(self.orch("board", "--json")[1])["data"]["language"], "pt")
        out = self.orch("board", "--repo", self.root)[1]
        self.assertIn("stale: work ", out)
        alias = self.plans / "latest.json"
        alias.symlink_to(snapshot)
        self.assertEqual(self.orch("board", "--publish", alias)[0], 1)
        self.assertTrue(alias.is_symlink())

    def test_board_caps_stale_plan_lines_with_a_plain_overflow_marker(self):
        for i in range(12):
            path = self.plans / f"work-{i:02d}.threads.json"
            thread = dict(id=f"worker-{i}", ref=f"PR-{i}", role="implementer", state="running")
            path.write_text(json.dumps(dict(repo="example", threads=[thread], updated_at="2026-11-19T10:00:00Z")),
                            encoding="utf-8")
        rc, out = self.orch("board")
        self.assertEqual(rc, 0, out)
        lines = out.splitlines()
        stale_lines = [i for i, line in enumerate(lines) if line.startswith("stale: ")]
        self.assertEqual(len(stale_lines), 10, out)
        self.assertEqual(lines[stale_lines[-1] + 1], "… 2 more (rerun with --full)")
        rc, out = self.orch("board", "--full")
        self.assertEqual(rc, 0, out)
        self.assertEqual(sum(line.startswith("stale: ") for line in out.splitlines()), 12, out)
        self.assertNotIn("rerun with --full", out)
