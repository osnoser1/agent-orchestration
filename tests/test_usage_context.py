"""Context and outcome aggregation for recorded usage."""

from hashlib import sha256
import json
import shlex
from pathlib import Path
import unittest
from subprocess import PIPE
from unittest.mock import patch

from tests._isolation import isolate_module, run_cli
from tests._usage_fixture import UsageTestsFixture, END, NOW, ORCH, START

setUpModule = isolate_module


class UsageTests(UsageTestsFixture, unittest.TestCase):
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
