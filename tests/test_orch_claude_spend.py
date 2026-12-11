import os
from unittest import mock

from tests import test_orch_probe as base

orch = base.orch
_run = base._run
_probe = base._probe


class TestClaudeSpend(base.TestClaudeUsageCache):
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
        self.assertEqual(windows["monthly"]["status"], "exhausted")
        ap = os.path.join(self.tmp, "assets.yaml")
        orch.edit_provider(ap, "provider-a", {"status": "ok", "resets_day": 15}, now=self.T0)
        with mock.patch.object(orch, "_infer_probe", return_value={"kind": "claude", "config_dir": self.cdir}), mock.patch(
            "urllib.request.urlopen", return_value=self.ok()
        ):
            rc, out = _run(orch.probe, _probe(ap, now=self.T0.isoformat(), provider="provider-a"))
        self.assertEqual(rc, 4, out)
        pool = orch.load_file(ap)["providers"][0]
        self.assertEqual(pool["status"], "exhausted")
        self.assertEqual(pool["window"], "monthly")
        self.assertNotIn("resets_at", pool)
        self.assertIn("monthly reset day 15", pool["status_note"])
        self.assertEqual(orch.provider_state(orch.load_file(ap), "provider-a", self.at(86400))[1], "exhausted")

    def test_spend_only_uses_percent_and_money(self):
        self.BODY = {"spend": {"enabled": True, "percent": 3, "currency": "EUR",
                               "used": {"amount_minor": 179, "exponent": 2},
                               "limit": {"amount_minor": 6000, "exponent": 2}}}
        (result, note), _ = self.probe(0, [self.ok()])
        self.assertIsNone(note)
        self.assertEqual((result["window"], result["used_percent"]), ("monthly", 3))
        self.assertEqual(result["status_note"], "EUR: used 1.79, limit 60.00")

