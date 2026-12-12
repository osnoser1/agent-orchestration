from itertools import product
import json
import tempfile
import unittest
from pathlib import Path

from tests._isolation import bind_orch, isolate_module
from tests._orch_test_support import CATALOG_PATH, orch


setUpModule = isolate_module


class QuotaPacingTest(unittest.TestCase):
    NOW = "2026-11-20T21:00:00Z"
    MODEL = "claude-opus-5-5"
    RESERVE = {"id": "reserve", "policy": "normal", "window": "5h", "used_percent": 90,
               "resets_at": "2026-11-20T21:10:00Z", "observed_at": NOW}
    FREE = {"id": "free", "policy": "preserve"}
    NEAR_RESET = {**RESERVE, "id": "near-reset", "used_percent": 5}

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.assets = self.root / "assets.yaml"
        script = Path(CATALOG_PATH).parent / "scripts" / "orch.py"
        self.run_orch = bind_orch(script, self.root, "--assets", str(self.assets), "--now", self.NOW)

    def configure(self, mode, *providers, **quota):
        self.assets.write_text(json.dumps({"preferences": {"quota": {"pacing": mode, **quota}},
                                           "providers": providers}), encoding="utf-8")

    def select(self, *pools, complexity="standard", risk="low"):
        available = ",".join(f"{pool}:{self.MODEL}" for pool in pools)
        return self.run_orch("select", "--available", available, "--complexity", complexity, "--risk", risk)

    def test_reserve_reranks_routine_work_and_keeps_the_only_offer_usable(self):
        self.configure("on", self.RESERVE, self.FREE)
        for complexity in ("trivial", "standard", "hard"):
            with self.subTest(complexity=complexity):
                rc, output = self.select("reserve", "free", complexity=complexity)
                self.assertEqual(rc, 0, output)
                self.assertIn("action: dispatch free/", output)
        self.assertIn("action: dispatch reserve/", self.select("reserve")[1])
        self.assertIn("action: dispatch reserve/", self.select("reserve", "free", risk="high")[1])
        self.assertIn("action: dispatch reserve/", self.select("reserve", "free", complexity="frontier")[1])

    def test_orchestrator_reserve_exemption_uses_the_configured_tier(self):
        self.assets.write_text(json.dumps({
            "preferences": {"quota": {"pacing": "on"}, "tier_floors": {"T4": 51},
                            "orchestrator": {"tiers": {"2": "T4"}}},
            "providers": [self.RESERVE, self.FREE],
        }), encoding="utf-8")
        rc, output = self.run_orch("select", "--role", "orchestrator", "--coordination", "2",
                                   "--complexity", "standard", "--risk", "low",
                                   "--available", f"reserve:{self.MODEL},free:{self.MODEL}")
        self.assertEqual(rc, 0, output)
        self.assertIn("action: launch the orchestrator on reserve/", output)

    def test_advisory_preserves_pick_and_emits_one_deterministic_note(self):
        pools = (self.RESERVE, self.NEAR_RESET, {**self.NEAR_RESET, "id": "other"})
        self.configure("legacy", *pools)
        offered = tuple(p["id"] for p in pools)
        before = self.select(*offered)
        self.configure("advisory", *pools)
        after = self.select(*offered)
        self.assertEqual(after, self.select(*offered))
        notes = [line for line in after[1].splitlines() if line.startswith("advisory: quota pacing")]
        self.assertEqual(len(notes), 1, after[1])
        self.assertIn("owner-approved temporary grant", notes[0])
        self.assertEqual((after[0], after[1].replace(notes[0] + "\n", "")), before)

    def test_stale_missing_and_out_of_cycle_windows_retain_legacy_pacing(self):
        for reading in ("2026-11-20T19:00:00Z", None, "2026-11-20T21:01:00Z", "2026-11-20T16:00:00Z"):
            with self.subTest(reading=reading):
                pool = {**self.RESERVE, "observed_at": reading}
                self.configure("legacy", pool, self.FREE)
                expected = self.select("reserve", "free")
                self.configure("on", pool, self.FREE)
                self.assertEqual(self.select("reserve", "free"), expected)

    def test_stale_binding_window_keeps_legacy_penalty_beside_fresh_window(self):
        stale = {"window": "7d", "used_percent": 90, "resets_at": "2026-11-24T09:00:00Z",
                 "observed_at": "2026-11-20T18:00:00Z"}
        for used in (10, 30):
            with self.subTest(used=used):
                fresh = {"window": "5h", "used_percent": used, "resets_at": "2026-11-20T22:00:00Z",
                         "observed_at": self.NOW}
                pool = {"id": "reserve", "policy": "normal", "windows": [fresh, stale]}
                self.configure("legacy", pool, self.FREE)
                expected = self.select("reserve", "free", complexity="hard")
                self.assertIn("action: dispatch free/", expected[1])
                self.configure("on", pool, self.FREE)
                self.assertEqual(self.select("reserve", "free", complexity="hard"), expected)

    def test_high_risk_keeps_legacy_penalty_for_fresh_over_pace_window(self):
        pool = {**self.RESERVE, "used_percent": 85, "resets_at": "2026-11-20T23:30:00Z"}
        self.configure("legacy", pool, self.FREE)
        expected = self.select("reserve", "free", complexity="hard", risk="high")
        self.assertIn("action: dispatch free/", expected[1])
        self.configure("on", pool, self.FREE)
        self.assertEqual(self.select("reserve", "free", complexity="hard", risk="high"), expected)

    def test_reserve_requires_minimum_usage_and_observed_elapsed_fraction(self):
        for used, reset, observed in (
            (3, "2026-11-21T01:55:00Z", self.NOW),
            (25, "2026-11-21T01:30:00Z", "2026-11-20T20:35:00Z"),
            (24, "2026-11-21T01:15:00Z", self.NOW),
        ):
            with self.subTest(used=used, reset=reset, observed=observed):
                pool = {**self.RESERVE, "used_percent": used, "resets_at": reset, "observed_at": observed}
                self.configure("legacy", pool, self.FREE)
                expected = self.select("reserve", "free")
                self.assertIn("action: dispatch reserve/", expected[1])
                self.configure("on", pool, self.FREE)
                self.assertEqual(self.select("reserve", "free"), expected)
                self.assertIn("reserve: projection unavailable", self.run_orch("history", "--pacing")[1])
        pool = {**self.RESERVE, "used_percent": 25, "resets_at": "2026-11-21T01:30:00Z"}
        self.configure("on", pool)
        self.assertIn("reserve: 250.0% projected", self.run_orch("history", "--pacing")[1])

    def test_advisory_is_default_and_on_uses_surplus_before_reset(self):
        earlier = {**self.RESERVE, "id": "earlier", "used_percent": 75, "resets_at": "2026-11-20T21:01:00Z"}
        pools = ("earlier", "near-reset")
        self.configure("legacy", earlier, self.NEAR_RESET)
        self.assertIn("action: dispatch earlier/", self.select(*pools)[1])
        self.configure(None, earlier, self.NEAR_RESET)
        self.assertIn("advisory: quota pacing", self.select(*pools)[1])
        self.assertIn("action: dispatch earlier/", self.select(*pools)[1])
        self.configure("on", earlier, self.NEAR_RESET)
        self.assertIn("action: dispatch near-reset/", self.select(*pools)[1])

    def test_configurable_reserve_and_pool_exemptions(self):
        self.configure("on", self.RESERVE, self.FREE, high_risk_reserve_percent=5)
        self.assertIn("action: dispatch reserve/", self.select("reserve", "free")[1])
        for override in ({"manual_reset": True}, {"policy": "ending"}, {"policy": "spend-first"}):
            with self.subTest(override=override):
                self.configure("on", {**self.RESERVE, **override}, self.FREE)
                self.assertIn("action: dispatch reserve/", self.select("reserve", "free")[1])

    def test_surplus_is_zero_for_every_premium_offer_regardless_of_grant(self):
        pacing = orch._sibling_module("orch_quota_pacing")
        catalog = orch.load_catalog_with_local(CATALOG_PATH, self.assets)
        now = orch.get_now(self.NOW)
        standard = {"cost_class": "normal", "effort": "low", "emergency_efforts": orch._emergency_efforts(catalog),
                    "service_tier": "default"}
        unrestricted = {**self.NEAR_RESET, "id": "codex"}
        emergency_model = orch.resolve_implementer(catalog, "gpt-6-3-astra")
        routine_model = orch.resolve_implementer(catalog, self.MODEL)
        for granted in (False, True):
            approved = [emergency_model["id"], f"{self.MODEL}@max"] if granted else []
            assets = {"providers": [unrestricted], "preferences": {"approved_emergency": approved}}
            allowed, _ = orch._emergency_access(catalog, assets, emergency_model, "codex", now)
            _, blocked_efforts = orch._emergency_access(catalog, assets, routine_model, "codex", now)
            self.assertEqual(allowed, granted)
            self.assertEqual("max" not in blocked_efforts, granted)
        for used, granted in product(range(101), (False, True)):
            pool = {**unrestricted, "used_percent": used}
            options = pacing.settings(orch, {})
            windows = pacing.projections(orch, pool, None, now, options)
            standard_surplus = pacing.surplus(windows, **standard, pool=pool)
            self.assertGreaterEqual(standard_surplus, 0.0)
            self.assertLessEqual(standard_surplus, 2.5)
            if used == 0:
                self.assertEqual(standard_surplus, 2.5)
            exclusions = (
                {"cost_class": "emergency"}, {"effort": "max"}, {"effort": "ultra"},
                {"pool": {**pool, "pay_per_use": True}},
                {"pool": {**pool, "service_tier": "fast-when-approved"},
                 "service_tier": "fast" if granted else "default"},
                {"pool": {**pool, "service_tier": "fast-when-approved"},
                 "service_tier": "ultrafast" if granted else "default"},
            )
            for exclusion in exclusions:
                with self.subTest(used=used, granted=granted, exclusion=exclusion):
                    self.assertEqual(pacing.surplus(windows, **{**standard, "pool": pool, **exclusion}), 0.0)

    def test_surplus_is_monotonic_as_usage_rises_near_reset(self):
        pacing = orch._sibling_module("orch_quota_pacing")
        now = orch.get_now(self.NOW)
        options = pacing.settings(orch, {})
        early_observation = {**self.NEAR_RESET, "window": "1h", "resets_at": "2026-11-20T21:05:00Z",
                             "observed_at": "2026-11-20T20:10:00Z"}
        for base in (self.NEAR_RESET, early_observation):
            with self.subTest(observed=base["observed_at"]):
                scores = []
                for used in range(101):
                    pool = {**base, "used_percent": used}
                    windows = pacing.projections(orch, pool, None, now, options)
                    scores.append(pacing.surplus(windows, cost_class="normal", effort="low", emergency_efforts=(),
                                                 service_tier="default", pool=pool))
                self.assertEqual(scores[0], 2.5)
                self.assertEqual(scores[-1], 0.0)
                self.assertTrue(all(previous >= current for previous, current in zip(scores, scores[1:])), scores)

    def test_budget_penalty_and_history_use_elapsed_floor_without_usage_floor(self):
        pacing = orch._sibling_module("orch_quota_pacing")
        now = orch.get_now(self.NOW)
        options = pacing.settings(orch, {})
        meter = {"id": "metered", "pay_per_use": True, "budget_usd": 50, "budget_window": "5h",
                 "spent_usd": 12, "observed_at": self.NOW, "resets_at": "2026-11-21T01:24:00Z"}
        self.configure("on", meter)
        self.assertEqual(pacing.budget_penalty(pacing.projections(orch, meter, None, now, options)), 2.0)
        self.assertIn("metered: $100.00 projected of $50 budget", self.run_orch("history", "--pacing")[1])

        early = {**meter, "resets_at": "2026-11-21T01:35:00Z"}
        self.configure("on", early)
        self.assertEqual(pacing.budget_penalty(pacing.projections(orch, early, None, now, options)), 0.0)
        self.assertIn("metered: projection unavailable", self.run_orch("history", "--pacing")[1])

    def test_metered_history_projects_matching_budget_without_a_surplus(self):
        meter = {**self.NEAR_RESET, "id": "metered", "pay_per_use": True,
                 "budget_usd": 50, "budget_window": "5h", "spent_usd": 58}
        self.configure("on", meter, self.FREE)
        result = self.run_orch("history", "--pacing")
        self.assertEqual(result, self.run_orch("history", "--pacing"))
        self.assertEqual(result[0], 0)
        self.assertIn("metered: $60.00 projected of $50 budget", result[1])
        self.assertIn("free: projection unavailable", result[1])
        self.assertTrue(result[1].endswith("ok: quota pacing on; 2 pool/window entries\n"))
        self.assertIn("action: dispatch free/", self.select("metered", "free")[1])
        self.configure("on", {**meter, "budget_window": "weekly"})
        self.assertIn("metered: projection unavailable", self.run_orch("history", "--pacing")[1])

    def test_check_validates_metered_fields_at_provider_and_window(self):
        pool = {"id": "metered", "pay_per_use": True, "budget_usd": 25, "budget_window": "monthly",
                "spent_usd": 0, "windows": [{"window": "monthly", "spent_usd": 12.5}]}
        self.configure("on", pool)
        self.assertEqual(self.run_orch("check")[0], 0)
        bad_fields = {"budget_usd": False, "budget_window": "sometimes", "spent_usd": -1,
                      "windows": [{"window": "monthly", "spent_usd": "unknown"}]}
        self.configure("on", {**pool, **bad_fields})
        rc, output = self.run_orch("check")
        self.assertEqual(rc, 1, output)
        for key in ("budget_usd", "budget_window", "spent_usd", "windows[0].spent_usd"):
            self.assertIn(f"assets metered: {key} must be", output)
        self.configure("on", {**pool, "budget_usd": 0})
        self.assertIn("budget_usd must be", self.run_orch("check")[1])

    def test_rebalance_preserves_unscored_efforts_and_checks_emergency_grants(self):
        snapshot = self.root / "work.threads.json"
        available = ("--available", f"reserve:{self.MODEL},free:{self.MODEL}")
        for mode, effort in product(("legacy", "advisory", "on"), ("none", "max")):
            with self.subTest(mode=mode, effort=effort):
                self.assets.write_text(json.dumps({
                    "preferences": {"quota": {"pacing": mode}, "approved_emergency": ["reserve:*"]},
                    "providers": [self.RESERVE, {**self.FREE, "policy": "spend-first"}],
                }), encoding="utf-8")
                snapshot.write_text(json.dumps({"repo": "app", "threads": [
                    {"id": "child", "ref": "#42", "role": "implementer", "state": "idle",
                     "current": f"reserve:{self.MODEL}@{effort}"},
                ]}), encoding="utf-8")
                rc, output = self.run_orch("rebalance", snapshot, *available)
                self.assertEqual(rc, 0, output)
                expected = f"-> free:{self.MODEL}@none" if effort == "none" else "ok: no better instance"
                self.assertIn(expected, output)

    def test_history_projection_output_contract(self):
        self.configure("advisory", *({"id": f"pool-{i:02d}"} for i in range(30)))
        rc, compact = self.run_orch("history", "--pacing")
        self.assertEqual(rc, 0)
        self.assertLessEqual(len(compact.splitlines()), 12)
        self.assertIn("pool-00: projection unavailable", compact)
        self.assertNotIn("pool-29:", compact)
        self.assertIn("20 more (rerun with --full)", compact)
        final = "ok: quota pacing advisory; 30 pool/window entries\n"
        self.assertTrue(compact.endswith(final))
        rc, full = self.run_orch("history", "--pacing", "--full")
        self.assertEqual(rc, 0)
        self.assertIn("pool-29: projection unavailable", full)
        self.assertTrue(full.endswith(final))

    def test_rebalance_uses_the_running_effort_for_surplus(self):
        earlier = {**self.RESERVE, "id": "earlier", "used_percent": 75, "resets_at": "2026-11-20T21:01:00Z"}
        self.assets.write_text(json.dumps({
            "preferences": {"quota": {"pacing": "on"}, "approved_emergency": [f"{self.MODEL}@max"]},
            "providers": [earlier, self.NEAR_RESET],
        }), encoding="utf-8")
        snapshot = self.root / "work.threads.json"
        available = ("--available", f"earlier:{self.MODEL},near-reset:{self.MODEL}")
        for effort, expected in (("max", "ok: no better instance"), ("high", f"-> near-reset:{self.MODEL}@high")):
            with self.subTest(effort=effort):
                snapshot.write_text(json.dumps({"repo": "app", "threads": [
                    {"id": "child", "ref": "#42", "role": "implementer", "state": "idle",
                     "current": f"earlier:{self.MODEL}@{effort}"},
                ]}), encoding="utf-8")
                rc, output = self.run_orch("rebalance", snapshot, *available)
                self.assertEqual(rc, 0, output)
                self.assertIn(expected, output)
