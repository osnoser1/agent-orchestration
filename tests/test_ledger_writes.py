"""CLI coverage for failure previews and ledger writes with a replay clock."""

import json
import os
from pathlib import Path
import tempfile
import unittest

from tests._isolation import isolate_module, run_cli

setUpModule = isolate_module


ROOT = Path(__file__).resolve().parents[1]
ORCH = ROOT / "skills/agent-orchestration/scripts/orch.py"
NOW = ("--now", "2026-11-20T21:00:00Z")
SKIP_NOTE = ("note: ledger write skipped with --now and no explicit ledger location; "
             "to record it, rerun with --ledger <ledger.jsonl>")
FAILURE = ("failure", "AssertionError: expected 3 got 4", "--ref", "X")


class TestLedgerWrites(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.scratch = Path(scratch.name)
        self.assets = self.scratch / "assets.yaml"
        self.ledger = self.scratch / "ledger.jsonl"

    def cli(self, *args, assets=""):
        env = dict(os.environ, HOME=str(self.scratch), AGENT_ORCHESTRATION_ASSETS=str(assets))
        result = run_cli(ORCH, *args, cwd=ROOT, env=env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout

    def test_help_lists_failure_dry_run(self):
        failure_usage = next(line for line in self.cli("--help").splitlines() if "orch.py failure " in line)
        self.assertIn("[--dry-run]", failure_usage)

    def test_policy_instructs_implementers_and_reviewers_to_isolate_probes(self):
        policy = self.cli("policy", "--check", "--full", assets=self.assets)
        for role in ("Implement", "Review"):
            line = next(line for line in policy.splitlines() if line.startswith(f"{role}:"))
            self.assertIn("AGENT_ORCHESTRATION_ASSETS", line)
            self.assertIn("temporary directory", line)

    def test_failure_dry_run_matches_real_call_without_creating_files(self):
        refusal = ("failure", "stop_reason: refusal", "--provider", "claudeAgent", "--ref", "Y")
        for args, category in ((FAILURE, "unknown"), (refusal, "refusal")):
            with self.subTest(category=category):
                before = set(self.scratch.iterdir())
                preview = self.cli(*args, "--dry-run", assets=self.assets)
                self.assertEqual(set(self.scratch.iterdir()), before)
                actual = self.cli(*args, assets=self.assets)
                self.assertEqual(actual, preview)
                row = json.loads(self.ledger.read_text(encoding="utf-8").splitlines()[-1])
                self.assertEqual((row["event"], row["category"]), ("friction", category))

    def test_replay_without_explicit_location_skips_each_write(self):
        report = ("report", "--event", "event-1", "--kind", "ack")
        friction = ("log", "--event", "friction", "--ref", "X", "--note", "Retry recovered",
                    "--category", "unknown", "--severity", "P3")
        for args, event, decision in (
            (FAILURE, "friction", "action: retry once"),
            (report, "report", "action: none"),
            (friction, "friction", "ok: skipped friction write"),
        ):
            with self.subTest(command=args):
                before = set(self.scratch.iterdir())
                preview = self.cli(*args, *NOW)
                self.assertEqual([line for line in preview.splitlines() if line.startswith("note:")], [SKIP_NOTE])
                self.assertEqual(preview.splitlines()[-1], decision)
                self.assertEqual(set(self.scratch.iterdir()), before)
                actual = self.cli(*args, *NOW, "--ledger", str(self.ledger))
                self.assertNotIn(SKIP_NOTE, actual)
                row = json.loads(self.ledger.read_text(encoding="utf-8").splitlines()[-1])
                self.assertEqual(row["event"], event)
