import json
import unittest

from tests._isolation import isolate_module
from tests.test_gate_telemetry import END, GateTelemetryFixture

setUpModule = isolate_module

OFFERS = "codex:gpt-6-2-sol,claudeAgent:claude-opus-5-5"
HARD = ("--complexity", "hard", "--risk", "high")
RESET = "2026-11-20T22:00:00Z"
WAKEUP = "2026-11-20T22:02:00Z"


class TestDeferTelemetry(GateTelemetryFixture, unittest.TestCase):
    def configure(self, *exhausted, **preferences):
        providers = [
            {"id": provider, "status": "exhausted", "exhausted_until": RESET}
            if provider in exhausted else {"id": provider, "status": "ok"}
            for provider in ("codex", "claudeAgent", "local")
        ]
        self.assets.write_text(
            "version: 1\n"
            f"preferences: {json.dumps({'ledger': {'usage_enabled': False}, **preferences})}\n"
            "providers:\n" + "".join(f"  - {json.dumps(provider)}\n" for provider in providers)
        )

    def test_capped_pool_is_not_replaced_by_a_provisional_pick(self):
        self.configure("codex", below_tier="proceed")
        out = self.cli("defer", "--ref", "PR-73", "--complexity", "hard", "--risk", "medium",
                       "--available", f"{OFFERS},local:claude-haiku-5-5", "--pool-busy", "claudeAgent=2")

        self.assertIn("action: queue PR-73 for the next batch", out)
        self.assertEqual(self.gate_reasons("defer-work"), ["pool-cap"])

    def test_owner_hold_reports_scalar_providers_shape_error(self):
        for scalar in ("5", "true"):
            with self.subTest(scalar=scalar):
                self.assets.write_text(f"providers: {scalar}\n")
                out = self.cli("defer", "--ref", "PR-1", "--user-hold", "--needs", "provider:codex/T3", rc=1)
                self.assertIn("providers: expected a list of mappings", out)
                self.assertEqual(self.assets.read_text(), f"providers: {scalar}\n")

    def test_quota_hold_with_capped_pools_resolves_the_defer_hold_as_changed(self):
        self.configure()
        command = ("defer", "--ref", "PR-8", "--available", OFFERS, *HARD)
        self.cli(*command, rc=5)
        self.configure("codex", "claudeAgent", below_tier="wait")
        self.assertIn("hold until", self.cli(*command, "--pool-busy", "codex=2", now=END))

        self.assertEqual(self.gate_reasons("defer"), ["usable-selection", "resolved-changed"])
        self.assertEqual(self.gate_reasons("defer-work"), ["hold"])

    def test_owner_hold_resolves_the_defer_hold_as_override(self):
        self.configure()
        self.cli("defer", "--ref", "PR-1", "--available", OFFERS, *HARD, rc=5)
        self.cli("defer", "--ref", "PR-1", "--user-hold", "--needs", "T2", now=END)

        self.assertEqual(self.gate_reasons("defer"), ["usable-selection", "resolved-override"])

    def test_quota_hold_resolves_the_defer_hold_as_changed(self):
        self.configure()
        command = ("defer", "--ref", "PR-6", "--available", OFFERS, *HARD)
        self.cli(*command, rc=5)
        self.configure("codex", "claudeAgent", below_tier="wait")
        self.assertIn("hold until", self.cli(*command, now=END))

        self.assertEqual(self.gate_reasons("defer"), ["usable-selection", "resolved-changed"])
        self.assertEqual(self.gate_reasons("defer-work"), ["hold"])

    def test_pool_cap_resolves_the_defer_hold_as_changed(self):
        self.configure()
        command = ("defer", "--ref", "PR-7", "--available", OFFERS, *HARD)
        self.cli(*command, rc=5)
        self.assertIn("queue PR-7 for the next batch",
                      self.cli(*command, "--pool-busy", "codex=2,claudeAgent=2", now=END))

        self.assertEqual(self.gate_reasons("defer"), ["usable-selection", "resolved-changed"])
        self.assertEqual(self.gate_reasons("defer-work"), ["pool-cap"])

    def test_retry_at_the_deadline_resolves_the_work_hold_as_changed(self):
        self.configure("codex", "claudeAgent", below_tier="wait")
        command = ("defer", "--ref", "PR-2", "--available", OFFERS, *HARD)
        self.assertIn("hold until", self.cli(*command))
        self.cli(*command, now=WAKEUP, rc=5)

        self.assertEqual(self.gate_reasons("defer-work"), ["hold", "resolved-changed"])

    def test_preferred_model_hold_clears_with_its_followup(self):
        self.configure("claudeAgent", ui_fallback="defer")
        out = self.cli("defer", "--ref", "PR-3", "--available", OFFERS,
                       "--complexity", "standard", "--risk", "medium", "--ui")
        self.assertIn("follow-up recorded", out)
        self.cli("followups", "--done", "PR-3", now=END)

        self.assertEqual(self.gate_reasons("defer-work"), ["preferred-model", "resolved-followups-done"])

    def test_pool_cap_is_part_of_the_gate_inputs(self):
        self.configure()
        command = ("defer", "--ref", "PR-4", "--available", OFFERS, *HARD, "--pool-busy", "codex=2,claudeAgent=2")
        self.assertIn("queue PR-4 for the next batch", self.cli(*command))
        self.cli(*command, "--pool-cap", "3", now=END, rc=5)

        self.assertEqual(self.gate_reasons("defer-work"), ["pool-cap", "resolved-changed"])

    def test_repeated_busy_entries_report_the_highest_count(self):
        self.configure()
        out = self.cli("defer", "--ref", "PR-5", "--available", "codex:gpt-6-2-sol", "--complexity",
                       "standard", "--risk", "medium", "--pool-busy", "codex=5,codex=2")

        self.assertIn("pool codex at cap 5/2", out)

    def test_stage_refusal_keeps_the_independent_items_reminder(self):
        self.configure("claudeAgent")
        (self.root / "plan.md").write_text(
            "# Plan\n\n## Current state\n\n- Owner thread: example-owner\n"
            "| ID | Item | State | Needs owner |\n| --- | --- | --- | --- |\n"
            "| one | First | pending | no |\n| two | Second | pending | no |\n"
        )
        out = self.cli("defer", "--ref", "one", "--available", OFFERS, *HARD, "--plan", "plan.md", rc=5)

        self.assertIn("evaluate the listed independent items", out.splitlines()[-1])
