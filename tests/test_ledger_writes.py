"""CLI coverage for failure previews and ledger writes with a replay clock."""

import json
import os
from datetime import datetime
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
FAILURE = ("failure", "AssertionError: expected 3 got 4", "--ref", "X", "--role", "implementer")
SELECT = ("log", "--event", "select", "--ref", "X", "--complexity", "standard",
          "--risk", "low", "--provider", "claudeAgent", "--model", "sonnet", "--effort", "medium")
RETRO = ("log", "--event", "retro", "--repo", "demo/app")


class TestLedgerWrites(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.scratch = Path(scratch.name)
        self.assets = self.scratch / "assets.yaml"
        self.ledger = self.scratch / "ledger.jsonl"
        self.default_ledger = self.scratch / ".config/agent-orchestration/ledger.jsonl"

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
        refusal = ("failure", "stop_reason: refusal", "--provider", "claudeAgent", "--ref", "Y", "--role", "reviewer")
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
            (friction, "friction", "ok: skipped friction write with --now and no explicit ledger location; "
             "to record it, rerun with --ledger <ledger.jsonl>"),
        ):
            with self.subTest(command=args):
                before = set(self.scratch.iterdir())
                preview = self.cli(*args, *NOW)
                expected_notes = [] if args == friction else [SKIP_NOTE]
                self.assertEqual([line for line in preview.splitlines() if line.startswith("note:")], expected_notes)
                self.assertEqual(preview.splitlines()[-1], decision)
                self.assertEqual(set(self.scratch.iterdir()), before)
                actual = self.cli(*args, *NOW, "--ledger", str(self.ledger))
                self.assertNotIn(SKIP_NOTE, actual)
                row = json.loads(self.ledger.read_text(encoding="utf-8").splitlines()[-1])
                self.assertEqual(row["event"], event)

    def test_failure_dry_run_repeats_next_refusal_with_history(self):
        refusal = ("failure", "stop_reason: refusal", "--provider", "claudeAgent", "--ref", "X", "--role", "implementer", "--full")
        next_attempt = (*refusal, "--run-id", "next", "--dry-run", *NOW)
        self.cli(*refusal, "--run-id", "first", *NOW, "--ledger", str(self.default_ledger))
        before = self.default_ledger.read_bytes()
        preview = self.cli(*next_attempt)
        self.assertIn("earlier refusals on this instance: 1/", preview)

        # A successful completion at the replay clock would reset the refusal history if recorded.
        self.cli("log", "--event", "complete", "--ref", "X", "--role", "implementer", "--outcome", "ok", *NOW)
        self.assertEqual(self.cli(*next_attempt), preview)
        self.assertEqual(self.default_ledger.read_bytes(), before)

    def test_replay_report_keeps_stale_plan_hint_until_written(self):
        plan = self.scratch / "plan.md"
        plan.write_text("# Sample plan\n\n## Current state\n", encoding="utf-8")
        stamp = datetime.fromisoformat("2026-11-18T20:00:00+00:00").timestamp()
        os.utime(plan, (stamp, stamp))
        report = ("report", "--kind", "update", "--plan", str(plan), "--event", "plan-update", *NOW)
        self.cli("report", "--kind", "ack", "--event", "earlier", *NOW, "--ledger", str(self.default_ledger))
        before = self.default_ledger.read_bytes()
        preview = self.cli(*report)
        self.assertIn(SKIP_NOTE, preview)
        self.assertIn("record the current state", preview)

        self.cli(*SELECT, *NOW)
        self.assertEqual(self.cli(*report), preview)
        self.assertEqual(self.default_ledger.read_bytes(), before)

        actual = self.cli(*report, "--ledger", str(self.default_ledger))
        self.assertEqual(actual, preview.removeprefix(SKIP_NOTE + "\n"))
        self.assertEqual(self.cli(*report, "--ledger", str(self.default_ledger)), "action: none\n")

    def test_replay_retro_checks_claims_without_writing(self):
        start = (*RETRO, "--phase", "start", *NOW)
        preview = self.cli(*start)
        self.assertIn(SKIP_NOTE, preview)
        self.assertNotIn("--claim", preview)
        self.assertFalse(self.default_ledger.parent.exists())

        explicit = ("--ledger", str(self.default_ledger))
        claim = self.cli(*start, *explicit).split("--claim ")[-1].strip()
        before = self.default_ledger.read_bytes()
        self.assertIn("retro already running", self.cli(*start))
        self.assertIn("retro claim already closed or replaced", self.cli(*RETRO, "--claim", "other", *NOW))
        finish = (*RETRO, "--claim", claim, *NOW)
        self.assertIn(SKIP_NOTE, self.cli(*finish))
        self.assertEqual(self.default_ledger.read_bytes(), before)
        self.assertIn("ok: logged retro", self.cli(*finish, *explicit))
