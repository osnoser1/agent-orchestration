"""Replay sanitized harness evidence through the public offline commands."""

import json
from pathlib import Path
import shlex
import sqlite3
import tempfile
import unittest

from tests._isolation import isolate_module as setUpModule, run_cli
from tests.harness_fixture_evidence import harness_fixture_evidence, t3_projection

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills/agent-orchestration/scripts"
ORCH = SCRIPTS / "orch.py"
FIXTURES = ROOT / "tests/fixtures/conformance"
CATALOG = ROOT / "tests/fixtures/behaviour/inputs/catalog.yaml"
NOW = "2026-11-20T20:02:00Z"


class HarnessConformance(unittest.TestCase):
    def replay(self, harness, root):
        fixture = json.loads((FIXTURES / f"{harness}.json").read_text(encoding="utf-8"))
        self.assertEqual((fixture["schema"], fixture["harness"]), (1, harness))
        evidence = harness_fixture_evidence(fixture)
        self.assertTrue(evidence["stopped"])
        self.assertFalse(harness_fixture_evidence({**fixture, "stop": {}})["stopped"])
        self.assertFalse(harness_fixture_evidence({**fixture, "cancel": {}})["stopped"])
        if harness == "t3":
            self.assertEqual(evidence["capability"], {
                "pool-a": "supported", "pool-b": "supported", "pool-c": "unsupported", "pool-d": "unknown",
            })
            self.assertFalse(harness_fixture_evidence({
                **fixture, "stop": {**fixture["stop"], "hasPendingChildRuns": True},
            })["stopped"])
            self.assertEqual(evidence["effective"], "pool-a:engine-b@high")
            discovery = root / "discovery.json"
            discovery.write_text(json.dumps(fixture["discovery"]), encoding="utf-8")
            available = "@" + str(discovery)
        else:
            self.assertEqual(evidence["capability"], {"high": "supported"})
            self.assertEqual(harness_fixture_evidence({
                **fixture, "requested": "pool-a:engine-a@low",
            })["capability"], {"low": "unsupported"})
            self.assertEqual(harness_fixture_evidence({
                **fixture, "discovery": {},
            })["capability"], {"high": "unknown"})
            self.assertFalse(harness_fixture_evidence({
                **fixture, "stop": {**fixture["stop"], "payload": {**fixture["stop"]["payload"], "turn_id": "another-turn"}},
            })["stopped"])
            self.assertEqual(evidence["effective"], fixture["requested"])
            available = ",".join(evidence["available"])
        self.assertIsNone(harness_fixture_evidence({**fixture, "effective": {}})["effective"])
        assets = root / "assets.yaml"
        assets.write_text(
            "providers:\n  - id: pool-a\n    status: ok\n  - id: pool-b\n    status: exhausted\n"
            "    reset_at: 2026-11-21T00:00:00Z\n", encoding="utf-8",
        )

        def cli(*args, want=0):
            result = run_cli(ORCH, "--harness", harness, *map(str, args), "--assets", str(assets),
                             "--now", NOW, cwd=root, capture_output=True, text=True)
            self.assertEqual(result.returncode, want, result.stdout + result.stderr)
            return result.stdout

        receipt, settings, ledger = (root / name for name in ("receipt.json", "settings.json", "ledger.jsonl"))
        arguments = ("select", "--complexity", "standard", "--risk", "low",
                     "--catalog", CATALOG, "--available", available, "--receipt", receipt, "--ledger", ledger)
        selection = cli(*arguments)
        self.assertIn("requested: pool-a/engine-a @ high", selection)
        self.assertNotIn("pool-c", selection)
        self.assertNotIn("pool-d", selection)
        outgoing = fixture["dispatch"] if harness == "t3" else {
            "instance": fixture["provider"], "model": "engine-a", "effort": "high", "tier": "default",
        }
        request = json.loads(receipt.read_text())["id"]
        binding = {"requestId": request, "destination": "project-example"}
        settings.write_text(json.dumps({**binding, "settings": outgoing}), encoding="utf-8")
        self.assertIn("action: dispatch pool-a/engine-a @ high",
                      cli("select", "--receipt", receipt, "--before-dispatch", settings))
        observed = fixture["effective"] if harness == "t3" else {
            **fixture["effective"]["payload"], "instance": fixture["provider"], "service_tier": "default",
        }
        settings.write_text(json.dumps({**binding, "threadId": evidence["thread"], "settings": observed}), encoding="utf-8")
        result = cli("log", "--receipt", receipt, "--read-back", settings, want=3 if harness == "t3" else 0)
        self.assertIn("reconfigure model" if harness == "t3" else "action: continue", result)
        row = json.loads(ledger.read_text(encoding="utf-8"))
        self.assertEqual(row["effective"], evidence["effective"])
        self.assertEqual(row["dispatch"]["id"], json.loads(receipt.read_text(encoding="utf-8"))["id"])

        plans = root / "plans"
        plans.mkdir()
        plan = plans / "example.md"
        plan.write_text("## Current state\n- Owner thread: example-owner\n", encoding="utf-8")
        cli("item", plan, "Task", "--new", "--state", "running", "--thread", evidence["thread"])
        paths = []
        for i, page in enumerate(fixture["pages"]):
            path = root / f"page-{i}.json"
            if harness == "codex":
                path = path.with_suffix(".jsonl")
                records = [*page, fixture["effective"], fixture["stop"]] if i == 0 else page
                payload = "".join(json.dumps(record) + "\n" for record in records)
            else:
                payload = json.dumps(page)
            path.write_text(payload, encoding="utf-8")
            paths.append(path)
        expected = "cancelled" if harness == "t3" else "interrupted"
        snapshot = root / "snapshot.json"
        cli("snapshot", "--from", harness, *paths, "--out", snapshot)
        rows = json.loads(snapshot.read_text(encoding="utf-8"))["threads"]
        self.assertEqual(len(rows), 2)
        row = next(row for row in rows if row["id"] == evidence["thread"])
        self.assertEqual((row["status"], row["last_run_outcome"]), ("idle", expected))
        tick = cli("tick", "--from", harness, *paths, "--mine", "example-owner")
        self.assertIn(f"conversations: 1 {expected}", tick)
        self.assertIn("Worker ID: " + evidence["thread"], tick)

    def test_claude(self):
        fixture = json.loads((FIXTURES / "claude.json").read_text(encoding="utf-8"))
        self.assertEqual((fixture["schema"], fixture["harness"]), (1, "claude"))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sessions = root / "projects" / "example"
            sessions.mkdir(parents=True)
            for name, rows in fixture["transcripts"].items():
                (sessions / f"{name}.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
            assets = root / "assets.yaml"
            assets.write_text("preferences:\n  ledger:\n    usage_enabled: true\n", encoding="utf-8")
            ledger = root / "ledger.jsonl"
            result = run_cli(ORCH, "usage", "--from", "claude", "--sessions", sessions.parent,
                             "--assets", assets, "--ledger", ledger, "--now", NOW,
                             cwd=root, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("1 recorded, 1 already recorded", result.stdout)
            raw = ledger.read_text(encoding="utf-8")
            entry, = map(json.loads, raw.splitlines())
            self.assertEqual((entry["source"], entry["model"], entry["role"]), ("claude", "engine-a", "unknown"))
            self.assertEqual(entry["observed_at"], "2026-11-20T20:00:00+00:00")
            expected = {"input_tokens": 95, "cached_input_tokens": 61, "cache_write_input_tokens": 23,
                        "output_tokens": 8, "context_input_tokens": 95, "context_cached_input_tokens": 61}
            for key, value in expected.items():
                self.assertEqual(entry["usage"][key], {"value": value, "provenance": "observed"})
            self.assertEqual(entry["usage"]["duration_ms"], {"provenance": "unknown"})
            for private in ("EXAMPLE-", "/example/", "req_example", "msg_example", "session-example", "session-resumed", "row-first"):
                self.assertNotIn(private, raw + result.stdout + result.stderr)

    def test_codex(self):
        self.run_fixture("codex")

    def test_t3(self):
        self.run_fixture("t3")
        with tempfile.TemporaryDirectory() as tmp:
            self.replay_t3_exact_sessions(Path(tmp))
        fixture = json.loads((FIXTURES / "t3.json").read_text(encoding="utf-8"))["usageAttribution"]
        for source in ("claude", "codex"):
            with self.subTest(source=source), tempfile.TemporaryDirectory() as tmp:
                self.replay_usage_attribution(fixture, source, Path(tmp))

    def replay_t3_exact_sessions(self, root):
        database = root / "state #example%.sqlite"
        links = [
            ("owner-example", "session-a"), ("fork-example", "session-a"),
            ("owner-example", "session-b"), ("owner-example", "session-b"),
            ("owner-example", "session-c"), ("worker-example", "session-c"),
            ("worker-example", "session-d"), ("untracked-example", "session-e"),
        ]
        t3_projection(database, [(thread, {"nativeThreadRef": {"nativeId": native}}) for thread, native in links]
                      + [("pending-example", {"nativeThreadRef": None})])
        original = database.read_bytes()
        mapping = root / "native.json"
        export = run_cli(ORCH, "export-sessions", "--from", "t3", "--state-db", database, "--out", mapping,
                         cwd=root, capture_output=True, text=True)
        self.assertEqual(export.returncode, 0, export.stdout + export.stderr)
        self.assertEqual(database.read_bytes(), original)
        self.assertEqual(json.loads(mapping.read_text(encoding="utf-8")), {"threads": [
            {"threadId": thread, "providerThreadId": native} for thread, native in sorted(set(links))
        ]})

        assets = root / "assets.yaml"
        assets.write_text("preferences:\n  ledger:\n    usage_enabled: true\n", encoding="utf-8")
        plans = root / "plans"
        plans.mkdir()
        (plans / "example.md").write_text(
            "## Current state\n- Owner thread: owner-example\n", encoding="utf-8",
        )
        (plans / "example.threads.json").write_text(json.dumps({
            "repo": "example", "threads": [
                {"id": "worker-example", "ref": "#10", "state": "closed", "role": "reviewer", "harness": "t3"},
            ],
        }), encoding="utf-8")

        reads = root / "thread-reads.json"
        reads.write_text(json.dumps({"threads": [{
            "threadId": "owner-example", "worktreePath": "/example/work",
            "model": "engine-a", "createdAt": NOW, "updatedAt": NOW,
        }]}), encoding="utf-8")

        for name, rows, roles in (
            ("pool-a", [("session-a", {}), ("session-b", {}), ("session-c", {}),
                        ("session-a", {"isSidechain": True, "agentId": "session-d"})],
             ["orchestrator", "orchestrator", "unknown", "unknown"]),
            ("pool-b", [("session-d", {}), ("session-e", {}), ("missing-session", {})],
             ["reviewer", "unknown", "orchestrator"]),
        ):
            sessions = root / name
            sessions.mkdir()
            (sessions / "transcripts.jsonl").write_text("".join(json.dumps(dict(
                type="assistant", sessionId=session, requestId=f"request-{name}-{i}", timestamp=NOW, cwd="/example/work",
                message={"model": "engine-a", "usage": {"output_tokens": 1}}, **extra,
            )) + "\n" for i, (session, extra) in enumerate(rows)), encoding="utf-8")
            ledger = root / f"{name}.jsonl"
            capture = run_cli(ORCH, "usage", "--from", "claude", "--sessions", sessions, "--map-from", "t3", mapping, reads,
                              "--assets", assets, "--plans-dir", plans, "--ledger", ledger, "--now", NOW,
                              cwd=root, capture_output=True, text=True)
            self.assertEqual(capture.returncode, 0, capture.stdout + capture.stderr)
            self.assertIn(f"{len(roles) - roles.count('unknown')} matched to plan threads", capture.stdout)
            captured = list(map(json.loads, ledger.read_text(encoding="utf-8").splitlines()))
            self.assertEqual([row["role"] for row in captured], roles)

    def test_codex_subagents_and_occupied_windows_do_not_inherit_parent(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sessions = root / "sessions"
            sessions.mkdir()
            worktree = "/example/work"
            old = "2026-11-20T19:00:00Z"
            start = "2026-11-20T20:00:00Z"
            mapping = root / "export.json"
            mapping.write_text(json.dumps({"threads": [
                {"threadId": "thread-a", "providerThreadId": "parent-session"},
            ]}), encoding="utf-8")
            read = root / "thread.json"
            read.write_text(json.dumps({
                "thread": {"threadId": "thread-a", "worktreePath": worktree},
                "recentRuns": [
                    {"model": "engine-a", "startedAt": old, "completedAt": old},
                    {"model": "engine-a", "startedAt": start, "completedAt": NOW},
                ],
            }), encoding="utf-8")
            (root / "plan.threads.json").write_text(json.dumps({
                "repo": "example", "threads": [
                    {"id": "thread-a", "ref": "#17", "state": "closed", "role": "orchestrator", "harness": "t3"},
                ],
            }), encoding="utf-8")
            assets = root / "assets.yaml"
            assets.write_text("preferences:\n  ledger:\n    usage_enabled: true\n", encoding="utf-8")

            def rollout(name, timestamp, source, *, model="engine-a"):
                records = [
                    ("session_meta", {"id": name, "cwd": worktree, "source": source}),
                    ("event_msg", {"type": "task_started", "turn_id": name}),
                ]
                if model:
                    records.append(("turn_context", {"turn_id": name, "model": model}))
                records.append(("event_msg", {"type": "task_complete", "turn_id": name}))
                (sessions / f"rollout-{name}.jsonl").write_text("".join(
                    json.dumps({"type": kind, "timestamp": timestamp, "payload": payload}) + "\n"
                    for kind, payload in records), encoding="utf-8")

            def capture(name):
                ledger = root / f"{name}.jsonl"
                result = run_cli(ORCH, "usage", "--from", "codex", "--sessions", sessions, "--map-from", "t3", mapping,
                                 read, "--assets", assets, "--plans-dir", root, "--ledger", ledger, "--now", NOW,
                                 cwd=root, capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                return [row["role"] for row in map(json.loads, ledger.read_text(encoding="utf-8").splitlines())]

            subagent = {"subagent": {"thread_spawn": {"parent_thread_id": "parent-session"}}}
            rollout("parent-session", start, "cli")
            rollout("child-session", NOW, subagent)
            self.assertEqual(capture("parent-and-child"), ["unknown", "orchestrator"])

            rollout("overlapping-session", NOW, "cli")
            rollout("parent-session", start, "cli", model=None)
            self.assertEqual(capture("occupied-window"), ["unknown", "unknown", "orchestrator"])

            rollout("child-session", old, subagent)
            self.assertEqual(capture("unoccupied-subagent"), ["unknown", "unknown", "orchestrator"])

            rollout("older-session", old, "cli")
            self.assertEqual(capture("older-session"), ["unknown", "orchestrator", "unknown", "orchestrator"])

    def test_t3_export_skips_invalid_rows_and_protects_existing_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            database = root / "state.sqlite"
            target = root / "export.json"
            target.write_text("previous export", encoding="utf-8")

            def reject(out, reason):
                result = run_cli(ORCH, "export-sessions", "--from", "t3", "--state-db", database, "--out", out,
                                 cwd=root, capture_output=True, text=True)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn(reason, result.stdout)
                action = result.stdout.splitlines()[-1]
                self.assertTrue(action.startswith("error: 1 problem(s); action: python3 "), action)
                self.assertEqual(target.read_text(encoding="utf-8"), "previous export")

            reject(target, "database is missing")
            self.assertFalse(database.exists())
            db = sqlite3.connect(database)
            db.close()
            reject(target, "missing the provider-thread projection")
            database.unlink()
            t3_projection(database, [("thread-example", {"nativeThreadRef": {"nativeId": "session-example"}}),
                                     ("drift-example", {"nativeThreadRef": {"differentId": "renamed"}})])
            original = database.read_bytes()
            def export(*flags):
                result = run_cli(ORCH, "export-sessions", "--from", "t3", "--state-db", database, "--out", target,
                                 *flags, cwd=root, capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(json.loads(target.read_text(encoding="utf-8")), {"threads": [
                    {"threadId": "thread-example", "providerThreadId": "session-example"},
                ]})
                self.assertIn("1 invalid row(s) skipped", result.stdout)
                return result.stdout.splitlines()[-1]

            self.assertTrue(export().startswith("action:"))
            assets = root / "assets.yaml"
            assets.write_text("preferences:\n  ledger:\n    session_export_skip_ratio: 0.5\n", encoding="utf-8")
            self.assertTrue(export("--assets", assets).startswith("ok:"))
            target.write_text("previous export", encoding="utf-8")
            reject(database, "overlaps the T3 state database")
            reject(root / "state.sqlite-wal", "overlaps the T3 state database")
            self.assertEqual(database.read_bytes(), original)

            database.unlink()
            t3_projection(database, [("drift-example", {"nativeThreadRef": {"nativeId": "bad/session"}})])
            reject(target, "no native sessions (1 invalid row(s) skipped)")

    def replay_usage_attribution(self, fixture, source, root):
        paths = []
        for i, payload in enumerate([fixture["listing"], *fixture["reads"]]):
            path = root / f"thread-{i}.json"
            path.write_text(json.dumps({"structuredContent": payload}), encoding="utf-8")
            paths.append(path)
        assets = root / "assets.yaml"
        assets.write_text("preferences:\n  ledger:\n    usage_enabled: true\n", encoding="utf-8")
        ledger = root / "ledger.jsonl"
        plans = root / "plans"
        plans.mkdir()
        plan = plans / "example.md"
        plan.write_text(
            "## Current state\n- Owner thread: owner-example\n\n### Items\n"
            "| ID | Item | State | PR / issue | Needs owner | Threads | Thread harnesses |\n"
            "|---|---|---|---|---|---|---|\n"
            '| work | Task | running | #10 | no | worker-example | {"worker-example":"t3"} |\n'
            '| other | Other | running | #11 | no | ambiguous-example | {"ambiguous-example":"t3"} |\n',
            encoding="utf-8",
        )
        sessions = root / "sessions"
        sessions.mkdir()

        def cli(*args):
            result = run_cli(ORCH, *args, "--assets", assets, "--now", NOW, cwd=root, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            return result.stdout

        for i, stamp in enumerate(("20:00:30", "20:01:30", "20:02:20", "20:02:40")):
            timestamp = f"2026-11-20T{stamp}Z"
            session, turn = f"session-example-{i}", f"turn-example-{i}"
            cwd = "/example/shared"
            if source == "claude":
                rows = [dict(type="assistant", sessionId=session, cwd=cwd, timestamp=timestamp, requestId=turn,
                             message={"model": "engine-a", "usage": {"output_tokens": i + 1}})]
            else:
                rows = [
                    dict(type="session_meta", payload={"id": session, "cwd": cwd}),
                    dict(type="event_msg", timestamp=timestamp, payload={"type": "task_started", "turn_id": turn}),
                    dict(type="turn_context", payload={"model": "engine-a", "turn_id": turn}),
                    dict(type="event_msg", timestamp=timestamp, payload={"type": "task_complete", "turn_id": turn}),
                ]
            (sessions / f"rollout-{i}.jsonl").write_text(
                "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")

        args = ("--from", source, "--sessions", sessions, "--ledger", ledger, "--map-from", "t3", *paths)
        (sessions / "rollout-copy.jsonl").write_bytes((sessions / "rollout-0.jsonl").read_bytes())
        first = cli("usage", *args)
        self.assertIn("4 recorded, 0 already recorded, 2 matched to plan threads, 2 unknown", first)
        self.assertIn("1 duplicate input row(s) skipped", first)
        self.assertEqual(first.splitlines()[-1], "action: none")
        before = ledger.read_bytes()
        replay = cli("usage", *args)
        self.assertIn("0 recorded, 5 already recorded, 0 matched to plan threads", replay)
        action = replay.splitlines()[-1]
        self.assertTrue(action.startswith("action: already-recorded rows keep their first attribution"))
        self.assertIn(f"usage --from {source} --map-from t3", action)
        self.assertIn('--ledger "$usage_ledger"', action)
        replay_command = action.split("usage_ledger=$(mktemp) && ", 1)[1]
        python, script, *replay_args = shlex.split(replay_command)
        self.assertEqual((python, Path(script)), ("python3", ORCH))
        self.assertEqual(replay_args[-2:], ["--ledger", "$usage_ledger"])
        fresh = cli(*replay_args[:-1], root / "fresh.jsonl")
        self.assertEqual(fresh, first)
        self.assertEqual(ledger.read_bytes(), before)
        raw = ledger.read_text(encoding="utf-8")
        self.assertNotIn("/example/shared", raw)
        self.assertNotIn("session-example", raw)
        self.assertNotIn("worker-example", raw)
        rows = [json.loads(row) for row in raw.splitlines()]
        self.assertEqual([(row["role"], row.get("ref")) for row in rows],
                         [("orchestrator", None), ("unknown", "#10"), ("unknown", None), ("unknown", None)])
        report = cli("history", "--ledger", ledger, "--role", "orchestrator", "--context")
        self.assertIn("context_window for engine-a", report)
        self.assertTrue(report.splitlines()[-1].startswith("action: "))

        (root / "catalog.local.yaml").write_text(
            "models:\n  - id: engine-a\n    context_window: 1000\n", encoding="utf-8")
        recovered = cli("history", "--ledger", ledger, "--role", "orchestrator", "--context")
        self.assertIn("1 turn(s)", recovered)
        self.assertEqual(ledger.read_bytes(), before)

    def run_fixture(self, harness):
        import sys
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp, patch.object(sys, "path", [str(SCRIPTS), *sys.path]):
            self.replay(harness, Path(tmp))
