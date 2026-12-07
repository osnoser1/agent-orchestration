import argparse
import contextlib
import copy
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from tests._isolation import isolate_module, run_cli  # noqa: E402
from tests._orch_test_support import CATALOG_PATH, FIXTURE_PATH, ORCH, _Args, _git, _run, _write, orch, _assert_none_due, _sel, _exh, _fu, _probe, _grouped_ag, _run_orch  # noqa: E402

setUpModule = isolate_module



class TestProbeMergeAndExhaustedThreshold(unittest.TestCase):
    def setUp(self):
        with open(FIXTURE_PATH, encoding="utf-8") as fh:
            self.fixture = json.load(fh)

    def test_exhaust_group_and_model_preserved_across_probe_merge(self):
        with tempfile.TemporaryDirectory() as tmp:
            assets_path = os.path.join(tmp, "assets.yaml")
            with open(assets_path, "w", encoding="utf-8") as fh:
                fh.write(
                    "version: 1\n"
                    "providers:\n"
                    "  - id: antigravity\n"
                    "    policy: spend-first\n"
                    "    status: ok\n"
                    "    probe: {kind: antigravity}\n"
                )

            fake_proc = subprocess.CompletedProcess(
                args=["agy"], returncode=0, stdout=json.dumps(self.fixture), stderr=""
            )
            probe_args = _Args(
                assets=assets_path,
                catalog=CATALOG_PATH,
                now="2026-11-20T21:00:00Z",
                provider="antigravity",
                low_threshold=None,
                exhausted_threshold=None,
                available=None,
            )
            with mock.patch("shutil.which", return_value="/usr/bin/agy"), mock.patch(
                "subprocess.run", return_value=fake_proc
            ), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(orch.probe(probe_args), 0)

            # Exhaust Gemini Models via --model gemini-4-neon with relative duration "Resets in 3h13m7s."
            # (a pool message: "Individual quota" would lock only the model, TestRetroSelectionRules)
            exhaust_args = _Args(
                assets=assets_path,
                catalog=CATALOG_PATH,
                now="2026-11-20T21:00:00Z",
                provider="antigravity",
                message="Quota limit reached… Resets in 3h13m7s.",
                group=None,
                model="gemini-4-neon",
            )
            buf_ex = io.StringIO()
            with contextlib.redirect_stdout(buf_ex):
                self.assertEqual(orch.exhaust(exhaust_args), 0)
            self.assertIn("antigravity (Gemini Models): exhausted until 2026-11-21T00:13:07+00:00", buf_ex.getvalue())

            loaded_after_ex = orch.load_file(assets_path)
            ag_ex = loaded_after_ex["providers"][0]
            self.assertEqual(ag_ex["status"], "ok")  # Gemini 4 Argon is still ok
            by_name_ex = {g["name"]: g for g in ag_ex["groups"]}
            self.assertEqual(by_name_ex["Gemini Models"]["status"], "exhausted")
            self.assertEqual(by_name_ex["Gemini Models"]["exhausted_until"], "2026-11-21T00:13:07+00:00")
            self.assertIn("Resets in 3h13m7s", by_name_ex["Gemini Models"]["status_note"])

            # Next probe (5 minutes later, same usage fixture) MUST merge and preserve Gemini Models exhaustion!
            probe_later = _Args(**{**probe_args.__dict__, "now": "2026-11-20T21:05:00Z"})
            buf_probe = io.StringIO()
            with mock.patch("shutil.which", return_value="/usr/bin/agy"), mock.patch(
                "subprocess.run", return_value=fake_proc
            ), contextlib.redirect_stdout(buf_probe):
                self.assertEqual(orch.probe(probe_later), 0)
            out_probe = buf_probe.getvalue()
            self.assertIn("antigravity: ok (1/3 groups usable)", out_probe)
            self.assertIn("group Gemini Models: exhausted", out_probe)

            loaded_after_probe = orch.load_file(assets_path)
            by_name_probe = {g["name"]: g for g in loaded_after_probe["providers"][0]["groups"]}
            self.assertEqual(by_name_probe["Gemini Models"]["status"], "exhausted")
            self.assertEqual(by_name_probe["Gemini Models"]["exhausted_until"], "2026-11-21T00:13:07+00:00")
            self.assertEqual(by_name_probe["Gemini 4 Argon"]["status"], "ok")

            # Selection skips gemini-4-neon (Gemini Models exhausted) and picks gemini-4-argon
            sel_args = _Args(
                assets=assets_path,
                catalog=CATALOG_PATH,
                now="2026-11-20T21:05:00Z",
                complexity="hard",
                risk="low",
                available="antigravity:gemini-4-neon,antigravity:gemini-4-argon",
                ui=False,
                fail_on_low=False,
                prefer_family=None,
                fallback=None,
                ref=None,
            )
            buf_sel = io.StringIO()
            with contextlib.redirect_stdout(buf_sel):
                self.assertEqual(orch.select(sel_args), 0)
            self.assertIn("implementer: antigravity / gemini-4-argon @ high", buf_sel.getvalue())
            self.assertIn("antigravity:gemini-4-neon: group Gemini Models exhausted", buf_sel.getvalue())

            # If a probe before exhausted_until shows Gemini Models genuinely recovered (0% used), clear exhaustion
            recovered_data = copy.deepcopy(self.fixture)
            for b in recovered_data["command"]["data"]["groups"][0]["buckets"]:
                b["remaining_fraction"] = 1.0
            fake_recovered = subprocess.CompletedProcess(
                args=["agy"], returncode=0, stdout=json.dumps(recovered_data), stderr=""
            )
            with mock.patch("shutil.which", return_value="/usr/bin/agy"), mock.patch(
                "subprocess.run", return_value=fake_recovered
            ), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(orch.probe(probe_later), 0)
            by_name_rec = {g["name"]: g for g in orch.load_file(assets_path)["providers"][0]["groups"]}
            self.assertEqual(by_name_rec["Gemini Models"]["status"], "ok")
            self.assertNotIn("exhausted_until", by_name_rec["Gemini Models"])

    def test_provider_level_exhaust_preserved_by_probe_until_expired_or_recovered(self):
        with tempfile.TemporaryDirectory() as tmp:
            assets_path = os.path.join(tmp, "assets.yaml")
            with open(assets_path, "w", encoding="utf-8") as fh:
                fh.write(
                    "version: 1\n"
                    "providers:\n"
                    "  - id: antigravity\n"
                    "    policy: spend-first\n"
                    "    status: ok\n"
                    "    probe: {kind: antigravity}\n"
                )

            # Provider-level exhaust without --group or --model
            exhaust_args = _Args(
                assets=assets_path,
                catalog=CATALOG_PATH,
                now="2026-11-20T21:00:00Z",
                provider="antigravity",
                message="Individual quota reached… Resets in 3h13m7s.",
                group=None,
                model=None,
            )
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(orch.exhaust(exhaust_args), 0)

            fake_proc = subprocess.CompletedProcess(
                args=["agy"], returncode=0, stdout=json.dumps(self.fixture), stderr=""
            )
            probe_args = _Args(
                assets=assets_path,
                catalog=CATALOG_PATH,
                now="2026-11-20T21:05:00Z",
                provider="antigravity",
                low_threshold=None,
                exhausted_threshold=None,
                available=None,
            )
            buf = io.StringIO()
            with mock.patch("shutil.which", return_value="/usr/bin/agy"), mock.patch(
                "subprocess.run", return_value=fake_proc
            ), contextlib.redirect_stdout(buf):
                rc = orch.probe(probe_args)
            self.assertEqual(rc, 4)
            ag = orch.load_file(assets_path)["providers"][0]
            self.assertEqual(ag["status"], "exhausted")
            self.assertEqual(ag["exhausted_until"], "2026-11-21T00:13:07+00:00")

            # After exhausted_until expires (2026-11-21T00:15:00Z), probe clears lockout to ok (2/3 groups usable)
            probe_expired = _Args(**{**probe_args.__dict__, "now": "2026-11-21T00:15:00Z"})
            buf_exp = io.StringIO()
            with mock.patch("shutil.which", return_value="/usr/bin/agy"), mock.patch(
                "subprocess.run", return_value=fake_proc
            ), contextlib.redirect_stdout(buf_exp):
                rc_exp = orch.probe(probe_expired)
            self.assertEqual(rc_exp, 0)
            self.assertIn("antigravity: ok (2/3 groups usable)", buf_exp.getvalue())
            ag_exp = orch.load_file(assets_path)["providers"][0]
            self.assertEqual(ag_exp["status"], "ok")
            self.assertNotIn("exhausted_until", ag_exp)

    def test_near_exhaustion_99_3_percent_marks_exhausted_by_default_and_configurable(self):
        near_data = copy.deepcopy(self.fixture)
        # Set Gemini Models 5h bucket to 99.3% used (remaining_fraction = 0.007)
        near_data["command"]["data"]["groups"][0]["buckets"][1]["remaining_fraction"] = 0.007

        with tempfile.TemporaryDirectory() as tmp:
            assets_path = os.path.join(tmp, "assets.yaml")
            with open(assets_path, "w", encoding="utf-8") as fh:
                fh.write(
                    "version: 1\n"
                    "providers:\n"
                    "  - id: antigravity\n"
                    "    policy: spend-first\n"
                    "    status: ok\n"
                    "    probe: {kind: antigravity}\n"
                )

            fake_proc = subprocess.CompletedProcess(
                args=["agy"], returncode=0, stdout=json.dumps(near_data), stderr=""
            )
            probe_args = _Args(
                assets=assets_path,
                catalog=CATALOG_PATH,
                now="2026-11-20T21:00:00Z",
                provider="antigravity",
                low_threshold=None,
                exhausted_threshold=None,
                available=None,
            )
            buf = io.StringIO()
            with mock.patch("shutil.which", return_value="/usr/bin/agy"), mock.patch(
                "subprocess.run", return_value=fake_proc
            ), contextlib.redirect_stdout(buf):
                rc = orch.probe(probe_args)
            self.assertEqual(rc, 0)
            out = buf.getvalue()
            self.assertIn("antigravity: ok (1/3 groups usable)", out)
            self.assertIn("group Gemini Models: exhausted (99.3% of 5h", out)

            loaded = orch.load_file(assets_path)
            by_name = {g["name"]: g for g in loaded["providers"][0]["groups"]}
            self.assertEqual(by_name["Gemini Models"]["status"], "exhausted")
            self.assertEqual(by_name["Gemini Models"]["used_percent"], 99.3)
            self.assertEqual(by_name["Gemini Models"]["window"], "5h")

            # Raising preferences.exhausted_threshold to 99.5 marks 99.3% as low instead of exhausted
            with open(assets_path, "w", encoding="utf-8") as fh:
                fh.write(
                    "version: 1\n"
                    "preferences:\n"
                    "  low_threshold: 85\n"
                    "  exhausted_threshold: 99.5\n"
                    "providers:\n"
                    "  - id: antigravity\n"
                    "    policy: spend-first\n"
                    "    status: ok\n"
                    "    probe: {kind: antigravity}\n"
                )
            buf_custom = io.StringIO()
            with mock.patch("shutil.which", return_value="/usr/bin/agy"), mock.patch(
                "subprocess.run", return_value=fake_proc
            ), contextlib.redirect_stdout(buf_custom):
                self.assertEqual(orch.probe(probe_args), 0)
            by_name_custom = {g["name"]: g for g in orch.load_file(assets_path)["providers"][0]["groups"]}
            self.assertEqual(by_name_custom["Gemini Models"]["status"], "low")

    def test_manual_reset_probe_keeps_99_percent_low_until_a_limit_error(self):
        for provider, group in (("codex", None), ("antigravity", "Test models")):
            with self.subTest(provider=provider), tempfile.TemporaryDirectory() as tmp:
                assets_path = os.path.join(tmp, "assets.yaml")
                _write(assets_path, f"version: 1\nproviders:\n  - id: {provider}\n    manual_reset: true\n")
                usage = {"used_percent": 99, "window": "5h", "resets_at": "2026-11-21T02:00:00Z"}
                result = {"groups": [{"name": group, "models": ["gemini-4-neon"], **usage}]} if group else usage
                if group:
                    usage = result["groups"][0]

                def probe():
                    with mock.patch.object(orch, f"probe_{provider}", return_value=(result, None)):
                        return _run(orch.probe, _probe(assets_path, provider=provider))

                def persisted():
                    p = orch.load_file(assets_path)["providers"][0]
                    return p, p["groups"][0] if group else p

                rc, out = probe()
                self.assertEqual(rc, 3, out)
                self.assertIn(f"{provider}: low", out)
                p, scope = persisted()
                self.assertEqual(p["status"], "low")
                self.assertEqual(scope["status"], "low")
                self.assertEqual(scope["used_percent"], 99)
                self.assertNotIn("exhausted_until", scope)

                # Even a drop from a threshold-crossing reading keeps a real, active lock.
                usage["used_percent"] = 100
                rc, out = probe()
                self.assertEqual(rc, 3, out)
                rc, out = _run(orch.exhaust, _exh(assets_path, provider, "Limit reached. Resets in 2h.", group=group))
                self.assertEqual(rc, 3, out)
                self.assertIn(f"manual reset for {provider}", out)
                usage["used_percent"] = 99
                rc, out = probe()
                self.assertEqual(rc, 4, out)
                p, scope = persisted()
                self.assertEqual(p["status"], "exhausted")
                self.assertEqual(scope["status"], "exhausted")
                self.assertIn("exhausted_until", scope)

    def test_scheduled_resume_when_no_candidate_left_deduplicates_and_excludes_emergency_and_pay_per_use(self):
        with tempfile.TemporaryDirectory() as tmp:
            assets_path = os.path.join(tmp, "assets.yaml")
            with open(assets_path, "w", encoding="utf-8") as fh:
                fh.write(
                    "version: 1\n"
                    "providers:\n"
                    "  - id: claude\n"
                    "    policy: preserve\n"
                    "    status: exhausted\n"
                    "    exhausted_until: 2026-11-23T08:00:00+00:00\n"
                    "  - id: antigravity\n"
                    "    policy: spend-first\n"
                    "    status: exhausted\n"
                    "    exhausted_until: 2026-11-21T00:13:07+00:00\n"
                    "    groups:\n"
                    '      - name: "Gemini Models"\n'
                    "        models: [gemini-4-neon]\n"
                    "        status: exhausted\n"
                    "        used_percent: 99.3\n"
                    "        window: 5h\n"
                    "        resets_at: 2026-11-21T00:13:07+00:00\n"
                    "  - id: openai-api\n"
                    "    policy: avoid\n"
                    "    pay_per_use: true\n"
                    "    status: ok\n"
                )

            # Even with emergency (claude-fable-5-2) and pay-per-use (openai-api:gpt-6-2-sol) in available,
            # select exits 4, computes earliest reset from non-emergency/non-pay-per-use tier candidates
            # (2026-11-21T00:13:07+00:00 + 2m = 2026-11-21T00:15:07+00:00), and records kind: resume once.
            sel_args = _Args(
                assets=assets_path,
                catalog=CATALOG_PATH,
                now="2026-11-20T21:00:00Z",
                complexity="hard",
                risk="low",
                available="claude:claude-opus-5-5,claude:claude-fable-5-2,antigravity:gemini-4-neon,openai-api:gpt-6-2-sol",
                ui=False,
                fail_on_low=False,
                prefer_family=None,
                fallback=None,
                ref="thread-child-1",
            )
            buf1 = io.StringIO()
            with contextlib.redirect_stdout(buf1):
                rc1 = orch.select(sel_args)
            self.assertEqual(rc1, 4)
            out1 = buf1.getvalue()
            self.assertIn("SCHEDULE_RESUME", out1)
            self.assertIn("2026-11-21T00:13:07+00:00", out1)
            self.assertIn("2026-11-21T00:15:07+00:00", out1)
            self.assertIn("followup recorded: [resume] thread-child-1 (needs T3, after 2026-11-21T00:15:07+00:00)", out1)

            fus = orch.load_file(assets_path).get("followups") or []
            self.assertEqual(len(fus), 1)
            self.assertEqual(
                fus[0],
                {
                    "kind": "resume",
                    "ref": "thread-child-1",
                    "recorded_at": "2026-11-20T21:00:00+00:00",
                    "needs": "T3",
                    "after": "2026-11-21T00:15:07+00:00",
                    "on_recovery": True,
                },
            )

            # Second conversation / retry with same ref does not schedule a duplicate
            buf2 = io.StringIO()
            with contextlib.redirect_stdout(buf2):
                rc2 = orch.select(sel_args)
            self.assertEqual(rc2, 4)
            self.assertIn("followup already scheduled: [resume] thread-child-1", buf2.getvalue())
            self.assertEqual(len(orch.load_file(assets_path).get("followups") or []), 1)

            # Before reset: followups --due does not mark it due (even if pay-per-use or emergency is in available)
            fu_before = _Args(
                assets=assets_path,
                catalog=CATALOG_PATH,
                now="2026-11-20T22:00:00Z",
                available="claude:claude-fable-5-2,openai-api:gpt-6-2-sol,antigravity:gemini-4-neon",
                due=True,
                add=False,
                done=None,
            )
            buf_before = io.StringIO()
            with contextlib.redirect_stdout(buf_before):
                self.assertEqual(orch.followups_cmd(fu_before), 0)
            _assert_none_due(self, buf_before.getvalue())

            # After antigravity resets (2026-11-21T00:16:00Z): due when antigravity:gemini-4-neon is in available
            fu_after = _Args(
                **{
                    **fu_before.__dict__,
                    "now": "2026-11-21T00:16:00Z",
                    "available": "antigravity:gemini-4-neon",
                }
            )
            buf_after = io.StringIO()
            with contextlib.redirect_stdout(buf_after):
                self.assertEqual(orch.followups_cmd(fu_after), 0)
            self.assertIn("followup due: [resume] thread-child-1 (needs T3; usable via antigravity (Gemini Models))", buf_after.getvalue())

            # Clear when the child resumes
            fu_done = _Args(**{**fu_after.__dict__, "done": "thread-child-1", "due": False})
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(orch.followups_cmd(fu_done), 0)
            self.assertFalse(orch.load_file(assets_path).get("followups"))

    def test_expired_group_lockout_clears_once_without_duplicate_provider_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            assets_path = os.path.join(tmp, "assets.yaml")
            with open(assets_path, "w", encoding="utf-8") as fh:
                fh.write(
                    "version: 1\n"
                    "providers:\n"
                    "  - id: antigravity\n"
                    "    policy: spend-first\n"
                    "    status: exhausted\n"
                    "    exhausted_until: 2026-11-21T00:13:07+00:00\n"
                    "    groups:\n"
                    '      - name: "Gemini Models"\n'
                    "        models: [gemini-4-neon]\n"
                    "        status: exhausted\n"
                    "        used_percent: 99.3\n"
                    "        window: 5h\n"
                    "        resets_at: 2026-11-21T00:13:07+00:00\n"
                )
            probe_args = _Args(
                assets=assets_path,
                catalog=CATALOG_PATH,
                now="2026-11-21T00:20:00Z",
                provider=None,
                low_threshold=None,
                exhausted_threshold=None,
                available=None,
            )
            buf1 = io.StringIO()
            with mock.patch("orch._infer_probe", return_value=None), contextlib.redirect_stdout(buf1):
                self.assertEqual(orch.probe(probe_args), 0)
            lines1 = [l for l in buf1.getvalue().splitlines() if "expired lockout cleared" in l]
            self.assertEqual(lines1, ["antigravity (Gemini Models): expired lockout cleared -> ok"])

            # Running probe a second time produces no duplicate recovery line
            buf2 = io.StringIO()
            with mock.patch("orch._infer_probe", return_value=None), contextlib.redirect_stdout(buf2):
                self.assertEqual(orch.probe(probe_args), 0)
            self.assertNotIn("expired lockout cleared", buf2.getvalue())


class TestSupervisionAndCheckpointsExtensions(unittest.TestCase):
    def setUp(self):
        self.catalog = orch.load_file(CATALOG_PATH)

    def test_deferred_launch_until_specific_provider_and_group_renews_enforces_tier(self):
        with tempfile.TemporaryDirectory() as tmp:
            assets_path = os.path.join(tmp, "assets.yaml")
            with open(assets_path, "w", encoding="utf-8") as fh:
                fh.write(
                    "version: 1\n"
                    "providers:\n"
                    "  - id: claude\n"
                    "    policy: preserve\n"
                    "    status: ok\n"
                    "  - id: claude-extra\n"
                    "    policy: normal\n"
                    "    status: exhausted\n"
                    "    exhausted_until: 2026-11-25T00:00:00+00:00\n"
                    "  - id: antigravity\n"
                    "    policy: spend-first\n"
                    "    status: ok\n"
                    "    groups:\n"
                    '      - name: "Gemini Models"\n'
                    "        models: [gemini-4-neon, gemini-4-hydrogen]\n"
                    "        status: exhausted\n"
                    "        used_percent: 100\n"
                    "        window: 7d\n"
                    "        resets_at: 2026-11-26T00:00:00+00:00\n"
                    '      - name: "Claude and GPT models"\n'
                    "        models: [claude-opus-5-5, claude-sonnet-5-5]\n"
                    "        status: ok\n"
                    "        used_percent: 20\n"
                    "        window: 7d\n"
                    "        resets_at: 2026-11-27T00:00:00+00:00\n"
                )

            # Bare provider:<id> is not accepted as a valid match
            self.assertEqual(
                orch.find_usable_in_available(
                    self.catalog,
                    orch.load_file(assets_path),
                    orch.get_now("2026-11-25T00:05:00Z"),
                    "provider:claude-extra",
                    ["claude-extra:claude-opus-5-5"],
                ),
                [],
            )
            self.assertEqual(
                orch.find_usable_in_available(
                    self.catalog,
                    orch.load_file(assets_path),
                    orch.get_now("2026-11-25T00:05:00Z"),
                    "claude-extra",
                    ["claude-extra:claude-opus-5-5"],
                ),
                [],
            )

            # Record provider+tier followup and grouped provider+group+tier followup
            for ref, needs, after in (
                ("batch-deferred-1", "provider:claude-extra/T3", "2026-11-25T00:02:00+00:00"),
                ("batch-gemini-group", "provider:antigravity/Gemini Models/T3", "2026-11-26T00:02:00+00:00"),
            ):
                add_args = _Args(
                    assets=assets_path,
                    catalog=CATALOG_PATH,
                    now="2026-11-20T21:00:00Z",
                    due=False,
                    add=True,
                    kind="resume",
                    ref=ref,
                    needs=needs,
                    after=after,
                    done=None,
                    available=None,
                )
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(orch.followups_cmd(add_args), 0)

            # At 2026-11-21: claude-extra is exhausted, and antigravity's Gemini Models group is exhausted
            # (even though primary claude AND antigravity's Claude and GPT models group are both ok!) -> neither due
            due_before = _Args(
                assets=assets_path,
                catalog=CATALOG_PATH,
                now="2026-11-21T12:00:00Z",
                due=True,
                add=False,
                done=None,
                available="claude:claude-opus-5-5,claude-extra:claude-opus-5-5,antigravity:claude-opus-5-5,antigravity:gemini-4-neon",
            )
            buf_before = io.StringIO()
            with contextlib.redirect_stdout(buf_before):
                self.assertEqual(orch.followups_cmd(due_before), 0)
            _assert_none_due(self, buf_before.getvalue())

            # At 2026-11-25T00:05:00Z: claude-extra has renewed, but if only below-T3 Haiku is available on claude-extra, still not due
            due_below_tier = _Args(
                **{
                    **due_before.__dict__,
                    "now": "2026-11-25T00:05:00Z",
                    "available": "claude-extra:claude-haiku-5-5,antigravity:claude-opus-5-5,antigravity:gemini-4-neon",
                }
            )
            buf_below = io.StringIO()
            with contextlib.redirect_stdout(buf_below):
                self.assertEqual(orch.followups_cmd(due_below_tier), 0)
            _assert_none_due(self, buf_below.getvalue())

            # With T3-meeting model on claude-extra at 2026-11-25T00:05:00Z: batch-deferred-1 is due, while batch-gemini-group is still not due
            due_mid = _Args(
                **{
                    **due_before.__dict__,
                    "now": "2026-11-25T00:05:00Z",
                }
            )
            buf_mid = io.StringIO()
            with contextlib.redirect_stdout(buf_mid):
                self.assertEqual(orch.followups_cmd(due_mid), 0)
            self.assertIn(
                "followup due: [resume] batch-deferred-1 (needs provider:claude-extra/T3; usable via claude-extra)",
                buf_mid.getvalue(),
            )
            self.assertNotIn("batch-gemini-group", buf_mid.getvalue())

            # At 2026-11-26T00:05:00Z: antigravity's Gemini Models group resets -> batch-gemini-group is now due too
            due_after = _Args(**{**due_before.__dict__, "now": "2026-11-26T00:05:00Z"})
            buf_after = io.StringIO()
            with contextlib.redirect_stdout(buf_after):
                self.assertEqual(orch.followups_cmd(due_after), 0)
            self.assertIn(
                "followup due: [resume] batch-gemini-group (needs provider:antigravity/Gemini Models/T3; usable via antigravity (Gemini Models))",
                buf_after.getvalue(),
            )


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
            rc, out = _run(orch.select, _sel(ap, "claude:claude-opus-5-5"))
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

class TestClaudeUsageCache(unittest.TestCase):
    T0 = datetime(2026, 11, 21, 4, 55, tzinfo=timezone.utc)
    BODY = {"five_hour": {"utilization": 31, "resets_at": "2026-11-21T09:00:00Z"}}

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cdir = os.path.join(tmp.name, "claude")
        os.makedirs(self.cdir)
        with open(os.path.join(self.cdir, ".credentials.json"), "w") as fh:
            json.dump({"claudeAiOauth": {"accessToken": "sk-secret-token"}}, fh)
        self.tmp = tmp.name
        self.cache_dir = os.path.join(tmp.name, "usage-cache")

    def cfg(self, **kw):
        return {"config_dir": self.cdir, "_cache_dir": self.cache_dir, **kw}

    def cache_files(self):
        return [os.path.join(self.cache_dir, f) for f in sorted(os.listdir(self.cache_dir))]

    def at(self, seconds):
        return self.T0 + timedelta(seconds=seconds)

    def ok(self):
        resp = mock.MagicMock()
        resp.__enter__.return_value.read.return_value = json.dumps(self.BODY).encode()
        return resp

    def err(self, msg):
        return urllib.error.URLError(msg)

    def http_error(self, status, message, headers):
        response = urllib.error.HTTPError("u", status, message, headers, None)
        self.addCleanup(response.close)
        return response

    def err429(self, retry_after=None):
        hdrs = {"Retry-After": retry_after} if retry_after else {}
        return self.http_error(429, "Too Many", hdrs)

    def probe(self, seconds, effects, **kw):
        with mock.patch("urllib.request.urlopen", side_effect=effects) as m:
            out = orch.probe_claude(self.cfg(**kw), self.at(seconds))
        return out, m.call_count

    def test_cache_hit_makes_no_request(self):
        (res, _), n = self.probe(0, [self.ok()])
        self.assertEqual((res["used_percent"], n), (31, 1))
        (res2, note), n2 = self.probe(299, [])
        self.assertEqual((res2, note, n2), (res, None, 0))

    def test_probe_writes_each_window_and_keeps_the_last_blocking_reset(self):
        self.BODY = {
            "five_hour": {"utilization": 100, "resets_at": "2026-11-21T05:30:00Z"},
            "seven_day": {"utilization": 99, "resets_at": "2026-11-25T15:00:00Z"},
        }
        ap = os.path.join(self.tmp, "assets.yaml")
        orch.edit_provider(ap, "provider-a", {"status": "ok"}, now=self.T0)
        cfg = {"kind": "claude", "config_dir": self.cdir}
        with mock.patch.object(orch, "_infer_probe", return_value=cfg), mock.patch(
            "urllib.request.urlopen", return_value=self.ok()
        ):
            rc, out = _run(orch.probe, _probe(ap, now=self.T0.isoformat(), provider="provider-a"))
        self.assertEqual(rc, 4, out)
        data = orch.load_file(ap)
        pool = data["providers"][0]
        self.assertEqual({w["window"]: w["used_percent"] for w in pool["windows"]}, {"5h": 100, "7d": 99})
        self.assertEqual(pool["exhausted_until"], "2026-11-25T15:00:00+00:00")
        self.assertEqual(orch.provider_state(data, "provider-a", self.at(3600))[1], "exhausted")
        self.assertEqual(orch.provider_state(data, "provider-a", self.at(7 * 86400))[1], "ok")

    def test_non_summary_window_reset_invalidates_the_cache(self):
        self.BODY = {
            "five_hour": {"utilization": 12, "resets_at": "2026-11-21T05:00:00Z"},
            "seven_day": {"utilization": 43, "resets_at": "2026-11-28T00:00:00Z"},
        }
        self.probe(0, [self.ok()])
        (res, note), n = self.probe(301, [self.ok()], _cache_ttl=3600)
        self.assertEqual((note, n), (None, 1))
        self.assertEqual([w["window"] for w in res["windows"]], ["7d"])

    def test_ttl_expiry_requests_again(self):
        self.probe(0, [self.ok()])
        (res, _), n = self.probe(301, [self.ok()])
        self.assertEqual((res["used_percent"], n), (31, 1))

    def test_429_retry_after_backs_off_and_reports_last_known(self):
        self.probe(0, [self.ok()])
        (res, note), n = self.probe(400, [self.err429("900")])
        self.assertIsNone(res)
        self.assertEqual(n, 1)
        self.assertEqual(
            note, "unverified (HTTP 429, backing off until 05:16Z); last known 31% of 5h at 04:55Z"
        )
        (res, note2), n2 = self.probe(800, [], _fresh=True)
        self.assertEqual((res, n2), (None, 0))
        self.assertIn("backing off until 05:16Z", note2)
        (res, _), n3 = self.probe(1400, [self.ok()])
        self.assertEqual((res["used_percent"], n3), (31, 1))
        (res, note), n4 = self.probe(1400 + 400, [self.err("boom")])
        self.assertEqual((res, n4), (None, 1), "backoff cleared by the success")
        self.assertNotIn("backing off", note)

    def test_429_http_date_and_default_backoff(self):
        cases = [
            ("Sat, 21 Nov 2026 05:00:00 GMT", "05:00Z"),
            ("Sat, 21 Nov 2026 05:00:00 -0000", "05:00Z"),
            (None, "05:05Z"),
            ("soon", "05:05Z"),
            ("\u00b3", "05:05Z"),
            ("9" * 30, "04:55Z"),  # capped at one day: renders the same clock time tomorrow
        ]
        for retry_after, until in cases:
            with self.subTest(retry_after=retry_after):
                shutil.rmtree(self.cache_dir, ignore_errors=True)
                (_, note), _ = self.probe(0, [self.err429(retry_after)])
                self.assertEqual(note, f"unverified (HTTP 429, backing off until {until})")

    def test_non_429_error_reports_last_known_without_backoff(self):
        self.probe(0, [self.ok()])
        for err in (self.err("boom"), self.http_error(500, "x", {})):
            (res, note), n = self.probe(400, [err])
            self.assertEqual((res, n), (None, 1))
            self.assertIn("last known 31% of 5h at 04:55Z", note)
        (res, _), n = self.probe(401, [self.ok()])
        self.assertEqual((res["used_percent"], n), (31, 1))

    def test_config_dirs_keep_separate_entries(self):
        other = os.path.join(self.tmp, "claude-work")
        shutil.copytree(self.cdir, other)
        self.probe(0, [self.ok()])
        self.probe(0, [self.err429()], config_dir=other)
        self.assertEqual(len(self.cache_files()), 2)
        (res, _), n = self.probe(10, [])
        self.assertEqual((res["used_percent"], n), (31, 0))
        (res, note), n = self.probe(10, [], config_dir=other)
        self.assertEqual((res, n), (None, 0))
        self.assertIn("backing off", note)

    def test_cached_result_past_its_reset_is_refetched(self):
        self.probe(0, [self.ok()])
        (_, _), n = self.probe(10, [self.ok()], _cache_ttl=10**6)
        self.assertEqual(n, 0)
        later = (datetime(2026, 11, 21, 9, 0, 1, tzinfo=timezone.utc) - self.T0).total_seconds()
        (res, note), n = self.probe(later, [self.err("boom")], _cache_ttl=10**6)
        self.assertEqual((res, n), (None, 1))

    def test_429_without_prior_data(self):
        (res, note), n = self.probe(0, [self.err429()])
        self.assertEqual((res, n), (None, 1))
        self.assertNotIn("last known", note)
        (res, note), n = self.probe(60, [])
        self.assertEqual((res, n), (None, 0))
        self.assertIn("backing off", note)

    def test_corrupt_cache_is_ignored(self):
        os.makedirs(self.cache_dir)
        key = orch.hashlib.sha256(self.cdir.encode()).hexdigest()[:16]
        with open(os.path.join(self.cache_dir, f"claude-{key}.json"), "w") as fh:
            fh.write("{not json")
        (res, _), n = self.probe(0, [self.ok()])
        self.assertEqual((res["used_percent"], n), (31, 1))

    def test_fresh_bypasses_ttl_only(self):
        self.probe(0, [self.ok()])
        (res, _), n = self.probe(10, [self.ok()], _fresh=True)
        self.assertEqual((res["used_percent"], n), (31, 1))

    def test_cache_outlives_probe_without_assets_file(self):
        ap = os.path.join(self.tmp, "assets.yaml")
        cfg = {"kind": "claude", "config_dir": self.cdir}
        args = _probe(ap, now="2026-11-21T04:55:00Z", provider="claude")
        args.fresh = False
        with mock.patch.object(orch, "_infer_probe", return_value=cfg), mock.patch(
            "urllib.request.urlopen", side_effect=[self.ok()]
        ) as m:
            _, first = _run(orch.probe, args)
            _, second = _run(orch.probe, args)
        self.assertEqual(m.call_count, 1)
        self.assertFalse(os.path.exists(ap))
        self.assertEqual(len(self.cache_files()), 1)
        self.assertNotIn("sk-secret-token", first + second)

    def test_token_never_written_to_cache(self):
        self.probe(0, [self.ok()])
        self.probe(400, [self.err429()])
        for path in self.cache_files():
            with open(path) as fh:
                self.assertNotIn("sk-secret-token", fh.read())


def _fail(message, ref="item-1", ledger=None, known=None, assets=None, full=True):
    return _Args(
        message=message, ref=ref, ledger=ledger, known=known, assets=assets, now="2026-11-20T21:00:00Z", full=full
    )


def _log_failure(ledger, ref, fclass, outcome="failed"):
    return _Args(
        assets=None, ledger=ledger, now="2026-11-20T21:00:00Z", event="complete", complexity="hard", risk="low",
        ui=False, surface="subagent", provider="codex", model="gpt-6-2-sol", effort="high", reviewer=None,
        outcome=outcome, findings=None, repo="demo", provisional=False, ref=ref, failure_class=fclass,
    )


class TestFailureCommand(unittest.TestCase):
    """`orch.py failure` maps a child's error text to class, retries and one action (references/supervision.md)."""

    def run_failure(self, args):
        rc, out = _run(orch.failure_cmd, args)
        lines = out.rstrip("\n").split("\n")
        self.assertTrue(lines[-1].startswith("action: "), out)
        return rc, {k: v for k, _, v in (ln.partition(": ") for ln in lines)}, out

    def ledger(self, tmp, entries):
        path = os.path.join(tmp, "ledger.jsonl")
        for ref, fclass, *outcome in entries:
            _run(orch.log_cmd, _log_failure(path, ref, fclass, *outcome))
        return path

    def test_quota_parses_reset_and_points_to_exhaust(self):
        rc, f, _ = self.run_failure(_fail("You've hit your weekly limit \u00b7 resets Nov 23, 3am (America/New_York)"))
        self.assertEqual(rc, 0)
        self.assertEqual(f["class"], "quota")
        self.assertEqual(f["resets"], "2026-11-23T03:00:00-05:00")
        self.assertEqual(f["retries"], "0/2")
        self.assertEqual(f["log"], "--event complete --outcome quota --failure-class quota --ref item-1")
        self.assertEqual(
            f["action"],
            "quota (resets 2026-11-23T03:00:00-05:00): if the limit is the model provider's, run orch.py exhaust <provider> \"<error text>\" "
            "(add --model or --group per references/quota-errors.md) and follow the quota order in references/harnesses.md; "
            "otherwise treat it as infra: rerun once",
        )

    def test_compact_output_keeps_the_log_flags_and_the_action(self):
        rc, out = _run(orch.failure_cmd, _fail("You've hit your weekly limit \u00b7 resets Nov 23, 3am (America/New_York)", full=False))
        lines = out.rstrip("\n").split("\n")
        self.assertEqual(rc, 0)
        self.assertEqual(len(lines), 2, out)
        self.assertEqual(lines[0], "log: --event complete --outcome quota --failure-class quota --ref item-1")
        self.assertTrue(lines[1].startswith("action: quota (resets 2026-11-23T03:00:00-05:00): "), out)

    def test_quota_failure_and_exhaust_share_the_configured_zone(self):
        with tempfile.TemporaryDirectory() as tmp:
            assets = Path(tmp) / "assets.yaml"
            message = "Quota limit reached. Try again at 4:10 PM\nUpgrade for more usage."
            for zone, reset, until in (
                ("Etc/GMT+5", "2026-11-20T16:10:00-05:00", "2026-11-20T16:10:00-05:00"),
                ("Invalid/Zone", "unknown", "2026-11-20T22:00:00+00:00"),
            ):
                with self.subTest(zone=zone):
                    assets.write_text(f"preferences:\n  quota_reset_timezone: {zone}\n"
                                      "providers:\n  - id: pool-a\n  - id: pool-b\n", encoding="utf-8")
                    _, failure, _ = self.run_failure(_fail(message, ledger=str(Path(tmp) / "ledger.jsonl"),
                                                           assets=str(assets)))
                    self.assertEqual(failure["resets"], reset)
                    rc, out = _run(orch.exhaust, _Args(provider="pool-a", message=message, assets=str(assets),
                                                       now="2026-11-20T21:00:00Z"))
                    self.assertEqual(rc, 0, out)
                    pools = orch.load_file(assets)["providers"]
                    self.assertEqual(pools[0]["exhausted_until"], until)
                    self.assertNotIn("exhausted_until", pools[1])

    def test_quota_without_a_reset_time(self):
        _, f, _ = self.run_failure(_fail("429 Too Many Requests: rate limit exceeded"))
        self.assertEqual((f["class"], f["resets"]), ("quota", "unknown"))

    def test_infra_signatures_get_one_rerun(self):
        for text in (
            "fetch failed: ETIMEDOUT 10.0.0.1:443", "read ECONNRESET", "HTTP 502 Bad Gateway", "503 Service Unavailable",
            "504 gateway timeout", "The runner lost communication with the server",
        ):
            _, f, _ = self.run_failure(_fail(text))
            self.assertEqual(f["class"], "infra", text)
            self.assertEqual(
                f["action"],
                "rerun the failed job or command once (references/verification.md); "
                "if it fails again, diagnose it as a real failure",
            )

    def test_context_cap_starts_a_narrower_replacement(self):
        for text in ("prompt is too long: 250001 tokens", "context length exceeded", "Reached maximum context", "stopped: max turns reached"):
            _, f, _ = self.run_failure(_fail(text))
            self.assertEqual(f["class"], "context-cap", text)
        self.assertEqual(f["log"], "--event complete --outcome failed --failure-class context-cap --ref item-1")
        self.assertEqual(
            f["action"],
            "confirm the old child stopped (references/supervision.md), then start a replacement with the partial "
            "results (branch, commit, last completed step) and a narrower scope covering only the remaining work",
        )

    def test_tool_error_retries_once_then_switches_model(self):
        for text in ("InputValidationError: missing field", "tool error: Edit failed", "spawn git ENOENT"):
            _, f, _ = self.run_failure(_fail(text))
            self.assertEqual((f["class"], f["action"]), ("tool", "retry once on the same model"), text)
        with tempfile.TemporaryDirectory() as tmp:
            led = self.ledger(tmp, [("item-1", "tool")])
            _, f, _ = self.run_failure(_fail("tool error: boom", ledger=led))
            self.assertEqual(f["retries"], "1/2")
            self.assertEqual(
                f["action"], "rerun select with the failing model removed from --available and dispatch its candidate"
            )

    def test_unknown_retries_once(self):
        _, f, _ = self.run_failure(_fail("something odd happened"))
        self.assertEqual((f["class"], f["retries"], f["action"]), ("unknown", "0/2", "retry once"))
        self.assertEqual(f["log"], "--event complete --outcome failed --failure-class unknown --ref item-1")

    def test_two_failed_retries_stop_and_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            led = self.ledger(tmp, [("item-1", "tool"), ("item-1", "unknown")])
            for text, cls in (("weird", "unknown"), ("tool error: x", "tool"), ("context length exceeded", "context-cap")):
                _, f, _ = self.run_failure(_fail(text, ledger=led))
                self.assertEqual((f["class"], f["retries"]), (cls, "2/2"))
                self.assertEqual(
                    f["action"],
                    "stop retrying item-1 and report it to the user with the evidence "
                    "(error text, last messages, ledger lines)",
                )

    def test_only_retry_classes_for_the_same_ref_count(self):
        with tempfile.TemporaryDirectory() as tmp:
            led = self.ledger(
                tmp,
                [("item-1", "quota"), ("item-1", "infra"), ("item-1", None), ("other", "tool"), ("other", "tool"), ("item-1", "unknown")],
            )
            _, f, _ = self.run_failure(_fail("weird", ledger=led))
            self.assertEqual((f["retries"], f["action"]), ("1/2", "retry once"))
            _, f, _ = self.run_failure(_fail("ETIMEDOUT", ledger=led))
            self.assertEqual(f["retries"], "1/2")
            self.assertTrue(f["action"].startswith("rerun the failed job"))

    def test_quota_and_infra_never_stop_at_the_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            led = self.ledger(tmp, [("item-1", "tool"), ("item-1", "tool")])
            _, f, _ = self.run_failure(_fail("rate limit reached, try again in 2h", ledger=led))
            self.assertEqual((f["class"], f["retries"]), ("quota", "2/2"))
            self.assertTrue(f["action"].startswith("quota (resets "))
            self.assertIn("if the limit is the model provider's", f["action"])

    def test_known_failures_win_over_every_class(self):
        known = ["eslint exploded=>run npm ci once, then rerun", "ETIMEDOUT=>never reached"]
        _, f, _ = self.run_failure(_fail("prompt is too long; eslint exploded", known=known))
        self.assertEqual((f["class"], f["known"], f["action"]), ("infra", "eslint exploded", "run npm ci once, then rerun"))
        with tempfile.TemporaryDirectory() as tmp:
            led = self.ledger(tmp, [("item-1", "tool"), ("item-1", "tool")])
            _, f, _ = self.run_failure(_fail("eslint exploded", ledger=led, known=known))
            self.assertEqual(f["action"], "run npm ci once, then rerun")

    def test_bare_numbers_are_not_http_statuses(self):
        for text in ("assert 1 == 2 at line 504", "expected 502 got 200", "AssertionError: 503 != 200"):
            _, f, _ = self.run_failure(_fail(text))
            self.assertEqual(f["class"], "unknown", text)
        for text in ("HTTP 502", "HTTP/1.1 503 upstream", "status: 504", "status code 502", "Bad Gateway", "Service Unavailable"):
            _, f, _ = self.run_failure(_fail(text))
            self.assertEqual(f["class"], "infra", text)

    def test_context_cap_wins_over_infra(self):
        _, f, _ = self.run_failure(_fail("context length exceeded after HTTP 503 retries"))
        self.assertEqual(f["class"], "context-cap")

    def test_third_party_rate_limit_is_quota_with_an_infra_escape(self):
        _, f, _ = self.run_failure(_fail("Rate limited by GitHub API"))
        self.assertEqual(f["class"], "quota")
        self.assertIn("otherwise treat it as infra: rerun once", f["action"])

    def test_tool_switches_model_only_after_a_tool_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            led = self.ledger(tmp, [("item-1", "tool"), ("item-1", "unknown")])
            _, f, _ = self.run_failure(_fail("tool error: boom", ledger=led))
            self.assertEqual((f["retries"], f["action"][:19]), ("2/2", "stop retrying item-"))
        with tempfile.TemporaryDirectory() as tmp:
            led = self.ledger(tmp, [("item-1", "unknown")])
            _, f, _ = self.run_failure(_fail("tool error: boom", ledger=led))
            self.assertEqual((f["retries"], f["action"]), ("1/2", "retry once on the same model"))

    def test_completion_ok_restarts_the_count_for_that_ref(self):
        with tempfile.TemporaryDirectory() as tmp:
            led = self.ledger(tmp, [("item-1", "tool"), ("item-1", "unknown"), ("item-1", None, "ok")])
            _, f, _ = self.run_failure(_fail("weird", ledger=led))
            self.assertEqual((f["retries"], f["action"]), ("0/2", "retry once"))
        with tempfile.TemporaryDirectory() as tmp:  # an infra rerun that passes is not a completion
            led = self.ledger(tmp, [("item-1", "unknown"), ("item-1", "infra", "ok"), ("item-1", "tool")])
            self.assertEqual(self.run_failure(_fail("weird", ledger=led))[1]["retries"], "2/2")

    def test_known_hit_logs_ok_or_failed_like_generic_infra(self):
        _, f, _ = self.run_failure(_fail("eslint exploded", known=["eslint exploded=>run npm ci"]))
        self.assertEqual(f["log"], "--event complete --outcome <ok|failed> --failure-class infra --ref item-1")

    def test_ref_is_required(self):
        rc, out = _run(orch.failure_cmd, _fail("x", ref=None))
        self.assertEqual(rc, 1)
        self.assertEqual(out.rstrip("\n").split("\n")[-1], "action: rerun failure with --ref <item>")

    def test_ref_slug_keeps_every_segment_of_a_relative_label_and_basenames_a_path(self):
        self.assertEqual(orch._clean_ref("PR-42/part a"), "PR-42-part-a")
        self.assertEqual(orch._clean_ref("/home/me/private/item-9/"), "item-9")
        self.assertEqual(orch._clean_ref("~/work/item-9"), "item-9")
        self.assertEqual(orch._clean_ref("../x/item-9"), "item-9")

    def test_known_pattern_must_be_regex_arrow_action(self):
        rc, out = _run(orch.failure_cmd, _fail("x", known=["no arrow"]))
        self.assertEqual(rc, 1)
        self.assertTrue(out.rstrip("\n").split("\n")[-1].startswith("action: fix the --known pattern"))
        rc, _ = _run(orch.failure_cmd, _fail("x", known=["(unclosed=>do it"]))
        self.assertEqual(rc, 1)

    def test_log_records_ref_and_class_without_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            led = os.path.join(tmp, "ledger.jsonl")
            rc, _ = _run(orch.log_cmd, _log_failure(led, "/home/me/private/repo/item-9", "tool"))
            self.assertEqual(rc, 0)
            with open(led, encoding="utf-8") as fh:
                entry = json.loads(fh.read())
            self.assertEqual((entry["ref"], entry["failure_class"]), ("item-9", "tool"))
            self.assertNotIn("/home/me", json.dumps(entry))
            rc, out = _run(orch.log_cmd, _log_failure(led, "x", "bogus"))
            self.assertEqual(rc, 1)
            self.assertIn("invalid failure class", out)


class TestRepoPolicy(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = os.path.join(self.tmp.name, "repo")
        os.makedirs(self.repo)
        self.assets = os.path.join(self.tmp.name, "assets.yaml")

    def put(self, rel, text):
        path = os.path.join(self.repo, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        return path

    def write_assets(self, text):
        with open(self.assets, "w", encoding="utf-8") as fh:
            fh.write(text)

    def run_policy(self, check=False, full=True, assets=None):
        args = _Args(
            repo=self.repo,
            check=check,
            full=full,
            assets=assets or self.assets,
            catalog=CATALOG_PATH,
        )
        return _run_orch(orch.policy_cmd, args)

    def test_no_policy_returns_ok_defaults(self):
        self.put("AGENTS.md", "# AGENTS\n\n- Keep changes small.\n")
        rc, out = self.run_policy(check=True)
        self.assertEqual(rc, 0)
        self.assertEqual(out.strip(), "ok: no policy found (defaults apply)")

    def test_locates_dot_agents_file_before_agents_md(self):
        self.put(".agents/orchestration.md", "# Orchestration\n- Land: `bun run land <pr>`\n")
        self.put("AGENTS.md", "# AGENTS\n\n## Orchestration\n- Land: `make land`\n")
        rc, out = self.run_policy()
        self.assertEqual(rc, 0)
        self.assertIn("policy: .agents/orchestration.md", out)
        self.assertIn("Land: `bun run land <pr>`", out)
        self.assertIn("ok: policy valid (1 field)", out)

    def test_unknown_and_duplicate_keys_error(self):
        self.put(
            "AGENTS.md",
            "# AGENTS\n\n## Orchestration\n"
            "- Implement: build-it\n"
            "- Implement: build-it-again\n"
            "- Mystery: something\n",
        )
        rc, out = self.run_policy()
        self.assertEqual(rc, 1)
        self.assertIn("duplicate policy key 'Implement'", out)
        self.assertIn("unknown policy key 'Mystery'", out)
        self.assertTrue(out.strip().splitlines()[-1].startswith("error: 2 problem(s); action: "))

    def test_models_typed_parsing_and_validation(self):
        self.put("docs/ui-guide.md", "# UI\n")
        self.put(
            "AGENTS.md",
            "## Orchestration\n"
            "- **Models**: UI/UX work → family:anthropic (project standard; follows [UI guide](docs/ui-guide.md)); "
            "SQL migrations → family:openai\n",
        )
        rc, out = self.run_policy(check=True)
        self.assertEqual(rc, 0, out)
        self.assertIn("family:anthropic", out)
        self.assertIn("family:openai", out)

        self.put("AGENTS.md", "## Orchestration\n- Models: UI/UX work → family:unknown-vendor\n")
        rc, out = self.run_policy()
        self.assertEqual(rc, 1)
        self.assertIn("unknown family 'unknown-vendor'", out)
        self.assertIn("Models: ui → family:anthropic", out)

        self.put("AGENTS.md", "## Orchestration\n- Models: UI/UX work → family:anthropic trailing prose\n")
        rc, out = self.run_policy()
        self.assertEqual(rc, 1)
        self.assertIn("unexpected trailing text", out)

    def test_high_risk_typed_parsing_and_source_existence(self):
        self.put("policy/risky-paths.txt", "auth/**\n")
        self.put(
            "AGENTS.md",
            "## Orchestration\n"
            "- `High risk`: db/migrations/**; src/[ab]/*.py; source:policy/risky-paths.txt; class:auth and payments\n",
        )
        rc, out = self.run_policy(check=True)
        self.assertEqual(rc, 0, out)
        self.assertIn("glob: db/migrations/**", out)
        self.assertIn("glob: src/[ab]/*.py", out)
        self.assertIn("source: policy/risky-paths.txt", out)
        self.assertIn("class: auth and payments", out)

        self.put("AGENTS.md", "## Orchestration\n- High risk: source:policy/missing.txt; /abs/path/**; bad***glob; empty[]glob\n")
        rc, out = self.run_policy(check=True)
        self.assertEqual(rc, 1)
        self.assertIn("source file does not exist: policy/missing.txt", out)
        self.assertIn("glob must be repo-relative", out)
        self.assertIn("invalid glob '***'", out)
        self.assertIn("High risk: db/migrations/**; source:<path>; class:<phrase>", out)

    def test_brace_globs_are_not_treated_as_free_text(self):
        self.put("AGENTS.md", "## Orchestration\n- High risk: apps/{web,api}/**\n")
        rc, out = self.run_policy()
        self.assertEqual(rc, 1)
        self.assertIn("brace expansion unsupported", out)
        self.assertIn("list each glob with ';'", out)
        self.assertNotIn("free-text format", out)

    def test_indented_continuations_and_non_bullet_errors(self):
        self.put(
            "AGENTS.md",
            "## Orchestration\n\n"
            "Repository policy for the agent-orchestration skill; it overrides the skill's defaults here.\n\n"
            "- High risk: db/**;\n"
            "  auth/**; billing/**\n",
        )
        rc, out = self.run_policy()
        self.assertEqual(rc, 0, out)
        self.assertIn("glob: db/**", out)
        self.assertIn("glob: auth/**", out)
        self.assertIn("glob: billing/**", out)

        for bad in (
            "## Orchestration\n- High risk: db/**;\nauth/**\n",
            "## Orchestration\n+ Land: make land PR=<n>\n",
            "## Orchestration\n- High risk: db/**\n  - nested\n",
            "## Orchestration\n- Implement: x\nstray prose line between bullets\n- Land: `make land`\n",
        ):
            self.put("AGENTS.md", bad)
            rc, _ = self.run_policy()
            self.assertEqual(rc, 1, bad)

    def test_dual_location_warns_only_when_agents_md_has_bullets(self):
        self.put(".agents/orchestration.md", "# Orchestration\n- Land: `bun run land <pr>`\n")
        self.put("AGENTS.md", "# AGENTS\n\n## Orchestration\nSee [.agents/orchestration.md](.agents/orchestration.md).\n")
        rc, out = self.run_policy()
        self.assertEqual(rc, 0, out)
        self.assertNotIn("warn:", out)

        self.put("AGENTS.md", "# AGENTS\n\n## Orchestration\n- Land: `make land`\n")
        rc, out = self.run_policy()
        self.assertEqual(rc, 0, out)
        self.assertIn("warn: both .agents/orchestration.md and AGENTS.md ## Orchestration exist", out)

    def test_default_repo_resolves_git_toplevel(self):
        _git(self.repo, "init", "-q", "-b", "main")
        self.put(".agents/orchestration.md", "- Known failures: /pod evicted/ => rerun\n")
        sub = os.path.join(self.repo, "packages", "core")
        os.makedirs(sub)
        prev = os.getcwd()
        try:
            os.chdir(sub)
            rc, out = _run_orch(orch.policy_cmd, _Args(repo=None, check=False, full=True, assets=self.assets, catalog=CATALOG_PATH))
            self.assertEqual(rc, 0, out)
            self.assertIn("policy: .agents/orchestration.md", out)
            rc, out = _run_orch(
                orch.failure_cmd,
                _Args(
                    message="pod evicted",
                    ref="PR-1",
                    known=None,
                    repo=None,
                    ledger=os.path.join(self.tmp.name, "ledger.jsonl"),
                    assets=self.assets,
                    now="2026-11-20T21:00:00Z",
                    full=True,
                ),
            )
            self.assertEqual(rc, 0, out)
            self.assertIn("known: pod evicted", out)
        finally:
            os.chdir(prev)

    def test_known_failures_typed_parsing_escapes_flags_and_arrow(self):
        self.put(
            "AGENTS.md",
            "## Orchestration\n"
            "- Known failures: /forge (?:502|503)|runner lost/ => rerun; "
            "/lockfile;corrupt/ => `rm -rf node_modules && npm ci`; /tls\\/reset/ => rerun; /a => b/ => rerun\n",
        )
        rc, out = self.run_policy()
        self.assertEqual(rc, 0, out)
        self.assertIn("/forge (?:502|503)|runner lost/ => rerun", out)
        self.assertIn("/lockfile;corrupt/ => `rm -rf node_modules && npm ci`", out)
        self.assertIn("/tls\\/reset/ => rerun", out)
        self.assertIn("/a => b/ => rerun", out)

        self.put("AGENTS.md", "## Orchestration\n- Known failures: /(unclosed/ => rerun; /ok/ => restart it; /err/i => rerun\n")
        rc, out = self.run_policy()
        self.assertEqual(rc, 1)
        self.assertIn("invalid regex", out)
        self.assertIn("must be 'rerun' or a backticked command", out)
        self.assertIn("flags unsupported; matching is case-insensitive", out)
        self.assertIn("Known failures: /ETIMEDOUT/ => rerun", out)

    def test_source_realpath_must_stay_inside_repo(self):
        outside = os.path.join(self.tmp.name, "outside.txt")
        with open(outside, "w", encoding="utf-8") as fh:
            fh.write("secret\n")
        os.makedirs(os.path.join(self.repo, "policy"), exist_ok=True)
        os.symlink(outside, os.path.join(self.repo, "policy", "link.txt"))
        self.put("AGENTS.md", "## Orchestration\n- High risk: source:policy/link.txt\n")
        rc, out = self.run_policy(check=True)
        self.assertEqual(rc, 1)
        self.assertIn("outside", out)

    def test_check_verifies_relative_links_and_skill_md(self):
        self.put(".agents/skills/build-plan/SKILL.md", "---\nname: build-plan\n---\n")
        self.put("docs/guide.md", "# Guide\n")
        self.put(
            "AGENTS.md",
            "## Orchestration\n"
            "- Implement: [build-plan](.agents/skills/build-plan/SKILL.md) per [guide](docs/guide.md#guide).\n"
            "- Review: [missing](docs/missing.md) and [bad-skill](.agents/skills/nope/SKILL.md).\n",
        )
        rc, out = self.run_policy(check=True)
        self.assertEqual(rc, 1)
        self.assertNotIn("build-plan", [l for l in out.splitlines() if l.startswith("error:")])
        self.assertIn("docs/missing.md", out)
        self.assertIn("SKILL.md", out)

    def test_free_text_format_rejected_and_action_does_not_tell_agent_to_edit(self):
        self.put("policy/risky.txt", "auth/**\n")
        self.put(
            "AGENTS.md",
            "## Orchestration\n"
            "- Models: UI/UX work → Anthropic (team preference).\n"
            "- High risk: database schemas, CI workflows, auth and secrets (see [risk policy](policy/risky.txt)).\n"
            "- Known failures: registry 502 or lost runner → rerun once before investigating\n",
        )
        rc, out = self.run_policy()
        self.assertEqual(rc, 1)
        self.assertIn("Models: free-text format is not supported", out)
        self.assertIn("High risk: free-text format is not supported", out)
        self.assertIn("Known failures: free-text format is not supported", out)
        self.assertNotIn("compat", out)
        self.assertEqual(
            out.strip().splitlines()[-1],
            "error: 3 problem(s); action: proceed with skill defaults for the invalid field(s) and tell the user once (converting is their call; references/repo-policy.md)",
        )

        # A leftover compat flag in assets.yaml no longer enables free text
        self.write_assets("version: 1\ncompat:\n  legacy_orchestration_policy: true\n")
        rc, out = self.run_policy(check=True)
        self.assertEqual(rc, 1)
        self.assertNotIn("warn: legacy", out)

        # failure_cmd ignores free-text Known failures and points at orch.py policy
        rc, out = _run_orch(
            orch.failure_cmd,
            _Args(
                message="registry 502",
                ref="PR-7",
                known=None,
                repo=self.repo,
                ledger=os.path.join(self.tmp.name, "ledger.jsonl"),
                assets=self.assets,
                now="2026-11-20T21:00:00Z",
                full=True,
            ),
        )
        self.assertEqual(rc, 0, out)
        self.assertIn("note: repo Known failures has 1 invalid entry; run orch.py policy", out)
        self.assertNotIn("known: registry 502", out)

    def test_neutral_agents_section_layout(self):
        for sk in ("implement-feature", "code-review", "open-pr"):
            self.put(f".agents/skills/{sk}/SKILL.md", f"---\nname: {sk}\n---\n")
        self.put("docs/release.md", "# Release\n")
        self.put("docs/ui-guide.md", "# UI\n")
        self.put("policy/risky-paths.txt", "auth/**\n")
        self.put(
            "AGENTS.md",
            "## Orchestration\n"
            "- Implement: [implement-feature](.agents/skills/implement-feature/SKILL.md).\n"
            "- Review: [code-review](.agents/skills/code-review/SKILL.md).\n"
            "- PR: [open-pr](.agents/skills/open-pr/SKILL.md).\n"
            "- Land: `make land PR=<n>` per [release guide](docs/release.md#land).\n"
            "- High risk: source:policy/risky-paths.txt; class:payments; class:auth\n"
            "- Models: UI/UX work → family:anthropic (follows [UI guide](docs/ui-guide.md))\n"
            "- Evidence: UI changes → screenshots; API changes → integration tests.\n"
            "- Checkpoints: new screens and public CLI flags.\n",
        )
        rc, out = self.run_policy(check=True)
        self.assertEqual(rc, 0, out)
        self.assertIn("ok: policy valid (8 fields)", out)

    def test_neutral_dot_agents_file_with_pointer_layout(self):
        for sk in ("implement-feature", "code-review", "open-pr"):
            self.put(f".agents/skills/{sk}/SKILL.md", f"---\nname: {sk}\n---\n")
        self.put("docs/release.md", "# Release\n")
        self.put("policy/risky-paths.txt", "deploy/**\n")
        self.put("AGENTS.md", "# AGENTS\n\nRepo policy lives in [.agents/orchestration.md](.agents/orchestration.md).\n")
        self.put(
            ".agents/orchestration.md",
            "# Orchestration\n\n"
            "- Implement: [implement-feature](.agents/skills/implement-feature/SKILL.md).\n"
            "- Review: [code-review](.agents/skills/code-review/SKILL.md).\n"
            "- PR: [open-pr](.agents/skills/open-pr/SKILL.md).\n"
            "- Land: `bun run land <pr>` per [release guide](docs/release.md).\n"
            "- High risk: source:policy/risky-paths.txt; deploy/**; config/**; class:payments; class:auth\n"
            "- Models: UI/UX work → family:anthropic; SQL migrations → family:openai\n"
            "- Known failures: /forge (?:502|503)|lost runner/ => rerun; /lockfile corrupt/ => `npm ci`\n",
        )
        rc, out = self.run_policy(check=True)
        self.assertEqual(rc, 0, out)
        self.assertIn("policy: .agents/orchestration.md", out)
        self.assertIn("ok: policy valid (7 fields)", out)

    def test_retro_land_field_is_a_known_descriptive_key(self):
        self.put(".agents/orchestration.md", "- Land: `bun run land <pr>`\n"
                 "- Retro land: `bun run retro:verify --check-land --dry-run --lane <lane>` on the final HEAD\n")
        rc, out = self.run_policy(check=True)
        self.assertEqual(rc, 0, out)
        self.assertIn("Retro land: `bun run retro:verify --check-land --dry-run --lane <lane>`", out)
        self.assertIn("ok: policy valid (2 fields)", out)

    def test_failure_partial_known_failures_explicit_repo_note_and_non_utf8(self):
        self.put(
            "AGENTS.md",
            "## Orchestration\n"
            "- Known failures: /pod evicted/ => rerun; /(broken/ => rerun\n",
        )
        rc, out = _run_orch(
            orch.failure_cmd,
            _Args(
                message="pod evicted",
                ref="PR-99",
                known=None,
                repo=self.repo,
                ledger=os.path.join(self.tmp.name, "ledger.jsonl"),
                assets=self.assets,
                now="2026-11-20T21:00:00Z",
                full=True,
            ),
        )
        self.assertEqual(rc, 0, out)
        self.assertIn("note: repo Known failures has 1 invalid entry; run orch.py policy", out)
        self.assertIn("known: pod evicted", out)
        policy_rerun_action = out.strip().splitlines()[-1]

        # --known REGEX=>rerun agrees with policy rerun action
        rc, out = _run_orch(
            orch.failure_cmd,
            _Args(
                message="pod evicted",
                ref="PR-99",
                known=["pod evicted=>rerun"],
                repo=self.repo,
                ledger=os.path.join(self.tmp.name, "ledger.jsonl"),
                assets=self.assets,
                now="2026-11-20T21:00:00Z",
                full=True,
            ),
        )
        self.assertEqual(rc, 0, out)
        self.assertEqual(out.strip().splitlines()[-1], policy_rerun_action)

        # Explicit --repo with missing policy prints note; implicit missing policy stays silent
        empty_dir = os.path.join(self.tmp.name, "empty")
        os.makedirs(empty_dir)
        rc, out = _run_orch(
            orch.failure_cmd,
            _Args(
                message="weird",
                ref="PR-99",
                known=None,
                repo=empty_dir,
                ledger=os.path.join(self.tmp.name, "ledger.jsonl"),
                assets=self.assets,
                now="2026-11-20T21:00:00Z",
                full=True,
            ),
        )
        self.assertEqual(rc, 0, out)
        self.assertIn("note: no repo policy found", out)

        # Non-UTF-8 AGENTS.md does not crash failure or policy
        with open(os.path.join(self.repo, "AGENTS.md"), "wb") as fh:
            fh.write(b"\xff\xfe## Orchestration\n- Known failures: /boom/ => rerun\n")
        rc, out = _run_orch(
            orch.failure_cmd,
            _Args(
                message="boom",
                ref="PR-99",
                known=None,
                repo=self.repo,
                ledger=os.path.join(self.tmp.name, "ledger.jsonl"),
                assets=self.assets,
                now="2026-11-20T21:00:00Z",
                full=True,
            ),
        )
        self.assertEqual(rc, 0, out)
        rc, _ = self.run_policy()
        self.assertEqual(rc, 0)

    def test_failure_autoloads_known_failures_from_repo_policy(self):
        self.put(
            "AGENTS.md",
            "## Orchestration\n"
            "- Known failures: /pod evicted/ => rerun; /stale cache/ => `rm -rf .cache && npm test`\n",
        )
        rc, out = _run_orch(
            orch.failure_cmd,
            _Args(
                message="build aborted: pod evicted during step 2",
                ref="PR-99",
                known=None,
                repo=self.repo,
                ledger=os.path.join(self.tmp.name, "ledger.jsonl"),
                assets=self.assets,
                now="2026-11-20T21:00:00Z",
                full=True,
            ),
        )
        self.assertEqual(rc, 0, out)
        self.assertIn("class: infra", out)
        self.assertIn("known: pod evicted", out)
        self.assertTrue(out.strip().splitlines()[-1].startswith("action: rerun"))

        rc, out = _run_orch(
            orch.failure_cmd,
            _Args(
                message="stale cache checksum mismatch",
                ref="PR-99",
                known=None,
                repo=self.repo,
                ledger=os.path.join(self.tmp.name, "ledger.jsonl"),
                assets=self.assets,
                now="2026-11-20T21:00:00Z",
                full=True,
            ),
        )
        self.assertEqual(rc, 0, out)
        self.assertEqual(out.strip().splitlines()[-1], "action: rm -rf .cache && npm test")

        # Explicit --known overrides repo policy
        rc, out = _run_orch(
            orch.failure_cmd,
            _Args(
                message="pod evicted",
                ref="PR-99",
                known=["pod evicted=>drain node"],
                repo=self.repo,
                ledger=os.path.join(self.tmp.name, "ledger.jsonl"),
                assets=self.assets,
                now="2026-11-20T21:00:00Z",
                full=True,
            ),
        )
        self.assertEqual(rc, 0, out)
        self.assertEqual(out.strip().splitlines()[-1], "action: drain node")

class TestDeferGateAndExhaustNext(unittest.TestCase):
    """Audit patterns B, C, D and legitimate holds: orch.py defer, exhaust with selection args, and exhaust --self."""

    NOW = "2026-11-22T02:00:00Z"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def _write_assets(self, text, name="assets.yaml"):
        path = os.path.join(self.tmp.name, name)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        return path

    def _defer(self, assets, **kw):
        defaults = dict(
            ref="item-1",
            role="implementer",
            complexity="standard",
            risk="medium",
            coordination=None,
            available="claudeAgent:claude-opus-5-5,codex:gpt-6-2-sol",
            implementer=None,
            ui=False,
            prefer_family=None,
            below_tier=None,
            user_hold=False,
            needs=None,
            after=None,
            on_recovery=False,
            pool_busy=None,
            pool_cap=2,
            catalog=CATALOG_PATH,
            assets=assets,
            now=self.NOW,
            full=False,
        )
        defaults.update(kw)
        return _run_orch(orch.defer_cmd, _Args(**defaults))

    def _exhaust(self, assets, provider, message, **kw):
        defaults = dict(
            provider=provider,
            message=message,
            group=None,
            model=None,
            is_self=False,
            complexity=None,
            risk=None,
            coordination=None,
            available=None,
            role=None,
            implementer=None,
            ui=False,
            below_tier=None,
            ref=None,
            schedule=None,
            catalog=CATALOG_PATH,
            assets=assets,
            now=self.NOW,
            full=False,
        )
        defaults.update(kw)
        return _run_orch(orch.exhaust, _Args(**defaults))

    def test_pattern_c_defer_refuses_when_dispatch_available_including_low_preserve_pool(self):
        ap = self._write_assets(
            "version: 1\nproviders:\n"
            "  - id: claudeAgent\n    policy: preserve\n    status: low\n"
            "  - id: codex\n    status: exhausted\n    exhausted_until: 2026-11-22T06:50:00+00:00\n"
        )
        rc, out = self._defer(
            ap,
            ref="PR-101",
            complexity="hard",
            risk="high",
            available="claudeAgent:claude-opus-5-5,codex:gpt-6-2-sol",
        )
        self.assertEqual(rc, 5, out)
        last = out.strip().splitlines()[-1]
        self.assertEqual(last, "action: dispatch claudeAgent/claude-opus-5-5 @ xhigh (service_tier=default) now; do not defer PR-101")

    def test_pattern_c_defer_refuses_when_stage_available_and_records_resume(self):
        ap = self._write_assets(
            "version: 1\nproviders:\n"
            "  - id: claudeAgent\n    status: exhausted\n    exhausted_until: 2026-11-22T06:50:00+00:00\n"
            "  - id: codex\n    status: ok\n"
        )
        rc, out = self._defer(
            ap,
            ref="PR-stage",
            complexity="hard",
            risk="high",
            available="claudeAgent:claude-opus-5-5,codex:gpt-6-2-sol",
        )
        self.assertEqual(rc, 5, out)
        self.assertIn("followup recorded: [resume] PR-stage", out)
        last = out.strip().splitlines()[-1]
        self.assertTrue(last.startswith("action: stage: dispatch Phase 1 codex/gpt-6-2-sol @ xhigh (service_tier=default) now;"), out)
        self.assertTrue(last.endswith("; do not defer PR-stage"), out)
        fus = (orch.load_file(ap) or {}).get("followups") or []
        self.assertEqual(len(fus), 1)
        self.assertEqual(fus[0]["kind"], "resume")
        self.assertEqual(fus[0]["ref"], "PR-stage")
        self.assertEqual(fus[0]["after"], "2026-11-22T06:52:00+00:00")

    def test_pattern_b_defer_reviewer_dispatches_same_family_with_degradation_note(self):
        ap = self._write_assets(
            "version: 1\nproviders:\n"
            "  - id: claudeAgent\n    status: ok\n"
            "  - id: codex\n    status: exhausted\n    exhausted_until: 2026-11-22T06:50:00+00:00\n"
        )
        rc, out = self._defer(
            ap,
            ref="PR-rev",
            role="reviewer",
            complexity="standard",
            risk="medium",
            available="claudeAgent:claude-opus-5-5,claudeAgent:claude-sonnet-5-5,codex:gpt-6-2-sol",
            implementer="claudeAgent:claude-opus-5-5",
        )
        self.assertEqual(rc, 5, out)
        self.assertIn("[note] reviewer degraded:", out)
        last = out.strip().splitlines()[-1]
        self.assertIn("claudeAgent/claude-sonnet-5-5 @ high (service_tier=default) now", last)
        self.assertIn("do not defer PR-rev", last)

    def test_correct_hold_when_all_tier_providers_exhausted_passes_through_and_records_followup(self):
        ap = self._write_assets(
            "version: 1\npreferences:\n  below_tier: wait\nproviders:\n"
            "  - id: claudeAgent\n    status: exhausted\n    exhausted_until: 2026-11-22T06:49:20+00:00\n"
            "  - id: codex\n    status: exhausted\n    exhausted_until: 2026-11-22T08:00:00+00:00\n"
            "  - id: antigravity\n    status: exhausted\n    exhausted_until: 2026-11-22T09:00:00+00:00\n"
            "  - id: local-small\n    status: ok\n"
        )
        rc, out = self._defer(
            ap,
            ref="PR-hold",
            complexity="hard",
            risk="high",
            available="claudeAgent:claude-opus-5-5,codex:gpt-6-2-sol,antigravity:gemini-4-neon,local-small:claude-haiku-5-5",
        )
        self.assertEqual(rc, 0, out)
        self.assertIn("followup recorded: [resume] PR-hold", out)
        last = out.strip().splitlines()[-1]
        self.assertEqual(last, "action: hold until 2026-11-22T06:51:20+00:00; follow-up recorded: schedule its wakeup")
        saved = orch.load_file(ap)
        fus = saved.get("followups") or []
        self.assertEqual(len(fus), 1)
        self.assertEqual(fus[0]["kind"], "resume")
        self.assertEqual(fus[0]["ref"], "PR-hold")
        self.assertEqual(fus[0]["after"], "2026-11-22T06:51:20+00:00")

    def test_defer_pool_at_cap_queues_only_when_no_free_pool_and_supports_grouped_pools(self):
        # All three pools ok, only codex at cap -> drops codex and dispatches a free pool instead of queueing!
        ap_multi = self._write_assets(
            "version: 1\nproviders:\n"
            "  - id: claudeAgent\n    status: ok\n"
            "  - id: codex\n    status: ok\n"
            "  - id: antigravity\n    status: ok\n",
            "multi.yaml",
        )
        rc_free, out_free = self._defer(
            ap_multi,
            ref="PR-free",
            complexity="standard",
            risk="medium",
            available="codex:gpt-6-2-sol,claudeAgent:claude-sonnet-5-5,antigravity:gemini-4-neon",
            pool_busy="codex=2",
            pool_cap=2,
        )
        self.assertEqual(rc_free, 5, out_free)
        last_free = out_free.strip().splitlines()[-1]
        self.assertNotIn("codex/", last_free)
        self.assertIn("do not defer PR-free", last_free)

        # Only claudeAgent usable and capped -> queues for next batch without quota follow-up.
        ap = self._write_assets(
            "version: 1\nproviders:\n"
            "  - id: claudeAgent\n    status: ok\n"
            "  - id: codex\n    status: exhausted\n    exhausted_until: 2026-11-22T06:50:00+00:00\n"
        )
        rc, out = self._defer(
            ap,
            ref="PR-batch2",
            complexity="standard",
            risk="medium",
            available="claudeAgent:claude-sonnet-5-5,codex:gpt-6-2-sol",
            pool_busy="claudeAgent=2",
            pool_cap=2,
        )
        self.assertEqual(rc, 0, out)
        last = out.strip().splitlines()[-1]
        self.assertEqual(
            last,
            "action: queue PR-batch2 for the next batch (pool claudeAgent at cap 2/2); treat as a batch cap, not a quota wait",
        )
        self.assertFalse((orch.load_file(ap) or {}).get("followups"))

        # Below cap still refuses deferral.
        rc_low, out_low = self._defer(
            ap,
            ref="PR-batch2",
            complexity="standard",
            risk="medium",
            available="claudeAgent:claude-sonnet-5-5,codex:gpt-6-2-sol",
            pool_busy="claudeAgent=1",
            pool_cap=2,
        )
        self.assertEqual(rc_low, 5, out_low)
        self.assertIn("do not defer PR-batch2", out_low.strip().splitlines()[-1])

        # Grouped provider: Gemini Models capped, Gemini 4 Argon free -> dispatches Argon; when Argon exhausted -> queues naming provider/group.
        ap_grp = self._write_assets(
            "version: 1\nproviders:\n"
            "  - id: antigravity\n    status: ok\n    groups:\n"
            "      - name: Gemini Models\n        models: [gemini-4-neon]\n        status: ok\n        window: 7d\n"
            "      - name: Gemini 4 Argon\n        models: [gemini-4-argon]\n        status: ok\n        window: 7d\n",
            "grp.yaml",
        )
        rc_g1, out_g1 = self._defer(
            ap_grp,
            ref="PR-grp",
            complexity="hard",
            risk="low",
            available="antigravity:gemini-4-neon,antigravity:gemini-4-argon",
            pool_busy="antigravity/Gemini Models=2",
            pool_cap=2,
        )
        self.assertEqual(rc_g1, 5, out_g1)
        self.assertIn("antigravity/gemini-4-argon @ high (service_tier=default) now; do not defer PR-grp", out_g1.strip().splitlines()[-1])

        rc_g2, out_g2 = self._defer(
            ap_grp,
            ref="PR-grp",
            complexity="hard",
            risk="low",
            available="antigravity:gemini-4-neon,antigravity:gemini-4-argon",
            pool_busy="antigravity/Gemini Models=2,antigravity/Gemini 4 Argon=2",
            pool_cap=2,
        )
        self.assertEqual(rc_g2, 0, out_g2)
        self.assertIn("pool antigravity/Gemini Models at cap 2/2", out_g2.strip().splitlines()[-1])

    def test_defer_pool_cap_with_hold_and_with_stage(self):
        # All exhausted + pool-busy -> still holds and records follow-up.
        ap_hold = self._write_assets(
            "version: 1\npreferences:\n  below_tier: wait\nproviders:\n"
            "  - id: claudeAgent\n    status: exhausted\n    exhausted_until: 2026-11-22T06:50:00+00:00\n"
            "  - id: codex\n    status: exhausted\n    exhausted_until: 2026-11-22T08:00:00+00:00\n",
            "cap-hold.yaml",
        )
        rc_h, out_h = self._defer(
            ap_hold,
            ref="PR-cap-hold",
            complexity="hard",
            risk="high",
            available="claudeAgent:claude-opus-5-5,codex:gpt-6-2-sol",
            pool_busy="codex=2",
            pool_cap=2,
        )
        self.assertEqual(rc_h, 0, out_h)
        self.assertIn("followup recorded: [resume] PR-cap-hold", out_h)
        self.assertIn("action: hold until 2026-11-22T06:52:00+00:00", out_h.strip().splitlines()[-1])

        # Stage plan with only claudeAgent=2 busy (Phase 1 pool codex is NOT capped) -> refuses and dispatches Phase 1 on codex!
        ap_stage = self._write_assets(
            "version: 1\nproviders:\n"
            "  - id: claudeAgent\n    status: exhausted\n    exhausted_until: 2026-11-22T06:50:00+00:00\n"
            "  - id: codex\n    status: ok\n",
            "cap-stage.yaml",
        )
        rc_s_free, out_s_free = self._defer(
            ap_stage,
            ref="PR-cap-stage-free",
            complexity="hard",
            risk="high",
            available="claudeAgent:claude-opus-5-5,codex:gpt-6-2-sol",
            pool_busy="claudeAgent=2",
            pool_cap=2,
        )
        self.assertEqual(rc_s_free, 5, out_s_free)
        self.assertIn("stage: dispatch Phase 1 codex/gpt-6-2-sol @ xhigh (service_tier=default) now", out_s_free.strip().splitlines()[-1])
        self.assertIn("do not defer PR-cap-stage-free", out_s_free.strip().splitlines()[-1])

        # Stage candidate pool is capped and no free pool exists -> queues without writing a stage follow-up.
        ap_stage_cap = self._write_assets(
            "version: 1\nproviders:\n"
            "  - id: claudeAgent\n    status: exhausted\n    exhausted_until: 2026-11-22T06:50:00+00:00\n"
            "  - id: codex\n    status: ok\n",
            "cap-stage-2.yaml",
        )
        rc_s, out_s = self._defer(
            ap_stage_cap,
            ref="PR-cap-stage",
            complexity="hard",
            risk="high",
            available="claudeAgent:claude-opus-5-5,codex:gpt-6-2-sol",
            pool_busy="codex=2",
            pool_cap=2,
        )
        self.assertEqual(rc_s, 0, out_s)
        self.assertEqual(
            out_s.strip().splitlines()[-1],
            "action: queue PR-cap-stage for the next batch (pool codex at cap 2/2); treat as a batch cap, not a quota wait",
        )
        self.assertFalse((orch.load_file(ap_stage_cap) or {}).get("followups"))

    def test_defer_pool_cap_preserves_ui_prefer_family_reviewer_and_provider_label(self):
        # N1: --ui with ui_fallback: ask and claude capped (codex free) -> queues on claude, never skips ask gate.
        ap_ui_ask = self._write_assets(
            "version: 1\npreferences:\n  ui_fallback: ask\nproviders:\n"
            "  - id: claude\n    status: ok\n"
            "  - id: codex\n    status: ok\n",
            "cap-ui-ask.yaml",
        )
        rc, out = self._defer(
            ap_ui_ask,
            ref="PR-ui-cap",
            complexity="standard",
            risk="low",
            ui=True,
            available="claude:claude-sonnet-5-5,codex:gpt-6-2-sol",
            pool_busy="claude=2",
            pool_cap=2,
        )
        self.assertEqual(rc, 0, out)
        self.assertNotIn("not offered", out)
        self.assertIn("pool claude at cap 2/2", out.strip().splitlines()[-1])

        # N1: --ui under ui_fallback: proceed with claude capped -> also queues on claude (no silent non-provisional dispatch).
        ap_ui_proc = self._write_assets(
            "version: 1\npreferences:\n  ui_fallback: proceed\nproviders:\n"
            "  - id: claude\n    status: ok\n"
            "  - id: codex\n    status: ok\n",
            "cap-ui-proc.yaml",
        )
        rc_p, out_p = self._defer(
            ap_ui_proc,
            ref="PR-ui-proc",
            complexity="standard",
            risk="low",
            ui=True,
            available="claude:claude-sonnet-5-5,codex:gpt-6-2-sol",
            pool_busy="claude=2",
            pool_cap=2,
        )
        self.assertEqual(rc_p, 0, out_p)
        self.assertIn("pool claude at cap 2/2", out_p.strip().splitlines()[-1])

        # N1: --prefer-family anthropic with claude capped -> queues on claude instead of dispatching codex.
        rc_f, out_f = self._defer(
            ap_ui_proc,
            ref="PR-fam-cap",
            complexity="standard",
            risk="low",
            prefer_family="anthropic",
            available="claude:claude-sonnet-5-5,codex:gpt-6-2-sol",
            pool_busy="claude=2",
            pool_cap=2,
        )
        self.assertEqual(rc_f, 0, out_f)
        self.assertIn("pool claude at cap 2/2", out_f.strip().splitlines()[-1])

        # N1: reviewer with implementer codex and claude capped -> queues on claude, never picks implementer's own model!
        rc_r, out_r = self._defer(
            ap_ui_proc,
            ref="PR-rev-cap",
            role="reviewer",
            complexity="standard",
            risk="medium",
            available="claude:claude-sonnet-5-5,codex:gpt-6-2-sol",
            implementer="codex:gpt-6-2-sol",
            pool_busy="claude=2",
            pool_cap=2,
        )
        self.assertEqual(rc_r, 0, out_r)
        self.assertIn("pool claude at cap 2/2", out_r.strip().splitlines()[-1])

        # N6: provider-level cap on a grouped provider must be labelled as provider only (no group suffix).
        ap_grp = self._write_assets(
            "version: 1\nproviders:\n"
            "  - id: antigravity\n    status: ok\n    groups:\n"
            "      - name: Gemini Models\n        models: [gemini-4-neon]\n        status: ok\n        window: 7d\n",
            "cap-prov-grp.yaml",
        )
        rc_pg, out_pg = self._defer(
            ap_grp,
            ref="PR-prov-cap",
            complexity="hard",
            risk="low",
            available="antigravity:gemini-4-neon",
            pool_busy="antigravity=2",
            pool_cap=2,
        )
        self.assertEqual(rc_pg, 0, out_pg)
        self.assertIn("(pool antigravity at cap 2/2)", out_pg.strip().splitlines()[-1])
        self.assertNotIn("Gemini Models", out_pg.strip().splitlines()[-1])

    def test_defer_user_hold_validation_recording_and_repeat_in_place(self):
        ap = self._write_assets("version: 1\nproviders:\n  - id: codex\n    status: ok\n")
        # Missing --needs -> error rc=1.
        rc_no_needs, out_no_needs = self._defer(
            ap,
            ref="batch-user",
            user_hold=True,
            complexity=None,
            risk=None,
            available=None,
            needs=None,
        )
        self.assertEqual(rc_no_needs, 1, out_no_needs)
        self.assertIn("--needs", out_no_needs.strip().splitlines()[-1])

        # Bad --after -> error rc=1.
        rc_bad_after, out_bad_after = self._defer(
            ap,
            ref="batch-user",
            user_hold=True,
            complexity=None,
            risk=None,
            available=None,
            needs="provider:codex/T3",
            after="not-an-iso-timestamp",
        )
        self.assertEqual(rc_bad_after, 1, out_bad_after)
        self.assertIn("--after", out_bad_after.strip().splitlines()[-1])

        # Valid user hold records resume follow-up.
        rc, out = self._defer(
            ap,
            ref="batch-user",
            user_hold=True,
            complexity=None,
            risk=None,
            available=None,
            needs="provider:codex/T3",
            after="2026-11-23T08:02:00+00:00",
        )
        self.assertEqual(rc, 0, out)
        self.assertIn("followup recorded: [resume] batch-user", out)
        last = out.strip().splitlines()[-1]
        self.assertEqual(last, "action: hold batch-user as the user asked; follow-up recorded: schedule its wakeup")
        fus = orch.load_file(ap).get("followups") or []
        self.assertEqual(len(fus), 1)
        self.assertEqual(fus[0]["kind"], "resume")
        self.assertEqual(fus[0]["ref"], "batch-user")
        self.assertEqual(fus[0]["needs"], "provider:codex/T3")
        self.assertEqual(fus[0]["after"], "2026-11-23T08:02:00+00:00")

        # Repeated identical user hold says follow-up in place.
        rc2, out2 = self._defer(
            ap,
            ref="batch-user",
            user_hold=True,
            complexity=None,
            risk=None,
            available=None,
            needs="provider:codex/T3",
            after="2026-11-23T08:02:00+00:00",
        )
        self.assertEqual(rc2, 0, out2)
        self.assertIn("followup already scheduled: [resume] batch-user", out2)
        self.assertEqual(
            out2.strip().splitlines()[-1],
            "action: hold batch-user as the user asked; follow-up in place: schedule its wakeup",
        )

    def test_defer_user_hold_canonicalizes_needs_and_warns_on_unlisted_provider(self):
        ap = self._write_assets(
            "version: 1\nproviders:\n"
            "  - id: antigravity\n    status: ok\n    groups:\n"
            '      - name: "Gemini Models"\n        models: [gemini-4-neon, gemini-4-hydrogen]\n        status: exhausted\n'
            "        exhausted_until: 2026-11-23T08:00:00+00:00\n"
            "  - id: codex\n    status: ok\n",
            "canon-needs.yaml",
        )
        # Group shorthand + model display-name alias rewrite to canonical group name and model id so _model_matches_need matches.
        rc_g, out_g = self._defer(
            ap,
            ref="user-grp",
            user_hold=True,
            complexity=None,
            risk=None,
            available=None,
            needs="provider:antigravity/Gemini/T4",
            after="2026-11-23T08:02:00+00:00",
        )
        self.assertEqual(rc_g, 0, out_g)
        rc_m, out_m = self._defer(
            ap,
            ref="user-alias",
            user_hold=True,
            complexity=None,
            risk=None,
            available=None,
            needs="GPT-6.2 Sol",
            after="2026-11-23T08:02:00+00:00",
        )
        self.assertEqual(rc_m, 0, out_m)
        by_ref = {fu["ref"]: fu for fu in (orch.load_file(ap).get("followups") or [])}
        self.assertEqual(by_ref["user-grp"]["needs"], "provider:antigravity/Gemini Models/T4")
        self.assertEqual(by_ref["user-alias"]["needs"], "gpt-6-2-sol")

        # Verify find_usable_in_available actually matches both stored canonical needs once renewed.
        cat = orch.load_file(CATALOG_PATH)
        loaded = orch.load_file(ap)
        after_reset = orch.get_now("2026-11-23T08:05:00Z")
        self.assertTrue(
            orch.find_usable_in_available(cat, loaded, after_reset, by_ref["user-grp"]["needs"], ["antigravity:gemini-4-neon"])
        )
        self.assertTrue(
            orch.find_usable_in_available(cat, loaded, after_reset, by_ref["user-alias"]["needs"], ["codex:gpt-6-2-sol"])
        )

        # Model id used as a group name must be rejected rather than stored as a group.
        rc_bad_grp, out_bad_grp = self._defer(
            ap,
            ref="user-bad-grp",
            user_hold=True,
            complexity=None,
            risk=None,
            available=None,
            needs="provider:antigravity/gemini-4-neon/T4",
        )
        self.assertEqual(rc_bad_grp, 1, out_bad_grp)
        self.assertIn("unknown quota group", out_bad_grp)

        # Unlisted provider is allowed with a note (unlisted providers default to ok).
        rc_unlisted, out_unlisted = self._defer(
            ap,
            ref="user-unlisted",
            user_hold=True,
            complexity=None,
            risk=None,
            available=None,
            needs="provider:new-prov/T3",
            after="2026-11-23T08:02:00+00:00",
        )
        self.assertEqual(rc_unlisted, 0, out_unlisted)
        self.assertIn("note: provider new-prov is not in assets.yaml (unlisted providers default to ok)", out_unlisted)
        self.assertIn("followup recorded: [resume] user-unlisted", out_unlisted)

    def test_defer_role_orchestrator_ladder_cap_hold_and_validation(self):
        ap = self._write_assets(
            "version: 1\nproviders:\n"
            "  - id: claudeAgent\n    status: ok\n"
            "  - id: codex\n    status: ok\n",
            "orch-defer.yaml",
        )
        # Usable orchestrator exists -> refuses deferral with rc=5 and names launch target.
        rc, out = self._defer(
            ap,
            ref="orch-1",
            role="orchestrator",
            complexity=None,
            risk=None,
            coordination=2,
            available="claudeAgent:claude-opus-5-5,codex:gpt-6-2-sol",
        )
        self.assertEqual(rc, 5, out)
        self.assertIn("orchestrator tier T3", out)
        self.assertIn("ladder:", out)
        last = out.strip().splitlines()[-1]
        self.assertTrue(last.startswith("action: launch the orchestrator on "), out)
        self.assertIn("; do not defer orch-1;", last)
        self.assertTrue(last.endswith("; log it with --role orchestrator --rubric <rubric>"), out)

        # Only usable orchestrator pool is at cap -> queues for next batch without quota follow-up.
        ap_cap = self._write_assets(
            "version: 1\nproviders:\n"
            "  - id: claudeAgent\n    status: exhausted\n    exhausted_until: 2026-11-22T06:50:00+00:00\n"
            "  - id: codex\n    status: ok\n",
            "orch-cap.yaml",
        )
        rc_cap, out_cap = self._defer(
            ap_cap,
            ref="orch-cap",
            role="orchestrator",
            complexity=None,
            risk=None,
            coordination=2,
            available="claudeAgent:claude-opus-5-5,codex:gpt-6-2-sol",
            pool_busy="codex=2",
            pool_cap=2,
        )
        self.assertEqual(rc_cap, 0, out_cap)
        self.assertEqual(
            out_cap.strip().splitlines()[-1],
            "action: queue orch-cap for the next batch (pool codex at cap 2/2); treat as a batch cap, not a quota wait",
        )
        self.assertFalse((orch.load_file(ap_cap) or {}).get("followups"))

        # All T3 orchestrator models exhausted -> passes through hold and records resume follow-up.
        ap_hold = self._write_assets(
            "version: 1\nproviders:\n"
            "  - id: claudeAgent\n    status: exhausted\n    exhausted_until: 2026-11-22T06:50:00+00:00\n"
            "  - id: codex\n    status: exhausted\n    exhausted_until: 2026-11-22T08:00:00+00:00\n",
            "orch-hold.yaml",
        )
        rc_h, out_h = self._defer(
            ap_hold,
            ref="orch-hold",
            role="orchestrator",
            complexity=None,
            risk=None,
            coordination=2,
            available="claudeAgent:claude-opus-5-5,codex:gpt-6-2-sol",
        )
        self.assertEqual(rc_h, 0, out_h)
        self.assertIn("followup recorded: [resume] orch-hold", out_h)
        self.assertIn("action: hold until 2026-11-22T06:52:00+00:00", out_h.strip().splitlines()[-1])

        # Validation errors: missing --coordination, worker flags on orchestrator, --coordination on implementer.
        rc_e1, out_e1 = self._defer(ap, role="orchestrator", complexity=None, risk=None, coordination=None)
        self.assertEqual(rc_e1, 1, out_e1)
        self.assertIn("--coordination 0|1|2", out_e1)
        rc_e2, out_e2 = self._defer(ap, role="orchestrator", complexity="hard", risk="medium", coordination=2)
        self.assertEqual(rc_e2, 1, out_e2)
        self.assertIn("does not accept worker flags", out_e2)
        rc_e3, out_e3 = self._defer(ap, role="implementer", coordination=2)
        self.assertEqual(rc_e3, 1, out_e3)
        self.assertIn("--coordination only applies with --role orchestrator", out_e3)

    def test_defer_ui_fallback_defer_records_followup_and_ask_passes_through(self):
        ap_defer = self._write_assets(
            "version: 1\npreferences:\n  ui_fallback: defer\nproviders:\n"
            "  - id: claudeAgent\n    status: exhausted\n    exhausted_until: 2026-11-22T06:50:00+00:00\n"
            "  - id: codex\n    status: ok\n",
            "ui-defer.yaml",
        )
        rc, out = self._defer(
            ap_defer,
            ref="PR-ui",
            complexity="standard",
            risk="low",
            ui=True,
            available="claudeAgent:claude-sonnet-5-5,codex:gpt-6-2-sol",
        )
        self.assertEqual(rc, 0, out)
        self.assertIn("followup recorded: [resume] PR-ui (needs ui-ux-review, after 2026-11-22T06:52:00+00:00)", out)
        self.assertEqual(
            out.strip().splitlines()[-1],
            "action: hold until 2026-11-22T06:52:00+00:00 (preferred ui-ux-review exhausted); follow-up recorded: schedule its wakeup",
        )
        fus = orch.load_file(ap_defer).get("followups") or []
        self.assertEqual(len(fus), 1)
        self.assertEqual(fus[0]["needs"], "ui-ux-review")
        self.assertEqual(fus[0]["after"], "2026-11-22T06:52:00+00:00")

        ap_ask = self._write_assets(
            "version: 1\npreferences:\n  ui_fallback: ask\nproviders:\n"
            "  - id: claudeAgent\n    status: exhausted\n    exhausted_until: 2026-11-22T06:50:00+00:00\n"
            "  - id: codex\n    status: ok\n",
            "ui-ask.yaml",
        )
        rc_a, out_a = self._defer(
            ap_ask,
            ref="PR-ui-ask",
            complexity="standard",
            risk="low",
            ui=True,
            available="claudeAgent:claude-sonnet-5-5,codex:gpt-6-2-sol",
        )
        self.assertEqual(rc_a, 0, out_a)
        self.assertTrue(out_a.strip().splitlines()[-1].startswith("action: ask the user once (preferred ui-ux-review exhausted"), out_a)

        # B.6: ask outcome with a capped pool notes the capped pool so the user knows the fallback is also at cap.
        rc_ac, out_ac = self._defer(
            ap_ask,
            ref="PR-ui-ask-cap",
            complexity="standard",
            risk="low",
            ui=True,
            available="claudeAgent:claude-sonnet-5-5,codex:gpt-6-2-sol",
            pool_busy="codex=2",
            pool_cap=2,
        )
        self.assertEqual(rc_ac, 0, out_ac)
        self.assertIn("note: pool(s) at cap: codex (2/2)", out_ac)
        self.assertTrue(out_ac.strip().splitlines()[-1].startswith("action: ask the user once (preferred ui-ux-review exhausted"), out_ac)

    def test_exhaust_with_selection_args_ends_with_next_dispatch_action(self):
        ap = self._write_assets(
            "version: 1\nproviders:\n"
            "  - id: codex\n    status: ok\n"
            "  - id: claudeAgent\n    status: ok\n"
        )
        rc, out = self._exhaust(
            ap,
            "codex",
            "You've hit your usage limit · resets Nov 22, 6:50am (UTC)",
            complexity="standard",
            risk="medium",
            available="codex:gpt-6-2-sol,claudeAgent:claude-sonnet-5-5",
        )
        self.assertEqual(rc, 0, out)
        self.assertIn("codex: exhausted until 2026-11-22T06:50:00+00:00", out)
        last = out.strip().splitlines()[-1]
        self.assertEqual(last, "action: dispatch claudeAgent/claude-sonnet-5-5 @ high (service_tier=default) now; choose the reviewer when its step starts")

    def test_exhaust_with_reviewer_role_dispatches_next_reviewer(self):
        ap = self._write_assets(
            "version: 1\nproviders:\n"
            "  - id: codex\n    status: ok\n"
            "  - id: claudeAgent\n    status: ok\n"
        )
        rc, out = self._exhaust(
            ap,
            "codex",
            "You've hit your usage limit · resets Nov 22, 6:50am (UTC)",
            complexity="standard",
            risk="medium",
            available="codex:gpt-6-2-sol,claudeAgent:claude-opus-5-5,claudeAgent:claude-sonnet-5-5",
            role="reviewer",
            implementer="claudeAgent:claude-opus-5-5",
        )
        self.assertEqual(rc, 0, out)
        self.assertIn("codex: exhausted until 2026-11-22T06:50:00+00:00", out)
        self.assertIn("[note] reviewer degraded:", out)
        last = out.strip().splitlines()[-1]
        self.assertEqual(
            last,
            "action: dispatch reviewer claudeAgent/claude-sonnet-5-5 @ high (service_tier=default) now; use a fresh review context; state the reviewer degradation in the report",
        )

    def test_exhaust_without_selection_args_keeps_line_and_adds_action(self):
        ap = self._write_assets("version: 1\nproviders:\n  - id: claude\n    status: ok\n")
        rc, out = self._exhaust(ap, "claude", "You've hit your weekly limit · resets Nov 23, 3am (UTC)")
        self.assertEqual(rc, 0, out)
        lines = out.strip().splitlines()
        self.assertEqual(lines[0], "claude: exhausted until 2026-11-23T03:00:00+00:00")
        self.assertEqual(
            lines[-1],
            "action: run select (or defer) with the exhausted model removed and follow its action: line",
        )

    def test_exhaust_self_holds_via_orchestrator_ladder_even_under_below_tier_proceed(self):
        # B.3 + #30 integration: orchestrator ladder never provisionally drops below its tier even under below_tier: proceed.
        ap = self._write_assets(
            "version: 1\npreferences:\n  below_tier: proceed\nproviders:\n"
            "  - id: claudeAgent\n    status: ok\n"
            "  - id: codex\n    status: ok\n"
        )
        rc, out = self._exhaust(
            ap,
            "claudeAgent",
            "You've hit your weekly limit · resets Nov 22, 6:50am (UTC)",
            is_self=True,
            coordination=2,
            available="claudeAgent:claude-opus-5-5,codex:claude-haiku-5-5",
        )
        self.assertEqual(rc, 4, out)
        self.assertIn("followup recorded: [resume] orchestrator-self", out)
        last = out.strip().splitlines()[-1]
        self.assertEqual(last, "action: hold until 2026-11-22T06:52:00+00:00; schedule this conversation's resume and pause any supervision schedule until then")

    def test_exhaust_with_orchestrator_role_dispatches_next_orchestrator_ladder(self):
        ap = self._write_assets(
            "version: 1\nproviders:\n"
            "  - id: claudeAgent\n    status: ok\n"
            "  - id: codex\n    status: ok\n"
        )
        rc, out = self._exhaust(
            ap,
            "claudeAgent",
            "You've hit your weekly limit · resets Nov 23, 3am (UTC)",
            role="orchestrator",
            coordination=2,
            available="claudeAgent:claude-opus-5-5,codex:gpt-6-2-sol",
        )
        self.assertEqual(rc, 0, out)
        self.assertIn("orchestrator tier T3", out)
        self.assertIn("ladder:", out)
        self.assertTrue(out.strip().splitlines()[-1].startswith("action: launch the orchestrator on codex/gpt-6-2-sol @ "), out)

    def test_exhaust_self_hold_names_the_supervision_schedule_to_pause(self):
        # Retro 2026-11-30: ~200 supervision ticks fired while the orchestrator's own account was out of quota.
        ap = self._write_assets("version: 1\nproviders:\n  - id: claudeAgent\n    status: ok\n")
        rc, out = self._exhaust(
            ap, "claudeAgent", "You've hit your weekly limit · resets Nov 22, 6:50am (UTC)",
            is_self=True, coordination=2, available="claudeAgent:claude-opus-5-5", schedule="sched-42",
        )
        self.assertEqual(rc, 4, out)
        self.assertEqual(
            out.strip().splitlines()[-1],
            "action: hold until 2026-11-22T06:52:00+00:00; schedule this conversation's resume, then pause supervision schedule "
            "sched-42 (enabled: false) once it is scheduled, and re-enable sched-42 on resume",
        )

    def test_exhaust_schedule_requires_self(self):
        ap = self._write_assets("version: 1\nproviders:\n  - id: claudeAgent\n    status: ok\n")
        rc, out = self._exhaust(ap, "claudeAgent", "You've hit your weekly limit · resets Nov 22, 6:50am (UTC)", schedule="s1")
        self.assertEqual(rc, 1, out)
        self.assertIn("--schedule only applies with --self", out)


    def test_pattern_d_exhaust_self_switches_conversation_or_holds_and_preserves_current_task(self):
        ap = self._write_assets(
            "version: 1\nproviders:\n"
            "  - id: claudeAgent\n    status: ok\n"
            "  - id: codex\n    status: ok\n"
            "followups:\n"
            "  - kind: resume\n    ref: current-task\n    needs: T4\n    after: 2026-11-25T00:00:00+00:00\n"
        )
        rc, out = self._exhaust(
            ap,
            "claudeAgent",
            "You've hit your weekly limit · resets Nov 23, 3am (UTC)",
            is_self=True,
            coordination=2,
            available="claudeAgent:claude-opus-5-5,codex:gpt-6-2-sol",
        )
        self.assertEqual(rc, 0, out)
        self.assertIn("claudeAgent: exhausted until 2026-11-23T03:00:00+00:00", out)
        self.assertIn("orchestrator tier T3", out)
        self.assertIn("ladder:", out)
        last = out.strip().splitlines()[-1]
        self.assertEqual(
            last,
            "action: switch this conversation to codex/gpt-6-2-sol @ medium in place, or hand off with orch.py launch <spec> "
            '(references/orchestrator.md "Orchestrator\'s own quota"); log it with --role orchestrator --rubric <rubric>',
        )

        # Exhaust the last remaining provider without --ref -> defaults to orchestrator-self, preserving current-task!
        rc2, out2 = self._exhaust(
            ap,
            "codex",
            "You've hit your usage limit · resets Nov 22, 6:50am (UTC)",
            is_self=True,
            coordination=2,
            available="claudeAgent:claude-opus-5-5,codex:gpt-6-2-sol",
            ref=None,
        )
        self.assertEqual(rc2, 4, out2)
        self.assertIn("codex: exhausted until 2026-11-22T06:50:00+00:00", out2)
        self.assertIn("followup recorded: [resume] orchestrator-self", out2)
        last2 = out2.strip().splitlines()[-1]
        self.assertEqual(last2, "action: hold until 2026-11-22T06:52:00+00:00; schedule this conversation's resume and pause any supervision schedule until then")
        by_ref = {fu["ref"]: fu for fu in (orch.load_file(ap).get("followups") or [])}
        self.assertIn("current-task", by_ref)
        self.assertEqual(by_ref["current-task"]["after"], "2026-11-25T00:00:00+00:00")
        self.assertIn("orchestrator-self", by_ref)
        self.assertEqual(by_ref["orchestrator-self"]["after"], "2026-11-22T06:52:00+00:00")

    def test_defer_and_exhaust_error_paths_and_silently_dropped_args(self):
        ap = self._write_assets("version: 1\nproviders:\n  - id: claude\n    status: ok\n")
        # defer --role reviewer without --implementer
        rc, out = self._defer(ap, role="reviewer", implementer=None)
        self.assertEqual(rc, 1, out)
        self.assertTrue(out.strip().splitlines()[-1].startswith("action: rerun defer --role reviewer"), out)

        # defer --pool-cap 0
        rc, out = self._defer(ap, pool_cap=0)
        self.assertEqual(rc, 1, out)
        self.assertIn("--pool-cap", out)

        # defer --pool-busy with bare integer instead of pool=N
        rc, out = self._defer(ap, pool_busy="2")
        self.assertEqual(rc, 1, out)
        self.assertIn("--pool-busy", out)

        # N3: defer --pool-busy with unknown provider (e.g. family name) or typo group name -> error rc=1
        rc, out = self._defer(
            ap,
            available="claude:claude-opus-5-5",
            pool_busy="anthropic=2",
        )
        self.assertEqual(rc, 1, out)
        self.assertIn("no entry in --available", out)

        ap_grp = self._write_assets(
            "version: 1\nproviders:\n"
            "  - id: antigravity\n    status: ok\n    groups:\n"
            "      - name: Gemini Models\n        models: [gemini-4-neon]\n        status: ok\n        window: 7d\n",
            "err-grp.yaml",
        )
        rc, out = self._defer(
            ap_grp,
            available="antigravity:gemini-4-neon",
            pool_busy="antigravity/Gemnii=2",
        )
        self.assertEqual(rc, 1, out)
        self.assertIn("does not match any quota group", out)

        # N6/B.1: defer --user-hold with invalid --needs (unknown target, bad group on listed provider, bare any) -> error rc=1
        for bad_needs in ("claud", "provider:claude/T9", "any"):
            rc, out = self._defer(
                ap,
                user_hold=True,
                complexity=None,
                risk=None,
                available=None,
                needs=bad_needs,
            )
            self.assertEqual(rc, 1, (bad_needs, out))
            self.assertTrue(out.strip().splitlines()[-1].startswith("action: rerun defer --user-hold"), out)
        rc, out = self._defer(
            ap_grp,
            user_hold=True,
            complexity=None,
            risk=None,
            available=None,
            needs="provider:antigravity/Gemnii/T4",
        )
        self.assertEqual(rc, 1, out)
        self.assertIn("unknown quota group", out)

        # defer --needs without --user-hold (silently dropped arg -> error)
        rc, out = self._defer(ap, needs="provider:claude/T3", user_hold=False)
        self.assertEqual(rc, 1, out)
        self.assertIn("--user-hold", out)

        # exhaust with partial selection args
        rc, out = self._exhaust(ap, "claude", "hit limit · resets Nov 23, 3am (UTC)", complexity="standard")
        self.assertEqual(rc, 1, out)
        self.assertIn("--complexity, --risk, and --available", out)

        # exhaust with --ref / --ui / --below-tier without core selection args (silently dropped -> error)
        for extra in ({"ref": "item-1"}, {"ui": True}, {"below_tier": "wait"}):
            rc, out = self._exhaust(ap, "claude", "hit limit · resets Nov 23, 3am (UTC)", **extra)
            self.assertEqual(rc, 1, (extra, out))
            self.assertTrue(out.strip().splitlines()[-1].startswith("action: rerun exhaust"), out)

        # exhaust --self without --coordination/--available or with worker flags
        rc, out = self._exhaust(ap, "claude", "hit limit · resets Nov 23, 3am (UTC)", is_self=True)
        self.assertEqual(rc, 1, out)
        self.assertIn("exhaust --self requires --coordination 0|1|2 and --available", out)

        rc, out = self._exhaust(
            ap, "claude", "hit limit · resets Nov 23, 3am (UTC)", is_self=True, available="claude:claude-opus-5-5"
        )
        self.assertEqual(rc, 1, out)
        self.assertIn("exhaust --self requires --coordination 0|1|2 and --available", out)

        rc, out = self._exhaust(
            ap,
            "claude",
            "hit limit · resets Nov 23, 3am (UTC)",
            is_self=True,
            complexity="hard",
            risk="medium",
            available="claude:claude-opus-5-5",
        )
        self.assertEqual(rc, 1, out)
        self.assertIn("omit worker flags", out)

    def test_exhaust_rejects_malformed_available_before_writing_lockout(self):
        text = "version: 1\nproviders:\n  - id: claudeAgent\n    status: ok\n  - id: codex\n    status: ok\n"
        ap = self._write_assets(text, "bad-avail.yaml")
        msg = "You've hit your weekly limit · resets Nov 23, 3am (UTC)"
        for kw in (
            dict(complexity="standard", risk="low"),
            dict(is_self=True, coordination=2),
            dict(role="orchestrator", coordination=2),
        ):
            rc, out = self._exhaust(ap, "claudeAgent", msg, available="claudeAgent claude-opus-5-5,codex:gpt-6-2-sol", **kw)
            self.assertEqual(rc, 1, (kw, out))
            self.assertIn("error: --available entries are not provider:model: ", out)
            self.assertNotIn("exhausted until", out)
            self.assertTrue(out.strip().splitlines()[-1].endswith("and rerun exhaust; nothing was recorded"), out)
            with open(ap, encoding="utf-8") as fh:
                self.assertEqual(fh.read(), text, kw)

    def test_defer_and_exhaust_self_keep_select_orchestrator_action_suffixes(self):
        text = (
            "version: 1\nproviders:\n"
            "  - id: antigravity\n    status: ok\n"
            "  - id: claudeAgent\n    status: ok\n"
            "  - id: codex\n    status: ok\n"
        )
        avail = "antigravity:gemini-4-argon,claudeAgent:claude-opus-5-5,codex:gpt-6-2-sol"
        ap_sel = self._write_assets(text, "sfx-select.yaml")
        rc_s, out_s = _run_orch(
            orch.select,
            _Args(
                role="orchestrator", complexity=None, risk=None, coordination=2, available=avail, ui=False,
                prefer_family=None, fallback=None, below_tier=None, ref="orch-sfx", fail_on_low=False, implementer=None,
                catalog=CATALOG_PATH, assets=ap_sel, now=self.NOW, full=False,
            ),
        )
        self.assertEqual(rc_s, 0, out_s)
        sel_last = out_s.strip().splitlines()[-1]
        sfx = "; ask the user before the provider switch; log it with --role orchestrator --rubric <rubric>"
        self.assertTrue(sel_last.endswith(sfx), out_s)
        # defer and exhaust --self name the phase-boundary rung, so the clause does not read as a gate on the self-switch
        sw_prefix = "provider switch (phase boundary, ask the user first): "
        sw = next(l for l in out_s.splitlines() if l.startswith(sw_prefix))[len(sw_prefix):]
        named = f"; ask the user before the phase-boundary provider switch to {sw}; log it with --role orchestrator --rubric <rubric>"

        ap_def = self._write_assets(text, "sfx-defer.yaml")
        rc_d, out_d = self._defer(
            ap_def, ref="orch-sfx", role="orchestrator", complexity=None, risk=None, coordination=2, available=avail
        )
        self.assertEqual(rc_d, 5, out_d)
        def_last = out_d.strip().splitlines()[-1]
        self.assertTrue(def_last.endswith("; do not defer orch-sfx" + named), out_d)
        self.assertEqual(def_last.split(";")[0], sel_last.split(";")[0])

        ap_ex = self._write_assets(text, "sfx-exhaust.yaml")
        rc_e, out_e = self._exhaust(
            ap_ex, "claudeAgent", "You've hit your weekly limit · resets Nov 23, 3am (UTC)",
            is_self=True, coordination=2, available=avail,
        )
        self.assertEqual(rc_e, 0, out_e)
        self.assertIn(sw_prefix, out_e)
        # exhausting claudeAgent can change the switch rung, so the action names exhaust's own rung
        sw_e = next(l for l in out_e.splitlines() if l.startswith(sw_prefix))[len(sw_prefix):]
        named = f"; ask the user before the phase-boundary provider switch to {sw_e}; log it with --role orchestrator --rubric <rubric>"
        ex_last = out_e.strip().splitlines()[-1]
        self.assertTrue(ex_last.startswith("action: switch this conversation to "), out_e)
        self.assertIn("orch.py launch <spec>", ex_last)
        self.assertTrue(ex_last.endswith(named), out_e)

    def test_defer_user_hold_notes_needs_that_never_become_due(self):
        ap = self._write_assets(
            "version: 1\nproviders:\n  - id: claudeAgent\n    status: ok\n  - id: antigravity\n    status: ok\n", "never-due.yaml"
        )
        cases = (
            ("emg-scoped", "provider:claudeAgent/claude-fable-5-2", "note: --needs claude-fable-5-2 is an emergency model"),
            ("emg-bare", "GPT-6.2 Astra", "note: --needs gpt-6-2-astra is an emergency model"),
            ("unrated", "provider:antigravity/gemini-pro-orchestrator-neon", "note: --needs gemini-pro-orchestrator-neon is unrated"),
        )
        for ref, needs, note in cases:
            rc, out = self._defer(ap, ref=ref, user_hold=True, complexity=None, risk=None, available=None, needs=needs)
            self.assertEqual(rc, 0, out)
            self.assertIn(note + ", so this follow-up never becomes due", out)
            self.assertTrue(out.strip().splitlines()[-1].startswith(f"action: hold {ref} as the user asked"), out)
        for ref, needs in (("rated", "provider:claudeAgent/claude-opus-5-5"), ("tier", "provider:claudeAgent/T3"), ("family", "anthropic")):
            rc, out = self._defer(ap, ref=ref, user_hold=True, complexity=None, risk=None, available=None, needs=needs)
            self.assertEqual(rc, 0, out)
            self.assertNotIn("never becomes due", out)

    def test_usage_lists_exhaust_role_orchestrator_form(self):
        usage = orch.__doc__.split("Exit codes")[0]
        exhaust_usage = usage[usage.index("orch.py exhaust"):usage.index("orch.py status")]
        self.assertIn("--role orchestrator --coordination 0|1|2 --available ...", exhaust_usage)
        self.assertIn("--self --coordination 0|1|2 --available ...", exhaust_usage)


class TestQualityEscalation(unittest.TestCase):
    """`orch.py escalate`, `select --role orchestrator --phase`, and their preferences."""

    PROVIDERS = (
        "providers:\n"
        "  - id: antigravity\n    status: ok\n"
        "  - id: claude\n    status: ok\n"
        "  - id: claudeAgent\n    status: ok\n"
        "  - id: codex\n    status: ok\n"
    )

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.assets = os.path.join(self.dir, "assets.yaml")
        self.ledger = os.path.join(self.dir, "ledger.jsonl")
        _write(self.assets, "version: 1\n" + self.PROVIDERS)

    def prefs(self, text):
        ap = os.path.join(self.dir, "prefs.yaml")
        _write(ap, "version: 1\npreferences:\n" + text + self.PROVIDERS)
        return ap

    def esc(self, current, available, cause="rework", role="implementer", ref="PR-7", **kw):
        base = dict(
            assets=self.assets, catalog=CATALOG_PATH, now="2026-11-20T21:00:00Z", ledger=self.ledger, role=role, ref=ref,
            current=current, cause=cause, available=available, findings=None, complexity=None, risk=None,
            coordination=None, implementer=None, dry_run=False, repo="demo-app", full=False, approved=False, to=None,
        )
        if role in ("implementer", "reviewer"):
            base.update(complexity="standard", risk="low")
        else:
            base.update(coordination=2)
        base.update(kw)
        rc, out = _run(orch.escalate_cmd, _Args(**base))
        return rc, out.rstrip("\n").split("\n")

    def rows(self):
        if not os.path.exists(self.ledger):
            return []
        with open(self.ledger, encoding="utf-8") as fh:
            return [json.loads(line) for line in fh if line.strip()]

    def seed(self, *entries):
        with open(self.ledger, "a", encoding="utf-8") as fh:
            for e in entries:
                fh.write(json.dumps(e) + "\n")

    # ---------- escalate: rungs ----------
    def test_effort_step_first_logs_the_row_with_its_cause(self):
        rc, lines = self.esc("codex:gpt-6-2-sol@medium", "codex:gpt-6-2-sol,claude:claude-opus-5-5")
        self.assertEqual(rc, 0, lines)
        self.assertEqual(lines, [
            "escalate: implementer codex/gpt-6-2-sol @ medium -> codex/gpt-6-2-sol @ high (cause rework; escalation 1 of 2)",
            "action: switch the implementer in place to codex/gpt-6-2-sol @ high (references/harnesses.md, Switch model in place) "
            "and continue; re-review after the change",
        ])
        self.assertEqual(self.rows(), [{
            "ts": "2026-11-20T21:00:00+00:00", "event": "escalate", "repo": "demo-app", "role": "implementer", "ref": "PR-7",
            "from": "codex:gpt-6-2-sol@medium", "to": "codex:gpt-6-2-sol@high", "cause": "rework",
        }])

    def test_escalation_keeps_the_actual_offer_and_rejects_an_unoffered_route(self):
        with open(self.assets, "a", encoding="utf-8") as fh:
            fh.write("  - id: pool-a\n")
        current = "pool-a:vendor-b/gpt-6-2-sol@medium"
        offers = "pool-a:vendor-a/gpt-6-2-sol,pool-a:vendor-b/gpt-6-2-sol"
        rc, lines = self.esc(current, offers)
        self.assertEqual(rc, 0, lines)
        self.assertIn("switch the implementer in place to pool-a/vendor-b/gpt-6-2-sol @ high", lines[-1])
        self.assertEqual(self.rows()[-1]["to"], "pool-a:vendor-b/gpt-6-2-sol@high")

        rc, lines = self.esc(current, offers, approved=True, to="pool-a:unlisted/gpt-6-2-sol@high")
        self.assertEqual(rc, 1, lines)
        self.assertIn("does not match current discovery", lines[0])

    def test_escalate_matches_provider_case_and_uses_the_advertised_pair(self):
        current, offers = "Codex:gpt-6-2-sol@medium", "codex:gpt-6.2-sol,claude:claude-opus-5-5"
        for approved in (False, True):
            with self.subTest(approved=approved):
                rc, lines = self.esc(current, offers, dry_run=True, approved=approved,
                                     to="CODEX:gpt-6-2-sol@high" if approved else None)
                self.assertEqual(rc, 0, lines)
                self.assertIn("switch the implementer in place to codex/gpt-6.2-sol @ high", lines[-1])
                self.assertNotIn("note: --current pair added to --available", lines)

    def test_escalate_approved_suffix_route_requires_a_configured_pool(self):
        current = "codex:gpt-6-2-sol@medium"
        target = "pool-a:vendor/gpt-6-2-sol"
        rc, lines = self.esc(current, f"codex:gpt-6-2-sol,{target}", approved=True, to=f"{target}@high")
        self.assertEqual(rc, 1, lines)
        self.assertIn("needs a provider entry in assets.yaml", lines[0])
        self.assertEqual(self.rows(), [])

    def test_model_step_prefers_the_same_provider_then_crosses_providers(self):
        # sonnet@xhigh has no higher non-emergency effort: the same-provider opus@high (51.84 > 49.92) beats the better-ranked neon
        rc, lines = self.esc("claude:claude-sonnet-5-5@xhigh", "claude:claude-sonnet-5-5,claude:claude-opus-5-5,antigravity:gemini-4-neon")
        self.assertEqual(rc, 0, lines)
        self.assertEqual(lines[0], "escalate: implementer claude/claude-sonnet-5-5 @ xhigh -> claude/claude-opus-5-5 @ high (cause rework; escalation 1 of 2)")
        # no same-provider model scores higher than sol@xhigh (55.74): workers cross providers without asking
        rc2, lines2 = self.esc("codex:gpt-6-2-sol@xhigh", "codex:gpt-6-2-sol,codex:gpt-6-1-terra,antigravity:gemini-4-neon", ref="PR-8")
        self.assertEqual(rc2, 0, lines2)
        self.assertEqual(lines2[-1], "action: switch the implementer in place to antigravity/gemini-4-neon @ high "
                                     "(references/harnesses.md, Switch model in place) and continue; re-review after the change")
        self.assertEqual(self.rows()[-1]["to"], "antigravity:gemini-4-neon@high")

    def test_model_step_when_the_current_model_is_no_longer_usable(self):
        ap = os.path.join(self.dir, "codex-out.yaml")
        _write(ap, "version: 1\nproviders:\n  - id: antigravity\n    status: ok\n  - id: codex\n    status: exhausted\n"
                   "    exhausted_until: 2026-11-23T08:00:00+00:00\n")
        rc, lines = self.esc("codex:gpt-6-2-sol@medium", "codex:gpt-6-2-sol,antigravity:gemini-4-neon", assets=ap)
        self.assertEqual(rc, 0, lines)
        self.assertIn("-> antigravity/gemini-4-neon @ medium (cause rework", lines[0])  # lowest neon effort above sol@medium (52.68)

    def test_never_steps_down_and_reports_when_no_higher_rung_exists(self):
        rc, lines = self.esc("antigravity:gemini-4-neon@xhigh", "antigravity:gemini-4-neon,claude:claude-opus-5-5,codex:gpt-6-2-sol")
        self.assertEqual(rc, 2, lines)
        self.assertEqual(lines[-1], "action: no higher rung: report it to the user with the evidence")
        self.assertEqual(self.rows(), [])
        for current, avail in (("codex:gpt-6-2-sol@medium", "codex:gpt-6-2-sol,claude:claude-haiku-5-5,codex:gpt-6-luna"),
                               ("claude:claude-sonnet-5-5@high", "claude:claude-sonnet-5-5,codex:gpt-6-1-terra,antigravity:gemini-4-neon")):
            target = orch.escalation_target(
                orch.load_catalog_with_local(CATALOG_PATH, self.assets), orch.load_file(self.assets), avail.split(","),
                dict(orch.FLOORS), "T2", orch.get_now("2026-11-20T21:00:00Z"), orch._parse_pme(current),
            )
            self.assertIsNotNone(target, current)
            self.assertGreater(target["score"], target["from_score"], current)

    def test_emergency_only_higher_rung_asks_the_user_once(self):
        asks = []
        for current, avail in (("claude:claude-opus-5-5@xhigh", "claude:claude-opus-5-5,codex:gpt-6-2-sol"),
                               ("antigravity:gemini-4-neon@xhigh", "antigravity:gemini-4-neon,codex:gpt-6-2-astra")):
            rc, lines = self.esc(current, avail)
            self.assertEqual(rc, 3, lines)
            self.assertTrue(lines[-1].startswith("action: ask the user once (only emergency models or efforts are higher: "), lines)
            self.assertIn("rerun this escalate with --approved --to ", lines[-1])
            asks.append(lines[-1])
        self.assertTrue(asks[0].endswith("higher: claude:claude-opus-5-5@max); once approved, rerun this escalate with --approved --to claude:claude-opus-5-5@max"), asks)
        self.assertIn("--approved --to codex:gpt-6-2-astra@<effort>", asks[1])
        self.assertEqual(self.rows(), [])

    def test_reviewer_never_lands_on_the_implementer_model(self):
        rc, lines = self.esc("claude:claude-sonnet-5-5@xhigh", "claude:claude-sonnet-5-5,claude:claude-opus-5-5,antigravity:gemini-4-neon",
                             role="reviewer", implementer="claude:claude-opus-5-5")
        self.assertEqual(rc, 0, lines)
        self.assertEqual(lines[0], "escalate: reviewer claude/claude-sonnet-5-5 @ xhigh -> antigravity/gemini-4-neon @ medium (cause rework; escalation 1 of 2)")
        rc2, lines2 = self.esc("claude:claude-sonnet-5-5@xhigh", "claude:claude-sonnet-5-5,claude:claude-opus-5-5",
                               role="reviewer", implementer="claude-opus-5-5", ref="PR-9")
        self.assertEqual(rc2, 3, lines2)  # only sonnet@max (emergency) is higher once the implementer's opus is excluded
        self.assertEqual(self.rows()[-1]["ref"], "PR-7")

    # ---------- escalate: triggers and cap ----------
    def test_triggers_and_below_threshold(self):
        cur, avail = "codex:gpt-6-2-sol@medium", "codex:gpt-6-2-sol"
        rc, lines = self.esc(cur, avail, cause="findings", findings=2)
        self.assertEqual((rc, lines), (0, ["action: no escalation (findings below threshold: 2 < 3); continue on codex/gpt-6-2-sol @ medium"]))
        self.assertEqual(self.rows(), [])
        rc, lines = self.esc(cur, avail, cause="findings", findings=3)
        self.assertEqual(rc, 0, lines)
        self.assertIn("(cause findings; escalation 1 of 2)", lines[0])
        self.assertEqual(self.rows()[-1]["findings"], 3)
        rc, lines = self.esc(cur, avail, cause="status", ref="PR-8")
        self.assertEqual(rc, 0, lines)
        self.assertEqual(self.rows()[-1]["cause"], "status")
        self.assertNotIn("findings", self.rows()[-1])
        # configurable thresholds: workers read preferences.escalation.findings, the orchestrator unflagged_findings
        ap = self.prefs("  escalation: {findings: 5, max: 2}\n  orchestrator:\n    unflagged_findings: 2\n")
        rc, lines = self.esc(cur, avail, cause="findings", findings=4, assets=ap, ref="PR-9")
        self.assertEqual(lines[-1], "action: no escalation (findings below threshold: 4 < 5); continue on codex/gpt-6-2-sol @ medium")
        rc, lines = self.esc("antigravity:gemini-4-argon@high", "antigravity:gemini-4-argon,antigravity:gemini-4-neon",
                             role="orchestrator", cause="findings", findings=2, assets=ap, ref="PR-9")
        self.assertEqual(rc, 0, lines)
        self.assertIn("-> antigravity/gemini-4-neon @ medium", lines[0])
        # validation
        rc, lines = self.esc(cur, avail, cause="findings")
        self.assertEqual(rc, 1, lines)
        self.assertIn("--findings", lines[-1])

    def test_cap_counts_earlier_escalations_per_ref_and_role(self):
        row = {"event": "escalate", "from": "codex:gpt-6-2-sol@low", "to": "codex:gpt-6-2-sol@medium", "cause": "rework"}
        self.seed({**row, "ref": "PR-7", "role": "implementer"}, {**row, "ref": "PR-7", "role": "implementer"},
                  {**row, "ref": "PR-7", "role": "reviewer"}, {**row, "ref": "PR-8", "role": "implementer"},
                  {"event": "select", "ref": "PR-7", "role": "implementer", "provider": "codex", "model": "gpt-6-2-sol", "effort": "low"})
        rc, lines = self.esc("codex:gpt-6-2-sol@medium", "codex:gpt-6-2-sol", ref="PR 7")
        self.assertEqual((rc, lines), (3, ["action: escalation cap reached (2 of 2) for PR-7: report it to the user with the evidence"]))
        self.assertEqual(len(self.rows()), 5)
        rc, lines = self.esc("codex:gpt-6-2-sol@medium", "codex:gpt-6-2-sol,antigravity:gemini-4-neon", role="reviewer",
                             implementer="claude-opus-5-5", ref="PR-7")
        self.assertEqual(rc, 0, lines)
        self.assertIn("escalation 2 of 2", lines[0])
        ap = self.prefs("  escalation: {findings: 3, max: 1}\n")
        rc, lines = self.esc("codex:gpt-6-2-sol@medium", "codex:gpt-6-2-sol", ref="PR-8", assets=ap)
        self.assertEqual(lines[-1], "action: escalation cap reached (1 of 1) for PR-8: report it to the user with the evidence")

    def test_dry_run_logs_nothing(self):
        rc, lines = self.esc("codex:gpt-6-2-sol@medium", "codex:gpt-6-2-sol", dry_run=True)
        self.assertEqual(rc, 0, lines)
        self.assertIn("note: dry run: nothing logged", lines)
        self.assertTrue(lines[-1].startswith("action: switch the implementer in place to codex/gpt-6-2-sol @ high"))
        self.assertEqual(self.rows(), [])

    def test_argument_validation_and_ignored_cross_role_flags(self):
        avail = "codex:gpt-6-2-sol"
        cases = (
            dict(role="reviewer"),  # no --implementer
            dict(complexity=None),  # implementer without --complexity
            dict(role="orchestrator", coordination=None),
            dict(current="codex:gpt-6-2-sol"),  # no @effort
            dict(available="codex"),
            dict(role="reviewer", implementer="no-such-model"),
        )
        for kw in cases:
            rc, lines = self.esc(kw.pop("current", "codex:gpt-6-2-sol@medium"), kw.pop("available", avail), **kw)
            self.assertEqual(rc, 1, (kw, lines))
            self.assertTrue(lines[-1].startswith("action: fix "), lines)
        rc, lines = self.esc("codex:gpt-6-2-sol@medium", avail, coordination=1, implementer="gpt-6-2-sol", dry_run=True)
        self.assertEqual(rc, 0, lines)
        self.assertIn("note: ignored for --role implementer: --coordination, --implementer", lines)

    # ---------- escalate: orchestrator ----------
    def test_orchestrator_climbs_its_same_provider_ladder(self):
        avail = "antigravity:gemini-4-argon,antigravity:gemini-4-neon,claudeAgent:claude-opus-5-5"
        rc, lines = self.esc("antigravity:gemini-4-argon@high", avail, role="orchestrator", cause="status", complexity="hard")
        self.assertEqual(rc, 0, lines)
        self.assertEqual(lines, [
            "note: ignored for --role orchestrator: --complexity",
            "escalate: orchestrator antigravity/gemini-4-argon @ high -> antigravity/gemini-4-neon @ medium (cause status; escalation 1 of 2)",
            "action: switch the orchestrator in place to antigravity/gemini-4-neon @ medium (references/harnesses.md, Switch model in place) "
            "and continue; re-review after the change",
        ])
        self.assertEqual(self.rows()[-1]["role"], "orchestrator")

    def test_orchestrator_provider_switch_asks_and_logs_nothing(self):
        rc, lines = self.esc("antigravity:gemini-4-argon@high", "antigravity:gemini-4-argon,codex:gpt-6-2-sol", role="orchestrator")
        self.assertEqual(rc, 3, lines)
        self.assertEqual(lines[-1], "action: ask the user once before switching the orchestrator's provider to codex/gpt-6-2-sol @ medium "
                                    "(phase boundary only); once approved, rerun this escalate with --approved --to codex:gpt-6-2-sol@medium")
        self.assertEqual(self.rows(), [])
        # the orchestrator's effort cap (high) holds: neon@high is the top of its ladder, opus@high scores lower
        rc2, lines2 = self.esc("antigravity:gemini-4-neon@high", "antigravity:gemini-4-neon,claudeAgent:claude-opus-5-5", role="orchestrator")
        self.assertEqual(rc2, 2, lines2)

    # ---------- fix round: unscored rungs, reviewer independence, --approved ----------
    def test_unscored_current_rung_never_steps_down(self):
        self.assertIsNone(orch._rung_score({"scores": {"high": 51}}, "medium"))
        repros = (  # (current, available, extra args) that used to "escalate" onto a weaker model
            ("codex:gpt-6-2-astra@xhigh", "codex:gpt-6-2-astra,codex:gpt-6-luna", dict(complexity="trivial")),
            ("claude:claude-fable-5-2@high", "claude:claude-fable-5-2,claude:claude-sonnet-5-5", {}),
            ("antigravity:gemini-pro-orchestrator-neon@high", "antigravity:gemini-pro-orchestrator-neon,antigravity:gemini-4-hydrogen",
             dict(role="orchestrator", coordination=0)),
        )
        for current, avail, kw in repros:
            rc, lines = self.esc(current, avail, **kw)
            self.assertEqual(rc, 3, (current, lines))
            here = current.replace(":", "/", 1).replace("@", " @ ")
            self.assertEqual(lines[-1], f"action: ask the user once (current rung {here} has no rated score, so no higher rung can be proven); "
                                        "once approved, rerun this escalate with --approved --to <P:M@E>")
        self.assertEqual(self.rows(), [])
        # an unrated effort may still climb to a higher RATED effort of the same model (argon rates only high)
        rc, lines = self.esc("antigravity:gemini-4-argon@medium", "antigravity:gemini-4-argon,antigravity:gemini-4-hydrogen")
        self.assertEqual(rc, 0, lines)
        self.assertIn("-> antigravity/gemini-4-argon @ high (cause rework", lines[0])

    def test_reviewer_escalation_follows_the_reviewer_fallback_order(self):
        # (a) a reviewer on the implementer's own model skips the same-model effort step
        rc, lines = self.esc("claude:claude-opus-5-5@high", "claude:claude-opus-5-5,codex:gpt-6-2-sol", role="reviewer",
                             implementer="claude-opus-5-5")
        self.assertEqual(rc, 0, lines)
        self.assertIn("-> codex/gpt-6-2-sol @ medium (cause rework", lines[0])
        # (b) a different family beats the same provider and family as the implementer
        rc, lines = self.esc("claude:claude-sonnet-5-5@xhigh", "claude:claude-opus-5-5,claude:claude-sonnet-5-5,codex:gpt-6-2-sol",
                             role="reviewer", implementer="claude-haiku-5-5", ref="PR-8")
        self.assertEqual(rc, 0, lines)
        self.assertIn("-> codex/gpt-6-2-sol @ medium (cause rework", lines[0])

    def test_approved_rerun_logs_the_asked_switch(self):
        avail = "antigravity:gemini-4-argon,codex:gpt-6-2-sol"
        rc, lines = self.esc("antigravity:gemini-4-argon@high", avail, role="orchestrator", cause="status", approved=True, to="codex:gpt-6-2-sol@medium")
        self.assertEqual(rc, 0, lines)
        self.assertEqual(lines, [
            "escalate: orchestrator antigravity/gemini-4-argon @ high -> codex/gpt-6-2-sol @ medium (cause status; escalation 1 of 2; approved)",
            "action: at this phase boundary switch the orchestrator in place to codex/gpt-6-2-sol @ medium "
            "(references/harnesses.md, Switch model in place) and continue; re-review after the change",
        ])
        self.assertEqual({k: v for k, v in self.rows()[-1].items() if k not in ("ts", "repo")}, {
            "event": "escalate", "role": "orchestrator", "ref": "PR-7", "from": "antigravity:gemini-4-argon@high",
            "to": "codex:gpt-6-2-sol@medium", "cause": "status", "approved": True})
        # unknown current score: the user's approval stands in for the proof
        rc, lines = self.esc("claude:claude-fable-5-2@high", "claude:claude-fable-5-2,claude:claude-opus-5-5", approved=True,
                             to="claude:claude-opus-5-5@xhigh", ref="PR-8")
        self.assertEqual(rc, 0, lines)
        self.assertEqual(self.rows()[-1]["to"], "claude:claude-opus-5-5@xhigh")
        n = len(self.rows())
        for kw in (dict(approved=True), dict(to="codex:gpt-6-2-sol@high"),  # the two go together
                   dict(approved=True, to="codex:gpt-6-2-sol@high", current="claude:claude-opus-5-5@xhigh"),  # 54.89 < 57.44: a step down
                   dict(approved=True, to="claude:claude-opus-5-5@high", role="reviewer", implementer="claude-opus-5-5"),  # independence
                   dict(approved=True, to="claude:claude-opus-5-5@none", current="claude:claude-opus-5-5@high"),  # unrated lower effort
                   dict(approved=True, to="claude:claude-fable-5-2@low", current="claude:claude-fable-5-2@xhigh"),  # unscored, lower
                   dict(approved=True, to="claude:claude-fable-5-2@high", current="claude:claude-fable-5-2@high"),  # same rung
                   dict(approved=True, to="nowhere:claude-opus-5-5@xhigh")):  # provider not offered
            rc, lines = self.esc(kw.pop("current", "codex:gpt-6-2-sol@medium"), "codex:gpt-6-2-sol,claude:claude-opus-5-5", ref="PR-9", **kw)
            self.assertEqual(rc, 1, (kw, lines))
            self.assertTrue(lines[-1].startswith("action: fix "), lines)
        self.assertEqual(len(self.rows()), n)
        ap = self.prefs("  escalation: {findings: 3, max: 1}\n")  # the cap still applies
        rc, lines = self.esc("claude:claude-fable-5-2@high", "claude:claude-fable-5-2,claude:claude-opus-5-5", approved=True,
                             to="claude:claude-opus-5-5@xhigh", ref="PR-8", assets=ap)
        self.assertEqual(lines[-1], "action: escalation cap reached (1 of 1) for PR-8: report it to the user with the evidence")

    def test_current_pair_added_by_catalog_id(self):
        rc, lines = self.esc("antigravity:Orchestrator (Argon)@high", "antigravity:gemini-4-hydrogen", role="orchestrator", coordination=0)
        self.assertNotIn("not in catalog", "\n".join(lines))

    def test_current_pair_missing_from_available_is_rejected(self):
        rc, lines = self.esc("codex:gpt-6-2-sol@medium", "claude:claude-opus-5-5")
        self.assertEqual(rc, 1, lines)
        self.assertIn("--current does not match current discovery", lines[0])
        self.assertNotIn("gpt-6-2-sol", "\n".join(lines))

    # ---------- check ----------
    def test_check_validates_escalation_and_phase_preferences(self):
        bad = self.prefs("  escalation: {findings: 0, max: 4}\n  orchestrator:\n    unflagged_findings: x\n    phase_effort: maybe\n")
        rc, out = _run(orch.check, _Args(assets=bad, catalog=CATALOG_PATH, now="2026-11-20T21:00:00Z", lockfile="", full=True))
        self.assertEqual(rc, 1, out)
        for key in ("escalation.findings", "escalation.max", "orchestrator.unflagged_findings", "orchestrator.phase_effort"):
            self.assertIn(key, out)
        good = self.prefs("  escalation: {findings: 3, max: 0}\n  orchestrator:\n    unflagged_findings: 3\n    phase_effort: off\n")
        rc, out = _run(orch.check, _Args(assets=good, catalog=CATALOG_PATH, now="2026-11-20T21:00:00Z", lockfile="", full=True))
        self.assertEqual(rc, 0, out)
        notmap = self.prefs("  escalation: 3\n")
        rc, out = _run(orch.check, _Args(assets=notmap, catalog=CATALOG_PATH, now="2026-11-20T21:00:00Z", lockfile="", full=True))
        self.assertEqual(rc, 1, out)


class TestPlanCheck(unittest.TestCase):
    """orch.py plan-check: a plan's "Current state" section stays bounded and history lives in <slug>.log.md."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def _plan(self, text, name="queue.md"):
        path = os.path.join(self.tmp.name, name)
        _write(path, text)
        return path

    def _check(self, path, **kw):
        args = dict(plan=path, max_lines=150, max_kb=40, full=False)
        args.update(kw)
        return _run_orch(orch.plan_check_cmd, _Args(**args))

    def test_bounded_plan_passes(self):
        path = self._plan("# Queue\n\n## Current state\n- PR 12 open\n\n## Remaining batches\n- b2\n")
        rc, out = self._check(path)
        self.assertEqual(rc, 0, out)
        self.assertIn("current state: 3 lines", out)
        self.assertTrue(out.strip().splitlines()[-1].startswith("action: ok"), out)

    def test_append_only_log_without_current_state_is_flagged(self):
        path = self._plan("# Queue\n" + "".join("- 2026-11-%02d: appended note\n" % (i % 28 + 1) for i in range(400)))
        rc, out = self._check(path)
        self.assertEqual(rc, 0, out)
        self.assertIn('warn: no "Current state" section', out)
        last = out.strip().splitlines()[-1]
        self.assertTrue(last.startswith('action: add a "## Current state" section (at most 150 lines)'), out)
        self.assertIn("move history to queue.log.md", last)
        self.assertNotIn("KB", last)

    def test_file_bound_alone_points_at_the_largest_section(self):
        # Review of #45: a 3-line state plus 44 KB of pending briefs and no history must not be told to trim state.
        path = self._plan("# Queue\n## Current state\n- a\n- b\n## Remaining batches\n" + "brief text " * 4100 + "\n")
        rc, out = self._check(path)
        self.assertEqual(rc, 0, out)
        self.assertNotIn("warn: current state", out)
        self.assertRegex(out, r"warn: file 4\d KB > 40 KB \(largest section: Remaining batches, 4\d KB\)")
        last = out.strip().splitlines()[-1]
        self.assertTrue(last.startswith("action: bring the file under 40 KB: move long briefs or history out of Remaining batches "
                                        "into files linked from the plan (history: queue.log.md)"), out)
        self.assertNotIn('rewrite "Current state"', last)

    def test_oversized_section_and_file_are_flagged(self):
        body = "## Current state\n" + "x" * 80 + "\n" + "".join("- item %d\n" % i for i in range(160)) + "## History\n" + "y" * 50000 + "\n"
        rc, out = self._check(self._plan(body))
        self.assertEqual(rc, 0, out)
        self.assertIn("warn: current state 162 lines > 150", out)
        self.assertIn("warn: file 51 KB > 40 KB (largest section: History, 49 KB)", out)
        last = out.strip().splitlines()[-1]
        self.assertTrue(last.startswith('action: rewrite "Current state" in place (at most 150 lines); bring the file under 40 KB'), out)
        self.assertIn("move long briefs or history out of History into files linked from the plan", last)

    def test_state_as_the_bulk_is_not_blamed_on_a_small_section(self):
        path = self._plan("# Title\n## Current state\n" + "- %s\n" % ("s" * 60) * 200)
        rc, out = self._check(path, max_kb=5)
        self.assertRegex(out, r"warn: file 1\d KB > 5 KB \(largest section: Current state, 1\d KB\)")
        last = out.strip().splitlines()[-1]
        self.assertIn('bring the file under 5 KB: summarize "Current state" fields and link bulky values from files', last)
        self.assertNotIn("briefs", last)

    def test_three_line_state_holding_the_bulk_is_told_to_summarize(self):
        # Delta review of #45: a 3-line, 44 KB plan whose bulk is Current state has no briefs or history to move.
        path = self._plan("# Q\n## Current state\n- " + "x" * 45000 + "\n")
        rc, out = self._check(path)
        self.assertEqual(rc, 0, out)
        self.assertNotIn("warn: current state", out)
        last = out.strip().splitlines()[-1]
        self.assertTrue(last.startswith('action: bring the file under 40 KB: summarize "Current state"'), out)
        self.assertNotIn("briefs", last)

    def test_long_heading_is_truncated_in_the_decision_line(self):
        name = "B" * 180
        path = self._plan("## Current state\n- a\n## " + name + "\n" + "brief " * 8000 + "\n")
        rc, out = self._check(path)
        for line in out.strip().splitlines():
            self.assertLessEqual(len(line), 350, line)
        self.assertNotIn(name, out)
        self.assertIn("B" * 39 + "…", out.strip().splitlines()[-1])

    def test_section_ends_at_next_heading_of_same_or_higher_level(self):
        path = self._plan("## Current state\n### Open children\n- a\n## Log\n" + "- old\n" * 300 + "## Later\n# Top\n- x\n")
        rc, out = self._check(path, max_lines=5)
        self.assertIn("current state: 3 lines", out)
        self.assertNotIn("warn: current state", out)

    def test_missing_plan_is_an_error(self):
        rc, out = self._check(os.path.join(self.tmp.name, "nope.md"))
        self.assertEqual(rc, 1, out)
        self.assertTrue(out.strip().splitlines()[-1].startswith("action: rebuild the plan file"), out)


class TestBoard(unittest.TestCase):
    """orch.py board: one row per Items-table row across every plan's "Current state" (references/supervision.md)."""

    PLAN = ("# Q\n## Current state (rewrite in place)\n- quota ok\n### Items\n"
            "| Item | What | State | PR / issue | Needs owner |\n|---|---|---|---|---|\n"
            "| A | cart badge count fix | landed | #748 | no |\n"
            "| B | checkout copy fixes | ready, held | #751 | yes: approve the merge |\n"
            "| C | price rounding | review | #752 | maybe |\n## Remaining batches\n- b3\n")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.plans = os.path.join(self.tmp.name, "plans")
        os.makedirs(self.plans)
        _write(os.path.join(self.plans, "shop.md"), self.PLAN)
        _write(os.path.join(self.plans, "project-c.md"), "# C\n## Current state\n- open: deploy\n")
        _write(os.path.join(self.plans, "shop-brief.md"), "GOAL: fix it\n")  # a brief, not a plan
        _write(os.path.join(self.plans, "shop.log.md"), "## Current state\n| Item | Needs owner |\n|---|---|\n| old | yes: x |\n")

    def cli(self, *args):
        p = run_cli(ORCH, "board", *args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    universal_newlines=True, cwd=self.tmp.name)
        return p.returncode, p.stdout

    def test_rows_put_owner_decisions_first_and_flag_plans_without_a_table(self):
        rc, out = self.cli("--plans-dir", self.plans)
        self.assertEqual(rc, 0, out)
        lines = out.strip().splitlines()
        self.assertEqual(lines[0], "board: 2 plan(s), 3 item(s), 1 need the owner")
        self.assertEqual(lines[1], "shop: B checkout copy fixes | ready, held | #751 | needs owner: yes, approve the merge | B: needs-owner, blocked"
                         f" | plan {os.path.join(self.plans, 'shop.md')} | item B")
        self.assertIn("shop: A cart badge count fix | landed | #748 | needs owner: no | A: done, finished", lines)
        self.assertIn("shop: C price rounding | review | #752 | needs owner: ? (maybe) | C: in-progress, blocked (invalid Needs owner cell)", lines)
        self.assertIn("project-c: no Items table in Current state", lines)
        self.assertNotIn("old", out)
        self.assertEqual(lines[-1], "action: bring the 1 owner decision(s) to the owner, one line each (SKILL.md Step 7); add an Items table "
                                    'to 1 plan(s) and fix 1 Needs owner cell(s) (references/supervision.md#items-table)')

    def test_json_lists_every_row_with_the_decision(self):
        rc, out = self.cli("--plans-dir", self.plans, "--json")
        doc = json.loads(out)
        self.assertEqual(doc["needs_owner"], 1)
        self.assertTrue(doc["decision"].startswith("action: bring the 1 owner decision(s)"))
        shop = next(p for p in doc["plans"] if p["plan"] == "shop")
        self.assertEqual([(i["item"], i["needs_owner"], i["decision"]) for i in shop["items"]],
                         [("A cart badge count fix", False, None), ("B checkout copy fixes", True, "approve the merge"),
                          ("C price rounding", None, None)])
        self.assertFalse(next(p for p in doc["plans"] if p["plan"] == "project-c")["has_items"])

    def test_default_folder_sits_next_to_assets_and_a_clean_board_is_ok(self):
        os.remove(os.path.join(self.plans, "project-c.md"))
        _write(os.path.join(self.plans, "shop.md"), self.PLAN.replace("| maybe |", "| no |").replace("yes: approve the merge", "no"))
        rc, out = self.cli("--assets", os.path.join(self.tmp.name, "assets.yaml"))
        self.assertEqual(out.strip().splitlines()[-1], "ok: 3 item(s) across 1 plan(s); none needs the owner")
        rc, out = self.cli("--plans-dir", os.path.join(self.tmp.name, "nope"))
        self.assertTrue(out.strip().startswith("board: 0 plan(s)"), out)
        self.assertIn("ok: no plans folder at", out.strip().splitlines()[-1])

    def test_a_row_wider_than_the_header_needs_attention(self):
        # Review of #47: an extra cell moved a real decision out of the Needs owner column.
        _write(os.path.join(self.plans, "project-c.md"), "## Current state\n| Item | State | PR / issue | Needs owner |\n|---|---|---|---|\n"
               "| fix A | waiting | #47 | no | yes: approve release |\n")
        rc, out = self.cli("--plans-dir", self.plans)
        self.assertIn("project-c: fix A | waiting | #47 | needs owner: ? (row has 5 cells, header 4)", out)
        rc, out = _run_orch(orch.plan_check_cmd, _Args(plan=os.path.join(self.plans, "project-c.md"), max_lines=150, max_kb=40, full=False))
        self.assertIn("warn: 1 Items row(s) whose cell count differs from the header: fix A", out)
        self.assertFalse(out.strip().splitlines()[-1].startswith("action: ok"), out)

    def test_fenced_examples_are_not_plan_data(self):
        # Review of #47: a fenced example table was published as a real decision.
        _write(os.path.join(self.plans, "project-c.md"), "# C\n```markdown\n## Current state\n| Item | Needs owner |\n|---|---|\n"
               "| sample | yes: SAMPLE_SENTINEL |\n```\n## Current state\n~~~\n| Item | Needs owner |\n|---|---|\n| s2 | yes: SENTINEL_2 |\n~~~\n- real\n")
        rc, out = self.cli("--plans-dir", self.plans, "--json")
        self.assertNotIn("SENTINEL", out)
        self.assertFalse(next(p for p in json.loads(out)["plans"] if p["plan"] == "project-c")["has_items"])

    def test_unreadable_plan_makes_the_board_partial(self):
        # Review of #47: an unreadable plan counted as a brief and the board ended ok.
        _write(os.path.join(self.plans, "shop.md"), self.PLAN.replace("| maybe |", "| no |").replace("yes: approve the merge", "no"))
        os.remove(os.path.join(self.plans, "project-c.md"))
        os.makedirs(os.path.join(self.plans, "locked.md"))  # a directory named like a plan cannot be read, even as root
        rc, out = self.cli("--plans-dir", self.plans)
        self.assertIn("locked: unreadable plan file", out)
        self.assertIn("1 unreadable", out.splitlines()[0])
        self.assertEqual(out.strip().splitlines()[-1], "action: restore read access to 1 plan file(s) (the board is partial), then rerun board")
        doc = json.loads(self.cli("--plans-dir", self.plans, "--json")[1])
        self.assertEqual(doc["unreadable"], ["locked"])

    def test_json_and_messages_carry_no_absolute_path(self):
        # Review of #47: plans_dir and the missing-folder message exposed the absolute local path.
        rc, out = self.cli("--plans-dir", self.plans, "--json")
        shown = json.loads(out)["plans_dir"]  # "plans", or "~/…/plans" when the temp folder sits under HOME
        self.assertEqual(shown, orch._safe_path(self.plans))
        self.assertTrue(shown == "plans" or shown.startswith("~/"), shown)
        rc, out = self.cli("--plans-dir", os.path.join(self.tmp.name, "nope"))
        self.assertNotIn(os.path.realpath(self.tmp.name), out)
        self.assertIn(f"ok: no plans folder at {orch._safe_path(os.path.join(self.tmp.name, 'nope'))};", out)
        home = os.path.expanduser("~")
        self.assertEqual(orch._safe_path(os.path.join(home, ".config", "x")), "~/.config/x")
        rc, out = _run_orch(orch.plan_check_cmd, _Args(plan=os.path.join(self.tmp.name, "gone.md"), max_lines=150, max_kb=40, full=False))
        self.assertNotIn(os.path.realpath(self.tmp.name), out)
        self.assertIn(f"error: plan file {orch._safe_path(os.path.join(self.tmp.name, 'gone.md'))} is not readable", out)

    def test_plan_check_reads_the_items_table(self):
        rc, out = _run_orch(orch.plan_check_cmd, _Args(plan=os.path.join(self.plans, "shop.md"), max_lines=150, max_kb=40, full=False))
        self.assertIn("items: 3 row(s), 1 need the owner", out)
        self.assertIn('warn: 1 Items row(s) without "no" or "yes: <decision>" in Needs owner: C price rounding', out)
        self.assertTrue(out.strip().splitlines()[-1].startswith('action: write each Needs owner cell as "no" or "yes: <decision>"'), out)
        self.assertIn("current state: 8 lines", out)  # "## Current state (rewrite in place)" counts as the section


class ActionableArgumentsTests(unittest.TestCase):
    def cli(self, *args):
        return run_cli(ORCH, *args, text=True, capture_output=True)

    def test_invalid_choice_examples_preserve_caller_arguments(self):
        for value, replacement in (("hgh", "high"), ("???", None)):
            with self.subTest(value=value):
                result = self.cli("select", "--risk=" + value, "--ref", "a ref", "--available", "codex:gpt-6-2-sol")
                self.assertEqual(result.returncode, 2)
                self.assertIn("valid values: low|medium|high", result.stderr)
                if replacement is None:
                    self.assertNotIn("corrected example:", result.stderr)
                    continue
                example = result.stderr.split("corrected example: ")[1].splitlines()[0]
                argv = shlex.split(example)
                self.assertEqual(argv[2:], ["select", "--risk=" + replacement, "--ref", "a ref", "--available", "codex:gpt-6-2-sol"])
                self.assertEqual(orch.build_parser().parse_args(argv[2:]).risk, replacement)
                self.assertEqual("did you mean" in result.stderr, value == "hgh")

    def test_unknown_flag_and_item_add(self):
        for args, hint in (
            (("select", "--tier", "low"), "--complexity/--risk"),
            (("select", "--riskk=low", "--available", "codex:gpt-6-2-sol"), "--risk"),
            (("item", "demo", "add", "A title"), "item demo 'A title'"),
            (("item", "demo", "add", "Title"), "item demo Title --new"),
        ):
            with self.subTest(args=args):
                result = self.cli(*args)
                self.assertEqual(result.returncode, 2)
                self.assertIn(hint, result.stderr.split("unrecognized arguments:")[1])

    def test_numeric_choices_only_list_valid_values(self):
        for value in ("10", "12", "22"):
            with self.subTest(value=value):
                result = self.cli("select", "--coordination", value, "--available", "codex:gpt-6-2-sol")
                self.assertIn("valid values: 0|1|2", result.stderr)
                self.assertNotIn("did you mean", result.stderr)
                self.assertNotIn("corrected example:", result.stderr)

    def test_item_example_preserves_flag_values(self):
        result = self.cli("item", "--event-file", "add", "demo", "add", "Title", "--note", "Title")
        example = shlex.split(result.stderr.split("corrected example: ")[1].splitlines()[0])
        self.assertEqual(example[2:], ["item", "--event-file", "add", "demo", "Title", "--note", "Title", "--new"])
        self.assertEqual(orch.build_parser().parse_args(example[2:]).item, "Title")

    def test_examples_require_a_complete_parse(self):
        for args in (
            ("select", "--risk", "hgh"),
            ("select", "--risk", "hgh", "--help"),
            ("select", "--risk", "hgh", "--complexity", "hadr", "--available", "codex:gpt-6-2-sol"),
            ("select", "--risk", "hgh", "--tire", "--available", "codex:gpt-6-2-sol"),
        ):
            with self.subTest(args=args):
                result = self.cli(*args)
                self.assertEqual(result.returncode, 2)
                self.assertNotIn("corrected example:", result.stderr)

    def test_flag_hints_exclude_weak_matches_and_hidden_options(self):
        for args in (("select", "--tire"), ("log", "--service-tierr")):
            with self.subTest(args=args):
                result = self.cli(*args)
                self.assertNotIn("did you mean", result.stderr)
                self.assertIn("--help", result.stderr)

    def test_documented_enum_values(self):
        for command, flag, choices in (
            ("log", "--event", orch.LOG_EVENTS),
            ("log", "--surface", orch.VALID_SURFACES),
            ("log", "--service-tier", orch.SERVICE_TIERS),
        ):
            with self.subTest(flag=flag):
                help_text = self.cli(command, "--help").stdout
                self.assertIn(f"[{flag} {'|'.join(choices)}]", help_text)

    def test_documented_defaults_match_effective_defaults(self):
        commands = orch.build_parser()._command_parsers
        for command, flag, fallback in (
            ("select", "--role", orch.DEFAULT_SELECT_ROLE),
            ("failure", "--role", orch.DEFAULT_REFUSAL_ROLE),
            ("land-check", "--merge-method", orch.DEFAULT_GITHUB_MERGE_METHOD),
            ("plan", "--outcome", orch.DEFAULT_PLAN_CLOSE_OUTCOME),
            ("review-round", "--result", orch.DEFAULT_REVIEW_RESULT),
            ("escalate", "--cause", None),
        ):
            with self.subTest(command=command, flag=flag):
                action = commands[command]._option_string_actions[flag]
                effective = fallback if action.default is None else action.default
                default = re.search(r"default:\s*(\w+)", action.help)
                self.assertEqual(default.group(1) if default else None, effective)
                if effective is None:
                    self.assertTrue(action.required)
                else:
                    self.assertIn(effective, action.choices)

    def test_choice_suggestions_require_a_unique_best_match(self):
        self.assertIsNone(orch._unique_close_choice("c", ["ca", "cb"]))
        self.assertEqual(orch._unique_close_choice("hgh", ["low", "medium", "high"]), "high")

    def test_enum_help_uses_accepted_values(self):
        parser = orch.build_parser()
        commands = next(action for action in parser._actions if action.dest == "cmd")
        for command, subparser in commands.choices.items():
            for action in subparser._actions:
                if action.choices is None or action.help == argparse.SUPPRESS:
                    continue
                with self.subTest(command=command, argument=action.dest):
                    choices = list(map(str, action.choices))
                    expected = ("choices: " + "|".join(choices) if action.metavar is not None
                                else "{" + ",".join(choices) + "}")
                    self.assertIn(expected, " ".join(subparser.format_help().split()))
                    for choice in action.choices:
                        subparser._check_value(action, choice)

if __name__ == "__main__":
    unittest.main()
