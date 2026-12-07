from datetime import datetime
from hashlib import sha256
import json
import os
import shlex
from pathlib import Path
import tempfile
import unittest
from subprocess import PIPE
from unittest.mock import patch

from tests._isolation import isolate_module, run_cli

setUpModule = isolate_module


ORCH = Path(__file__).resolve().parents[1] / "skills/agent-orchestration/scripts/orch.py"
NOW = "2026-11-20T21:00:00Z"
START = "2026-11-20T20:00:00Z"
END = "2026-11-20T20:01:00Z"


class UsageTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.assets = self.root / "assets.yaml"
        self.ledger = self.root / "ledger.jsonl"
        self.catalog = self.root / "catalog.yaml"
        self.catalog.write_text(
            "models:\n  - id: engine-a\n    context_window: 1000\n"
            "    usage_usd_per_million: {uncached_input_tokens: 100, cached_input_tokens: 10, output_tokens: 500}\n",
            encoding="utf-8",
        )
        self.configure()

    def configure(self, **options):
        fields = {"usage_enabled": True, **options}
        ledger = "".join(f"    {key}: {json.dumps(value)}\n" for key, value in fields.items())
        self.assets.write_text("preferences:\n  ledger:\n" + ledger, encoding="utf-8")

    def run_cli(self, command, *args):
        catalog = () if command == "ledger-check" else ("--catalog", str(self.catalog))
        result = run_cli(ORCH, command, *args, "--assets", str(self.assets), "--ledger", str(self.ledger),
                         *catalog, "--now", NOW, cwd=self.root, stdout=PIPE, stderr=PIPE, text=True)
        return result.returncode, result.stdout + result.stderr

    def capture(self, source, run, *args, role="orchestrator"):
        return self.run_cli("usage", "--from", source, "--run-id", run, "--role", role, *args)

    def rows(self):
        return [json.loads(line) for line in self.ledger.read_text(encoding="utf-8").splitlines()]

    def test_empty_ledger_is_rejected_before_access(self):
        for command in ("usage", "history", "log"):
            for value in ("", "  "):
                with self.subTest(command=command, value=value):
                    args = ("--from", "manual") if command == "usage" else ()
                    result = run_cli(ORCH, command, *args, "--ledger", value, cwd=self.root,
                                     stdout=PIPE, stderr=PIPE, text=True)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("error:", result.stdout)
                    self.assertIn("action:", result.stdout)
                    self.assertIn("--ledger", result.stdout)
                    self.assertFalse(self.ledger.exists())

    def test_empty_file_and_directory_options(self):
        for args, flag in (
            (("usage", "--from", "claude", "--sessions", " "), "--sessions"),
            (("usage", "--from", "claude", "--map-from", "t3", ""), "--map-from"),
            (("usage", "--from", "claude", "--repo= "), "--repo"),
            (("usage", "--from", "manual", "--ledger", "", "--ledger", str(self.ledger)), "--ledger"),
            (("snapshot", "--from", "t3", "fixture.json", "--out", ""), "--out"),
            (("board", "--publish", " "), "--publish"),
            (("log", "--repo-dir", ""), "--repo-dir"),
            (("log", "--event", "friction", "--repo-dir", " "), "--repo-dir"),
        ):
            with self.subTest(flag=flag):
                result = run_cli(ORCH, *args, cwd=self.root, stdout=PIPE, stderr=PIPE, text=True)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn(f"error: {flag}", result.stdout)
                self.assertIn("action:", result.stdout.splitlines()[-1])

    def test_event_weighted_context_counts_each_event_once_per_bucket(self):
        def turn(tokens, stamp=END, ref="#17"):
            return {"event": "usage", "role": "orchestrator", "ref": ref,
                    "observed_at": stamp, "repo": "sample/project", "thread_key": "owner",
                    "usage": {"context_window": {"value": 1000}, "context_input_tokens": {"value": tokens}}}

        def event(stamp, result, ref="#17"):
            return {"event": "review-round", "ts": stamp, "result": result, "ref": ref,
                    "repo": "sample/project"}

        records = [
            event(START, "clean"), *[turn(200) for _ in range(12)], turn(800), turn(400, ref="#18"),
            turn(800, "2026-11-20T20:05:00Z"), event("2026-11-20T20:02:00Z", "findings"),
            event("2026-11-20T20:02:00Z", "clean"), event("2026-11-20T20:32:00Z", "clean"),
            event("2026-11-20T20:02:00Z", "findings", ref="#18"),
        ]
        self.ledger.write_text("".join(json.dumps(row) + "\n" for row in records), encoding="utf-8")
        rc, out = self.run_cli("history", "--role", "orchestrator", "--context", "--quality-events")
        self.assertEqual(rc, 0, out)
        self.assertIn("0–<25%: rework 1/2", out)
        self.assertIn("75–<100%: rework 1/3", out)
        self.assertIn("25–<50%: rework n/a", out)
        self.assertIn("derived 12/12", out)
        self.assertNotIn("quality events by", self.run_cli("history", "--role", "orchestrator", "--context")[1])
        with self.assets.open("a", encoding="utf-8") as assets:
            assets.write("  history:\n    quality_events: true\n")
        self.assertIn("quality events by", self.run_cli("history", "--role", "orchestrator", "--context")[1])
        self.assertNotIn("quality events by", self.run_cli(
            "history", "--role", "orchestrator", "--context", "--no-quality-events")[1])

    def test_context_locates_model_less_recovery_action(self):
        self.assertEqual(self.capture("manual", "no-model", "--estimate", "context_input_tokens=250")[0], 0)
        rc, out = self.run_cli("history", "--role", "orchestrator", "--context")
        self.assertEqual(rc, 0, out)
        action = out.splitlines()[-1]
        self.assertIn("cannot bucket rows without a model or stored window", out)
        self.assertIn("action: recapture in a fresh ledger", action)
        self.assertNotIn("rerun", action)

    def test_context_derives_rates_from_outcomes_in_time_and_scope(self):
        def turn(ref, stamp, tokens, **fields):
            return {"event": "usage", "role": "orchestrator", "ref": ref,
                    "observed_at": stamp, "repo": "sample/project",
                    "usage": {"context_window": {"value": 1000}, "context_input_tokens": {"value": tokens}},
                    **fields}

        def event(kind, stamp, ref="#17", **fields):
            return {"event": kind, "ts": stamp, "ref": ref, "repo": "sample/project", **fields}

        rows = [
            turn("#17", "2026-11-20T19:59:59Z", 200),
            turn("#17", START, 200),
            turn("#17", END, 800, thread_key="owner-a", quality={"rework": 0}),
            {**turn("#17", END, 800, thread_key="owner-b"), "role": "reviewer"},
            turn("#18", END, 800, thread_key="owner-a"),
            turn("#17", END, 800, thread_key="owner-b"),
            turn("#17", NOW, 800, thread_key="owner-a"),
            turn("#17", None, 800, ts=END),
            {**turn("#17", END, 800), "repo": "sample/other"},
            event("review-round", "2026-11-19T20:00:00Z", result="clean"),
            event("review-round", "2026-11-20T20:15:00Z", result="findings"),
            event("review-round", "2026-11-20T20:15:00Z", result="findings"),
            event("review-round", "2026-11-20T20:16:00Z", result="clean"),
            event("escalate", "2026-11-20T20:30:00Z", cause="rework"),
            event("friction", "2026-11-20T19:59:59Z", failure_class="context-cap"),
            event("friction", "2026-11-20T20:30:00Z", failure_class="context-cap"),
            event("stalled-tick", "2026-11-20T20:30:00Z", thread_key="owner-a", classification="stalled"),
            {"event": "board-nudge", "ts": "2026-11-19T20:00:00Z", "thread_key": "owner-a", "reason": "stale"},
            {"event": "board-nudge", "ts": "2026-11-20T20:30:00Z", "thread_key": "owner-a", "reason": "lag"},
        ]
        self.ledger.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        rc, out = self.run_cli("history", "--role", "orchestrator", "--context")
        self.assertEqual(rc, 0, out)
        low, high = (next(line for line in out.splitlines() if line.startswith(bucket))
                     for bucket in ("0–<25%", "75–<100%"))
        self.assertIn("rework observed 0/0 derived 2/2", low)
        self.assertIn("rework observed 0/1 derived 2/2", high)
        self.assertIn("stall observed 0/0 derived 2/2", high)
        self.assertIn("missed notice observed 0/0 derived 2/2", high)
        self.assertIn("minimum 5", out)
        self.assertEqual(out.splitlines()[-1], "ok: 8 orchestrator turn(s)")
        assets = self.assets.read_text(encoding="utf-8")
        self.assets.write_text(assets + "  history:\n    quality_min_turns: 1\n", encoding="utf-8")
        rc, out = self.run_cli("history", "--role", "orchestrator", "--context")
        self.assertEqual(rc, 0, out)
        self.assertEqual(out.splitlines()[-1], "ok: 8 orchestrator turn(s)")

    def test_quality_overrides_and_legacy_join_with_repository_ambiguity(self):
        observed_at = "2026-11-20T20:00:00Z"
        rows = []
        for ref, amount in (("unique", 200), ("ambiguous", 800)):
            rows.append({"event": "usage", "role": "orchestrator", "ref": ref, "observed_at": observed_at,
                         "usage": {"context_window": {"value": 1000}, "context_input_tokens": {"value": amount}}})
            rows.extend([
                {"event": "review-round", "result": "findings", "repo": "one", "ref": ref,
                 "ts": "2026-11-20T20:02:00Z"},
                {"event": "friction", "category": "no-ops", "severity": "P3", "repo": "one", "ref": ref,
                 "ts": "2026-11-19T20:05:00Z"},
                {"event": "friction", "category": "no-ops", "severity": "P1", "repo": "one", "ref": ref,
                 "ts": "2026-11-20T20:05:00Z"},
            ])
        rows.append({"event": "review-round", "result": "clean", "repo": "other", "ref": "ambiguous",
                     "ts": "2026-11-20T20:04:00Z"})
        rows.append({**rows[0], "repo": "one", "ref": "unique",
                     "usage": {"context_window": {"value": 1000}, "context_input_tokens": {"value": 800}}})
        self.ledger.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        base = self.assets.read_text(encoding="utf-8")
        history = ("  history:\n    quality_window_minutes: 5\n    quality_min_turns: 1\n"
                   "    quality_signals: {friction.category.no-ops.severity.P1: stall}\n")
        for pools in ([{"id": "pool-a", "family": "example"}],
                      [{"id": "pool-a", "family": "example"}, {"id": "pool-b", "family": "example"}]):
            with self.subTest(pools=len(pools)):
                self.assets.write_text(base + history + f"providers: {json.dumps(pools)}\n", encoding="utf-8")
                rc, out = self.run_cli("history", "--role", "orchestrator", "--context")
                self.assertEqual(rc, 0, out)
                buckets = [line for line in out.splitlines() if "derived" in line]
                self.assertEqual(len(buckets), 2, out)
                for bucket in buckets:
                    self.assertIn("rework observed 0/0 derived n/a", bucket)
                    self.assertIn("stall observed 0/0 derived 1/1", bucket)
                self.assertIn("quality coverage: sparse rework, missed notice (minimum 1", out)
        self.assets.write_text(base + history.replace("quality_window_minutes: 5", "quality_window_minutes: 4"),
                               encoding="utf-8")
        self.assertIn("stall observed 0/0 derived 0/1",
                      self.run_cli("history", "--role", "orchestrator", "--context", "--ref", "unique")[1])

    def test_context_attributes_twelve_refless_owner_turns_by_plan_item(self):
        plans = self.root / "report-plans"
        plans.mkdir()
        (plans / "sample.md").write_text(
            "## Current state\n- Owner thread: owner-a\n- Repo: sample/project\n\n### Items\n"
            "| ID | Item | State | PR / issue | Needs owner |\n"
            "|---|---|---|---|---|\n"
            "| work | Task | in progress | #7 | no |\n"
            "| extra | Other repository | in progress | another/other#7 | no |\n",
            encoding="utf-8",
        )
        owner = sha256(b"owner-a").hexdigest()
        rows = [
            {"event": "usage", "thread_key": owner, "repo": "project", "role": "orchestrator",
             "observed_at": "2026-11-18T20:00:00Z" if index == 0 else START,
             "usage": {"context_input_tokens": {"value": amount}, "context_window": {"value": 1000}}}
            for amount in (100, 300, 600, 900) for index in range(3)
        ]
        rows.extend([
            {"event": "review-round", "repo": "project", "ref": "#7", "result": "findings", "ts": END},
            {"event": "escalate", "repo": "project", "ref": "PR-7", "cause": "rework", "ts": END},
            {"event": "complete", "repo": "unrelated", "ref": "#7", "outcome": "stall", "ts": START},
            {"event": "board-nudge", "thread_key": owner, "reason": "lag", "ts": END},
        ])
        args = ("history", "--role", "orchestrator", "--context", "--plans-dir", str(plans))
        self.ledger.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        rc, out = self.run_cli(*args)
        self.assertEqual(rc, 0, out)
        self.assertEqual(out.count("rework observed 0/0 derived n/a"), 4, out)
        self.assertIn("quality coverage from (UTC): rework 2026-11-20", out)
        with self.ledger.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"event": "review-round", "repo": "project", "ref": "#7",
                                     "result": "clean", "ts": "2026-11-19T00:00:00Z"}) + "\n")
        rc, out = self.run_cli(*args)
        self.assertEqual(rc, 0, out)
        self.assertEqual(out.count("rework observed 0/0 derived 2/2"), 4, out)
        self.assertEqual(out.count("stall observed 0/0 derived n/a"), 4, out)
        self.assertEqual(out.count("missed notice observed 0/0 derived n/a"), 4, out)
        self.assertIn("quality coverage from (UTC): rework 2026-11-19, stall n/a, missed notice 2026-11-20", out)

    def test_context_counts_first_positive_of_another_type_after_signal_coverage_starts(self):
        plans = self.root / "plans"
        plans.mkdir()
        (plans / "sample.md").write_text(
            "## Current state\n- Owner thread: owner-a\n- Repo: sample/project\n\n### Items\n"
            "| ID | Item | State | PR / issue | Needs owner |\n"
            "|---|---|---|---|---|\n"
            "| work | Task | in progress | #7 | no |\n",
            encoding="utf-8",
        )
        thread = sha256(b"owner-a").hexdigest()
        turns = [
            {"event": "usage", "thread_key": thread, "repo": "project", "role": "orchestrator",
             "observed_at": START, "usage": {"context_input_tokens": {"value": amount},
                                             "context_window": {"value": 1000}}}
            for amount in (200, 800) for _ in range(3)
        ]
        item = {"repo": "project", "ref": "#7"}
        clean = {"event": "review-round", **item, "result": "clean"}
        covered = [{**clean, "ts": "2026-11-19T20:00:00Z"}, {**clean, "ts": END}]
        args = ("history", "--role", "orchestrator", "--context")
        for positive in ({"event": "escalate", "cause": "rework"}, {"event": "complete", "outcome": "rework"}):
            with self.subTest(event=positive["event"]):
                first = {**positive, **item, "ts": END}
                for evidence, rate in ((covered, "3/3"), ([], "n/a")):
                    self.ledger.write_text("".join(json.dumps(row) + "\n" for row in [*turns, *evidence, first]),
                                           encoding="utf-8")
                    rc, out = self.run_cli(*args)
                    self.assertEqual(rc, 0, out)
                    self.assertEqual(out.count(f"rework observed 0/0 derived {rate}"), 2, out)

    def test_context_actions_advance_from_recapture_to_event_collection_to_sparse_ok(self):
        history = "\n  history:\n    quality_signals: {review-round.result.findings: rework}\n"
        self.assets.write_text(self.assets.read_text(encoding="utf-8") + history, encoding="utf-8")
        plans = self.root / "plans"
        plans.mkdir()
        (plans / "sample.threads.json").write_text(json.dumps({
            "repo": "sample", "threads": [{"id": "plan-owner", "ref": "task", "state": "running", "role": "orchestrator"}],
        }), encoding="utf-8")
        evidence = self.root / "turns.json"
        evidence.write_text(json.dumps({"thread": {"threadId": "plan-owner"}, "recentRuns": [
            {"runId": f"turn-{index}", "status": "completed", "completedAt": END, "executedModel": "engine-a",
             "usage": {"contextWindow": 1000, "contextInputTokens": 200 if index < 5 else 800}}
            for index in range(10)
        ]}), encoding="utf-8")
        legacy = {"event": "usage", "role": "orchestrator", "source": "t3", "observed_at": END,
                  "usage": {"context_window": {"value": 1000}, "context_input_tokens": {"value": 200}}}
        self.ledger.write_text(json.dumps(legacy) + "\n", encoding="utf-8")
        args = ("history", "--role", "orchestrator", "--context")
        _, out = self.run_cli(*args)
        self.assertIn("action: recapture in a fresh ledger", out)
        _, capture = [line.removeprefix("run: ") for line in out.splitlines() if line.startswith("run: ")]
        python, script, *argv = shlex.split(capture.split(" && ")[1])
        self.assertEqual((python, Path(script)), ("python3", ORCH))
        self.assertEqual(argv[-3:], ["$@", "--ledger", "$usage_ledger"])
        with patch.object(self, "ledger", self.root / "fresh.jsonl"):
            replay = run_cli(ORCH, *argv[:-3], "--from", "t3", "--input", str(evidence), "--ledger", str(self.ledger),
                             cwd=self.root, stdout=PIPE, stderr=PIPE, text=True)
            self.assertEqual(replay.returncode, 0, replay.stdout + replay.stderr)
            _, out = self.run_cli(*args)
            self.assertIn("no eligible events for rework", out)
            self.assertIn("action: log configured events", out)
            self.assertIn("capture 5 new eligible turns per bucket", out)
            with self.ledger.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps({"event": "review-round", "ts": END, "repo": "sample",
                                         "ref": "task", "result": "clean"}) + "\n")
            _, out = self.run_cli(*args)
            self.assertEqual(out.count("rework observed 0/0 derived 0/5"), 2, out)
            self.assertIn("quality coverage: sparse rework", out)
            self.assertEqual(out.splitlines()[-1], "ok: 10 orchestrator turn(s)")

    def test_context_report_resolves_missing_windows_without_reimport(self):
        self.assertEqual(self.capture("manual", "legacy", "--model", "engine-b",
                                      "--estimate", "context_input_tokens=800")[0], 0)
        self.assertEqual(self.capture("manual", "unknown", "--model", "engine-b",
                                      "--estimate", "context_input_tokens=200")[0], 0)
        evidence = self.root / "turn.json"
        evidence.write_text(json.dumps({"recentRuns": [{
            "runId": "recorded", "status": "completed", "executedModel": "engine-a",
            "usage": {"contextWindow": 800, "contextInputTokens": 300},
        }]}), encoding="utf-8")
        self.assertEqual(self.capture("t3", "recorded", "--input", str(evidence))[0], 0)
        before = self.ledger.read_bytes()
        args = ("history", "--context", "--role", "orchestrator")
        rc, out = self.run_cli(*args)
        self.assertEqual(rc, 0, out)
        self.assertIn("unknown window: 2 turn(s)", out)
        self.assertIn("context_window for engine-b", out)
        self.assertTrue(out.splitlines()[-1].startswith("action: "), out)
        self.configure(context_unknown_window_ratio=0.75)
        rc, out = self.run_cli(*args)
        self.assertEqual(rc, 0, out)
        self.assertNotIn("context_window for", out.splitlines()[-1])
        self.configure()
        (self.root / "catalog.local.yaml").write_text(
            "models:\n  - id: engine-a\n    context_window: 2000\n  - id: engine-b\n    context_window: 1000\n",
            encoding="utf-8",
        )
        rc, out = self.run_cli(*args)
        self.assertEqual(rc, 0, out)
        for bucket in ("0–<25%", "25–<50%", "75–<100%"):
            self.assertIn(f"{bucket}: 1 turn(s)", out)
        self.assertNotIn("context_window for", out.splitlines()[-1])
        self.assertEqual(self.ledger.read_bytes(), before)

    def test_opt_in_and_legacy_history(self):
        self.configure(usage_enabled=False)
        rc, out = self.capture("codex", "turn-a", "--input", "missing-file")
        self.assertEqual(rc, 0, out)
        self.assertIn("disabled", out)
        self.assertFalse(self.ledger.exists())
        self.configure()
        self.ledger.write_text('{"event":"complete","repo":"example","ref":"PR-1","outcome":"ok"}\n', encoding="utf-8")
        rc, out = self.capture("manual", "turn-a")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.rows()[-1]["usage"]["input_tokens"], {"provenance": "unknown"})
        rc, out = self.run_cli("history")
        self.assertEqual(rc, 0, out)
        self.assertIn("PR-1", out)
        self.assertNotIn("unreferenced", out)
        rc, out = self.run_cli("ledger-check")
        self.assertEqual(rc, 0, out)
        self.assertNotIn("suspicious repo", out)

    def test_codex_cumulative_totals_and_last_request(self):
        path = self.root / "rollout.jsonl"

        def record(kind, stamp=START, **values):
            return dict(type="event_msg", timestamp=stamp, payload=dict(type=kind, **values))

        def tokens(total, last):
            def counters(values):
                return dict(zip(("input_tokens", "cached_input_tokens", "output_tokens"), values))
            return record("token_count", info={"total_token_usage": counters(total),
                                                "last_token_usage": counters(last), "model_context_window": 800})

        events = [
            record("task_started", turn_id="turn-before"),
            tokens((300, 100, 12), (300, 100, 12)),
            record("task_complete", turn_id="turn-before", stamp=END),
            record("task_started", turn_id="turn-a"),
            {"type": "turn_context", "payload": {"turn_id": "turn-a", "model": "engine-a", "cwd": "/private/example"}},
            tokens((300, 100, 12), (300, 100, 12)),
            tokens((700, 300, 22), (400, 200, 10)),
            tokens((1200, 600, 37), (500, 300, 15)),
            tokens((1200, 600, 37), (500, 300, 15)),
            record("task_complete", turn_id="turn-a", stamp=END, last_agent_message="PRIVATE-CONTENT"),
            record("task_started", turn_id="turn-after"),
            tokens((2200, 1000, 50), (1000, 400, 13)),
        ]
        path.write_text("".join(json.dumps(row) + "\n" for row in events), encoding="utf-8")
        rc, out = self.capture("codex", "turn-a", "--input", str(path), "--estimate", "duration_ms=61000")
        self.assertEqual(rc, 0, out)
        usage = self.rows()[0]["usage"]
        expected = {"input_tokens": 900, "cached_input_tokens": 500, "output_tokens": 25,
                    "context_input_tokens": 500, "duration_ms": 60000}
        for name, value in expected.items():
            self.assertEqual(usage[name], {"value": value, "provenance": "observed"})
        self.assertEqual(usage["context_window"], {"value": 800, "provenance": "observed", "source": "harness"})
        self.assertEqual(usage["usd"], {"value": 0.0575, "provenance": "estimated"})
        raw = self.ledger.read_text(encoding="utf-8")
        for private in ("PRIVATE-CONTENT", "/private/example", str(path), "turn-a"):
            self.assertNotIn(private, raw + out)
        self.assertEqual(self.capture("codex", "turn-a", "--input", str(path))[0], 0)
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(self.capture("codex", "turn-after", "--input", str(path))[0], 1)

    def test_t3_matching_missing_counts_and_refresh_quality(self):
        path = self.root / "read.json"
        runs = [
            {"runId": "before", "status": "completed", "executedModel": "engine-a", "providerInstanceId": "pool-a",
             "startedAt": START, "completedAt": END,
             "usage": {"inputTokens": 900, "cachedInputTokens": 700, "outputTokens": 10, "contextInputTokens": 800}},
            {"runId": "after", "status": "completed", "executedModel": "engine-a", "providerInstanceId": "pool-b",
             "startedAt": START, "completedAt": END,
             "usage": {"inputTokens": 400, "cachedInputTokens": 50, "outputTokens": 10, "contextInputTokens": 200}},
            {"runId": "unrelated", "status": "failed", "model": "engine-a", "providerInstanceId": "pool-a",
             "startedAt": START, "completedAt": END},
        ]
        path.write_text(json.dumps({"recentRuns": runs, "items": [{"text": "PRIVATE-CONTENT"}]}), encoding="utf-8")
        for run, extra in (
            ("after", ["--refresh-from", "t3:before", "--quality", "rework=0"]),
            ("unrelated", ["--estimate", "output_tokens=15", "--quality", "stall=1"]),
            ("before", ["--quality", "rework=1", "--quality", "missed_notice=2"]),
        ):
            rc, out = self.capture("t3", run, "--input", str(path), *extra)
            self.assertEqual(rc, 0, out)
        requested_only = self.rows()[1]
        self.assertEqual(requested_only["requested_model"], "engine-a")
        self.assertNotIn("model", requested_only)
        missing = requested_only["usage"]
        self.assertEqual(missing["context_window"], {"provenance": "unknown"})
        self.assertEqual(missing["duration_ms"], {"value": 60000, "provenance": "observed"})
        self.assertEqual(missing["input_tokens"], {"provenance": "unknown"})
        self.assertEqual(missing["output_tokens"], {"value": 15, "provenance": "estimated"})
        rc, out = self.run_cli("history", "--role", "orchestrator", "--context")
        self.assertEqual(rc, 0, out)
        self.assertIn("refreshes: 1; matched pairs: 1", out)
        self.assertIn("uncached input: 200 -> 350", out)
        self.assertIn("cached input: 700 -> 50", out)
        self.assertIn("estimated USD: 0.032 -> 0.0405", out)
        self.assertIn("75–<100%", out)
        self.assertIn("missed notice observed 1/1", out)
        self.assertIn("unknown context", out)
        before = self.ledger.read_bytes()
        rc, hidden = self.run_cli("history", "--role", "orchestrator", "--context", "--hide-amounts")
        self.assertEqual(rc, 0, hidden)
        self.assertNotIn("0.032", hidden)
        self.assertNotIn("200 -> 350", hidden)
        self.assertEqual(self.ledger.read_bytes(), before)

    def test_bulk_codex_dates_attribution_and_replay(self):
        sessions = self.root / "sessions"
        day = sessions / "2026" / "11" / "20"
        day.mkdir(parents=True)
        plans = self.root / "plans"
        plans.mkdir()
        (plans / "work.threads.json").write_text(json.dumps({
            "repo": "example", "threads": [
                {"id": "session-a", "ref": "PR-7", "state": "closed", "role": "reviewer"},
            ],
        }), encoding="utf-8")

        def rollout(session, turns):
            rows = [{"type": "session_meta", "payload": {"id": session}}]
            for turn, end in turns:
                rows.extend([
                    {"type": "event_msg", "timestamp": START, "payload": {"type": "task_started", "turn_id": turn}},
                    {"type": "turn_context", "payload": {"turn_id": turn, "model": "engine-a"}},
                ])
                if end:
                    rows.append({"type": "event_msg", "timestamp": end,
                                 "payload": {"type": "task_complete", "turn_id": turn}})
            (day / f"rollout-{session}.jsonl").write_text(
                "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")

        rollout("session-a", [("old", "2026-11-20T20:00:59Z"), ("a", END), ("active", None)])
        rollout("session-b", [("b", END)])
        args = ("--from", "codex", "--sessions", str(sessions), "--since", "2026-11-20T15:01:00-05:00")
        rc, out = self.run_cli("usage", *args)
        self.assertEqual(rc, 0, out)
        self.assertEqual(len(out.splitlines()), 2)
        self.assertIn("2 recorded", out)
        a, b = self.rows()
        self.assertEqual((a["ref"], a["role"], a["model"]), ("PR-7", "reviewer", "engine-a"))
        self.assertEqual(a["usage"]["context_window"]["source"], "catalog")
        self.assertEqual(b["role"], "unknown")
        self.assertNotIn("ref", b)
        self.ledger.rename(str(self.ledger) + ".archive-0000000000000001")
        rc, out = self.run_cli("usage", *args)
        self.assertEqual(rc, 0, out)
        self.assertIn("2 already recorded", out)
        self.assertFalse(self.ledger.exists())

    def test_bulk_claude_request_keys_attribution_and_replay(self):
        config = self.root / "claude-config"
        sessions = config / "projects" / "example"
        sessions.mkdir(parents=True)
        sidechains = sessions / "session-a" / "subagents"
        sidechains.mkdir(parents=True)
        plans = self.root / "plans"
        plans.mkdir()
        (plans / "work.threads.json").write_text(json.dumps({
            "repo": "example", "threads": [
                {"id": "session-a", "ref": "PR-7", "state": "closed", "role": "orchestrator", "harness": "claude"},
                {"id": "agent-a", "ref": "PR-8", "state": "closed", "role": "reviewer", "harness": "claude"},
                {"id": "session-b", "ref": "PR-9", "state": "closed", "role": "reviewer", "harness": "t3"},
            ],
        }), encoding="utf-8")
        (plans / "work.md").write_text(
            "## Current state\n\n### Items\n"
            "| ID | Item | State | PR / issue | Needs owner | Threads | Thread harnesses |\n"
            "|---|---|---|---|---|---|---|\n"
            '| work | Capture | done | #42 | no | session-b | {"session-b":"claude"} |\n',
            encoding="utf-8",
        )
        self.catalog.write_text(self.catalog.read_text(encoding="utf-8").replace("output_tokens: 500",
                                "output_tokens: 500, cache_write_input_tokens: 20"), encoding="utf-8")

        usage = {"input_tokens": 3, "cache_read_input_tokens": 20, "cache_creation_input_tokens": 7, "output_tokens": 5}

        def record(session, request, stamp=END, model="engine-a", **extra):
            return {"type": "assistant", "sessionId": session, "requestId": request, "timestamp": stamp,
                    "message": {"id": "msg-fallback", "model": model, "usage": usage}, **extra}

        def write(path, *records):
            path.write_text("".join(json.dumps(row) + "\n" for row in records), encoding="utf-8")

        a = record("session-a", "request-shared")
        write(sessions / "session-a.jsonl", record("session-a", "request-old", START), a,
              record("session-a", "request-old", END), record("session-a", "no-stamp", None))
        write(sessions / "session-a-copy.jsonl", a)
        b = {**a, "sessionId": "session-b"}
        path_model = record("session-b", "path-model", model="provider/PRIVATE-PATH")
        fallback = record("session-b", None)
        fallback["message"]["usage"] = {"input_tokens": 4, "output_tokens": 0}
        invalid = record("session-b", "invalid/path")
        write(sessions / "session-b.jsonl", b, path_model, fallback, fallback, invalid)
        write(sessions / "session-c.jsonl", {**fallback, "sessionId": "session-c"})
        write(sidechains / "agent-a.jsonl",
              record("session-a", "sidechain-id", isSidechain=True, agentId="agent-a"),
              record("session-a", "sidechain-unknown", isSidechain=True))

        args = ("--from", "claude", "--since", "2026-11-20T15:01:00-05:00")
        for pools in (("pool-a",), ("pool-a", "pool-b")):
            with self.subTest(pools=pools), patch.dict(os.environ, CLAUDE_CONFIG_DIR=str(config)):
                self.configure()
                with self.assets.open("a", encoding="utf-8") as stream:
                    stream.write("providers:\n" + "".join(f"  - id: {pool}\n" for pool in pools))
                rc, out = self.run_cli("usage", *args)
                self.assertEqual(rc, 0, out)
                self.assertIn("5 recorded", out)
                self.assertIn("3 already recorded", out)
                self.assertIn("1 invalid ID(s)", out)
                self.assertIn("1 without a response timestamp", out)
                rows = self.rows()
                self.assertEqual(len({row["run_key"] for row in rows}), 5)
                self.assertCountEqual([(row.get("ref"), row["role"]) for row in rows],
                                      [("PR-7", "orchestrator"), ("PR-8", "reviewer"), (None, "unknown"),
                                       ("#42", "unknown"), ("#42", "unknown")])
                parent = next(row for row in rows if row["role"] == "orchestrator")
                self.assertEqual(parent["usage"]["usd"], {"provenance": "estimated", "value": 0.00384})
                missing = next(row["usage"] for row in rows if row["usage"]["output_tokens"].get("value") == 0)
                self.assertEqual(missing["input_tokens"], {"provenance": "unknown"})
                raw = self.ledger.read_text(encoding="utf-8")
                for private in ("PRIVATE-PATH", "request-shared", "msg-fallback", "session-b", "agent-a", str(config)):
                    self.assertNotIn(private, raw + out)
                archive = self.ledger.with_suffix(".jsonl.archive-0000000000000001")
                self.ledger.rename(archive)
                rc, out = self.run_cli("usage", *args, "--sessions", str(sessions))
                self.assertEqual(rc, 0, out)
                self.assertIn("8 already recorded", out)
                self.assertFalse(self.ledger.exists())
                archive.unlink()

    def test_bulk_directory_skips_oversized_files(self):
        claude = {"type": "assistant", "sessionId": "session-a", "requestId": "request-a", "timestamp": END,
                  "message": {"model": "engine-a", "usage": {"output_tokens": 2}}}
        codex = [{"type": "event_msg", "timestamp": END, "payload": {"type": kind, "turn_id": "turn-a"}}
                 for kind in ("task_started", "task_complete")]
        for source, rows in (("claude", [claude]), ("codex", codex)):
            with self.subTest(source=source):
                sessions = self.root / source
                sessions.mkdir()
                transcript = "".join(json.dumps(row) + "\n" for row in rows)
                limit = len(transcript.encode("utf-8"))
                self.configure(usage_source_bytes=limit)
                (sessions / "rollout-a.jsonl").write_text(transcript, encoding="utf-8")
                (sessions / "rollout-PRIVATE-OVERSIZE.jsonl").write_text(transcript + "\n", encoding="utf-8")
                args = ("--from", source, "--sessions", str(sessions))
                rc, out = self.run_cli("usage", *args)
                self.assertEqual(rc, 0, out)
                self.assertIn("1 recorded, 0 already recorded, 1 oversized file(s) skipped", out)
                self.assertIn("action: raise preferences.ledger.usage_source_bytes", out)
                self.assertNotIn("PRIVATE-OVERSIZE", out)
                (sessions / "rollout-bad.jsonl").write_text("{", encoding="utf-8")
                rc, out = self.run_cli("usage", *args)
                self.assertEqual(rc, 1, out)
                self.assertIn("1 incomplete file(s), 1 oversized file(s) skipped", out)
                self.assertTrue(out.splitlines()[-1].startswith("action: restore readable"), out)
                self.assertIn("raise preferences.ledger.usage_source_bytes", out)
                self.assertEqual(self.rows()[-1]["source"], source)

    def test_bulk_claude_partial_file_and_invalid_arguments(self):
        sessions = self.root / "projects"
        sessions.mkdir()
        transcript = sessions / "example.jsonl"
        a = {"type": "assistant", "sessionId": "session-a", "requestId": "request-a", "timestamp": END,
             "message": {"model": "engine-a", "usage": {"output_tokens": 2}}}
        b = {**a, "requestId": "request-b"}
        first = json.dumps(a) + "\n"
        transcript.write_text(first + '{"PRIVATE-PARTIAL"', encoding="utf-8")
        os.utime(transcript, (0, 0))
        args = ("--from", "claude", "--sessions", str(sessions))
        rc, out = self.run_cli("usage", *args)
        self.assertEqual(rc, 1, out)
        self.assertIn("1 recorded, 0 already recorded, 1 incomplete file(s)", out)
        self.assertIn("action: restore readable Claude session JSONL", out)
        self.assertNotIn("PRIVATE-PARTIAL", out + self.ledger.read_text(encoding="utf-8"))
        transcript.write_text(first + json.dumps(b) + "\n", encoding="utf-8")
        rc, out = self.run_cli("usage", *args)
        self.assertEqual(rc, 0, out)
        self.assertIn("1 recorded, 1 already recorded", out)
        for flag in (("--since", "2026-11-20"), ("--input", str(transcript)), ("--run-id", "request-a")):
            with self.subTest(flag=flag):
                rc, out = self.run_cli("usage", *args, *flag)
                self.assertEqual(rc, 1, out)
                self.assertTrue(out.startswith("action:"), out)
        self.assertEqual(len(self.rows()), 2)

    def test_bulk_t3_list_and_read_overlap(self):
        source = self.root / "t3.json"
        run = {"runId": "terminal-a", "status": "completed", "model": "requested-a",
               "executedModel": "engine-a", "startedAt": START, "completedAt": END,
               "usage": {"contextWindow": 900}}
        plans = self.root / "plans"
        plans.mkdir()
        (plans / "capture.md").write_text(
            "## Current state\n\n### Items\n"
            "| ID | Item | State | PR / issue | Needs owner | Threads | Thread harnesses |\n"
            "|---|---|---|---|---|---|---|\n"
            '| work | Capture | done | #24 | no | worker-a | {"worker-a":"t3"} |\n',
            encoding="utf-8",
        )
        source.write_text(json.dumps({"structuredContent": {"threads": [
            {"threadId": "worker-a", "recentRuns": [run, {"runId": "active", "status": "running"}]},
            {"threadId": "summary", "latestRunId": "summary-only", "status": "completed"},
        ]}}), encoding="utf-8")
        rc, out = self.run_cli("usage", "--from", "t3", "--input", str(source))
        self.assertEqual(rc, 0, out)
        entry, = self.rows()
        self.assertEqual((entry["role"], entry["ref"], entry["model"]), ("unknown", "#24", "engine-a"))
        self.assertEqual(entry["requested_model"], "requested-a")
        self.assertEqual(entry["usage"]["context_window"]["source"], "harness")

        source.write_text(json.dumps({"thread": {"threadId": "worker-a"}, "recentRuns": [run]}), encoding="utf-8")
        rc, out = self.capture("t3", "terminal-a", "--input", str(source))
        self.assertEqual(rc, 0, out)
        self.assertIn("already recorded", out)
        rc, out = self.run_cli("history", "--usage", "--ref", "#24", "--role", "unknown", "--by", "model")
        self.assertEqual(rc, 0, out)
        self.assertIn("engine-a: 1 run(s)", out)

    def test_mapping_preserves_exact_ids_on_incomplete_input_and_leaves_sidechains_native(self):
        sessions = self.root / "sessions"
        sessions.mkdir()
        plans = self.root / "plans"
        plans.mkdir()
        for i, role in enumerate(("orchestrator", "reviewer", "implementer")):
            (plans / f"plan-{i}.threads.json").write_text(json.dumps({
                "repo": "example", "threads": [
                    {"id": f"thread-{i}", "ref": f"PR-{i}", "state": "closed", "role": role, "harness": "t3"},
                ],
            }), encoding="utf-8")
        evidence = self.root / "thread.json"
        evidence.write_text(json.dumps({"threads": [
            {"threadId": "thread-0", "providerThreadId": "session-a"},
            {"threadId": "thread-1", "providerThreadId": "session-b"},
            {"threadId": "thread-2", "worktreePath": "/example/work", "model": "engine-a",
             "createdAt": START, "updatedAt": END},
        ]}), encoding="utf-8")

        def request(session, request_id, **extra):
            return dict(type="assistant", sessionId=session, requestId=request_id, timestamp=END, cwd="/example/work",
                        message={"model": "engine-a", "usage": {"output_tokens": 1}}, **extra)

        rows = [request("session-a", "request-a"),
                request("session-a", "request-side", agentId="session-b", isSidechain=True),
                request("session-c", "request-c")]
        (sessions / "transcript.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows) + "{\n",
                                                 encoding="utf-8")
        args = ("--from", "claude", "--sessions", str(sessions), "--map-from", "t3", str(evidence))
        rc, out = self.run_cli("usage", *args)
        self.assertEqual(rc, 1, out)
        self.assertIn("1 matched to plan threads, 2 unknown, 1 incomplete file(s)", out)
        self.assertIn('re-import into a fresh ledger with usage_ledger=$(mktemp)', out)
        self.assertEqual([(entry["role"], entry.get("ref")) for entry in self.rows()],
                         [("orchestrator", "PR-0"), ("unknown", None), ("unknown", None)])

        transcript = sessions / "transcript.jsonl"
        content = transcript.read_text(encoding="utf-8").removesuffix("{\n")
        transcript.write_text(content, encoding="utf-8")
        limit = max(transcript.stat().st_size, evidence.stat().st_size)
        self.configure(usage_source_bytes=limit)
        (sessions / "oversized.jsonl").write_text(" " * (limit + 1), encoding="utf-8")
        with patch.object(self, "ledger", self.root / "fresh.jsonl"):
            rc, out = self.run_cli("usage", *args)
        self.assertEqual(rc, 0, out)
        self.assertIn("1 matched to plan threads, 2 unknown, 1 oversized file(s) skipped", out)
        self.assertIn("action: raise preferences.ledger.usage_source_bytes and any lower repo Ledger limit", out)
        self.assertIn('--ledger "$usage_ledger"', out)

    def test_live_transcript_preserves_inference_and_corrupt_replay_keeps_ambiguity_evidence(self):
        sessions = self.root / "sessions"
        sessions.mkdir()
        (self.root / "plan.threads.json").write_text(json.dumps({
            "repo": "example", "threads": [
                {"id": "thread-a", "ref": "PR-1", "state": "closed", "role": "orchestrator", "harness": "t3"},
            ],
        }), encoding="utf-8")
        evidence = self.root / "thread.json"
        evidence.write_text(json.dumps({"threads": [
            {"threadId": "thread-a", "worktreePath": "/example/work", "model": "engine-a",
             "createdAt": START, "updatedAt": END},
        ]}), encoding="utf-8")
        clock = datetime.fromisoformat(NOW.replace("Z", "+00:00")).timestamp()

        def request(session, cwd):
            return json.dumps(dict(type="assistant", sessionId=session, requestId=session,
                                   timestamp=END, cwd=cwd,
                                   message={"model": "engine-a", "usage": {"output_tokens": 1}}))

        live = sessions / "live.jsonl"
        live.write_text(request("session-a", "/example/work") + '\n{"type":', encoding="utf-8")
        os.utime(live, (clock - 60, clock - 60))
        (sessions / "complete.jsonl").write_text(request("session-b", "/elsewhere"), encoding="utf-8")
        args = ("--from", "claude", "--sessions", str(sessions), "--plans-dir", str(self.root),
                "--map-from", "t3", str(evidence))
        rc, out = self.run_cli("usage", *args)
        self.assertEqual(rc, 0, out)
        self.assertIn("1 matched to plan threads, 1 unknown, 1 live file(s)", out)
        self.assertTrue(out.endswith("action: none\n"), out)
        self.assertEqual([row["role"] for row in self.rows()], ["unknown", "orchestrator"])

        broken = sessions / "broken.jsonl"
        broken.write_text(request("session-c", "/elsewhere") + "\n{\n" +
                          request("session-d", "/example/work") + "\n", encoding="utf-8")
        os.utime(broken, (clock - 60, clock - 60))
        with patch.object(self, "ledger", self.root / "corrupt.jsonl"):
            rc, out = self.run_cli("usage", *args)
            self.assertEqual(rc, 1, out)
            self.assertIn("0 matched to plan threads, 3 unknown", out)
            self.assertIn("1 incomplete file(s)", out)
            self.assertIn("--skip-incomplete", out.splitlines()[-1])
        command = out.splitlines()[-1].split(" && ", 1)[1]
        executable, script, *argv = shlex.split(command)
        self.assertEqual((executable, Path(script)), ("python3", ORCH))
        self.assertEqual(argv[-2:], ["--ledger", "$usage_ledger"])
        with patch.object(self, "ledger", self.root / "replay.jsonl"):
            replay = run_cli(ORCH, *argv[:-1], str(self.ledger), cwd=self.root, stdout=PIPE, stderr=PIPE, text=True)
            self.assertEqual(replay.returncode, 0, replay.stdout + replay.stderr)
            self.assertIn("0 matched to plan threads, 2 unknown", replay.stdout)
            self.assertIn("1 incomplete file(s) skipped", replay.stdout)
            self.assertIn("skipped files may hide ambiguous matches", replay.stdout)
            self.assertEqual([row["role"] for row in self.rows()], ["unknown", "unknown"])

        broken.write_text("{\n" + request("session-d", "/elsewhere") + "\n", encoding="utf-8")
        os.utime(broken, (clock - 60, clock - 60))
        with patch.object(self, "ledger", self.root / "unambiguous.jsonl"):
            rc, out = self.run_cli("usage", *args, "--skip-incomplete")
            self.assertEqual(rc, 0, out)
            self.assertIn("1 matched to plan threads, 1 unknown", out)
            owner = self.rows()[1]
            self.assertEqual(owner["thread_key"], sha256(b"thread-a").hexdigest())
            self.assertEqual(owner["repo"], "example")

        self.configure(usage_live_seconds=30)
        with patch.object(self, "ledger", self.root / "outside-window.jsonl"):
            rc, out = self.run_cli("usage", *args, "--skip-incomplete")
            self.assertEqual(rc, 0, out)
            self.assertIn("2 incomplete file(s) skipped", out)
            self.assertNotIn("live file(s)", out)

    def test_damaged_codex_rollout_supplies_ambiguity_but_no_usage(self):
        sessions = self.root / "sessions"
        sessions.mkdir()
        (self.root / "plan.threads.json").write_text(json.dumps({
            "repo": "example", "threads": [
                {"id": "thread-a", "ref": "PR-1", "state": "closed", "role": "orchestrator", "harness": "t3"},
            ],
        }), encoding="utf-8")
        evidence = self.root / "thread.json"
        evidence.write_text(json.dumps({"threads": [
            {"threadId": "thread-a", "worktreePath": "/example/work", "model": "engine-a",
             "createdAt": START, "updatedAt": END},
        ]}), encoding="utf-8")

        def rollout(session, cwd, damaged=False):
            def row(kind, **payload):
                return json.dumps({"type": kind, "timestamp": START, "payload": payload}) + "\n"

            return (row("session_meta", id=session, cwd=cwd) + ("{\n" if damaged else "")
                    + row("event_msg", type="thread_settings_applied",
                          thread_settings={"service_tier": "ultrafast"})
                    + row("event_msg", type="task_started", turn_id=session)
                    + row("turn_context", turn_id=session, model="engine-a")
                    + row("event_msg", type="task_complete", turn_id=session))

        (sessions / "rollout-usable.jsonl").write_text(rollout("session-a", "/example/work"), encoding="utf-8")
        broken = sessions / "rollout-damaged.jsonl"
        broken.write_text(rollout("session-b", "/example/work", damaged=True), encoding="utf-8")
        args = ("usage", "--from", "codex", "--sessions", str(sessions), "--plans-dir", str(self.root),
                "--map-from", "t3", str(evidence), "--skip-incomplete")
        rc, out = self.run_cli(*args)
        self.assertEqual(rc, 0, out)
        self.assertIn("1 recorded, 0 already recorded, 0 matched to plan threads, 1 unknown", out)
        self.assertEqual([(row["role"], row["service_tier"]) for row in self.rows()], [("unknown", "ultrafast")])

        broken.write_text(rollout("session-b", "/elsewhere", damaged=True), encoding="utf-8")
        with patch.object(self, "ledger", self.root / "unambiguous-codex.jsonl"):
            rc, out = self.run_cli(*args)
            self.assertEqual(rc, 0, out)
            self.assertIn("1 recorded, 0 already recorded, 1 matched to plan threads, 0 unknown", out)
            self.assertEqual([row["role"] for row in self.rows()], ["orchestrator"])

    def test_bulk_capacity_and_partial_rollout_retry(self):
        sessions = self.root / "sessions"
        sessions.mkdir()
        args = ("--from", "codex", "--sessions", str(sessions))
        event = lambda kind, run: json.dumps({"type": "event_msg", "payload": {"type": kind, "turn_id": run}}) + "\n"
        a = event("task_started", "a") + event("turn_aborted", "a")
        b = event("task_started", "b") + event("task_complete", "b")
        path = sessions / "rollout-partial.jsonl"
        path.write_text(a + '{"type":', encoding="utf-8")
        clock = datetime.fromisoformat(NOW.replace("Z", "+00:00")).timestamp()
        os.utime(path, (clock - 1, clock - 1))
        with patch.object(self, "ledger", self.root / "live-codex.jsonl"):
            rc, out = self.run_cli("usage", *args)
            self.assertEqual(rc, 0, out)
            self.assertIn("1 recorded, 0 already recorded, 1 live file(s)", out)
            self.assertTrue(out.endswith("action: none\n"), out)
        os.utime(path, (0, 0))
        self.configure(usage_max_rows=1)
        rc, out = self.run_cli("usage", *args)
        self.assertEqual(rc, 1, out)
        self.assertIn("1 recorded", out)
        self.assertIn("1 incomplete file", out)
        path.write_text(a + b, encoding="utf-8")
        rc, out = self.run_cli("usage", *args)
        self.assertEqual(rc, 1, out)
        self.assertIn("1 already recorded", out)
        self.assertIn("usage row limit reached", out)
        self.configure(usage_max_rows=2)
        rc, out = self.run_cli("usage", *args)
        self.assertEqual(rc, 0, out)
        self.assertEqual(len(self.rows()), 2)

    def test_explicit_attribution_and_refresh_source_error(self):
        rc, out = self.capture("manual", "after", "--refresh-from", "typo:before")
        self.assertEqual(rc, 1, out)
        self.assertIn("--refresh-from source must be codex, manual, or t3", out)
        for missing in ("codex", "codex:", ""):
            with self.subTest(missing=missing):
                rc, out = self.capture("manual", "after", "--refresh-from", missing)
                self.assertEqual(rc, 1, out)
                self.assertIn("--refresh-from SOURCE:ID", out)
        rc, out = self.capture("manual", "before", "--ref", "PR-3", "--model", "engine-a")
        self.assertEqual(rc, 0, out)
        entry, = self.rows()
        self.assertEqual((entry["ref"], entry["model"]), ("PR-3", "engine-a"))

    def test_project_can_restrict_user_opt_in(self):
        policy = self.root / "AGENTS.md"
        policy.write_text('## Orchestration\n- Ledger: {"usage_enabled": true}\n', encoding="utf-8")
        self.configure(usage_enabled=False)
        rc, out = self.capture("manual", "turn-a")
        self.assertEqual(rc, 0, out)
        self.assertIn("disabled", out)
        self.assertFalse(self.ledger.exists())

        policy.write_text('## Orchestration\n- Ledger: {"usage_enabled": false}\n', encoding="utf-8")
        self.configure()
        rc, out = self.capture("manual", "turn-a")
        self.assertEqual(rc, 0, out)
        self.assertIn("repo Ledger policy", out)
        self.assertFalse(self.ledger.exists())

        policy.write_text('## Orchestration\n- Ledger: {"usage_max_rows": 1}\n', encoding="utf-8")
        self.assertEqual(self.capture("manual", "turn-a")[0], 0)
        self.assertEqual(self.capture("manual", "turn-b")[0], 1)
        self.assertEqual(len(self.rows()), 1)

    def test_bounds_and_duplicate_across_archives(self):
        self.configure(usage_max_rows=1, usage_source_bytes=8)
        path = self.root / "oversize.json"
        path.write_text('{"recentRuns":[]}', encoding="utf-8")
        rc, out = self.capture("t3", "turn-a", "--input", str(path))
        self.assertEqual(rc, 1, out)
        self.assertIn("usage_source_bytes", out)
        self.assertNotIn(str(path), out)
        self.assertFalse(self.ledger.exists())
        self.assertEqual(self.capture("manual", "turn-a")[0], 0)
        self.ledger.rename(str(self.ledger) + ".archive-0000000000000001")
        self.assertEqual(self.capture("manual", "turn-a")[0], 0)
        rc, out = self.capture("manual", "turn-b")
        self.assertEqual(rc, 1, out)
        self.assertIn("usage_max_rows", out)
        self.assertFalse(self.ledger.exists())
