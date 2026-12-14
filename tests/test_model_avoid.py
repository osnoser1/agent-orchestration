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
