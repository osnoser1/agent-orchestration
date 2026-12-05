import argparse
import json
from pathlib import Path
import tempfile
import unittest

from tests._isolation import isolate_module as setUpModule, run_cli
from tests.test_orch import orch


ORCH = Path(__file__).resolve().parents[1] / "skills/agent-orchestration/scripts/orch.py"
START = "2026-11-20T21:00:00Z"
END = "2026-11-20T21:10:00Z"


class GateTelemetryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.assets = self.root / "assets.yaml"
        self.ledger = self.root / "ledger.jsonl"
        (self.root / "AGENTS.md").write_text(
            "## Orchestration\n- Repo-name: example\n- Prod: prod.example\n")

    def cli(self, *args, now=START, rc=0):
        result = run_cli(ORCH, *args, "--assets", self.assets, "--now", now, cwd=self.root,
                         capture_output=True, text=True)
        self.assertEqual(result.returncode, rc, result.stdout + result.stderr)
        self.assertRegex(result.stdout.splitlines()[-1], r"^(action|ok|error): ")
        return result.stdout

    def test_manual_and_auto_resolutions_and_retro_threshold(self):
        land = ("land-check", "--ref", "PR-42", "--risk", "high",
                "--available", "codex:gpt-6.2-sol")
        self.assets.write_text("preferences: {ledger: {usage_enabled: false}}\n"
                               "followups:\n  - {ref: current-task, kind: preferred-review, needs: T1}\n")
        self.cli(*land, rc=3)
        self.cli("followups", "--done", "current-task", now=END)
        self.cli(*land, now=END)

        prod = ("prod-check", "--target", "prod.example")
        self.cli(*prod, rc=3)
        self.cli(*prod, "--landed", now=END)

        report = self.cli("history", "--gates")
        self.assertIn("land-check: holds 1, auto-resolved 0, manually cleared 1, open 0, median wait 600s", report)
        self.assertIn("prod-check: holds 1, auto-resolved 1, manually cleared 0, open 0, median wait 600s", report)
        self.assertNotIn("land-check:", self.cli("history", "--gates", "--since", END))
        self.assertIn("land-check:", self.cli("history", "--gates", "--repo", "example", "--ref", "PR-42"))
        self.assertNotIn("land-check:", self.cli("history", "--gates", "--repo", "other"))
        self.assertIn("ISO timestamp", self.cli("history", "--gates", "--since", "2026-11-20", rc=1))
        retro = self.cli("retro-check", "--repo", "example", now=END)
        self.assertIn("gate friction: land-check manual clears 1/1 (100% > 30%)", retro)
        self.assets.write_text("preferences: {retro: {gate_manual_clear_ratio: 1}}\n")
        self.assertNotIn("gate friction:", self.cli("retro-check", "--repo", "example", now=END))

    def test_only_gate_codes_and_safe_item_refs_go_in_the_ledger(self):
        ref = "prompt: PRIVATE SOURCE sk-proj-secret_value_goes_here"
        self.cli("land-check", "--ref", ref, "--risk", "low", "--repo", self.root / "missing", rc=3)
        rows = [json.loads(line) for line in self.ledger.read_text().splitlines()]
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(set(row), {"event", "gate", "ref", "reason", "ts"})
        self.assertEqual((row["event"], row["gate"], row["reason"]), ("gate", "land-check", "checkout-unreadable"))
        self.assertNotIn("PRIVATE", json.dumps(row))
        self.assertNotIn("secret", json.dumps(row))

    def test_unchanged_inputs_are_a_separate_manual_signal(self):
        args = argparse.Namespace(assets=str(self.assets))
        inputs = {"head": "unchanged", "evidence": ["PRIVATE INPUT"]}
        gate = orch._Gate(args, "land-check", "PR-17", repo="example", now=orch.get_now(START))
        gate.inputs = inputs
        gate.hold("review-required")
        retry = orch._Gate(args, "land-check", "PR-17", repo="example", now=orch.get_now(END))
        retry.inputs = dict(inputs)
        retry.passed()
        self.assertIn("manually cleared 1 (1 unchanged-input), open 0, median wait 600s",
                      self.cli("history", "--gates"))
        self.assertNotIn("PRIVATE INPUT", self.ledger.read_text())
        self.assertNotIn("PRIVATE INPUT", self.ledger.with_suffix(".jsonl.gates.json").read_text())

    def test_followups_match_all_blockers_and_use_the_selected_ledger(self):
        alternate = self.root / "project-ledger.jsonl"
        self.assets.write_text("followups:\n"
                               "  - {ref: PR-42, kind: preferred-review, needs: T1}\n"
                               "  - {ref: current-task, kind: preferred-review, needs: T1}\n"
                               "  - {ref: PR-99, kind: preferred-review, needs: T1}\n")
        hold = self.cli("land-check", "--ref", "PR-42", "--risk", "high",
                        "--available", "codex:gpt-6.2-sol", "--ledger", alternate, rc=3)
        self.assertIn("--ledger", hold.splitlines()[-1])
        for ref in ("PR-99", "PR-42"):
            self.cli("followups", "--done", ref, "--ledger", alternate, now=END)
            self.assertIn("manually cleared 0, open 1", self.cli("history", "--gates", "--ledger", alternate))
        self.cli("followups", "--done", "current-task", "--ledger", alternate, now=END)
        self.assertIn("manually cleared 1, open 0", self.cli("history", "--gates", "--ledger", alternate))
        self.assertFalse(self.ledger.exists())

    def test_explicit_override_resolves_the_matching_production_hold(self):
        args = ("prod-check", "--target", "prod.example")
        self.cli(*args, rc=3)
        self.cli(*args, "--plan-exception", now=END)
        self.assertIn("manually cleared 1, open 0", self.cli("history", "--gates"))
        self.assertIn('"reason":"resolved-exception"', self.ledger.read_text())

    def test_repo_override_changes_the_retro_ratio(self):
        args = ("prod-check", "--target", "prod.example")
        self.cli(*args, rc=3)
        self.cli(*args, "--plan-exception", now=END)
        with (self.root / "AGENTS.md").open("a") as policy:
            policy.write('- Retro: {"gate_manual_clear_ratio": 1}\n')
        self.assertNotIn("gate friction:", self.cli("retro-check", "--repo", "example", now=END))
