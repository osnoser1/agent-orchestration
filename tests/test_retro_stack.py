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
from tests._isolation import isolate_module as setUpModule, run_cli  # noqa: E402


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
            rc, out = self.orch("failure", problem, "--ref", ref)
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
        self.assertEqual(json.loads(self.orch("board", "--json")[1])["language"], "pt")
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


class ReviewConvergenceTests(RetroWorkspace):
    def rows(self):
        return [row for row in super().rows() if row["event"] != "gate"]

    def orch(self, *args, **kwargs):
        if (args[0] == "review-round" and "--self" not in args and "--text-only" not in args
                and "--report" not in args
                and ("--result" not in args or args[args.index("--result") + 1] != "clean")):
            findings = self.root / "findings.md"
            findings.write_text("P2 src/app.py:1 — preserve input validation.\n", encoding="utf-8")
            args = (*args, "--findings-file", findings)
        return super().orch(*args, **kwargs)

    def review_checkout(self):
        checkout = self.root / "example"
        checkout.mkdir()
        self.git("init", "-q", cwd=checkout)
        return checkout

    def review_commit(self, checkout, text):
        (checkout / "file.txt").write_text(text, encoding="utf-8")
        self.git("add", "file.txt", cwd=checkout)
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "-c", "commit.gpgsign=false",
                 "-c", "core.hooksPath=/dev/null", "commit", "--date", NOW, "-m", text, cwd=checkout)
        return self.git("rev-parse", "HEAD", cwd=checkout)

    def test_review_evidence_pins_range_and_names_the_tree_diff_after_an_amend(self):
        checkout = self.review_checkout()
        base = self.review_commit(checkout, "base")
        first = self.review_commit(checkout, "first")
        review = ("review-round", "--ref", "PR-7", "--repo-dir", checkout, "--base", base, "--result", "clean",
                  "--evidence", "unit:passed", "--evidence", "https://example.invalid/checks/1")
        land = ("land-check", "--ref", "PR-7", "--repo", checkout, "--base", base, "--risk", "low")
        rc, out = self.orch(*review, "--run-id", "review-1", "--head", first)
        self.assertEqual(rc, 0, out)
        self.assertIn(f"{base}..{first} (full", out)
        self.assertEqual(self.rows()[0]["evidence"], ["unit:passed", "https://example.invalid/checks/1"])
        self.assertIn("action: land now", self.orch(*land)[1])
        self.git("reset", "--hard", base, cwd=checkout)
        head = self.review_commit(checkout, "rewritten")
        rc, out = self.orch(*land)
        self.assertEqual(rc, 3, out)
        self.assertIn("stale", out)
        self.assertIn(f"{first}..{head}", out)
        self.assertIn("hold landing; re-review the delta", out)
        self.assertEqual(self.orch(*review, "--run-id", "review-1", "--head", head)[0], 1)
        rc, out = self.orch(*review, "--run-id", "review-2", "--head", head, "--delta-from", first)
        self.assertEqual(rc, 0, out)
        self.assertIn(f"{first}..{head} (delta", out)
        self.assertEqual(self.rows()[-1]["base"], base)
        self.assertEqual(self.rows()[-1]["delta_from"], first)
        self.assertIn("action: land now", self.orch(*land)[1])
        self.assertEqual(self.orch(*review, "--run-id", "late-review", "--head", first)[0], 0)
        self.assertIn("action: land now", self.orch(*land)[1])
        self.assertIn("git range-diff", self.orch("land-check", "--repo", checkout, "--ref", "PR-7",
                                                            "--risk", "low", "--base", first)[1])

    def test_equivalent_rebase_reuses_reviews_and_keeps_parallel_findings_open(self):
        checkout = self.review_checkout()
        base = self.review_commit(checkout, "base")
        head = self.review_commit(checkout, "change")
        self.assets.write_text("preferences: {ledger: {repo_aliases: {old-name: example}}}\n")
        review = ("review-round", "--ref", "PR-7", "--repo", "old-name", "--repo-dir", checkout,
                  "--base", base, "--head", head, "--evidence", "unit:passed")
        land = ("land-check", "--ref", "PR-7", "--repo", checkout, "--risk", "low")
        self.assertEqual(self.orch(*review, "--run-id", "angle-a", "--result", "findings")[0], 0)
        self.assertEqual(self.orch(*review, "--run-id", "angle-b", "--result", "clean")[0], 0)
        self.assertEqual(self.orch(*land, "--base", base)[0], 3)
        unaliased = ("review-round", "--ref", "PR-8", "--repo", "explicit-name", "--repo-dir", checkout,
                     "--base", base, "--head", head, "--evidence", "unit:passed")
        self.assertEqual(self.orch(*unaliased, "--run-id", "angle-c", "--result", "clean")[0], 0)
        named_land = ("land-check", "--ref", "PR-8", "--repo", checkout, "--risk", "low", "--base", base)
        self.assertIn("set Repo-name", self.orch(*named_land)[1])
        self.assertEqual(self.orch(*named_land, "--repo-name", "explicit-name")[0], 0)

        self.git("reset", "--hard", base, cwd=checkout)
        (checkout / "other.txt").write_text("unrelated")
        self.git("add", "other.txt", cwd=checkout)
        new_base = self.review_commit(checkout, "base")
        new_head = self.review_commit(checkout, "change")
        self.assertEqual(self.orch(*land, "--base", new_base)[0], 3)
        self.assertEqual(self.orch(*review, "--run-id", "resolution", "--result", "clean",
                                   "--resolves", "angle-a")[0], 0)
        rc, out = self.orch(*land, "--base", new_base, "--head", new_head)
        self.assertEqual(rc, 0, out)
        self.assertIn("equivalent", out)
        whitespace_head = self.review_commit(checkout, "change ")
        rc, out = self.orch(*land, "--base", new_base, "--head", whitespace_head)
        self.assertEqual(rc, 3, out)
        self.assertIn(f"{base}..{head}", out)
        self.assertIn(f"{new_base}..{whitespace_head}", out)

        newline_head = self.review_commit(checkout, "change\n")
        self.assertEqual(self.orch(*land, "--base", new_base, "--head", newline_head)[0], 3)

    def test_tick_retains_a_design_gap_when_another_reviewer_reports_clean(self):
        checkout = self.review_checkout()
        base = self.review_commit(checkout, "base")
        head = self.review_commit(checkout, "change")
        review = ("review-round", "--ref", "PR-7", "--repo-dir", checkout, "--base", base,
                  "--head", head, "--evidence", "unit:passed")
        snapshot = self.plans / "work.threads.json"
        snapshot.write_text(json.dumps({"repo": checkout.name, "threads": [
            {"id": "worker", "ref": "PR-7", "role": "implementer", "state": "running"},
        ]}))
        self.assertEqual(self.orch(*review, "--run-id", "angle-a", "--result", "design-gap")[0], 0)
        self.assertEqual(self.orch(*review, "--run-id", "angle-b", "--result", "clean")[0], 0)
        self.assertIn("require redesign", self.orch("tick", snapshot)[1])

    def test_review_patch_id_distinguishes_binary_changes_and_mode_changes(self):
        checkout = self.review_checkout()
        target = checkout / "asset.bin"
        target.write_bytes(b"\x00base")
        self.git("add", target.name, cwd=checkout)
        base = self.review_commit(checkout, "base")
        target.write_bytes(b"\x00changed")
        self.git("add", target.name, cwd=checkout)
        head = self.review_commit(checkout, "base")
        review = ("review-round", "--ref", "PR-7", "--repo-dir", checkout, "--base", base,
                  "--head", head, "--evidence", "unit:passed", "--result", "clean", "--run-id", "binary")
        land = ("land-check", "--ref", "PR-7", "--repo", checkout, "--base", base, "--risk", "low")
        self.assertEqual(self.orch(*review)[0], 0)
        self.assertEqual(self.orch(*land)[0], 0)
        self.git("update-index", "--chmod=+x", target.name, cwd=checkout)
        mode_head = self.review_commit(checkout, "base")
        self.assertEqual(self.orch(*land, "--head", mode_head)[0], 3)
        self.git("reset", "--hard", head, cwd=checkout)
        target.write_bytes(b"\x00different")
        self.git("add", target.name, cwd=checkout)
        binary_head = self.review_commit(checkout, "base")
        self.assertEqual(self.orch(*land, "--head", binary_head)[0], 3)

    def test_dirty_and_uncovered_ranges_cannot_satisfy_landing(self):
        checkout = self.review_checkout()
        base = self.review_commit(checkout, "base")
        head = self.review_commit(checkout, "first")
        review = ("review-round", "--ref", "PR-7", "--repo-dir", checkout, "--base", base,
                  "--head", head, "--evidence", "unit:passed", "--result", "clean")
        land = ("land-check", "--ref", "PR-7", "--repo", checkout, "--base", base, "--risk", "low")
        self.assertIn("record a full review", self.orch(*land)[1])
        self.assertEqual(self.orch(*review, "--run-id", "invalid", "--delta-from", base)[0], 1)
        (checkout / "file.txt").write_text("uncommitted", encoding="utf-8")
        rc, out = self.orch(*review, "--run-id", "dirty")
        self.assertEqual(rc, 0, out)
        self.assertIn("dirty tree", out)
        self.assertTrue(self.rows()[-1]["dirty"])
        self.git("restore", "file.txt", cwd=checkout)
        self.assertIn("dirty tree", self.orch(*land)[1])
        self.assertEqual(self.orch(*review, "--run-id", "clean")[0], 0)
        self.assertIn("action: land now", self.orch(*land)[1])
        self.assertEqual(self.orch("land-check", "--ref", "PR-7", "--repo", checkout, "--risk", "low")[0], 3)

    def test_review_detects_tracked_dirt_only_at_examined_head(self):
        checkout = self.review_checkout()
        base = self.review_commit(checkout, "base")
        head = self.review_commit(checkout, "reviewed")
        args = ("review-round", "--ref", "PR-7", "--repo-dir", checkout, "--base", base, "--head", head,
                "--evidence", "unit:passed", "--result", "clean")
        self.git("checkout", "-q", "--detach", base, cwd=checkout)
        (checkout / "file.txt").write_text("local edits", encoding="utf-8")
        (checkout / "scratch.txt").write_text("scratch", encoding="utf-8")
        rc, out = self.orch(*args, "--run-id", "different-checkout")
        self.assertEqual(rc, 0, out)
        self.assertFalse(self.rows()[-1]["dirty"], out)
        rc, out = self.orch(*args, "--run-id", "remote-dirty", "--dirty")
        self.assertEqual(rc, 0, out)
        self.assertTrue(self.rows()[-1]["dirty"], out)
        self.git("restore", "file.txt", cwd=checkout)
        self.git("checkout", "-q", "--detach", head, cwd=checkout)
        rc, out = self.orch(*args, "--run-id", "same-checkout")
        self.assertEqual(rc, 0, out)
        self.assertFalse(self.rows()[-1]["dirty"], out)

    def test_review_rejects_unstable_or_credentialed_evidence_urls(self):
        checkout = self.review_checkout()
        base = self.review_commit(checkout, "base")
        head = self.review_commit(checkout, "reviewed")
        args = ("review-round", "--ref", "PR-7", "--repo-dir", checkout, "--base", base, "--head", head,
                "--run-id", "review-1", "--result", "clean")
        for url in ("https://example.invalid/result?token=fixture", "https://example.invalid/result#fixture",
                    "https://test:fixture@example.invalid/result"):
            with self.subTest(url=url):
                rc, out = self.orch(*args, "--evidence", url)
                self.assertEqual(rc, 1, out)
                self.assertIn("credentials, query or fragment", out)
                self.assertNotIn("fixture", out)
                self.assertFalse(self.ledger.exists())

    def test_landing_requires_a_readable_ledger_for_ranges_and_signals(self):
        self.ledger.write_bytes(b"\xff")
        args = ("land-check", "--ref", "PR-7", "--risk", "low")
        self.assertEqual(self.orch(*args), (0, "action: land now\n"))
        for signal in (False, True):
            with self.subTest(signal=signal):
                if signal:
                    self.assets.write_text("preferences: {review: {signal: 'status:cross-review'}}\n")
                flags = () if signal else ("--base", "a" * 40)
                rc, out = self.orch(*args, *flags)
                self.assertEqual(rc, 3, out)
                self.assertIn("restore access to the review ledger", out)

    def test_range_evidence_keeps_the_exact_head_attestation_gate(self):
        checkout = self.review_checkout()
        (checkout / ".agents").mkdir()
        (checkout / ".agents/orchestration.md").write_text("- Review-signal: status:cross-review\n")
        self.git("add", ".agents", cwd=checkout)
        base = self.review_commit(checkout, "base")
        head = self.review_commit(checkout, "first")
        self.review_attempts(cwd=checkout)
        rc, out = self.orch("review-round", "--ref", "PR-7", "--run-id", "review-1", "--repo-dir", checkout,
                            "--base", base, "--head", head, "--result", "clean", "--reviewer", "pool-b:gpt-6-2-sol@high",
                            "--implementer", "claude-sonnet-5-5", "--report", "https://example.invalid/reviews/1")
        self.assertEqual(rc, 0, out)
        land = ("land-check", "--ref", "PR-7", "--risk", "low", "--repo", checkout, "--base", base, "--head", head)
        self.assertEqual(self.orch(*land)[0], 3)
        signal = self.root / "attestation.json"
        evidence = dict(signal="status:cross-review", run_id="review-1", author_run_id="review-1",
                        provider="pool-b", model="gpt-6-2-sol", head=base, posted_by="reviewer")
        signal.write_text(json.dumps(evidence))
        self.assertEqual(self.orch(*land, "--attestation", signal)[0], 3)
        signal.write_text(json.dumps(dict(evidence, head=head)))
        self.assertEqual(self.orch(*land, "--attestation", signal)[0], 0)
    def test_third_findings_round_stops(self):
        for n in range(1, 4):
            rc, out = self.orch("review-round", "--repo", "app", "--ref", "PR-7", "--run-id", f"review-{n}",
                                "--result", "findings", "--finding-class", "regression-vs-base")
            self.assertEqual(rc, 0, out)
            self.assertEqual("stop-and-redesign" in out, n == 3)
        self.assertEqual(len(self.rows()), 3)

    def test_only_reproduced_blocking_classes_hold_at_the_cap(self):
        self.assets.write_text("preferences: {review: {max_rounds: 1}}\n")
        for kind in ("regression-vs-base", "security", "data-loss", "other"):
            with self.subTest(kind=kind):
                args = ("review-round", "--ref", kind, "--run-id", "review-1", "--result", "findings")
                rc, out = self.orch(*args, "--finding-class", f"{kind}=2", "--finding-class", kind)
                self.assertEqual(rc, 0, out)
                self.assertEqual(self.rows()[-1]["finding_classes"], {kind: 3})
                action = "file 3 follow-up issue(s) and add 0 line(s) to Accepted risk" if kind == "other" else "stop-and-redesign"
                self.assertIn("action: " + action, out)
                self.assertIn("action: " + action, self.orch(*args)[1])
        self.assertEqual(len(self.rows()), 4)
        for kind in ("security=0", "other=-2", "unknown", "other=two"):
            with self.subTest(kind=kind):
                self.assertEqual(self.orch("review-round", "--ref", "bad", "--run-id", "invalid",
                                           "--finding-class", kind)[0], 1)
        self.assertEqual(len(self.rows()), 4)
        rc, out = self.orch("review-round", "--ref", "unclassified", "--run-id", "review-1", "--result", "findings")
        self.assertEqual(rc, 0, out)
        self.assertIn("action: classify remaining findings", out)

    def test_review_cap_counts_issues_and_accepted_risks(self):
        self.assets.write_text("preferences: {review: {max_rounds: 1}}\n")
        args = ("review-round", "--ref", "PR-7", "--run-id", "review-1", "--result", "findings")
        rc, out = self.orch(*args, "--finding-class", "follow-up=2", "--finding-class", "accepted-risk",
                            "--finding-class", "accepted-risk=2")
        self.assertEqual(rc, 0, out)
        action = "action: file 2 follow-up issue(s) and add 3 line(s) to Accepted risk in the PR body, then land"
        self.assertEqual(out.splitlines()[-1], action)
        self.assertEqual(self.orch(*args)[1].splitlines()[-1], action)
        self.assertEqual([r["finding_classes"] for r in self.rows()], [{"follow-up": 2, "accepted-risk": 3}])

        other = ("review-round", "--ref", "PR-8", "--run-id", "review-2", "--finding-class", "accepted-risk=2")
        rc, out = self.orch(*other)
        self.assertEqual(rc, 0, out)
        self.assertIn("action: file 0 follow-up issue(s) and add 2 line(s) to Accepted risk", out)
        rc, out = self.orch("review-round", "--ref", "PR-9", "--run-id", "review-3",
                            "--finding-class", "accepted-risk", "--finding-class", "security")
        self.assertEqual(rc, 0, out)
        self.assertIn("action: stop-and-redesign", out)

    def test_review_cap_can_require_issues_for_accepted_risks(self):
        self.assets.write_text("preferences: {review: {max_rounds: 1, after_cap_nonblocking: [follow-up]}}\n")
        args = ("review-round", "--repo", "app", "--ref", "PR-7", "--run-id", "review-1",
                "--finding-class", "accepted-risk=2")
        rc, out = self.orch(*args)
        self.assertEqual(rc, 0, out)
        self.assertIn("action: file 2 follow-up issue(s) and add 0 line(s) to Accepted risk", out)
        target = self.root / "target"
        (target / ".agents").mkdir(parents=True)
        policy = target / ".agents/orchestration.md"
        policy.write_text('- Review-options: {"after_cap_nonblocking":["follow-up","accepted-risk"]}\n')
        rc, out = self.orch(*args, "--repo-dir", target)
        self.assertEqual(rc, 0, out)
        self.assertIn("action: file 0 follow-up issue(s) and add 2 line(s) to Accepted risk", out)
        self.assets.write_text("preferences: {review: {max_rounds: 1}}\n")
        policy.write_text('- Review-options: {"after_cap_nonblocking":["follow-up"]}\n')
        self.assertIn("action: file 2 follow-up issue(s) and add 0 line(s) to Accepted risk",
                      self.orch(*args, "--repo-dir", target)[1])
        self.assertEqual([r["finding_classes"] for r in self.rows()], [{"accepted-risk": 2}])

    def test_self_review_counts_passes_separately_and_stops_idempotently(self):
        for ref, pools in (("PR-1", ""), ("PR-2", "providers: [{id: first}]\n"),
                           ("PR-3", "providers: [{id: first}, {id: second}]\n")):
            with self.subTest(ref=ref):
                self.assets.write_text(pools)
                base = ("review-round", "--ref", ref)
                args = (*base, "--self", "--run-id")
                passes = (("pass-1", 1), ("pass-1", 1), ("pass-2", 2), ("pass-3", 2), ("pass-1", 2))
                for pass_id, expected in passes:
                    rc, out = self.orch(*args, pass_id)
                    self.assertEqual(rc, 0, out)
                    self.assertIn(f"self-review: {expected}/2", out)
                    self.assertEqual("action: stop self-review; request the cross-family review" in out, expected == 2)
                rc, out = self.orch(*base, "--run-id", "review-1", "--result", "findings")
                self.assertEqual(rc, 0, out)
                self.assertIn("round: 1/3", out)
                self.assertEqual([r["run_id"] for r in self.rows() if r["ref"] == ref], ["pass-1", "pass-2", "review-1"])

    def test_review_caps_obey_target_policy_and_validate_types(self):
        self.assets.write_text("preferences: {review: {max_rounds: 1, max_self_passes: 1, after_cap_blocking: [security]}}\n")
        self.assertEqual(self.orch("check")[0], 0)
        args = ("review-round", "--ref", "PR-7", "--run-id", "review-1", "--finding-class", "security")
        self.assertIn("action: stop-and-redesign", self.orch(*args, "--repo", "app")[1])
        target = self.root / "target"
        (target / ".agents").mkdir(parents=True)
        policy = target / ".agents/orchestration.md"
        policy.write_text('- Repo-name: app\n- Review-options: {"max_self_passes":0,"after_cap_blocking":["data-loss"]}\n')
        self.assertEqual(self.orch("policy", "--repo", target)[0], 0)
        self.assertIn("action: file 1 follow-up issue(s)", self.orch(*args, "--repo-dir", target)[1])
        rc, out = self.orch("review-round", "--repo-dir", target, "--ref", "PR-7", "--self", "--run-id", "pass-1")
        self.assertEqual(rc, 0, out)
        self.assertIn("self-review: 0/0", out)
        self.assertEqual(len(self.rows()), 1)
        self.assets.write_text("preferences: {review: {max_self_passes: -1, after_cap_blocking: [other],"
                               " after_cap_nonblocking: [accepted-risk]}}\n")
        rc, out = self.orch("check", "--full")
        self.assertEqual(rc, 1, out)
        self.assertIn("preferences.review.max_self_passes", out)
        self.assertIn("preferences.review.after_cap_blocking", out)
        self.assertIn("preferences.review.after_cap_nonblocking", out)
        policy.write_text('- Review-options: {"after_cap_blocking":"security","max_self_passes":true}\n')
        self.assertEqual(self.orch("policy", "--repo", target)[0], 1)
        policy.write_text('- Review-options: {"after_cap_nonblocking":["follow-up","follow-up"]}\n')
        self.assertEqual(self.orch("policy", "--repo", target)[0], 1)

    def test_review_round_idempotence_and_stop_options(self):
        self.assets.write_text("preferences: {review: {stop_on_regression: false, max_rounds: 5}}\n")
        options = ("review-round", "--repo", "app", "--ref", "PR-7")
        self.assertIn("action: diff-check", self.orch(*options, "--text-only")[1])
        self.assertFalse(self.ledger.exists())
        self.assertIn("action: fix the findings", self.orch(*options, "--run-id", "first", "--result", "regression")[1])
        self.orch(*options, "--run-id", "first", "--result", "regression")
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(self.orch(*options, "--run-id", "first", "--result", "clean")[0], 1)
        self.assertIn("stop-and-redesign", self.orch(*options, "--run-id", "next", "--result", "design-gap")[1])

    def test_review_round_keeps_recorded_result_when_classifying(self):
        self.assets.write_text("preferences: {review: {max_rounds: 1, stop_on_regression: false}}\n")
        args = ("review-round", "--ref", "PR-7", "--run-id", "review-1")
        rc, out = self.orch(*args, "--result", "regression")
        self.assertEqual(rc, 0, out)
        self.assertIn("action: classify remaining findings", out)
        rc, out = self.orch(*args, "--finding-class", "follow-up")
        self.assertEqual(rc, 0, out)
        self.assertIn("round: 1/1", out)
        self.assertIn("action: file 1 follow-up issue", out)
        self.assertEqual(self.rows()[-1]["result"], "regression")
        clean = ("review-round", "--ref", "PR-8", "--run-id", "review-2")
        self.assertEqual(self.orch(*clean, "--result", "clean")[0], 0)
        before = self.rows()
        rc, out = self.orch(*clean, "--finding-class", "accepted-risk")
        self.assertEqual(rc, 1, out)
        self.assertIn("action: pass --finding-class for a review with findings", out)
        self.assertEqual(self.rows(), before)

    def test_refusal_retries_reworded_brief_then_switches(self):
        options = ("failure", 'stop_reason: "refusal"', "--ref", "PR-7", "--provider", "pool-a", "--model", "claude-sonnet-5-5")
        rc, out = self.orch(*options, "--run-id", "review-1")
        self.assertEqual(rc, 0, out)
        self.assertIn("retry on the same provider instance in the same thread: reword the brief", out)
        self.assertEqual(self.rows()[0]["category"], "refusal")
        self.assertEqual(self.rows()[0]["family"], "anthropic")
        self.orch(*options, "--run-id", "review-1")
        self.assertEqual(len(self.rows()), 1)
        rc, out = self.orch(*options, "--run-id", "review-2")
        self.assertEqual(rc, 0, out)
        self.assertIn("plus --role reviewer --exclude-provider pool-a, then follow its action line", out)

    def test_refusal_skips_matching_path_and_keeps_cross_family(self):
        self.assets.write_text("providers: [{id: pool-a, policy: spend-first}, {id: pool-b, policy: preserve}]\n")
        (self.root / ".agents").mkdir()
        policy = self.root / ".agents/orchestration.md"
        policy.write_text('- Review-skip: pool-a -> auth/**/*.py\n- Refusal: {"retries":0}\n')
        rc, out = self.orch("failure", 'stop_reason: "refusal"', "--provider", "pool-a", "--model", "claude-sonnet-5-5",
                            "--ref", "PR-7", "--run-id", "review-1")
        self.assertEqual(rc, 0, out)
        self.assertIn("plus --role reviewer --exclude-provider pool-a, then follow its action line", out)
        args = ("select", "--role", "reviewer", "--risk", "low", "--complexity", "standard",
                "--implementer", "gpt-6-2-sol", "--available", "pool-a:claude-sonnet-5-5,pool-b:claude-sonnet-5-5")
        self.assertIn("dispatch reviewer pool-a", self.orch(*args)[1])
        rc, out = self.orch(*args, "--paths", r".\auth\token.py")
        self.assertEqual(rc, 0, out)
        self.assertIn("dispatch reviewer pool-b", out)
        self.assertNotIn("reviewer degraded", out)
        policy.write_text("- Review-skip: pool-a -> auth/*.py\n")
        self.assertIn("dispatch reviewer pool-a", self.orch(*args, "--paths", "auth/deep/token.py")[1])

    def test_refusals_require_structured_fields_and_extend_local_catalog(self):
        (self.root / "catalog.local.yaml").write_text("refusal_patterns: {anthropic: [custom_block]}\n")
        args = ("--ref", "PR-7", "--run-id", "review-1")
        for provider, message in (("codex", "TypeError: content_filter() failed"),
                                  ("antigravity", "context length exceeded while reading blocklist.json")):
            rc, out = self.orch("failure", message, "--provider", provider, *args)
            self.assertEqual(rc, 0, out)
            self.assertNotEqual(self.rows()[-1]["category"], "refusal")
        for provider, message in (("codex", "finish_reason: content_filter"), ("antigravity", "finishReason: PROHIBITED_CONTENT"),
                                  ("claudeAgent", 'stop_reason: "refusal"'), ("claudeAgent", "code: custom_block")):
            rc, out = self.orch("failure", message, "--provider", provider, "--ref", message.split()[-1])
            self.assertEqual(rc, 0, out)
            self.assertEqual(self.rows()[-1]["category"], "refusal", out)

    def test_refusals_match_complete_values_in_dotted_sdk_fields(self):
        cases = (
            ("codex", "choice.finish_reason=content_filter", True),
            ("antigravity", "candidate.finishReason=PROHIBITED_CONTENT", True),
            ("claudeAgent", 'message.stop_reason="refusal"', True),
            ("codex", "error.code: content_policy_violation", True),
            ("codex", 'code: "content_filter helper failed"', False),
            ("codex", "type=content_filter.NotAllowed", False),
            ("claudeAgent", "code=refusal()", False),
            ("claudeAgent", "code='refusal\"", False),
        )
        for i, (provider, message, refusal) in enumerate(cases):
            with self.subTest(message=message):
                rc, out = self.orch("failure", message, "--provider", provider, "--ref", f"PR-{i}")
                self.assertEqual(rc, 0, out)
                self.assertEqual(self.rows()[-1]["category"] == "refusal", refusal, out)

    def test_refusal_reports_unreadable_ledger(self):
        original = b"\xff\xfe\xfd"
        self.ledger.write_bytes(original)
        rc, out = self.orch("failure", 'stop_reason: "refusal"', "--provider", "claudeAgent", "--ref", "PR-7")
        self.assertEqual(rc, 1, out)
        self.assertEqual(out.splitlines()[-1], "action: restore ledger access and rerun failure to determine whether a retry remains")
        self.assertEqual(self.ledger.read_bytes(), original)

    def review_attempts(self, *, ref="PR-7", implementer="claude-sonnet-5-5", reviewer="gpt-6-2-sol", cwd=None):
        for role, provider, model in (("implementer", "pool-a", implementer), ("reviewer", "pool-b", reviewer)):
            observed = f"{provider}:{model}@high"
            rc, out = self.orch("log", "--event", "select", "--ref", ref, "--role", role, "--complexity", "standard",
                                "--risk", "low", "--provider", provider, "--model", model, "--effort", "high",
                                "--requested", observed, "--effective", observed, cwd=cwd)
            self.assertEqual(rc, 0, out)

    def test_reviewer_attestation_checks_actual_review_and_exact_head(self):
        (self.root / ".agents").mkdir()
        (self.root / ".agents/orchestration.md").write_text("- Review-signal: status:cross-review\n", encoding="utf-8")
        head = "a" * 40
        rc, out = self.orch("land-check", "--ref", "PR-7", "--risk", "low")
        self.assertEqual(rc, 3, out)
        rc, out = self.orch("review-round", "--ref", "PR-7", "--run-id", "review-1", "--result", "clean", "--head", head,
                            "--reviewer", "pool-b/gpt-6.2-sol @ high", "--implementer", "claude-sonnet-5-5")
        self.assertEqual(rc, 0, out)
        signal = self.root / "attestation.json"
        signal.write_text(json.dumps(dict(signal="status:cross-review", run_id="review-1", author_run_id="review-1",
                                          provider="pool-b", model="gpt-6-2-sol", head=head, posted_by="reviewer")))
        land = ("land-check", "--ref", "PR-7", "--risk", "low", "--attestation", signal)
        self.assertEqual(self.orch(*land, "--head", head)[0], 3)
        self.review_attempts(implementer="gpt-6-2-sol")
        self.assertEqual(self.orch(*land, "--head", head)[0], 3)
        self.review_attempts()
        signal.write_text(json.dumps({**json.loads(signal.read_text()), "model": "gpt-6.2-sol", "head": head.upper()}))
        self.assertEqual(self.orch(*land, "--head", head)[0], 0)
        self.assertEqual(self.orch(*land, "--head", "b" * 40)[0], 3)
        evidence = json.loads(signal.read_text())
        signal.write_text(json.dumps({**evidence, "author_run_id": "lead"}))
        self.assertEqual(self.orch(*land, "--head", head)[0], 3)
        self.orch("review-round", "--ref", "PR-7", "--run-id", "review-2", "--result", "findings")
        signal.write_text(json.dumps(evidence))
        self.assertEqual(self.orch(*land, "--head", head)[0], 3)

    def test_at_cap_follow_ups_keep_the_exact_head_attestation_gate(self):
        (self.root / ".agents").mkdir()
        (self.root / ".agents/orchestration.md").write_text('- Review-signal: status:cross-review\n- Review-options: {"max_rounds":1}\n')
        self.review_attempts()
        head = "a" * 40
        args = ("review-round", "--ref", "PR-7", "--result", "findings", "--head", head,
                "--reviewer", "pool-b:gpt-6-2-sol@high", "--implementer", "claude-sonnet-5-5")
        signal = self.root / "attestation.json"
        evidence = dict(signal="status:cross-review", run_id="review-1", author_run_id="review-1",
                        provider="pool-b", model="gpt-6-2-sol", head=head, posted_by="reviewer")
        signal.write_text(json.dumps(evidence))
        land = ("land-check", "--ref", "PR-7", "--risk", "low", "--attestation", signal)
        snapshot = self.plans / "active.threads.json"
        snapshot.write_text(json.dumps(dict(repo=self.root.name, threads=[
            dict(id="worker", ref="PR-7", role="implementer", state="running")])))
        rc, out = self.orch(*args, "--run-id", "review-1")
        self.assertEqual(rc, 0, out)
        self.assertIn("action: classify remaining findings", out)
        self.assertEqual(self.orch(*land, "--head", head)[0], 3)
        rc, out = self.orch(*args, "--run-id", "review-1", "--finding-class", "accepted-risk")
        self.assertEqual(rc, 0, out)
        self.assertIn("action: file 0 follow-up issue(s) and add 1 line(s) to Accepted risk", out)
        self.assertEqual(self.orch(*land, "--head", head)[0], 0)
        self.assertEqual(self.orch(*land, "--head", "b" * 40)[0], 3)
        self.assertNotIn("require redesign", self.orch("tick", snapshot)[1])
        rc, out = self.orch(*args, "--run-id", "review-2", "--finding-class", "data-loss")
        self.assertEqual(rc, 0, out)
        self.assertIn("action: stop-and-redesign", out)
        signal.write_text(json.dumps({**evidence, "run_id": "review-2", "author_run_id": "review-2"}))
        self.assertEqual(self.orch(*land, "--head", head)[0], 3)
        self.assertIn("require redesign", self.orch("tick", snapshot)[1])

    def test_design_gaps_and_regressions_still_block_at_the_cap(self):
        (self.root / ".agents").mkdir()
        (self.root / ".agents/orchestration.md").write_text(
            '- Review-signal: status:cross-review\n- Review-options: {"max_rounds":1,"stop_on_regression":true}\n')
        head = "a" * 40
        signal = self.root / "attestation.json"
        signal.write_text(json.dumps(dict(signal="status:cross-review", run_id="review-1", author_run_id="review-1",
                                          provider="pool-b", model="gpt-6-2-sol", head=head, posted_by="reviewer")))
        cases = [(result, kind) for result in ("design-gap", "regression") for kind in (None, "accepted-risk", "follow-up")]
        for i, (result, kind) in enumerate(cases):
            ref = f"PR-{i + 10}"
            self.review_attempts(ref=ref)
            snapshot = self.plans / f"cap-{i}.threads.json"
            snapshot.write_text(json.dumps(dict(repo=self.root.name, threads=[
                dict(id="worker", ref=ref, role="implementer", state="running")])))
            finding = ("--finding-class", kind) if kind else ()
            review = ("review-round", "--ref", ref, "--run-id", "review-1", "--result", result, "--head", head,
                      "--reviewer", "pool-b:gpt-6-2-sol@high", "--implementer", "claude-sonnet-5-5", *finding)
            land = ("land-check", "--ref", ref, "--risk", "low", "--head", head, "--attestation", signal)
            checks = ((review, 0, "action: stop-and-redesign"),
                      (("tick", snapshot), 0, "1 review rounds require redesign"),
                      (land, 3, "action: hold landing"))
            for argv, expected_rc, expected_out in checks:
                with self.subTest(result=result, finding_class=kind, command=argv[0]):
                    rc, out = self.orch(*argv)
                    self.assertEqual(rc, expected_rc, out)
                    self.assertIn(expected_out, out)

    def test_attested_landing_holds_on_invalid_review_options(self):
        self.assets.write_text("preferences: {review: {max_rounds: 1, after_cap_blocking: []}}\n")
        (self.root / ".agents").mkdir()
        policy = self.root / ".agents/orchestration.md"
        signal_policy = "- Review-signal: status:cross-review\n"
        policy.write_text(signal_policy)
        self.review_attempts()
        head = "a" * 40
        rc, out = self.orch("review-round", "--ref", "PR-7", "--run-id", "review-1", "--finding-class", "security",
                            "--head", head, "--reviewer", "pool-b:gpt-6-2-sol@high", "--implementer", "claude-sonnet-5-5")
        self.assertEqual(rc, 0, out)
        signal = self.root / "attestation.json"
        signal.write_text(json.dumps(dict(signal="status:cross-review", run_id="review-1", author_run_id="review-1",
                                          provider="pool-b", model="gpt-6-2-sol", head=head, posted_by="reviewer")))
        land = ("land-check", "--ref", "PR-7", "--risk", "low", "--head", head, "--attestation", signal)
        self.assertEqual(self.orch(*land)[0], 0)
        invalid = '- Review-options: {"after_cap_blocking":["data_loss"]}\n'
        policy.write_text(signal_policy + invalid)
        rc, out = self.orch(*land)
        self.assertEqual(rc, 3, out)
        self.assertIn("action: hold landing; repair Review-options in repo policy", out)
        policy.write_text("- Review-signal: none\n" + invalid)
        rc, out = self.orch(*land)
        self.assertEqual(rc, 3, out)
        self.assertIn("action: hold landing; repair Review-options in repo policy", out)
        policy.write_text("- Review-signal: none\n")
        self.assertEqual(self.orch(*land)[0], 0)

    def test_review_signal_relay_requires_policy_and_recorded_report(self):
        (self.root / ".agents").mkdir()
        policy = self.root / ".agents/orchestration.md"
        policy.write_text("- Review-signal: label:cross review\n")
        head = "a" * 40
        link = "https://example.invalid/runs/1"
        self.review_attempts(implementer="gpt-6-2-sol", reviewer="claude-sonnet-5-5")
        self.assertEqual(self.orch("review-round", "--ref", "PR-7", "--run-id", "review-1", "--result", "clean", "--head", head,
                                   "--reviewer", "pool-b:claude-sonnet-5-5@high", "--implementer", "gpt-6-2-sol", "--report", link)[0], 0)
        signal = self.root / "attestation.json"
        evidence = dict(signal="label:cross review", run_id="review-1", posted_by="orchestrator", report=link,
                        provider="pool-b", model="claude-sonnet-5-5", head=head)
        signal.write_text(json.dumps(evidence))
        land = ("land-check", "--ref", "PR-7", "--risk", "low", "--attestation", signal, "--head", head)
        self.assertEqual(self.orch(*land)[0], 3)
        policy.write_text(policy.read_text() + "- Review-attest: orchestrator-with-run-id\n")
        self.assertEqual(self.orch(*land)[0], 0)
        signal.write_text(json.dumps({**evidence, "provider": "pool-a"}))
        self.assertEqual(self.orch(*land)[0], 3)

    def test_invalid_review_settings_fail_closed_and_check_names_them(self):
        self.assets.write_text("""preferences:
  review: {signal: 'status:', attest: invalid, stop_on_regression: never, max_rounds: false}
  refusal: {retries: -1}
  rebalance: invalid
  worker_self_review: complex
""")
        (self.root / "catalog.local.yaml").write_text("refusal_patterns: {google: ['[']}\n")
        self.assertEqual(self.orch("land-check", "--ref", "PR-7", "--risk", "low")[0], 3)
        rc, out = self.orch("check", "--full")
        self.assertEqual(rc, 1, out)
        for key in ("review.signal", "review.attest", "review.stop_on_regression", "review.max_rounds", "refusal.retries",
                    "rebalance", "worker_self_review", "refusal_patterns"):
            self.assertIn(key, out)

    def test_review_round_targets_repo_and_enriches_without_adding_round(self):
        target = self.root / "target"
        (target / ".agents").mkdir(parents=True)
        (target / ".agents/orchestration.md").write_text('- Repo-name: app\n- Review-options: {"max_rounds":1}\n')
        args = ("review-round", "--repo-dir", target, "--ref", "PR-2")
        self.assertEqual(self.orch(*args, "--text-only", "--run-id", "first", "--result", "findings")[0], 1)
        self.assertIn("stop-and-redesign", self.orch(*args, "--run-id", "first", "--result", "findings",
                                                    "--finding-class", "regression-vs-base")[1])
        self.assertEqual(self.rows()[0]["repo"], "app")
        out = self.orch(*args, "--run-id", "first", "--result", "findings", "--head", "b" * 40,
                        "--reviewer", "pool-b:gpt-6-2-sol@high", "--implementer", "claude-sonnet-5-5")[1]
        self.assertIn("round: 1/1", out)
        snapshot = self.plans / "review.threads.json"
        snapshot.write_text(json.dumps(dict(repo="app", threads=[dict(id="lead", ref="PR-2", role="orchestrator", state="idle")])))
        self.assertIn("review rounds", self.orch("tick", snapshot, "--repo", target)[1])
        self.orch(*args, "--run-id", "second", "--result", "clean")
        self.assertIn("action: none", self.orch("tick", snapshot, "--repo", target)[1])

    def test_review_round_treats_repo_as_name_even_when_a_subdirectory_exists(self):
        self.git("init", "-q")
        self.git("remote", "add", "origin", "https://example.invalid/team/monorepo.git")
        (self.root / "app").mkdir()
        (self.root / ".agents").mkdir()
        (self.root / ".agents/orchestration.md").write_text('- Review-options: {"max_rounds":1}\n')
        args = ("review-round", "--ref", "PR-9", "--result", "findings", "--run-id", "review-1")
        rc, out = self.orch(*args, "--repo", "app")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.rows()[0]["repo"], "app")
        self.assertIn("round: 1/3", out)
        self.assertIn("round: 1/1", self.orch(*args, "--repo", "monorepo")[1])
        self.assertEqual(self.orch(*args, "--repo", "./app")[0], 1)

    def test_launch_targets_repo_for_worker_and_reviewer_policy(self):
        target = self.root / "target"
        (target / ".agents").mkdir(parents=True)
        (target / ".agents/orchestration.md").write_text("- Worker-self-review: full\n- Review-skip: claudeAgent -> auth/**\n")
        specs = self.root / "specs"
        specs.mkdir()
        spec = specs / "example.launch.yaml"
        payload = self.root / "payload.json"
        (specs / "brief.md").write_text("A brief.\n")
        for role in ("implementer", "orchestrator", "reviewer"):
            spec.write_text(f"version: 1\nrole: {role}\ntitle: Example\nrepo: ../target\nbrief: brief.md\n"
                            "rubric: {size: 0, uncertainty: 0, deps: 0, consequences: 0, verification: 0, coordination: 0}\n"
                            + ("implementer: gpt-6-2-sol\n" if role == "reviewer" else ""))
            args = ("launch", spec, "--out", payload, "--no-probe", "--available", "codex:gpt-6-2-sol,claudeAgent:claude-sonnet-5-5")
            if role == "reviewer":
                rc, out = self.orch(*args)
                self.assertEqual(rc, 0, out)
                self.assertEqual(json.loads(payload.read_text())["modelSelection"]["instanceId"], "claudeAgent")
                rc, out = self.orch(*args, "--paths", "auth/file.py", "--exclude-provider", "codex")
                self.assertEqual(rc, 3, out)
            else:
                rc, out = self.orch(*args, "--exclude-provider", "codex")
                self.assertEqual(rc, 0, out)
                data = json.loads(payload.read_text())
                self.assertEqual(data["modelSelection"]["instanceId"], "claudeAgent")
                if role == "implementer":
                    self.assertIn("worker self-review: full", data["message"])

    def test_rebalance_preserves_effort_and_matches_exact_model(self):
        self.assets.write_text("providers:\n  - id: reserve\n    policy: preserve\n  - id: first\n    policy: spend-first\n")
        snapshot = self.plans / "work.threads.json"
        snapshot.write_text(json.dumps(dict(repo="app", threads=[dict(id="worker-1", ref="PR-7", role="implementer",
                                    state="running", current="reserve:claude-sonnet-5-5@high", can_switch=True)])))
        rc, out = self.orch("rebalance", snapshot, "--available", "reserve:claude-sonnet-5-5,first:claude-sonnet-5-5")
        self.assertEqual(rc, 0, out)
        self.assertIn("first:claude-sonnet-5-5@high", out)
        self.assertIn("action: suggest", out)
        self.assertIn("ok: no better instance", self.orch("rebalance", snapshot, "--available", "reserve:claude-sonnet-5-5")[1])
        (self.root / ".agents").mkdir()
        policy = self.root / ".agents/orchestration.md"
        policy.write_text("- Rebalance: auto\n")
        available = "reserve:claude-sonnet-5-5,first:claude-sonnet-5-5,other:gpt-6-2-sol"
        self.assertIn("action: suggest", self.orch("rebalance", snapshot, "--available", available)[1])
        data = json.loads(snapshot.read_text())
        data["threads"][0].update(state="idle", current="reserve/claude-sonnet-5-5 @ high")
        snapshot.write_text(json.dumps(data))
        self.assertIn("action: apply the marked moves", self.orch("rebalance", snapshot, "--available", available)[1])
        data["threads"][0]["can_switch"] = False
        snapshot.write_text(json.dumps(data))
        self.assertIn("action: suggest", self.orch("rebalance", snapshot, "--available", available)[1])
        data["threads"][0]["current"] = "first:claude-sonnet-5-5@high"
        snapshot.write_text(json.dumps(data))
        self.assertIn("ok: no better instance", self.orch("rebalance", snapshot, "--available", "reserve:claude-sonnet-5-5")[1])
        self.assertEqual(self.orch("rebalance", snapshot, "--available", "not-a-pair")[0], 1)
        self.assets.write_text("preferences: {tier_floors: null}\n")
        rc, out = self.orch("rebalance", snapshot, "--available", available)
        self.assertEqual(rc, 0, out)
        self.assets.write_text("preferences: {tier_floors: {T3: invalid}}\n")
        self.assertIn("fix preferences.tier_floors", self.orch("rebalance", snapshot, "--available", available)[1])
        policy.write_text("- Rebalance: off\n")
        self.assertIn("ok: rebalancing is off", self.orch("rebalance", snapshot, "--available", available)[1])


class SurfaceTests(RetroWorkspace):
    def test_surface_is_deterministic_and_respects_policy_and_capability(self):
        cases = (
            ((), 0, "subagent", "bounded-work"),
            (("--phases", "3"), 3, "conversation", "phases"),
            (("--children", "4"), 3, "conversation", "children"),
            (("--stacked",), 3, "conversation", "stacked"),
            (("--expected-hours", "4"), 3, "conversation", "hours"),
            (("--repo", "other"), 3, "conversation", "other-repo"),
            (("--owner-steers",), 3, "conversation", "owner-steers"),
            (("--owner-steers", "--no-conversations"), 0, "subagent", "harness"),
        )
        for args, expected, surface, rule in cases:
            with self.subTest(args=args):
                rc, out = self.orch("surface", *args)
                self.assertEqual(rc, expected, out)
                self.assertIn(f"surface: {surface}\n", out)
                self.assertIn(f"rule: {rule}\n", out)
        self.assets.write_text("preferences: {new_conversations: allow, surface: {orchestrator_min_phases: 2}}\n")
        (self.root / ".agents").mkdir()
        policy = self.root / ".agents/orchestration.md"
        self.assertEqual(self.orch("surface", "--phases", "2")[0], 0)
        policy.write_text('- Surface: {"orchestrator_min_phases":5}\n- Conversations: ask\n')
        self.assertIn("rule: bounded-work", self.orch("surface", "--phases", "4")[1])
        self.assertEqual(self.orch("surface", "--phases", "5")[0], 3)
        self.assertEqual(self.orch("surface", "--phases", "5", "--approved")[0], 0)
        self.assertEqual(self.orch("surface", "--expected-hours", "nan")[0], 1)

    def test_surface_compares_repo_names_and_aliases_without_case(self):
        (self.root / ".agents").mkdir()
        (self.root / ".agents/orchestration.md").write_text("- Repo-name: Example-App\n")
        self.assets.write_text("preferences: {ledger: {repo_aliases: {Legacy-App: example-app}}}\n")
        for repo in ("EXAMPLE-APP", "legacy-APP"):
            with self.subTest(repo=repo):
                rc, out = self.orch("surface", "--repo", repo)
                self.assertEqual(rc, 0, out)
                self.assertIn("rule: bounded-work", out)
        checkout = self.root / "wt-fixture"
        checkout.mkdir()
        rc, out = self.orch("surface", "--repo", "example-app", cwd=checkout)
        self.assertEqual(rc, 0, out)
        self.assertIn("note: current repository name is unknown", out)
        self.assertIn("rule: bounded-work", out)

    def test_surface_rule_is_carried_through_selection_history_and_board(self):
        model = "gpt-6-2-sol"
        selection = ("--role", "orchestrator", "--ref", "work", "--surface-rule", "phases")
        for available in (f"pool-one:{model}", f"pool-one:{model},pool-two:{model}"):
            rc, out = self.orch("select", *selection, "--coordination", "0", "--available", available)
            self.assertEqual(rc, 0, out)
            self.assertIn("surface: conversation (phases)", out)
        rc, out = self.orch("log", *selection, "--complexity", "standard", "--risk", "low",
                            "--provider", "pool-one", "--model", model, "--effort", "high")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.rows()[-1]["surface"], "conversation")
        self.assertIn("conversation (phases)", self.orch("history", "--ref", "work")[1])
        (self.plans / "sample.threads.json").write_text(json.dumps({
            "repo": self.root.name,
            "threads": [{"ref": "work", "role": "orchestrator", "state": "running", "id": "thread-1"}],
        }))
        rc, out = self.orch("board", "--json")
        self.assertEqual(rc, 0, out)
        thread = json.loads(out)["plans"][0]["threads"][0]
        self.assertEqual((thread["surface"], thread["surface_rule"]), ("conversation", "phases"))


class ProductionReportingRetroTests(RetroWorkspace):
    def set_policy(self, text):
        (self.root / ".agents").mkdir(exist_ok=True)
        (self.root / ".agents/orchestration.md").write_text(text, encoding="utf-8")

    def friction(self, severity="P3", ref="PR-7", now=NOW):
        return self.orch("log", "--event", "friction", "--repo", "app", "--category", "no-ops", "--severity", severity,
                         "--ref", ref, "--note", "fixture observation", now=now)

    def test_production_respects_landing_window_and_incident(self):
        self.set_policy("- Prod: deploy/live/**; production.example.invalid\n- Prod-changes: direct-on-incident\n")
        cmd = ("prod-check", "--target", "deploy/live/service")
        rc, out = self.orch(*cmd)
        self.assertEqual(rc, 3, out)
        self.assertIn("wait for the carrying PR", out)
        window = ("--landed", "--observation-until", "2026-11-20T22:00:00Z")
        rc, out = self.orch(*cmd, *window)
        self.assertEqual(rc, 3, out)
        self.assertEqual(self.orch(*cmd, *window, "--window-approved")[0], 0)
        self.assertIn("action: delegate", self.orch(*cmd, "--landed")[1])
        self.assertIn("action: act directly", self.orch(*cmd, "--active-incident", "INC-1")[1])

    def test_production_classification_fails_closed_on_bad_inputs(self):
        self.set_policy("- Prod: deploy/live/**; production.example.invalid\n- Prod-changes: direct-on-incident\n")
        for target in ("./deploy/live/app", r".\deploy\live\app", r"deploy\./tmp/../live//app",
                       "PRODUCTION.EXAMPLE.INVALID", "PRODUCTION.EXAMPLE.INVALID."):
            with self.subTest(target=target):
                rc, out = self.orch("prod-check", "--target", target)
                self.assertEqual(rc, 3, out)
                self.assertIn("wait for the carrying PR", out)
        self.set_policy("- Prod: production.example.invalid.\n- Prod-changes: direct-on-incident\n")
        cmd = ("prod-check", "--target", "production.example.invalid")
        self.assertEqual(self.orch(*cmd, "--repo", self.root / "missing")[0], 3)
        self.assertEqual(self.orch(*cmd, "--active-incident", "   ")[0], 1)
        local_now = "2026-11-20T22:00:00-05:00"
        self.assertEqual(self.orch(*cmd, "--landed", "--observation-until", "2026-11-20T23:00:00", now=local_now)[0], 1)
        rc, out = self.orch(*cmd, "--landed", "--observation-until", "2026-11-21T04:00:00+00:00", now=local_now)
        self.assertEqual(rc, 3, out)
        self.assertIn("observe until", out)

    def test_production_explicit_plan_and_owner_approvals(self):
        self.set_policy("- Prod: production.example.invalid\n- Prod-changes: ask\n- Prod-window-override: allow\n")
        cmd = ("prod-check", "--target", "production.example.invalid", "--plan-exception",
               "--observation-until", "2026-11-20T20:00:00-05:00")
        self.assertIn("ask the owner to authorize", self.orch(*cmd)[1])
        self.assertIn("action: delegate", self.orch(*cmd, "--change-approved")[1])
        self.set_policy("- Prod: invalid target with spaces\n")
        self.assertEqual(self.orch(*cmd, "--change-approved")[0], 3)

    def test_reporting_propagates_language_and_suppresses_duplicate_acks(self):
        self.assets.write_text("preferences: {owner_language: es}\n", encoding="utf-8")
        rc, out = self.orch("report", "--event", "ready-1", "--kind", "update", "--conversation-language", "en")
        self.assertEqual(rc, 0, out)
        self.assertIn("action: report once in es", out)
        self.assertTrue(self.orch("report", "--event", "ready-1", "--kind", "update")[1].endswith("action: none\n"))
        self.assertTrue(self.orch("report", "--event", "release-1", "--kind", "resource-release")[1].endswith("action: none\n"))
        self.assertEqual(self.rows()[-1]["kind"], "resource-release")
        self.set_policy("- Owner-language: en\n- Report-acks: true\n")
        self.assertIn("action: report once in es", self.orch("report", "--event", "ack-1", "--kind", "ack")[1])
        self.assertIn("action: none", self.orch("report", "--event", "no-reply-1", "--kind", "no-reply")[1])
        self.assets.write_text("preferences: {owner_language: null}\n")
        self.assertIn("action: report once in en", self.orch("report", "--event", "ready-2", "--kind", "update", "--conversation-language", "es")[1])
        self.set_policy("- Report-acks: true\n")
        args = ("report", "--event", "ready-3", "--kind", "update", "--conversation-language", "es")
        self.assertEqual(self.orch(*args, "--repo", self.root / "missing")[0], 1)
        self.assertIn("action: report once in es", self.orch(*args)[1])

    def test_launch_validates_conversation_language_and_resolves_target_policy(self):
        target = self.root / "target"
        (target / ".agents").mkdir(parents=True)
        (target / ".agents/orchestration.md").write_text("- Owner-language: es\n")
        self.assets.write_text("preferences: {owner_language: null}\n")
        spec = self.root / "example.launch.yaml"
        payload = self.root / "payload.json"
        (self.root / "brief.md").write_text("A brief.\n")
        spec.write_text(f"version: 1\nrole: implementer\ntitle: Example\nrepo: {target}\nbrief: brief.md\n"
                        "rubric: {size: 0, uncertainty: 0, deps: 0, consequences: 0, verification: 0, coordination: 0}\n")
        args = ("launch", spec, "--out", payload, "--no-probe", "--available", "codex:gpt-6-2-sol", "--conversation-language")
        self.assertEqual(self.orch(*args, "bad tag")[0], 1)
        self.assertFalse(payload.exists())
        rc, out = self.orch(*args, "en")
        self.assertEqual(rc, 0, out)
        self.assertIn("OWNER_LANGUAGE: es", json.loads(payload.read_text())["message"])

    def test_retro_gap_rechecks_at_claim_and_severe_friction_bypasses(self):
        old = self.orch("log", "--event", "retro", "--phase", "start", "--repo", "app", now="2026-11-20T20:00:00Z")[1]
        claim = old.strip().split("--claim ")[-1]
        self.orch("log", "--event", "retro", "--repo", "app", "--claim", claim, now="2026-11-20T20:05:00Z")
        for i in range(3):
            self.friction(ref=f"PR-{i}")
        self.assertIn("minimum gap", self.orch("retro-check", "--repo", "app")[1])
        self.assertIn("minimum gap", self.orch("log", "--event", "retro", "--phase", "start", "--if-due", "--repo", "app")[1])
        self.friction("P1")
        self.assertIn("action: run retro", self.orch("retro-check", "--repo", "app")[1])

    def test_retro_applies_checkout_policy_to_its_own_repo(self):
        self.set_policy('- Repo-name: other\n- Retro: {"min_gap_hours":48,"max_groups_per_day":1,"bypass_severity":"off"}\n')
        self.friction("P0")
        check = ("retro-check", "--repo", "app")
        self.assertIn("action: run retro", self.orch(*check)[1])
        self.assertEqual(self.orch(*check, "--repo-dir", self.root / "missing")[0], 1)
        self.assertIn("ok: no retro", self.orch(*check, "--repo-dir", self.root)[1])
        self.assertIn("action: run retro", self.orch("log", "--event", "retro", "--phase", "start", "--if-due", "--repo", "app")[1])

    def test_retro_gap_counts_expired_starts_and_zero_disables_gap(self):
        self.assets.write_text("preferences: {retro: {min_gap_hours: 12, bypass_severity: 'off'}}\n")
        start = ("log", "--event", "retro", "--repo", "app", "--phase", "start")
        check = ("retro-check", "--repo", "app")
        for i in range(3):
            self.friction("P0", ref=f"PR-{i}", now="2026-11-20T08:00:00-05:00")
        claim = self.orch(*start, now="2026-11-20T09:00:00-05:00")[1].strip().split("--claim ")[-1]
        self.assertIn("minimum gap", self.orch(*check, now="2026-11-20T23:00:00+02:00")[1])
        self.assertIn("minimum gap", self.orch(*start, "--if-due", now="2026-11-20T23:00:00+02:00")[1])
        self.orch("log", "--event", "retro", "--repo", "app", "--claim", claim, "--defer-rows", "1,2,3",
                  now="2026-11-20T09:01:00-05:00")
        self.assets.write_text("preferences: {retro: {min_gap_hours: 0, bypass_severity: 'off'}}\n")
        self.assertIn("action: run retro", self.orch(*check, now="2026-11-20T13:55:00Z")[1])

    def test_retro_link_reconciles_old_reservation_without_counting_it_today(self):
        self.assets.write_text("preferences: {retro: {max_groups_per_day: 1}}\n")
        first = "2026-11-20T16:10:00-05:00"
        later = "2026-11-21T22:15:00+01:00"
        self.friction(now=first)
        start = ("log", "--event", "retro", "--repo", "app", "--phase", "start")
        claim = self.orch(*start, now=first)[1].strip().split("--claim ")[-1]
        args = ("retro-check", "--repo", "app")
        self.assertIn("action: file", self.orch(*args, "--claim", claim, "--file", "group-one", "--rows", "1", now=first)[1])
        self.assertIn("action: dispatch #10", self.orch(*args, "--dispatch", "#10", now=later)[1])
        claim = self.orch(*start, now=later)[1].strip().split("--claim ")[-1]
        filing = (*args, "--claim", claim, "--file", "group-one")
        self.assertIn("ok: linked group-one", self.orch(*filing, "--issue", "#11", now=later)[1])
        self.assertEqual(self.rows()[-1]["ts"], first)
        self.assertIn("new --file", self.orch(*filing, "--rows", "2", now=later)[1])
        self.assertIn("groups: 1 retro group(s)", self.orch(*args, "--dispatch", "#12", now=later)[1])

    def test_retro_releases_reservation_and_rechecks_closed_issues(self):
        self.assets.write_text("preferences: {retro: {max_groups_per_day: 1}}\n")
        self.friction("P0")
        start = ("log", "--event", "retro", "--repo", "app", "--phase", "start")
        claim = self.orch(*start)[1].strip().split("--claim ")[-1]
        check = ("retro-check", "--repo", "app")
        group = (*check, "--claim", claim, "--file")
        self.assertIn("action: file", self.orch(*group, "abandoned", "--rows", "1")[1])
        self.assertIn("ok: released", self.orch(*group, "abandoned", "--release")[1])
        self.assertIn("action: file", self.orch(*group, "new-group", "--rows", "1")[1])
        self.assertIn("ok: linked", self.orch(*group, "new-group", "--issue", "#11")[1])
        later = "2026-11-21T05:00:00Z"
        self.assertIn("ok: no retro", self.orch(*check, now=later)[1])
        self.assertIn("action: run retro", self.orch(*check, "--closed-issue", "#11", now=later)[1])
        self.assertIn("action: run retro", self.orch(*start, "--if-due", "--closed-issue", "#11", now=later)[1])

    def test_check_validates_production_reporting_and_retro_settings(self):
        self.assets.write_text("""preferences:
  owner_language: 123
  report_acks: maybe
  prod_changes: bogus
  prod_window_override: bogus
  retro: {max_groups_per_day: 0, min_gap_hours: -5, bypass_severity: P1}
""")
        rc, out = self.orch("check", "--full")
        self.assertEqual(rc, 1, out)
        for key in ("owner_language", "report_acks", "prod_changes", "prod_window_override", "retro.max_groups_per_day",
                    "retro.min_gap_hours", "retro.bypass_severity"):
            self.assertIn(f"preferences.{key}", out)
        self.set_policy("""- Prod: invalid target
- Prod-changes: bogus
- Prod-window-override: bogus
- Owner-language: 123
- Report-acks: maybe
- Retro: {"min_gap_hours":-5}
""")
        rc, out = self.orch("policy", "--repo", self.root, "--check", "--full")
        self.assertEqual(rc, 1, out)
        for key in ("Prod", "Prod-changes", "Prod-window-override", "Owner-language", "Report-acks", "Retro"):
            self.assertIn(key + ":", out)

    def test_filing_cap_counts_dispatch_and_keeps_open_issue_rows_claimed(self):
        self.assets.write_text("preferences: {retro: {max_groups_per_day: 1}}\n", encoding="utf-8")
        self.friction(ref="PR-1")
        self.friction(ref="PR-2")
        claim = self.orch("log", "--event", "retro", "--repo", "app", "--phase", "start")[1].strip().split("--claim ")[-1]
        base = ("retro-check", "--repo", "app", "--claim", claim)
        self.assertIn("action: file group-one", self.orch(*base, "--file", "group-one", "--rows", "1")[1])
        reservation = self.ledger.read_bytes()
        for issue in ("", "   "):
            with self.subTest(issue=issue):
                rc, out = self.orch(*base, "--file", "group-one", "--issue", issue)
                self.assertEqual(rc, 1, out)
                self.assertEqual(self.ledger.read_bytes(), reservation)
        self.assertIn("ok: linked", self.orch(*base, "--file", "group-one", "--issue", "#11")[1])
        self.assertIn("already linked", self.orch(*base, "--file", "group-two", "--rows", "1")[1])
        self.assertIn("action: hold", self.orch(*base, "--file", "group-two", "--rows", "2")[1])
        self.assertIn("action: dispatch #11", self.orch("retro-check", "--repo", "app", "--dispatch", "#11")[1])
        self.assertIn("action: hold", self.orch("retro-check", "--repo", "app", "--dispatch", "#12")[1])
        self.assertEqual(self.orch("log", "--event", "retro", "--repo", "app", "--claim", claim, "--defer-rows", "2")[0], 0)
        rc, out = self.orch("retro-check", "--repo", "app", "--full")
        self.assertEqual(rc, 0, out)
        self.assertIn("row 2:", out)
        self.assertNotIn("row 1:", out)
