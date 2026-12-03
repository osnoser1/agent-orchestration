import json
from pathlib import Path
import tempfile
import unittest
from subprocess import PIPE

from tests._isolation import isolate_module as setUpModule, run_cli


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
        self.assertEqual(usage["context_window"], {"value": 1000, "provenance": "observed", "source": "catalog"})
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
        missing = self.rows()[1]["usage"]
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
        self.assertIn("missed notice 1/1", out)
        self.assertIn("unknown context", out)
        before = self.ledger.read_bytes()
        rc, hidden = self.run_cli("history", "--role", "orchestrator", "--context", "--hide-amounts")
        self.assertEqual(rc, 0, hidden)
        self.assertNotIn("0.032", hidden)
        self.assertNotIn("200 -> 350", hidden)
        self.assertEqual(self.ledger.read_bytes(), before)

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
