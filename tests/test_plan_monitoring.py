"""Plan supervision, worker snapshots, and report hints."""

from datetime import datetime
from hashlib import sha256
import json
import os
import shlex
import unittest

from tests._isolation import isolate_module, run_cli
from tests._orch_test_support import orch
from tests._plan_items_fixture import PlanItemsFixture, HEADER, NOW, ORCH, REPO_ROOT

setUpModule = isolate_module


class PlanItems(PlanItemsFixture, unittest.TestCase):
    def test_tick_requires_matching_assignment_harness_and_contiguous_t3_pages(self):
        self.plan.write_text(HEADER + "- Owner thread: owner-a\n")
        workers = ["00000000-0000-4000-8000-00000000000" + str(i) for i in range(1, 4)]
        for tag, worker in zip(("t3", "codex", None), workers):
            flags = ("--thread-harness", tag) if tag else ()
            self.run_orch("item", "sample", worker, "--new", "--state", "running", "--thread", worker, *flags)
        pages = []
        for cursor, next_cursor in ((0, 10), (10, 20), (20, None)):
            page = self.root / f"page-{cursor}.json"
            page.write_text(json.dumps({"cursor": cursor, "structuredContent": {"threads": [], "nextCursor": next_cursor}}))
            pages.append(page)
        for incomplete in ((pages[0], pages[2]), (pages[2],)):
            output = self.run_orch("tick", "--from", "t3", *incomplete)
            self.assertIn("3 unobserved", output)
            self.assertNotIn("not open", output)
        output = self.run_orch("tick", "--from", "t3", *reversed(pages))
        self.assertIn("1 not open, 2 unobserved", output)
        self.assertIn("Worker ID: " + workers[0], output)
        sessions = self.root / "sessions"
        sessions.mkdir()
        output = self.run_orch("tick", "--from", "codex", sessions)
        self.assertIn("1 not open, 2 unobserved", output)
        self.assertIn("Worker ID: " + workers[1], output)

    def test_compact_tick_explains_board_pages_for_remaining_assignments(self):
        rows = "".join(f"| work-{i} | Work {i} | in progress | no | worker |\n" for i in range(orch.CAP + 1))
        self.plan.write_text(HEADER + "- Owner thread: owner-a\n\n"
                             "| ID | Item | State | Needs owner | Threads |\n"
                             "|---|---|---|---|---|\n" + rows, encoding="utf-8")
        snapshot = self.root / "snapshot.json"
        snapshot.write_text(json.dumps({"threads": [
            {"id": "worker", "status": "idle", "last_run_outcome": "failed", "last_activity_at": NOW},
        ]}), encoding="utf-8")
        output = self.run_orch("tick", "--plans-dir", self.plans, "--snapshot", snapshot)
        for hint in ("data.plans", "16 KB per page", "--repo OWNER/REPO", "--exceptions",
                     "--cursor <next_cursor>", "until next_cursor is null or absent", "Restart without --cursor"):
            self.assertIn(hint, output)

    def test_batch_tick_classifies_and_routes_once_per_day(self):
        self.assets.write_text("preferences:\n  ledger: {usage_enabled: true}\n", encoding="utf-8")
        self.plan.write_text(HEADER + "- Owner thread: owner-a\n", encoding="utf-8")
        other = self.plans / "second.md"
        other.write_text(HEADER, encoding="utf-8")
        (self.plans / "second.threads.json").write_text(json.dumps({"repo": "app", "threads": [
            {"id": "owner-b", "ref": "plan", "role": "orchestrator", "state": "idle"},
        ]}), encoding="utf-8")
        recent = "2026-11-20T20:55:00Z"
        old = "2026-11-20T19:59:00Z"
        reset = "2026-11-21T08:30:00Z"
        specs = {
            "healthy": ("running", recent, "unknown", {}),
            "slow": ("running", old, "failed", {}),
            "stalled": ("idle", old, "completed", {"pending_background_work": True}),
            "failed": ("idle", old, "failed", {}),
            "interrupted": ("idle", old, "interrupted", {}),
            "cancelled": ("idle", old, "cancelled", {}),
            "quota": ("idle", old, "quota", {"reset_at": reset}),
            "finished": ("idle", recent, "completed", {}),
            "waiting": ("idle", old, "quota", {"wait_kind": "provider-reset"}),
            "building": ("idle", old, "unknown", {"wait_kind": "command", "pending_background_work": True}),
            "approval": ("waiting", old, "failed", {"wait_kind": "approval"}),
        }
        snapshot = self.root / "snapshot.json"
        snapshot.write_text(json.dumps({"threads": [
            {"id": worker, "status": status, "last_activity_at": stamp, "last_run_outcome": outcome, **extra}
            for worker, (status, stamp, outcome, extra) in specs.items()
        ]}), encoding="utf-8")
        rows = {}
        for worker in (*specs, "unlisted", "missing"):
            flags = ("--thread", worker) if worker != "missing" else ()
            out = self.run_orch("item", "sample", f"Work {worker}", "--state", "in progress", "--json", *flags)
            rows[worker] = json.loads(out)["data"]["id"]
        self.run_orch("item", other, "Second failure", "--state", "in progress", "--thread", "failed")
        self.run_orch("item", "sample", "Shared failure", "--state", "in progress", "--thread", "failed")
        self.run_orch("item", "sample", "Finished item", "--state", "done", "--thread", "slow")
        args = ("--plans-dir", self.plans, "--snapshot", snapshot)
        first = self.run_orch("tick", *args)
        self.assertIn("orchestrator: owner-a", first)
        self.assertIn("orchestrator: owner-b", first)
        self.assertEqual(first.count("  action: send these steps"), 2)
        self.assertIn("If the failure reports quota", first)
        self.assertIn("decide whether to keep the worker stopped or authorize a replacement", first)
        self.assertIn("Worker ID: cancelled", first)
        self.assertIn("orch.py select --role '<role>' --complexity '<complexity>' --risk '<risk>'", first)
        self.assertIn("--available '<available>'", first)
        self.assertIn("'--replace-thread=<worker-id>' '--thread=<new-id>'", first)
        self.assertIn("fill <worker-id> from Worker ID", first)
        self.assertIn("Worker ID: stalled", first)
        self.assertIn("Worker ID: interrupted", first)
        self.assertIn("resume the worker", first)
        self.assertIn("select", first)
        self.assertIn(reset.replace("Z", "+00:00"), first)
        self.assertIn("collect", first)
        self.assertIn("--thread", first)
        for count in ("4 healthy", "1 slow", "1 unobserved"):
            self.assertIn(count, first)
        same_day = self.run_orch("tick", *args)
        ledger = self.root / "ledger.jsonl"
        claim, = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines()]
        self.assertEqual((claim["event"], claim["classification"], claim["ref"]),
                         ("stalled-tick", "stalled", rows["stalled"]))
        self.assertEqual(claim["thread_key"], sha256(b"owner-a").hexdigest())
        self.assertNotIn("orchestrator:", same_day)
        self.assertIn("provide verified observations for unlisted", same_day.splitlines()[-1])
        board = json.loads(self.run_orch("board", "--json"))["data"]
        alerts = board["stalled_conversations"]
        self.assertEqual({r["classification"] for r in alerts},
                         {"stalled", "failed", "interrupted", "cancelled", "quota", "finished-unreported", "no-thread"})
        self.assertEqual({r["item"] for r in alerts if r["plan"] == "sample"} & set(rows.values()),
                         {rows[k] for k in ("stalled", "failed", "interrupted", "cancelled", "quota", "finished", "missing")})
        self.run_orch("item", "sample", rows["stalled"], "--thread", "worker-replacement")
        self.run_orch("item", "sample", rows["finished"], "--state", "done")
        alerts = json.loads(self.run_orch("board", "--json"))["data"]["stalled_conversations"]
        self.assertFalse(any(r["thread"] in ("stalled", "finished") for r in alerts))
        self.assertIn("Worker ID: interrupted", self.run_orch("tick", *args, now="2026-11-21T21:00:00Z"))

    def test_owner_can_inspect_alerts_without_claiming_another_owners_work(self):
        worker = "thread:delegated-task:command%3Amcp%3A" + "1234567890abcdef" * 8 + "%3Adelegate-task%3Aworker"
        self.plan.write_text(HEADER + "- Owner thread: owner-a\n", encoding="utf-8")
        second = self.plans / "other.md"
        second.write_text(HEADER + "- Owner thread: owner-b\n", encoding="utf-8")
        self.run_orch("item", self.plan, "First task", "--state", "running", "--thread", worker)
        self.run_orch("item", second, "Second task", "--state", "running", "--thread", "worker-b")
        pages = [self.root / "page1.json", self.root / "page2.json"]
        old = "2026-11-20T19:00:00Z"
        first_row = dict(threadId=worker, status="idle", updatedAt=old)
        pages[0].write_text(json.dumps({"threads": [first_row], "nextCursor": 1}))
        pages[1].write_text(json.dumps({"structuredContent": {"threads": [
            first_row, dict(threadId="worker-b", status="rolled_back", updatedAt=old),
            dict(threadId="waiting", status="idle", updatedAt=old, pendingBackgroundTasks=[{"awaited": True}]),
            dict(threadId="blocked", status="failed", updatedAt=old, blockedOnThreadWait=True),
            dict(threadId="starting", status="starting", updatedAt=old, pendingBackgroundTasks=[]),
        ], "nextCursor": None}}))
        snapshot = self.root / "snapshot.json"
        self.run_orch("snapshot", "--from", "t3", *pages, "--out", snapshot)
        streamed = run_cli(ORCH, "snapshot", "--from", "t3", *map(str, pages), "--assets", str(self.assets),
                           cwd=self.root, check=True, capture_output=True, text=True)
        payload = json.loads(snapshot.read_text())
        self.assertEqual(json.loads(streamed.stdout), payload)
        self.assertIn("action:", streamed.stderr)
        rows = {t["id"]: t for t in payload["threads"]}
        self.assertEqual(len(rows), 5)
        self.assertEqual(rows[worker]["last_activity_at"], old)
        self.assertEqual(rows["worker-b"]["last_run_outcome"], "interrupted")
        self.assertEqual(rows["waiting"]["status"], "waiting")
        self.assertTrue(rows["waiting"]["pending_background_work"])
        self.assertEqual(rows["blocked"]["status"], "waiting")
        self.assertEqual(rows["starting"]["status"], "queued")
        self.assertFalse(rows["starting"]["pending_background_work"])

        focused = self.run_orch("tick", "--from", "t3", *pages, "--mine", "owner-a")
        self.assertIn("Worker ID: " + worker, focused)
        self.assertNotIn("owner-b", focused)
        view = self.run_orch("board", "--mine", "owner-a")
        self.assertIn("stalled | activity 120m ago | recipient owner-a", view)
        self.assertNotIn("Second task", view)
        full = self.run_orch("board", "--mine", "owner-a", "--full")
        self.assertIn("Worker ID: " + worker, full)
        self.assertIn("resume the worker", full)
        board = json.loads(self.run_orch("board", "--mine", "owner-b", "--json"))["data"]
        self.assertEqual([p["plan"] for p in board["plans"]], ["other"])
        self.assertEqual([r["thread"] for r in board["stalled_conversations"]], ["worker-b"])
        remaining = self.run_orch("tick", "--snapshot", snapshot)
        self.assertIn("orchestrator: owner-b", remaining)
        self.assertNotIn("orchestrator: owner-a", remaining)

    def test_t3_snapshot_keeps_the_latest_observation_across_pages(self):
        pages = [self.root / "page1.json", self.root / "page2.json"]
        snapshot = self.root / "snapshot.json"
        newer = "2026-11-20T19:30:00-01:00"
        pages[0].write_text(json.dumps({"threads": [
            {"threadId": "worker-a", "status": "interrupted", "updatedAt": "2026-11-20T20:00:00Z"},
            {"threadId": "worker-b", "status": "starting"},
        ], "nextCursor": 1}), encoding="utf-8")
        pages[1].write_text(json.dumps({"threads": [
            {"threadId": "worker-a", "status": "running", "updatedAt": newer},
            {"threadId": "worker-b", "status": "waiting", "updatedAt": newer},
        ], "nextCursor": None}), encoding="utf-8")
        expected = [
            {"id": "worker-a", "status": "running", "last_activity_at": newer, "last_run_outcome": "unknown", "harness": "t3"},
            {"id": "worker-b", "status": "waiting", "last_activity_at": newer, "last_run_outcome": "unknown", "harness": "t3"},
        ]
        for order in (pages, pages[::-1]):
            with self.subTest(first_page=order[0].name):
                out = self.run_orch("snapshot", "--from", "t3", *order, "--out", snapshot)
                self.assertNotIn("duplicate conversation ID", out)
                self.assertEqual(json.loads(snapshot.read_text(encoding="utf-8"))["threads"], expected)

    def test_codex_rollouts_drive_owner_tick_and_board(self):
        sessions = REPO_ROOT / "tests/fixtures/golden/input/codex-sessions"
        files = sorted(sessions.rglob("rollout-*.jsonl"))
        snapshot = self.root / "codex.json"
        self.run_orch("snapshot", "--from", "codex", sessions, files[0], "--out", snapshot)
        rows = json.loads(snapshot.read_text())["threads"]
        self.assertEqual([(row["status"], row["last_run_outcome"]) for row in rows],
                         [("idle", "quota"), ("idle", "interrupted"), ("idle", "completed"), ("running", "completed")])
        self.assertNotIn("reset_at", rows[0])
        self.assertEqual(rows[3]["last_activity_at"], "2026-11-20T19:04:00+00:00")
        self.plan.write_text(HEADER + "- Owner thread: example-owner\n", encoding="utf-8")
        for row in rows:
            self.run_orch("item", self.plan, f"Work {row['id'][-1]}", "--state", "in progress", "--thread", row["id"])
        report = self.run_orch("tick", "--from", "codex", sessions, "--mine", "example-owner", "--full")
        self.assertIn("1 finished-unreported, 1 interrupted, 1 quota, 1 slow", report)
        self.assertIn("""codex exec resume -c 'service_tier="<tier>"' """ + rows[1]["id"], report)
        self.assertIn("confirm the worker is still stopped on quota", report)
        self.assertIn("""codex exec resume -c 'service_tier="<tier>"' """ + rows[1]["id"],
                      self.run_orch("board", "--mine", "example-owner", "--full"))
        self.assertIn("action: none", self.run_orch("tick", "--snapshot", snapshot, "--mine", "example-owner"))

    def test_codex_ignores_unassigned_logs_and_incomplete_tail(self):
        sessions = REPO_ROOT / "tests/fixtures/golden/input/codex-sessions"
        files = sorted(sessions.rglob("rollout-*.jsonl"))
        explicit = self.root / "renamed.jsonl"
        explicit.write_bytes(files[2].read_bytes() + b'{"text":"\xc2')
        unassigned = self.root / "rollout-2026-11-20T19-00-00-00000000-0000-4000-8000-000000000099.jsonl"
        unassigned.write_text("invalid\n")
        self.run_orch("item", self.plan, "Completed", "--new", "--state", "running",
                      "--thread", "00000000-0000-4000-8000-000000000003")
        reverted = self.root / ("rollout-2026-11-20T19-00-00-00000000-0000-4000-8000-000000000003_"
                                "00000000-0000-4000-8000-000000000097.jsonl")
        explicit.rename(reverted)
        report = self.run_orch("tick", "--from", "codex", self.root)
        self.assertIn("1 finished-unreported", report)
        reverted.rename(explicit)
        self.assertNotIn("invalid", report)
        self.assertIn("skipped 1 unreadable or invalid Codex rollout",
                      self.run_orch("snapshot", "--from", "codex", self.root, explicit, "--out", self.root / "out.json"))

    def test_codex_explicit_offsets_and_review_end(self):
        worker = "00000000-0000-4000-8000-000000000001"
        rollout = self.root / "rollout.jsonl"
        source = next((REPO_ROOT / "tests/fixtures/golden/input/codex-sessions").rglob(f"*{worker}.jsonl"))
        events = [json.loads(line) for line in source.read_text().splitlines()]
        terminal = events[-1]["payload"]
        terminal["error"]["message"] = "Usage limit reached. Try again at 2026-11-21T08:02:00-05:00."
        output = self.root / "codex.json"
        rollout.write_text("\n".join(map(json.dumps, events)))
        self.run_orch("snapshot", "--from", "codex", rollout, "--out", output)
        self.assertEqual(json.loads(output.read_text())["threads"][0]["reset_at"], "2026-11-21T08:02:00-05:00")

        del terminal["error"]
        terminal.update(type="turn_aborted", reason="review_ended")
        rollout.write_text("\n".join(map(json.dumps, events)))
        self.run_orch("snapshot", "--from", "codex", rollout, "--out", output)
        self.assertEqual(json.loads(output.read_text())["threads"][0]["last_run_outcome"], "completed")

    def test_batch_tick_uses_work_type_bounds_and_skips_bad_snapshot_rows(self):
        worker = "thread:delegated-task:command%3Amcp%3Aabc%3Adelegate-task%3Areview-1"
        self.plan.write_text(HEADER + "- Owner thread: owner-a\n", encoding="utf-8")
        self.assets.write_text("preferences: {tick: {stall_minutes: 100, stall_minutes_by_work_type: {verify: 20}}}\n",
                               encoding="utf-8")
        for thread in (worker, "other", "bad-status"):
            self.run_orch("item", "sample", f"Work {thread}", "--state", "in progress", "--thread", thread)
        snapshot = self.root / "snapshot.json"
        idle = {"status": "idle", "last_activity_at": "2026-11-20T20:40:00Z", "last_run_outcome": "unknown"}
        threads = [
            {"id": worker, "work_type": "verify", **idle},
            {"id": "other", **idle},
            {"id": "other", **idle, "last_run_outcome": "failed"},
            {"id": "id,with|delimiters", **idle},
            {"id": "", **idle},
            {"id": "x" * 201, **idle},
            {"id": "bad-status", **idle, "status": "invalid"},
        ]
        args = ("--plans-dir", self.plans, "--snapshot", snapshot)
        snapshot.write_text(json.dumps({"threads": threads}), encoding="utf-8")
        out = self.run_orch("tick", *args)
        self.assertIn("Worker ID: " + worker, out)
        self.assertNotIn("Worker ID: other", out)
        self.assertIn("note: skipped 4 invalid snapshot row(s)", out)
        self.assertIn("duplicate conversation ID", out)
        self.assertIn("provide verified observations for other, bad-status", out.splitlines()[-1])
        snapshot.write_text("{}", encoding="utf-8")
        self.assertIn("provide a threads array", self.run_orch("tick", *args, want=1))

    def test_nudge_age_tracks_plan_even_with_fresh_threads_and_claims_once_per_day(self):
        self.assets.write_text("preferences:\n  ledger: {usage_enabled: true}\n", encoding="utf-8")
        ledger = self.root / "ledger.jsonl"
        self.run_orch("item", self.plan, "Item one")
        ts = datetime.fromisoformat("2026-11-19T21:00:00+00:00").timestamp()
        os.utime(self.plan, (ts, ts))
        snapshot = self.plans / "sample.threads.json"
        snapshot.write_text(json.dumps({"repo": "sample", "updated_at": NOW, "threads": [
            {"id": "worker", "ref": "W", "role": "implementer", "state": "running"},
            {"id": "owner-thread", "ref": "O", "role": "orchestrator", "state": "running"}]}), encoding="utf-8")
        self.assertFalse(self.board(now="2026-11-20T20:59:59Z")["stale"])
        display = self.board()
        self.assertEqual((display["age_hours"], display["stale"], display["owning_thread"]), (24, True, "owner-thread"))
        self.assertFalse(ledger.exists())
        claim = self.board("--nudge")
        self.assertEqual(claim["nudge"]["key"], display["nudge"]["key"])
        self.assertEqual(claim["nudge"]["thread"], "owner-thread")
        self.assertIsNone(self.board("--nudge")["nudge"])
        self.assertIsNone(self.board()["nudge"])
        event, = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines()]
        self.assertEqual((event["event"], event["reason"], event["ts"]),
                         ("board-nudge", "stale", "2026-11-20T21:00:00+00:00"))
        self.assertEqual(event["thread_key"], sha256(b"owner-thread").hexdigest())
        tomorrow = self.board("--nudge", now="2026-11-21T00:00:00Z")
        self.assertNotEqual(tomorrow["nudge"]["key"], claim["nudge"]["key"])
        out = self.run_orch("tick", snapshot)
        self.assertIn("record the current state", out.splitlines()[-1])
        self.assertIn("orch.py item", out.splitlines()[-1])
        self.assertNotIn("item sync", out)
        self.assertNotIn("orch.py item", self.run_orch("tick", snapshot))

    def test_quality_claim_io_failure_preserves_board_and_tick_decisions(self):
        self.assets.write_text("preferences:\n  ledger: {usage_enabled: true}\n", encoding="utf-8")
        (self.root / "ledger.jsonl").mkdir()
        self.plan.write_text(HEADER + "- Owner thread: owner-a\n", encoding="utf-8")
        self.run_orch("item", self.plan, "Stalled task", "--state", "in progress", "--thread", "idle-worker")
        old = "2026-11-19T20:00:00Z"
        stamp = datetime.fromisoformat(old).timestamp()
        os.utime(self.plan, (stamp, stamp))
        page = json.loads(self.run_orch("board", "--nudge", "--json"))
        board = page["data"]
        self.assertIsNotNone(board["plans"][0]["nudge"])
        self.assertIn("send the listed daily nudges", page["decision"]["next"])
        self.assertTrue(any("quality claim telemetry could not be written" in note for note in page["warnings"]))
        self.assertIsNone(self.board("--nudge")["nudge"])

        snapshot = self.root / "snapshot.json"
        snapshot.write_text(json.dumps({"threads": [
            {"id": "idle-worker", "status": "idle", "last_activity_at": old,
             "last_run_outcome": "completed", "pending_background_work": True},
        ]}), encoding="utf-8")
        out = self.run_orch("tick", "--plans-dir", self.plans, "--snapshot", snapshot)
        self.assertIn("quality claim telemetry could not be written", out)
        self.assertIn("action: route the listed blocks", out.splitlines()[-1])
        self.assertNotIn("quality claim telemetry", self.run_orch("tick", "--plans-dir", self.plans, "--snapshot", snapshot))

    def test_quality_claims_follow_usage_for_invalid_or_unreadable_ledger_policy(self):
        self.assets.write_text("preferences:\n  ledger: {usage_enabled: true}\n", encoding="utf-8")
        self.plan.write_text(HEADER + "- Owner thread: owner-a\n", encoding="utf-8")
        self.run_orch("item", self.plan, "Stalled task", "--state", "in progress", "--thread", "idle-worker")
        stamp = datetime.fromisoformat("2026-11-19T20:00:00Z").timestamp()
        os.utime(self.plan, (stamp, stamp))
        (self.root / ".agents").mkdir()
        policy = self.root / ".agents" / "orchestration.md"
        ledger = self.root / "ledger.jsonl"
        for day, contents in enumerate((b'- Ledger: {"usage_enabled":"no"}\n', b"\xff"), 20):
            with self.subTest(day=day):
                policy.write_bytes(contents)
                now = f"2026-11-{day}T21:00:00Z"
                usage = self.run_orch("usage", "--from", "manual", "--role", "orchestrator",
                                      "--run-id", "sample-run", now=now, want=1)
                self.assertTrue(usage.startswith("error: 1 problem(s); action: "), usage)
                self.assertIn("valid UTF-8 Ledger policy", usage)
                board = self.board("--nudge", now=now)
                self.assertIsNotNone(board["nudge"])
                self.assertFalse(ledger.exists())

    def test_report_repeats_item_hint_until_state_is_recorded(self):
        (self.root / ".agents").mkdir()
        (self.root / ".agents/orchestration.md").write_text("- Repo-name: sample\n", encoding="utf-8")
        self.run_orch("item", self.plan, "Item one")
        row = self.board()["items"][0]
        args = ("--event", "queued-event", "--kind", "update", "--plan", self.plan, "--item", row["id"], "--state", "queued")
        first = self.run_orch("report", *args)
        self.assertIn("orch.py item", first)
        self.assertIn("report once", first)
        self.assertIn("orch.py board --mine", first)
        self.assertIn("orch.py item", self.run_orch("report", *args))
        self.run_orch("item", self.plan, row["id"], "--state", "queued")
        self.assertEqual(self.run_orch("report", *args), "action: none\n")

    def test_report_suggests_one_item_update_per_day_for_stale_plan(self):
        (self.root / ".agents").mkdir()
        (self.root / ".agents/orchestration.md").write_text("- Repo-name: sample\n", encoding="utf-8")
        self.run_orch("item", self.plan, "Item one")
        ts = datetime.fromisoformat("2026-11-19T20:00:00+00:00").timestamp()
        os.utime(self.plan, (ts, ts))
        args = ("--kind", "update", "--plan", self.plan)
        first = self.run_orch("report", *args, "--event", "first")
        self.assertIn("record the current state", first)
        self.assertIn("orch.py item", first)
        self.assertNotIn("item sync", first)
        self.assertEqual(self.run_orch("report", *args, "--event", "first"), "action: none\n")
        self.assertNotIn("orch.py item", self.run_orch("report", *args, "--event", "second"))
        self.assertIn("orch.py item", self.run_orch("report", *args, "--event", "third", now="2026-11-21T00:00:00Z"))

    def test_corrupt_nudge_state_leaves_read_only_board_available(self):
        self.run_orch("item", self.plan, "Some work")
        ts = datetime.fromisoformat("2026-11-19T20:00:00+00:00").timestamp()
        os.utime(self.plan, (ts, ts))
        (self.plans / "sample.threads.json").write_text(json.dumps({"repo": "sample", "threads": [
            {"id": "owner-thread", "ref": "O", "role": "orchestrator", "state": "running"}]}), encoding="utf-8")
        claims = self.plans / ".board-nudges.json"
        for invalid in ("{broken", "[]", '{"days": {"sample": 5}}'):
            with self.subTest(invalid=invalid):
                claims.write_text(invalid, encoding="utf-8")
                out = self.run_orch("board")
                self.assertEqual(out.count("note: board nudge state"), 1)
                page = json.loads(self.run_orch("board", "--json"))
                doc = page["data"]
                self.assertTrue(doc["plans"][0]["stale"])
                self.assertEqual(len(page["warnings"]), 1)
                export = self.root / "board.json"
                self.run_orch("board", "--publish", export)
                self.assertEqual(json.loads(export.read_text())["notes"], page["warnings"])
                self.run_orch("board", "--nudge", want=1)
                self.assertEqual(claims.read_text(), invalid)

    def test_lagging_board_and_tick_commands_keep_the_custom_plan_folder(self):
        env, _ = self.fake_forge({"demo/app": {4: {"pullState": "MERGED"}}})
        custom = self.root / "custom plans"
        custom.mkdir()
        self.plan = custom / "sample.md"
        self.plan.write_text("Repo: demo/app\n" + HEADER, encoding="utf-8")
        self.assets.write_text("preferences: {board: {reconcile: true}}\n", encoding="utf-8")
        self.run_orch("item", self.plan, "Some work", "--state", "queued", "--ref", "#4")
        snapshot = custom / "sample.threads.json"
        snapshot.write_text(json.dumps({"repo": "sample", "threads": [
            {"id": "owner-thread", "ref": "O", "role": "orchestrator", "state": "running",
             "progress_at": "2026-11-20T18:00:00Z"}]}), encoding="utf-8")

        action = self.board("--plans-dir", custom, env=env)["nudge"]["action"]
        self.assertIn("item sync", action)
        self.assertIn("--plans-dir 'custom plans'", action)
        tick = self.run_orch("tick", snapshot, env=env)
        self.assertIn("item sync", tick)
        self.assertIn("confirm stop", tick.splitlines()[-1])
        for directive in (action, tick.splitlines()[-1]):
            command = shlex.split(directive.partition("; run ")[2])
            result = run_cli(ORCH, *command[1:], "--now", NOW, cwd=self.root, env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("1 lagging", result.stdout)
