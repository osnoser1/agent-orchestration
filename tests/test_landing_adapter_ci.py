"""Report head-scoped CI evidence from the existing forge read."""

from pathlib import Path
import unittest

from tests._isolation import isolate_module
from tests._landing_adapter_fixture import LandingAdapterFixture

setUpModule = isolate_module


class LandingAdapterCI(LandingAdapterFixture, unittest.TestCase):
    def ci(self, *, draft=True, **fields):
        self.set_forge(draft=draft, checks=[
            {"name": "Lint", "status": "passed"},
            {"name": "Unit", "status": "failed", "required": True},
            {"name": "Build", "status": "failed", "required": True},
            {"name": "Preview", "status": "failed", "required": False},
            {"name": "iOS", "status": "skipped"},
            {"name": "Android", "status": "pending"},
        ], **fields)

    def record_ci(self, run, **kwargs):
        return self.record(run, self.head, "--forge-state", str(self.forge), **kwargs)

    def test_clean_reports_checks_and_names_each_required_failure_in_action(self):
        self.ci()
        out = self.record_ci("ci")
        self.assertIn(f"CI at {self.head}:", out)
        self.assertIn("passed: Lint; failed: Build, Preview, Unit; skipped: iOS", out)
        self.assertNotIn("Android", out)
        self.assertIn("warning:", out)
        self.assertIn("action: for failed required checks Build, Unit, fix the failures and re-review "
                      "the delta, or rerun those checks on the reviewed head", out)
        self.assertFalse(self.calls.exists())

    def test_disabled_warning_keeps_check_summary(self):
        self.ci()
        assets = Path(self.env["AGENT_ORCHESTRATION_ASSETS"])
        assets.write_text("preferences: {review: {warn_red_ci_on_clean: false}}\n")
        out = self.record_ci("disabled")
        self.assertIn("failed: Build, Preview, Unit", out)
        self.assertNotIn("warning:", out)
        self.assertTrue(out.endswith("action: review complete\n"))
        assets.write_text("preferences: {review: {warn_red_ci_on_clean: typo}}\n")
        self.assertIn("preferences.review.warn_red_ci_on_clean", self.cli("check", rc=1))

    def test_stale_or_missing_ci_is_silent(self):
        self.ci(head=self.base)
        self.assertNotIn("CI at ", self.record_ci("stale"))
        self.set_forge()
        self.assertNotIn("CI at ", self.record_ci("missing"))

    def test_landing_reports_only_skipped_on_draft_and_reads_once(self):
        self.ci()
        out = self.prepare()
        self.assertIn(f"CI at {self.head}: skipped: iOS", out)
        self.assertNotIn("failed:", out)
        self.assertEqual(self.operations(), ["read"])
        self.ci(draft=False)
        self.assertNotIn("CI at ", self.prepare())
        self.assertEqual(self.operations(), ["read", "read"])
