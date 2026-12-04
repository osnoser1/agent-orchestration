"""Exercise guarded worker dispatch and resume through select and log."""

import json
from pathlib import Path
import tempfile
import unittest

from tests._isolation import isolate_module as setUpModule, run_cli

ROOT = Path(__file__).resolve().parents[1]
ORCH = ROOT / "skills/agent-orchestration/scripts/orch.py"
CATALOG = ROOT / "tests/fixtures/behaviour/inputs/catalog.yaml"
FIXTURES = ROOT / "tests/fixtures/conformance"
NOW = "2026-11-20T21:00:00Z"
EXPIRY = "2026-11-20T22:00:00Z"
SETTINGS = {"instance": "pool-a", "model": "engine-a", "effort": "high", "tier": "default"}


class DispatchSettings(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.assets = self.directory / "assets.yaml"
        self.catalog = self.directory / "catalog.yaml"
        self.catalog.write_text(CATALOG.read_text().replace(
            "version: 1\n", "version: 1\nquirks: {pool-a: {t3_tier_option: speed}}\n",
        ))
        self.ledger = self.directory / "ledger.jsonl"
        self.receipt = self.directory / "receipt.json"
        self.evidence = self.directory / "evidence.json"
        self.assets.write_text("providers: [{id: pool-a}]\n")

    def cli(self, *argv, now=NOW, want=0):
        result = run_cli(ORCH, "--harness", "example", *argv, "--assets", self.assets,
                         "--now", now, cwd=self.directory, capture_output=True, text=True)
        self.assertEqual(result.returncode, want, result.stdout + result.stderr)
        return result.stdout.splitlines()[-1]

    def select(self, *flags, operation="dispatch", **kwargs):
        return self.cli("select", "--ref", "item-a", "--available", "pool-a:engine-a",
                        "--complexity", "standard", "--risk", "low", "--catalog", self.catalog,
                        "--ledger", self.ledger, "--receipt", self.receipt, "--operation", operation, *flags, **kwargs)

    def preflight(self, evidence, **kwargs):
        self.evidence.write_text(json.dumps(evidence))
        return self.select("--before-dispatch", self.evidence, **kwargs)

    def log(self, evidence, **kwargs):
        self.evidence.write_text(json.dumps(evidence))
        return self.cli("log", "--receipt", self.receipt, "--read-back", self.evidence, **kwargs)

    def rows(self):
        return [json.loads(line) for line in self.ledger.read_text().splitlines()]

    def test_observed_executed_model_wins_and_reconfiguration_is_required(self):
        fixture = json.loads((FIXTURES / "t3.json").read_text())
        self.assertIn("--before-dispatch", self.select())
        self.assertIn("dispatch pool-a", self.preflight({"settings": SETTINGS}))
        self.assertIn("reconfigure", self.log({"settings": fixture["effective"]}, want=3))
        self.assertIn("reconfigure", self.preflight({"settings": SETTINGS}, want=3))
        self.assertIn("reconfigure", self.log({"settings": {}}, want=3))
        self.assertIn("continue", self.log({"settings": SETTINGS}))
        rows = self.rows()
        self.assertEqual([row["dispatch"]["observed"]["model"] for row in rows], ["engine-b", None, "engine-a"])
        self.assertEqual(len({row["dispatch"]["id"] for row in rows}), 1)
        self.assertIn("continue", self.log({"settings": SETTINGS}))
        self.assertEqual(len(self.rows()), 3)

    def test_fast_tier_alias_and_inheritance(self):
        self.assets.write_text(
            "providers: [{id: pool-a, service_tier: fast, effort_key: workLevel}]\n"
        )
        self.select()
        parent = {"instance": "pool-a", "model": "Engine A",
                  "options": {"workLevel": "HIGH", "speed": "priority"}}
        evidence = {"settings": {}, "inherit": list(SETTINGS), "parent": {"settings": parent, "verified": False}}
        self.assertIn("establish", self.preflight(evidence, want=3))
        evidence["parent"]["verified"] = True
        self.assertIn("service_tier=fast", self.preflight(evidence))
        self.assertIn("continue", self.log(evidence))
        self.assertEqual(self.rows()[0]["dispatch"]["observed"], {**SETTINGS, "tier": "fast"})

    def test_expiry_rechecked_on_dispatch_and_resume(self):
        self.assets.write_text(
            "providers: [{id: pool-a, service_tier: fast-when-approved}]\n"
            f'preferences: {{approved_fast: [{{target: pool-a, until: "{EXPIRY}"}}]}}\n'
        )
        for operation in ("dispatch", "resume"):
            with self.subTest(operation=operation):
                self.receipt = self.directory / f"{operation}.json"
                self.select(operation=operation)
                evidence = {"settings": {**SETTINGS, "tier": "fast"}}
                self.assertIn(operation, self.preflight(evidence, operation=operation))
                self.assertIn("rerun select", self.preflight(evidence, operation=operation, now=EXPIRY, want=3))

    def test_metered_spend_denied_before_resume(self):
        self.select(operation="resume")
        self.assets.write_text("providers: [{id: pool-a, pay_per_use: true}]\n")
        action = self.preflight({"settings": SETTINGS}, operation="resume", want=3)
        self.assertIn("pay-per-use", action)

    def test_ordinary_unknowns_are_recorded(self):
        self.select()
        self.preflight({"settings": SETTINGS})
        self.assertIn("unsupported", self.log({"settings": {}}))
        self.assertEqual(self.rows()[0]["dispatch"]["observed"], dict.fromkeys(SETTINGS))

    def test_receipt_rejects_action_changes_and_unchecked_read_back(self):
        self.select()
        self.assertIn("preflight", self.log({"settings": SETTINGS}, want=3))
        self.assertIn("receipt", self.preflight({"settings": SETTINGS}, operation="resume", want=3))
        self.assertFalse(self.ledger.exists())


    def test_codex_rollout_exact_match(self):
        fixture = json.loads((FIXTURES / "codex.json").read_text())
        self.select()
        self.preflight({"settings": SETTINGS})
        capture = {**fixture["effective"]["payload"], "instance": fixture["provider"], "service_tier": "standard"}
        self.assertEqual(self.log({"settings": capture}), "action: continue")
        self.assertEqual(self.rows()[0]["dispatch"]["observed"], SETTINGS)

    def test_emergency_grant_rechecked_between_selection_and_dispatch(self):
        self.catalog.write_text(self.catalog.read_text().replace("cost: normal", "cost: emergency", 1))
        self.assets.write_text(
            f'preferences: {{approved_emergency: [{{target: "pool-a:*", until: "{EXPIRY}"}}]}}\n'
        )
        self.select()
        self.assertIn("dispatch", self.preflight({"settings": SETTINGS}))
        self.assertIn("ask", self.preflight({"settings": SETTINGS}, now=EXPIRY, want=3))

    def test_read_back_of_unexpected_fast_tier_requires_correction(self):
        self.select()
        self.assertIn("tier", self.preflight({"settings": {**SETTINGS, "tier": "priority"}}, want=3))
        self.preflight({"settings": SETTINGS})
        action = self.log({"settings": {**SETTINGS, "options": {"fastMode": True}, "tier": None}}, want=3)
        self.assertIn("reconfigure the worker (tier)", action)
        self.assertEqual(self.rows()[0]["dispatch"]["observed"]["tier"], "fast")
