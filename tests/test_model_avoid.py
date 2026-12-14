import tempfile
import unittest
from pathlib import Path

from tests._isolation import isolate_module, run_cli
from tests._orch_test_support import ORCH

setUpModule = isolate_module
INPUTS = Path(__file__).parent / "fixtures" / "behaviour" / "inputs"
NOW = "2026-11-20T21:00:00Z"


class ModelAvoidTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.assets = self.root / "assets.yaml"
        self.assets.write_text((INPUTS / "model-avoid.yaml").read_text())

    def cli(self, *args):
        result = run_cli(
            ORCH, *args, "--assets", str(self.assets), "--catalog", str(INPUTS / "catalog.yaml"),
            "--now", NOW, text=True, capture_output=True,
        )
        return result.returncode, result.stdout + result.stderr

    def test_selection_filters_model_on_every_provider_and_keeps_shared_pool(self):
        args = ("select", "--complexity", "hard", "--risk", "medium", "--available")
        denied = "pool-a:engine-b,pool-b:vendor/ENGINE_B"
        rc, out = self.cli(*args, denied)
        self.assertNotIn("action: dispatch", out)
        rc, out = self.cli(*args, denied + ",pool-a:engine-a")
        self.assertEqual(rc, 0, out)
        self.assertIn("action: dispatch pool-a/engine-a", out)

    def test_exhaust_excludes_avoided_fallback_and_retains_usable_sibling(self):
        args = ("exhaust", "pool-b", "quota reached resets in 2 hours", "--group", "shared", "--complexity", "hard", "--risk", "medium")
        for available, expected_rc, expected in (
            ("pool-a:engine-b", 3, "action: no usable model"),
            ("pool-a:engine-b,pool-a:engine-a", 0, "action: dispatch pool-a/engine-a"),
        ):
            with self.subTest(available=available):
                rc, out = self.cli(*args, "--available", available)
                self.assertEqual(rc, expected_rc, out)
                self.assertIn(expected, out)

    def test_check_warns_on_unknown_model_and_policy_only_overlap_via_alias(self):
        self.assets.write_text("""preferences:
  models:
    avoid: [unknown-model]
providers:
  - id: pool-a
    groups:
      - {name: sampled, models: [engine-b, engine-a], used_percent: 15, window: 5h}
      - {name: model-override, models: [engine-b-latest], policy: avoid}
""")
        rc, out = self.cli("check")
        self.assertEqual(rc, 0, out)
        self.assertIn("warning: preferences.models.avoid entry 'unknown-model'", out)
        self.assertIn("policy-only group 'model-override' overlaps probed group 'sampled'", out)

    def test_check_rejects_malformed_model_preferences(self):
        for value in ("[false]", "'engine-b'", "null", "['']"):
            with self.subTest(value=value):
                self.assets.write_text(f"preferences:\n  models:\n    avoid: {value}\n")
                rc, out = self.cli("check")
                self.assertEqual(rc, 1, out)
                self.assertIn("preferences.models.avoid: expected a list of non-empty strings", out)

    def test_dispatch_hold_checks_reported_executed_and_target_models(self):
        for target, observed, executed in (
            ("engine-a", "vendor/engine-b", "engine-a"),
            ("engine-a", "engine-a", "vendor/engine-b"),
            ("vendor/engine-b", "engine-a", "engine-a"),
        ):
            with self.subTest(target=target, observed=observed, executed=executed):
                rc, out = self.cli(
                    "dispatch-check", "--ref", "example", "--expected", f"pool-a:{target}@high",
                    "--provider", "pool-a", "--model", observed, "--executed-model", executed,
                    "--effort", "high", "--service-tier", "default",
                )
                self.assertEqual(rc, 3, out)
                self.assertIn("remove 'Engine_B_Latest' from preferences.models.avoid", out)

    def test_dispatch_enforces_avoid_even_with_settings_verification_off(self):
        self.assets.write_text(self.assets.read_text().replace("preferences:\n", "preferences:\n  dispatch: {verify: off}\n"))
        for target, expected_rc, decision in (
            ("engine-a", 0, "dispatch-check: off"),
            ("engine-b", 3, "model_policy"),
        ):
            with self.subTest(target=target):
                rc, out = self.cli("dispatch-check", "--ref", "example", "--expected", f"pool-a:{target}@high")
                self.assertEqual(rc, expected_rc, out)
                self.assertIn(decision, out)

    def test_uncatalogued_avoid_covers_qualified_and_snapshot_offers(self):
        for entry, model in (
            ("gemini-4-carbon", "google-ai-ultra/gemini-4-carbon"),
            ("gemini-4-carbon", "router:google-ai-ultra/gemini-4-carbon-2026-12-13"),
            ("gemini-4-carbon", "gemini-4-carbon-20261213"),
            ("google-ai-ultra/gemini-4-carbon", "gemini-4-carbon"),
        ):
            for mode in ("check", "off"):
                with self.subTest(entry=entry, model=model, mode=mode):
                    self.assets.write_text(f"preferences: {{models: {{avoid: [{entry!r}]}}, dispatch: {{verify: {mode}}}}}\n")
                    rc, out = self.cli("select", "--complexity", "hard", "--risk", "medium", "--available", f"pool-a:{model}")
                    self.assertEqual(rc, 3, out)
                    self.assertIn("pay-per-use/avoid, skipped", out)
                    for target, observed in (("engine-a", model), (model, "engine-a")):
                        rc, out = self.cli(
                            "dispatch-check", "--ref", "example", "--expected", f"pool-a:{target}@high",
                            "--provider", "pool-a", "--model", observed, "--effort", "high", "--service-tier", "default",
                        )
                        self.assertEqual(rc, 3, out)
                        self.assertIn("model_policy", out)
                        self.assertIn(f"remove {entry!r}", out)

    def test_avoid_does_not_treat_a_tag_as_a_standalone_model(self):
        self.assets.write_text("preferences: {models: {avoid: ['vendor/unknown-model:engine-a']}}\n")
        rc, out = self.cli("select", "--complexity", "hard", "--risk", "medium", "--available", "pool-a:engine-a")
        self.assertEqual(rc, 0, out)
        self.assertIn("action: dispatch pool-a/engine-a", out)

    def test_malformed_avoid_configuration_blocks_selection_and_verification(self):
        for config, key in (("models: [engine-b]", "models"), ("models: {avoid: engine-b}", "models.avoid")):
            with self.subTest(config=config):
                self.assets.write_text(f"preferences:\n  {config}\n  dispatch: {{verify: off}}\n")
                for command in (
                    ("select", "--complexity", "hard", "--risk", "medium", "--available", "pool-a:engine-b"),
                    ("dispatch-check", "--ref", "example", "--expected", "pool-a:engine-b@high"),
                    ("exhaust", "pool-a", "quota reached resets in 2 hours"),
                ):
                    rc, out = self.cli(*command)
                    self.assertEqual(rc, 1, out)
                    self.assertIn(f"preferences.{key}:", out)
                    self.assertIn(str(self.assets), out)
                    self.assertIn("avoid: [model-id, ...]", out)

    def test_check_reports_invalid_base_map_once_with_harness(self):
        self.assets.write_text("preferences: {models: null}\nharnesses: {t3: {preferences: {dispatch: {verify: check}}}}\n")
        rc, out = self.cli("check")
        self.assertEqual(rc, 1, out)
        self.assertIn("preferences.models: must be a map", out)
        self.assertNotIn("harnesses.t3.preferences.models", out)

    def test_check_warns_on_uncatalogued_qualified_group_overlap(self):
        self.assets.write_text("""providers:
  - id: pool-a
    groups:
      - {name: sampled, models: [vendor/unknown-model, engine-a], used_percent: 15, window: 5h}
      - {name: model-override, models: [unknown-model], policy: avoid}
""")
        rc, out = self.cli("check")
        self.assertEqual(rc, 0, out)
        self.assertIn("policy-only group 'model-override' overlaps probed group 'sampled'", out)

    def test_orchestrator_phase_will_not_recommend_avoided_current_model(self):
        for mode in ("on", "off"):
            with self.subTest(mode=mode):
                self.assets.write_text(
                    f"preferences: {{models: {{avoid: [engine-b]}}, orchestrator: {{phase_effort: {mode}}}}}\n"
                )
                rc, out = self.cli(
                    "select", "--role", "orchestrator", "--coordination", "0", "--phase", "review",
                    "--current", "pool-a:engine-b@medium", "--available", "pool-a:engine-a,pool-a:engine-b",
                )
                self.assertEqual(rc, 0, out)
                self.assertIn("action: launch the orchestrator on pool-a/engine-a", out)
                self.assertNotIn("stay on pool-a/engine-b", out)
