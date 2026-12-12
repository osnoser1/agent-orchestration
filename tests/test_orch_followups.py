import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from tests._isolation import isolate_module
from tests._orch_test_support import FIXTURE_PATH, _Args, _run, _write, orch, _assert_none_due, _sel, _exh, _fu, _probe, _grouped_ag

setUpModule = isolate_module


class TestAuditFollowUps(unittest.TestCase):
    """Red→green repros for the audit's follow-up items."""

    def test_f1_resume_after_is_updated_when_the_task_is_exhausted_again(self):
        with tempfile.TemporaryDirectory() as tmp:
            ap = os.path.join(tmp, "assets.yaml")
            _write(
                ap,
                "version: 1\npreferences:\n  below_tier: wait\nproviders:\n"
                "  - id: claude\n    status: exhausted\n    exhausted_until: 2026-11-21T04:30:00+00:00\n"
                "followups:\n  - kind: resume\n    ref: t-stale\n    needs: T4\n    after: 2026-11-21T00:15:07+00:00\n",
            )
            rc, out = _run(orch.select, _sel(ap, "claude:claude-opus-5-5", now="2026-11-21T01:00:00Z", ref="t-stale"))
            self.assertEqual(rc, 4, out)
            self.assertIn("followup updated", out)
            fus = orch.load_file(ap)["followups"]
            self.assertEqual(fus, [{"kind": "resume", "ref": "t-stale", "needs": "T4", "after": "2026-11-21T04:32:00+00:00", "on_recovery": True,
                  "recorded_at": "2026-11-21T01:00:00+00:00"}])

    def test_f2_resume_followup_waits_for_its_after_time_on_a_renewing_provider(self):
        with tempfile.TemporaryDirectory() as tmp:
            ap = os.path.join(tmp, "assets.yaml")
            _write(ap, "version: 1\nproviders:\n  - id: claude\n    status: low\n    used_percent: 90\n")
            _run(
                orch.followups_cmd,
                _fu(ap, add=True, kind="resume", ref="batch-renew", needs="provider:claude/T3", after="2026-11-25T00:02:00+00:00"),
            )
            _, before = _run(orch.followups_cmd, _fu(ap, due=True, available="claude:claude-opus-5-5"))
            _assert_none_due(self, before)
            _, after = _run(
                orch.followups_cmd, _fu(ap, now="2026-11-25T00:03:00Z", due=True, available="claude:claude-opus-5-5")
            )
            self.assertIn("followup due: [resume] batch-renew", after)

    def test_f2_quota_resume_is_due_early_when_its_pool_recovers_before_after(self):
        # A resume recorded while the needed pool was exhausted fires as soon as that pool is usable again,
        # even before its `after` time (early renewals happen); a renewing-provider deferral keeps waiting.
        with tempfile.TemporaryDirectory() as tmp:
            ap = os.path.join(tmp, "assets.yaml")
            _write(
                ap,
                "version: 1\npreferences:\n  below_tier: wait\nproviders:\n"
                "  - id: claude\n    status: exhausted\n    exhausted_until: 2026-11-27T15:59:36+00:00\n",
            )
            rc, out = _run(orch.select, _sel(ap, "claude:claude-opus-5-5", ref="t-early"))
            self.assertEqual(rc, 4, out)
            fu = orch.load_file(ap)["followups"][0]
            self.assertEqual(fu["after"], "2026-11-27T16:01:36+00:00")
            self.assertIs(fu.get("on_recovery"), True)
            # Still exhausted: not due.
            _, still = _run(orch.followups_cmd, _fu(ap, now="2026-11-21T09:00:00Z", due=True, available="claude:claude-opus-5-5"))
            _assert_none_due(self, still)
            # The probe shows the pool recovered days early (status back to ok): due now.
            _run(orch.status_cmd, _Args(assets=ap, now="2026-11-21T10:00:00Z", provider="claude", state="ok"))
            _, early = _run(orch.followups_cmd, _fu(ap, now="2026-11-21T10:05:00Z", due=True, available="claude:claude-opus-5-5"))
            self.assertIn("followup due: [resume] t-early", early)
            # The manual quota-resume form can opt in too.
            rc_add, _ = _run(
                orch.followups_cmd,
                _fu(ap, add=True, kind="resume", ref="t-manual", needs="T4", after="2026-11-30T00:00:00+00:00", on_recovery=True),
            )
            self.assertEqual(rc_add, 0)
            _, manual = _run(orch.followups_cmd, _fu(ap, now="2026-11-21T10:05:00Z", due=True, available="claude:claude-opus-5-5"))
            self.assertIn("followup due: [resume] t-manual", manual)

    def test_f3_probe_leaves_a_missing_assets_file_uncreated_unless_init(self):
        with tempfile.TemporaryDirectory() as tmp:
            ap = os.path.join(tmp, "sub", "assets.yaml")
            with mock.patch.object(orch, "_infer_probe", return_value=None), mock.patch("shutil.which", return_value=None):
                rc, out = _run(orch.probe, _probe(ap))
                self.assertEqual(rc, 0)
                self.assertFalse(os.path.exists(ap))
                self.assertIn("--init", out)
                _run(orch.probe, _probe(ap, init=True))
            self.assertTrue(os.path.exists(ap))

    def test_f3_wait_records_resume_without_ref_and_with_unknown_reset(self):
        with tempfile.TemporaryDirectory() as tmp:
            ap = os.path.join(tmp, "assets.yaml")
            _write(ap, "version: 1\npreferences:\n  below_tier: wait\nproviders:\n  - id: claude\n    status: exhausted\n")
            rc, out = _run(orch.select, _sel(ap, "claude:claude-opus-5-5", run_id="auto"))
            self.assertEqual(rc, 4, out)
            self.assertIn("reset time unknown", out)
            self.assertEqual(orch.load_file(ap)["followups"], [{"kind": "resume", "ref": "current-task", "needs": "T4", "on_recovery": True,
                  "recorded_at": "2026-11-20T21:00:00+00:00"}])


class TestAuditRecheck(unittest.TestCase):
    """Red→green repros for the second audit pass on d5ad9da."""

    def setUp(self):
        with open(FIXTURE_PATH, encoding="utf-8") as fh:
            self.fixture = json.load(fh)

    def test_n1_expired_model_cap_resume_is_ready_without_available(self):
        with tempfile.TemporaryDirectory() as tmp:
            ap = os.path.join(tmp, "assets.yaml")
            _write(ap, "version: 1\nproviders:\n  - id: claude\n    status: ok\n")
            rc_ex, _ = _run(orch.exhaust, _exh(ap, "claude", "Opus limit · resets Nov 21, 2am (UTC)", model="claude-opus-5-5"))
            self.assertEqual(rc_ex, 0)
            rc, out = _run(orch.select, _sel(ap, "claude:claude-opus-5-5,claude:claude-sonnet-5-5", ref="t-cap"))
            self.assertEqual(rc, 0, out)
            self.assertEqual(orch.load_file(ap)["followups"][0]["needs"], "provider:claude/claude-opus-5-5/T4")
            _, pend = _run(orch.followups_cmd, _fu(ap, now="2026-11-21T02:03:00Z", due=True))
            self.assertIn("followup pending: needs provider:claude/claude-opus-5-5/T4", pend)
            self.assertIn("usable in assets via claude", pend)

    def test_n2_fail_on_low_stage_keeps_its_resume_pending_while_the_pool_is_low(self):
        with tempfile.TemporaryDirectory() as tmp:
            ap = os.path.join(tmp, "assets.yaml")
            _write(
                ap,
                "version: 1\nproviders:\n"
                "  - id: claude\n    status: exhausted\n    exhausted_until: 2026-11-23T08:00:00+00:00\n"
                "  - id: antigravity\n    status: low\n    used_percent: 90\n"
                "  - id: codex\n    status: ok\n",
            )
            avail = "claude:claude-opus-5-5,antigravity:gemini-4-neon,codex:gpt-6-2-sol"
            rc, out = _run(orch.select, _sel(ap, avail, fail_on_low=True, ref="task-low-stage"))
            self.assertEqual(rc, 0, out)
            self.assertIn("STAGE", out)
            self.assertNotIn("followup due", out)
            fu = orch.load_file(ap)["followups"][0]
            self.assertIs(fu.get("fail_on_low"), True)
            _, still = _run(orch.followups_cmd, _fu(ap, due=True, available=avail))
            _assert_none_due(self, still)
            _run(orch.status_cmd, _Args(assets=ap, now="2026-11-21T00:00:00Z", provider="antigravity", state="ok"))
            _, due = _run(orch.followups_cmd, _fu(ap, now="2026-11-21T00:05:00Z", due=True, available=avail))
            self.assertIn("followup due: [resume] task-low-stage", due)

    def test_n3_probe_derived_groups_reject_bare_exhaust_under_a_custom_provider_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            ap = os.path.join(tmp, "assets.yaml")
            _write(ap, "version: 1\nproviders:\n" + _grouped_ag().replace("- id: antigravity", "- id: ag-work"))
            rc, out = _run(orch.exhaust, _exh(ap, "ag-work", "Individual quota reached. Resets in 1h."))
            self.assertEqual(rc, 1, out)
            self.assertIn("--model", out)

    def test_n3_probe_treats_exhausted_group_without_used_percent_as_recovered(self):
        with tempfile.TemporaryDirectory() as tmp:
            ap = os.path.join(tmp, "assets.yaml")
            extra = (
                "    probe: {kind: antigravity}\n"
                "    exhausted_until: 2026-11-21T03:00:00+00:00\n"
                '    status_note: "Individual quota reached"\n'
            )
            text = "version: 1\nproviders:\n" + _grouped_ag(pst="exhausted", pextra=extra, gem="exhausted")
            text = text.replace("        used_percent: 10\n", "")
            _write(ap, text)
            fake = subprocess.CompletedProcess(args=["agy"], returncode=0, stdout=json.dumps(self.fixture), stderr="")
            with mock.patch("shutil.which", return_value="/usr/bin/agy"), mock.patch("subprocess.run", return_value=fake):
                rc, out = _run(orch.probe, _probe(ap, now="2026-11-20T21:05:00Z", provider="antigravity"))
            self.assertEqual(rc, 0, out)
            self.assertEqual(orch.load_file(ap)["providers"][0]["status"], "ok")

    def test_n3_followups_add_refreshes_a_stale_resume_after(self):
        with tempfile.TemporaryDirectory() as tmp:
            ap = os.path.join(tmp, "assets.yaml")
            _write(ap, "version: 1\nproviders: []\n")
            _run(orch.followups_cmd, _fu(ap, add=True, kind="resume", ref="r1", needs="T3", after="2026-11-21T00:15:07+00:00"))
            rc, out = _run(
                orch.followups_cmd,
                _fu(ap, now="2026-11-21T01:00:00Z", add=True, kind="resume", ref="r1", needs="T3", after="2026-11-21T04:32:00+00:00"),
            )
            self.assertEqual(rc, 0)
            self.assertIn("followup updated", out)
            self.assertEqual(
                orch.load_file(ap)["followups"],
                [{"kind": "resume", "ref": "r1", "needs": "T3", "after": "2026-11-21T04:32:00+00:00",
                  "recorded_at": "2026-11-21T01:00:00+00:00"}],
            )
            _, same = _run(
                orch.followups_cmd,
                _fu(ap, now="2026-11-21T01:00:00Z", add=True, kind="resume", ref="r1", needs="T3", after="2026-11-21T04:32:00+00:00"),
            )
            self.assertIn("followup already scheduled", same)


if __name__ == "__main__":
    unittest.main()
