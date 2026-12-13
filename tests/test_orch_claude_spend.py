import os
import unittest
from unittest import mock

from tests import test_orch_probe as base
from tests._orch_test_support import _sel
from tests._isolation import isolate_module

setUpModule = isolate_module

orch = base.orch
_run = base._run
_probe = base._probe


class TestClaudeSpend(unittest.TestCase):
    T0 = base.TestClaudeUsageCache.T0
    setUp = base.TestClaudeUsageCache.setUp
    cfg = base.TestClaudeUsageCache.cfg
    at = base.TestClaudeUsageCache.at
    ok = base.TestClaudeUsageCache.ok
    probe = base.TestClaudeUsageCache.probe

    def test_spend_cap_is_a_monthly_window(self):
        self.BODY = {
            "five_hour": None, "seven_day": None,
            "extra_usage": {"is_enabled": True, "monthly_limit": 6000, "used_credits": 179.0,
                            "utilization": 2.98, "currency": "USD", "decimal_places": 2,
                            "spend_limit_reached": False, "daily": None, "weekly": None},
            "spend": {"used": {"amount_minor": 179, "exponent": 2},
                      "limit": {"amount_minor": 6000, "exponent": 2}, "percent": 3,
                      "severity": "normal", "enabled": True},
        }
        (result, note), _ = self.probe(0, [self.ok()])
        self.assertIsNone(note)
        self.assertEqual((result["window"], result["used_percent"], result["resets_at"]), ("monthly", 2.98, None))
        self.assertIn("USD", result["status_note"])

    def test_spend_cap_variants_and_standard_windows(self):
        self.BODY = {
            "five_hour": {"utilization": 31, "resets_at": "2026-11-21T09:00:00Z"},
            "seven_day": {"utilization": 40, "resets_at": "2026-11-27T09:00:00Z"},
            "extra_usage": {"is_enabled": True, "utilization": 3, "spend_limit_reached": True,
                            "currency": "USD", "used_credits": 3, "monthly_limit": 100, "decimal_places": 2,
                            "daily": {"utilization": 20}, "weekly": {"utilization": 60}},
            "spend": {"enabled": True, "percent": 4},
        }
        (result, _), _ = self.probe(0, [self.ok()])
        windows = {w["window"]: w for w in result["windows"]}
        self.assertEqual(set(windows), {"5h", "7d", "monthly", "daily", "weekly"})
        self.assertTrue(windows["monthly"]["informational"])
        ap = os.path.join(self.tmp, "assets.yaml")
        orch.edit_provider(ap, "provider-a", {"status": "ok", "resets_day": 15}, now=self.T0)
        with mock.patch.object(orch, "_infer_probe", return_value={"kind": "claude", "config_dir": self.cdir}), mock.patch(
            "urllib.request.urlopen", return_value=self.ok()
        ):
            rc, out = _run(orch.probe, _probe(ap, now=self.T0.isoformat(), provider="provider-a"))
        self.assertEqual(rc, 0, out)
        pool = orch.load_file(ap)["providers"][0]
        self.assertEqual(pool["status"], "ok")
        self.assertEqual(pool["window"], "7d")
        self.assertEqual(pool["resets_at"], "2026-11-27T09:00:00+00:00")
        self.assertIn("monthly reset day 15", pool["spend_note"])
        self.assertEqual(orch.provider_state(orch.load_file(ap), "provider-a", self.at(86400))[1], "ok")

    def test_spend_only_uses_percent_and_money(self):
        self.BODY = {"spend": {"enabled": True, "percent": 3, "currency": "EUR",
                               "used": {"amount_minor": 179, "exponent": 2},
                               "limit": {"amount_minor": 6000, "exponent": 2}}}
        (result, note), _ = self.probe(0, [self.ok()])
        self.assertIsNone(note)
        self.assertEqual((result["window"], result["used_percent"]), ("monthly", 3))
        self.assertEqual(result["status_note"], "EUR: used 1.79, limit 60.00")


    def test_explicit_limit_without_valid_percent_blocks(self):
        for pct in (None, "100", float("nan")):
            with self.subTest(pct=pct):
                self.BODY = {"extra_usage": {"is_enabled": True, "utilization": pct, "spend_limit_reached": True}}
                (result, note), _ = self.probe(0, [self.ok()], _fresh=True)
                self.assertIsNone(note)
                self.assertEqual(result["windows"][0]["status"], "exhausted")
                self.assertEqual(result["used_percent"], 100)

    def test_sub_cap_limit_without_valid_percent_blocks(self):
        for name in ("daily", "weekly"):
            for pct in (None, "100", float("nan")):
                with self.subTest(window=name, pct=pct):
                    self.BODY = {"five_hour": None, "seven_day": None,
                                 "extra_usage": {"is_enabled": True, "utilization": 2,
                                                 name: {"utilization": pct, "spend_limit_reached": True}}}
                    (result, note), _ = self.probe(0, [self.ok()], _fresh=True)
                    sub = next(w for w in result["windows"] if w["window"] == name)
                    self.assertEqual(sub["status"], "exhausted")
                    self.assertEqual(result["status"], "exhausted")

    def test_invalid_money_exponents_do_not_crash_or_expand(self):
        for exponent in (-1, 400):
            with self.subTest(exponent=exponent):
                self.BODY = {"spend": {"enabled": True, "percent": 2, "used": {"amount_minor": 100, "exponent": exponent}}}
                (result, note), _ = self.probe(0, [self.ok()], _fresh=True)
                self.assertIsNone(note)
                self.assertLess(len(result.get("status_note", "")), 100)

    def test_reset_day_validation_and_note_without_amounts(self):
        ap = os.path.join(self.tmp, "assets.yaml")
        for value in (0, 99, "abc", True):
            with self.subTest(value=value):
                orch.edit_provider(ap, "provider-a", {"resets_day": value}, now=self.T0)
                rc, out = _run(orch.check, base._Args(assets=ap, catalog=base.CATALOG_PATH, lockfile=""))
                self.assertNotEqual(rc, 0, out)
                self.assertIn("resets_day", out)
                self.assertIn("action:", out)
        orch.edit_provider(ap, "provider-a", {"resets_day": 15}, now=self.T0)
        self.BODY = {"extra_usage": {"is_enabled": True, "utilization": 2}}
        with mock.patch.object(orch, "_infer_probe", return_value={"kind": "claude", "config_dir": self.cdir}), mock.patch(
            "urllib.request.urlopen", return_value=self.ok()
        ):
            rc, out = _run(orch.probe, _probe(ap, now=self.T0.isoformat(), provider="provider-a"))
        self.assertEqual(rc, 0, out)
        self.assertIn("reset day 15", orch.load_file(ap)["providers"][0]["spend_note"])

    def test_standard_window_reset_replaces_prior_reset(self):
        ap = os.path.join(self.tmp, "assets.yaml")
        orch.edit_provider(ap, "provider-a", {"status": "ok"}, now=self.T0)
        extra = {"is_enabled": True, "utilization": 2, "currency": "USD", "used_credits": 100, "monthly_limit": 5000, "decimal_places": 2}
        config = {"kind": "claude", "config_dir": self.cdir}
        for seconds, five, seven in ((0, 100, 20), (600, 10, 100)):
            self.BODY = {"five_hour": {"utilization": five, "resets_at": "2026-11-21T05:40:00Z"},
                         "seven_day": {"utilization": seven, "resets_at": "2026-11-27T09:00:00Z"}, "extra_usage": extra}
            with mock.patch.object(orch, "_infer_probe", return_value=config), mock.patch("urllib.request.urlopen", return_value=self.ok()):
                args = _probe(ap, now=self.at(seconds).isoformat(), provider="provider-a")
                args.fresh = True
                rc, out = _run(orch.probe, args)
            self.assertEqual(rc, 4, out)
        self.assertEqual(orch.load_file(ap)["providers"][0]["exhausted_until"], "2026-11-27T09:00:00+00:00")

    def test_overflow_does_not_block_standard_windows(self):
        ap = os.path.join(self.tmp, "assets.yaml")
        for pct in (85, 100):
            with self.subTest(pct=pct):
                orch.edit_provider(ap, "provider-a", {"status": "ok"}, now=self.T0)
                self.BODY = {"five_hour": {"utilization": 10, "resets_at": "2026-11-21T09:00:00Z"},
                             "seven_day": {"utilization": 20, "resets_at": "2026-11-27T09:00:00Z"},
                             "extra_usage": {"is_enabled": True, "utilization": pct, "spend_limit_reached": pct == 100}}
                args = _probe(ap, now=self.T0.isoformat(), provider="provider-a")
                args.fresh = True
                with mock.patch.object(orch, "_infer_probe", return_value={"kind": "claude", "config_dir": self.cdir}), mock.patch(
                    "urllib.request.urlopen", return_value=self.ok()
                ):
                    rc, out = _run(orch.probe, args)
                self.assertEqual(rc, 0, out)
                self.assertEqual(orch.load_file(ap)["providers"][0]["status"], "ok")

    def test_spend_note_does_not_change_select_after_standard_exhaustion(self):
        ap = os.path.join(self.tmp, "assets.yaml")
        for name in ("provider-a", "provider-b"):
            orch.edit_provider(ap, name, {"status": "ok", "policy": "preserve"}, now=self.T0)
        self.BODY = {"five_hour": {"utilization": 100, "resets_at": "2026-11-21T05:40:00Z"},
                     "seven_day": {"utilization": 20, "resets_at": "2026-11-27T09:00:00Z"},
                     "extra_usage": {"is_enabled": True, "utilization": 2, "currency": "USD",
                                     "used_credits": 100, "monthly_limit": 5000, "decimal_places": 2}}
        with mock.patch.object(orch, "_infer_probe", return_value={"kind": "claude", "config_dir": self.cdir}), mock.patch(
            "urllib.request.urlopen", return_value=self.ok()
        ):
            rc, out = _run(orch.probe, _probe(ap, now=self.T0.isoformat(), provider="provider-b"))
        self.assertEqual(rc, 4, out)
        args = _sel(ap, "provider-a:claude-opus-5-5,provider-b:claude-opus-5-5", now=self.T0.isoformat(),
                         complexity="hard", risk="medium", ref="step-1")
        rc, out = _run(orch.select, args)
        self.assertEqual(rc, 0, out)
        self.assertIn("action: dispatch provider-a/", out)

    def test_other_provider_daily_percent_still_rounds(self):
        data = {"groups": [{"name": "test", "buckets": [{"window": "daily", "remaining_fraction": 0.88}]}]}
        result, note = orch.parse_antigravity_usage(data, self.T0)
        self.assertIsNone(note)
        self.assertIs(type(result["groups"][0]["used_percent"]), int)
        self.assertEqual(result["groups"][0]["used_percent"], 12)

    def test_non_finite_percentage_without_limit_is_unverified(self):
        self.BODY = {"extra_usage": {"is_enabled": True, "utilization": float("nan")}}
        (result, note), _ = self.probe(0, [self.ok()])
        self.assertIsNone(result)
        self.assertIn("unverified", note)
