"""Harness configuration resolves discovery routes to shared state in memory."""

import tempfile
import unittest
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path


from tests._isolation import isolate_module, run_cli

setUpModule = isolate_module


SCRIPT = Path(__file__).resolve().parents[1] / "skills/agent-orchestration/scripts/orch_harness.py"
SPEC = spec_from_file_location("orch_harness", SCRIPT)
HARNESS = module_from_spec(SPEC)
SPEC.loader.exec_module(HARNESS)


class TestHarnessDetection(unittest.TestCase):
    def test_precedence_matches_explicit_environment_and_verified_signals(self):
        env = {"AGENT_ORCHESTRATION_HARNESS": "configured", "CODEX_THREAD_ID": "session"}
        self.assertEqual(HARNESS.detect_harness(" chosen ", env, True), "chosen")
        self.assertEqual(HARNESS.detect_harness(None, env, True), "configured")
        self.assertEqual(HARNESS.detect_harness(None, {"CODEX_THREAD_ID": "session"}), "codex")
        self.assertEqual(HARNESS.detect_harness(None, {"CODEX_THREAD_ID": "session"}, True), "t3")
        env = {"CODEX_THREAD_ID": "session", "T3CODE_THREAD_ID": "thread"}
        self.assertEqual(HARNESS.detect_harness(None, env), "t3")
        self.assertEqual(HARNESS.detect_harness(None, {}, True), "t3")

    def test_generic_environment_does_not_identify_the_active_harness(self):
        self.assertIsNone(HARNESS.detect_harness(None, {"CODEX_HOME": "/fixture", "CODEX_THREAD_ID": " "}))
        self.assertIsNone(HARNESS.detect_harness(None, {}, {"max_escalations": 2}))


class TestEffectiveAssets(unittest.TestCase):
    def test_allowlist_intersects_discovery_and_preserves_dispatch_spelling(self):
        assets = {
            "providers": [
                {"id": "pool-a", "aliases": {"gateway": ["offerA", "offer-A"]}, "status": "exhausted",
                 "groups": [{"name": "tools", "status": "low"}], "policy": "preserve"},
                {"id": "pool-b", "aliases": {"gateway": "offerB"}, "status": "ok"},
            ],
            "harnesses": {"gateway": {"providers": {"pool-a": {"service_tier": "fast", "effort_key": "level"}}}},
        }
        view = HARNESS.effective_assets(assets, "gateway")
        self.assertIsInstance(view, dict)
        self.assertEqual(view.harness, "gateway")
        self.assertEqual(view.provider_ids, {"pool-a"})
        self.assertEqual(view.canonical_provider("offerA"), "pool-a")
        self.assertEqual(view.canonical_provider("pool-a"), "pool-a")
        self.assertEqual(view.canonical_provider("OfferA"), "pool-a")
        self.assertEqual(view.canonical_provider("POOL-A"), "pool-a")
        self.assertEqual(view.offers(["OfferA:Model A", "POOL-A:Model A"]),
                         ["OfferA:Model A", "POOL-A:Model A"])
        self.assertEqual(view.offers(["offerA:Model A", "offerB:Model B", "offer-A:Model A v2", "unknown:Model C"]),
                         ["offerA:Model A", "offer-A:Model A v2"])
        self.assertEqual(view.offers([]), [])
        self.assertEqual([pool["id"] for pool in view["providers"]], ["pool-a", "pool-b"])
        self.assertEqual(view["providers"][0]["status"], "exhausted")
        self.assertEqual(view["providers"][0]["policy"], "preserve")
        self.assertEqual(view["providers"][0]["effort_key"], "level")
        self.assertEqual(view["providers"][0]["service_tier"], "fast")
        view["providers"][0]["groups"][0]["status"] = "exhausted"
        self.assertEqual(assets["providers"][0]["groups"][0]["status"], "low")
        self.assertNotIn("service_tier", assets["providers"][0])

    def test_case_variant_alias_collision_is_rejected(self):
        assets = {"providers": [{"id": "pool-a", "aliases": {"t3": "route"}},
                                {"id": "pool-b", "aliases": {"t3": "Route"}}]}
        errors, _ = HARNESS.configuration_issues(assets)
        self.assertTrue(any("more than one shared pool" in error for error in errors), errors)
        self.assertEqual(HARNESS.effective_assets(assets, "t3").offers(["ROUTE:model"]), [])

    def test_empty_allowlist_differs_from_an_omitted_allowlist(self):
        assets = {"providers": [{"id": "pool-a"}], "harnesses": {"isolated": {"providers": {}}, "open": {}}}
        for harness in (None, "open", "unconfigured"):
            with self.subTest(harness=harness):
                view = HARNESS.effective_assets(assets, harness)
                self.assertIsNone(view.provider_ids)
                self.assertEqual(view.offers("pool-a:model-a, unknown:model-b "), ["pool-a:model-a", "unknown:model-b"])
        view = HARNESS.effective_assets(assets, "isolated")
        self.assertEqual(view.provider_ids, set())
        self.assertEqual(view.offers(["pool-a:model-a", "unknown:model-b", "malformed", "unknown:"]),
                         ["malformed", "unknown:"])

    def test_independent_harnesses_can_reuse_a_local_alias(self):
        assets = {
            "providers": [
                {"id": "pool-a", "aliases": {"first": "account"}},
                {"id": "pool-b", "aliases": {"second": "account"}},
                {"id": "pool-c", "aliases": ["common"]},
            ],
        }
        self.assertEqual(HARNESS.configuration_issues(assets), ([], []))
        for harness, provider in (("first", "pool-a"), ("second", "pool-b")):
            with self.subTest(harness=harness):
                view = HARNESS.effective_assets(assets, harness)
                self.assertEqual(view.canonical_provider("account"), provider)
                self.assertEqual(view.canonical_provider("common"), "pool-c")
        unscoped = HARNESS.effective_assets(assets, None)
        self.assertEqual(unscoped.canonical_provider("common"), "pool-c")
        with self.assertRaises(HARNESS.UnscopedProviderAlias):
            unscoped.canonical_provider("account")

    def test_nested_preferences_preserve_shared_approvals_and_base_keys(self):
        assets = {
            "preferences": {
                "review": {"max_rounds": 3, "cross_family_high_risk": True},
                "tick": {"interval_minutes": 30, "signals": {"a": ["check-a"]}},
                "approved_fast": ["pool-a"],
                "approved_emergency": ["model-a@high"],
            },
            "harnesses": {
                "local": {
                    "preferences": {
                        "review": {"cross_family_high_risk": False},
                        "tick": {"signals": {"b": ["check-b"]}},
                        "approved_fast": ["pool-b"],
                        "approved_emergency": [],
                    },
                    "routines": {"tick": {"interval_minutes": 45}},
                    "adapters": {"snapshot": "codex"},
                },
            },
        }
        local = HARNESS.effective_assets(assets, "local")
        shared = HARNESS.effective_assets(assets, None)
        self.assertIs(local.scoped_review_requirement, False)
        self.assertIsNone(shared.scoped_review_requirement)
        self.assertIs(shared["preferences"]["review"]["cross_family_high_risk"], True)
        self.assertEqual(local["preferences"]["review"], {"max_rounds": 3, "cross_family_high_risk": False})
        self.assertEqual(local["preferences"]["approved_fast"], ["pool-a"])
        self.assertEqual(local["preferences"]["approved_emergency"], ["model-a@high"])
        self.assertEqual(local["preferences"]["tick"], {
            "interval_minutes": 45, "signals": {"a": ["check-a"], "b": ["check-b"]},
        })
        self.assertEqual(local.routines, {"tick": {"interval_minutes": 45}})
        self.assertEqual(local.adapters, {"snapshot": "codex"})
        self.assertEqual(shared.routines, {})
        self.assertEqual(shared.adapters, {})
        self.assertEqual(shared["preferences"]["tick"], {"interval_minutes": 30, "signals": {"a": ["check-a"]}})
        local["preferences"]["tick"]["signals"]["a"].append("more")
        self.assertEqual(assets["preferences"]["tick"]["signals"], {"a": ["check-a"]})
        errors, _ = HARNESS.configuration_issues(assets)
        self.assertEqual(len(errors), 2)
        self.assertTrue(all("put shared approvals in base preferences" in error for error in errors), errors)

    def test_explicit_preferences_override_routine_shorthand(self):
        assets = {"harnesses": {"local": {
            "routines": {"tick": {"interval_minutes": 45}},
            "preferences": {"tick": {"interval_minutes": 20}},
        }}}
        local = HARNESS.effective_assets(assets, "local")
        self.assertEqual(local["preferences"]["tick"]["interval_minutes"], 20)


class TestHarnessConfigurationChecks(unittest.TestCase):
    def test_alias_collisions_across_global_and_local_aliases_are_rejected(self):
        assets = {"providers": [
            {"id": "pool-a", "aliases": ["global", "pool-b"]},
            {"id": "pool-b", "aliases": {"gateway": ["global", "local"]}},
            {"id": "pool-c", "aliases": {"gateway": "local"}},
        ]}
        errors, notes = HARNESS.configuration_issues(assets)
        self.assertEqual(notes, [])
        self.assertEqual(len(errors), 3, errors)
        self.assertTrue(any("global provider aliases" in error and "'pool-b'" in error for error in errors), errors)
        self.assertTrue(any("for gateway" in error and "'global'" in error for error in errors), errors)
        self.assertTrue(any("for gateway" in error and "'local'" in error for error in errors), errors)
        view = HARNESS.effective_assets(assets, "gateway")
        with self.assertRaises(HARNESS.AmbiguousProviderAlias):
            view.canonical_provider("pool-b")
        with self.assertRaises(HARNESS.AmbiguousProviderAlias):
            view.canonical_provider("global")
        self.assertEqual(view.offers(["global:model", "local:model", "pool-b:model"]), [])
        self.assertEqual(HARNESS.effective_assets(assets, "direct").canonical_provider("global"), "pool-a")

    def test_invalid_local_settings_cannot_override_shared_provider_state(self):
        assets = {
            "providers": [{"id": "pool-a", "aliases": ["route-a"], "status": "exhausted", "policy": "preserve"}],
            "harnesses": {"local": {
                "providers": {
                    "route-a": {},
                    "pool-a": {"status": "ok", "policy": "ending", "service_tier": "turbo", "effort_key": None},
                },
                "routines": {"tick": {"interval_minutes": True}},
                "adapters": {"snapshot": "arbitrary-shell-command"},
                "preferences": {"review": {"cross_family_high_risk": "false"}},
            }},
        }
        expected_errors = (
            "canonical provider ID", "unknown key 'status'", "unknown key 'policy'", ".service_tier", ".effort_key",
            ".routines.tick.interval_minutes", ".adapters.snapshot", ".review.cross_family_high_risk",
        )
        errors, notes = HARNESS.configuration_issues(assets)
        self.assertEqual(len(errors), len(expected_errors), errors)
        for expected in expected_errors:
            self.assertTrue(any(expected in error for error in errors), errors)
        self.assertEqual(notes, [])
        view = HARNESS.effective_assets(assets, "local")
        self.assertEqual(view.provider_ids, {"pool-a"})
        self.assertEqual(view["providers"], assets["providers"])
        self.assertEqual(view.routines, {})
        self.assertEqual(view.adapters, {})
        self.assertIsNone(view.scoped_review_requirement)

    def test_reports_invalid_shapes_without_using_them(self):
        assets = {
            "providers": [{"id": "pool-a"}],
            "harnesses": {"local": {"providers": [], "preferences": [], "other": {}}, "secondary": None},
        }
        errors, notes = HARNESS.configuration_issues(assets)
        self.assertEqual(len(errors), 4, errors)
        self.assertEqual(notes, [])
        self.assertEqual(HARNESS.effective_assets(assets, "local").offers(["pool-a:model"]), [])
        self.assertEqual(HARNESS.effective_assets(assets, "secondary").offers(["pool-a:model"]), [])
        self.assertEqual(HARNESS.effective_assets({**assets, "harnesses": []}, "local").offers(["pool-a:model"]), [])
        self.assertEqual(HARNESS.effective_assets(assets, "unspecified").offers(["pool-a:model"]), ["pool-a:model"])

    def test_malformed_alias_configuration_blocks_discovery_and_quota_writes(self):
        assets = {"providers": [{"id": "pool-a", "aliases": "route"}]}
        errors, _ = HARNESS.configuration_issues(assets)
        self.assertEqual(len(errors), 1)
        view = HARNESS.effective_assets(assets, "local")
        with self.assertRaises(HARNESS.AmbiguousProviderAlias):
            view.offers(["route:model"])
        with self.assertRaises(HARNESS.AmbiguousProviderAlias):
            view.canonical_provider("route")

    def test_shared_probe_account_warning_omits_probe_values(self):
        private_path = "/private/account-path"
        assets = {"providers": [
            {"id": "pool-a", "probe": {"kind": "claude", "config_dir": private_path}},
            {"id": "pool-b", "probe": {"config_dir": private_path, "kind": "claude", "stale_minutes": 1}},
            {"id": "pool-c", "probe": {"kind": "claude", "config_dir": "/private/other"}},
            {"id": "pool-d"},
            {"id": "pool-e"},
        ]}
        errors, notes = HARNESS.configuration_issues(assets)
        self.assertEqual(errors, [])
        self.assertEqual(len(notes), 1, notes)
        self.assertIn("pool-a and pool-b", notes[0])
        self.assertIn("use aliases", notes[0])
        self.assertNotIn(private_path, notes[0])
        self.assertNotIn("claude", notes[0])

    def test_check_prints_first_harness_note(self):
        with tempfile.TemporaryDirectory() as tmp:
            assets = Path(tmp) / "assets.yaml"
            assets.write_text(
                "providers:\n  - id: codex\n  - id: pool-a\n    probe: {kind: codex}\n",
                encoding="utf-8",
            )
            result = run_cli(SCRIPT.with_name("orch.py"), "check", "--assets", str(assets),
                             cwd=tmp, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("warning: assets providers codex and pool-a share a probe account", result.stdout)
        self.assertEqual(result.stdout.splitlines()[-1], "ok: catalog and assets valid")

    def test_implicit_and_explicit_probes_of_the_same_account_warn(self):
        assets = {"providers": [
            {"id": "codex"},
            {"id": "pool-a", "probe": {"kind": "codex", "stale_minutes": 1}},
        ]}
        errors, notes = HARNESS.configuration_issues(assets)
        self.assertEqual(errors, [])
        self.assertEqual(len(notes), 1)
        self.assertIn("codex and pool-a share a probe account", notes[0])


if __name__ == "__main__":
    unittest.main()
