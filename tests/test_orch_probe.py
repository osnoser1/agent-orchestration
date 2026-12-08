import contextlib
import copy
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from tests._isolation import isolate_module, run_cli
from tests._orch_test_support import CATALOG_PATH, FIXTURE_PATH, ORCH, _Args, _run, _write, orch, _assert_none_due, _exh, _probe

setUpModule = isolate_module


class TestProbeMergeAndExhaustedThreshold(unittest.TestCase):
    def setUp(self):
        with open(FIXTURE_PATH, encoding="utf-8") as fh:
            self.fixture = json.load(fh)

    def _probe_codex_windows(self, **windows):
        now = "2026-12-07T12:00:00Z"
        with tempfile.TemporaryDirectory() as tmp:
            assets = os.path.join(tmp, "assets.yaml")
            _write(assets, "providers:\n  - id: codex\n    status: low\n"
                   f"    probe: {{kind: codex, codex_home: '{tmp}'}}\n")
            session = os.path.join(tmp, "sessions", "2026", "12", "07")
            os.makedirs(session)
            _write(os.path.join(session, "rollout-test.jsonl"), json.dumps({
                "timestamp": now,
                "payload": {"type": "token_count", "rate_limits": windows},
            }) + "\n")

            result = run_cli(ORCH, "probe", "--full", "--now", now, "--assets", assets,
                             "--catalog", CATALOG_PATH, cwd=tmp, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout, orch.load_file(assets)["providers"][0]

    def test_codex_keeps_expired_primary_when_secondary_reset_raises(self):
        output, pool = self._probe_codex_windows(
            primary={"used_percent": 90, "resets_at": 1000},
            secondary={"used_percent": 90, "resets_at": 1800000000000000000},
        )
        self.assertIn("codex: ok (0% of reset)", output)
        self.assertEqual(pool["status"], "ok")

    def test_codex_ignores_out_of_range_reset_and_keeps_expired_window(self):
        for reset in (1e12, 1e30, 1800000000000000000):
            with self.subTest(reset=reset):
                output, pool = self._probe_codex_windows(
                    primary={"used_percent": 90, "resets_at": 1000},
                    secondary={"used_percent": 100, "resets_at": reset},
                )
                self.assertIn("codex: ok (0% of reset)", output)
                self.assertEqual((pool["used_percent"], pool["window"]), (0, "reset"))

                output, pool = self._probe_codex_windows(
                    primary={"used_percent": 100, "resets_at": reset},
                    secondary={"used_percent": 12, "window_minutes": 300, "resets_at": 1796688000},
                )
                self.assertIn("codex: ok (12% of 5h", output)
                self.assertEqual((pool["used_percent"], pool["window"]), (12, "5h"))

    def test_codex_ignores_reset_string_outside_utc_range(self):
        output, pool = self._probe_codex_windows(
            primary={"used_percent": 100, "resets_at": "9999-12-31T23:59:59-12:00"},
            secondary={"used_percent": 12, "window_minutes": 300},
        )
        self.assertIn("codex: ok (12% of 5h)", output)
        self.assertEqual((pool["used_percent"], pool["window"]), (12, "5h"))

    def test_codex_ignores_invalid_window_numbers(self):
        for fields in ({"window_minutes": float("inf")}, {"window_minutes": "invalid"},
                       {"used_percent": "invalid"}, {"used_percent": float("nan")}):
            with self.subTest(fields=fields):
                output, pool = self._probe_codex_windows(
                    primary={"used_percent": 100, **fields},
                    secondary={"used_percent": 12, "window_minutes": 300},
                )
                self.assertIn("codex: ok (12% of 5h)", output)
                self.assertEqual((pool["used_percent"], pool["window"]), (12, "5h"))

    def test_codex_probe_reports_expired_window_as_reset(self):
        output, pool = self._probe_codex_windows(
            primary={"used_percent": 100, "window_minutes": 300, "resets_at": 1000},
        )
        self.assertIn("codex: ok (0% of reset)", output)
        self.assertEqual((pool["status"], pool["used_percent"], pool["window"]), ("ok", 0, "reset"))

    def test_antigravity_probe_defaults_kept_group_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            assets = os.path.join(tmp, "assets.yaml")
            _write(assets, """providers:
  - id: antigravity
    probe: {kind: antigravity, group: Sampled}
    groups:
      - name: Unobserved
        models: [gemini-4-argon]
""")
            output, pool = self._probe_antigravity_group(assets, 100, expected_rc=0)
            self.assertIn("antigravity: ok (1/2 groups usable)", output)
            self.assertIn("group Unobserved: ok [gemini-4-argon]", output)
            self.assertEqual(pool["status"], "ok")
            self.assertEqual(pool["groups"][1]["status"], "ok")

    def _probe_antigravity_group(self, assets, used_percent, *, expected_rc):
        sample = {"groups": [{
            "name": "Sampled", "models": ["gemini-4-neon"], "used_percent": used_percent, "window": "5h",
        }]}
        args = _probe(assets, provider="antigravity")
        args.full = True
        with mock.patch.object(orch, "probe_antigravity", return_value=(sample, None)):
            rc, output = _run(orch.probe, args)
        self.assertEqual(rc, expected_rc, output)
        return output, orch.load_file(assets)["providers"][0]

    def test_antigravity_probe_retains_provider_lock_with_unobserved_groups(self):
        cases = (("zero sample", 0, False, "ok"),
                 ("unobserved exhausted group", 20, False, "exhausted"),
                 ("manual reset", 100, True, "ok"))
        until = "2026-11-21T00:00:00+00:00"
        for case, pct, manual_reset, unobserved_status in cases:
            with self.subTest(case=case), tempfile.TemporaryDirectory() as tmp:
                assets = os.path.join(tmp, "assets.yaml")
                _write(assets, f"""providers:
  - id: antigravity
    status: exhausted
    exhausted_until: {until}
    manual_reset: {str(manual_reset).lower()}
    probe: {{kind: antigravity, group: Sampled}}
    groups:
      - name: Sampled
        status: {'exhausted' if manual_reset else 'ok'}
      - name: Unobserved
        status: {unobserved_status}
""")
                _, pool = self._probe_antigravity_group(assets, pct, expected_rc=4)
                self.assertEqual((pool["status"], pool["exhausted_until"]), ("exhausted", until))
                self.assertNotIn("used_percent", pool["groups"][1])

    def test_antigravity_probe_keeps_selected_group_without_usage(self):
        with tempfile.TemporaryDirectory() as tmp:
            assets = os.path.join(tmp, "assets.yaml")
            _write(assets, """providers:
  - id: antigravity
    status: ok
    used_percent: 40
    window: 5h
    probe: {kind: antigravity, group: Sampled}
    groups:
      - name: Unobserved
        status: ok
        models: [gemini-4-argon]
""")
            data = {"groups": [{"name": "Sampled", "models": ["gemini-4-neon"],
                                "buckets": [{"window": "5h", "remaining_fraction": 0}]}]}
            response = subprocess.CompletedProcess(["agy"], 0, json.dumps(data), "")
            args = _probe(assets, provider="antigravity")
            args.full = True
            output = io.StringIO()
            with mock.patch("shutil.which", return_value="/usr/bin/agy"), mock.patch(
                "subprocess.run", return_value=response
            ), contextlib.redirect_stdout(output):
                self.assertEqual(orch.probe(args), 0)
            self.assertIn("antigravity: ok (1/2 groups usable)", output.getvalue())
            self.assertIn("group Unobserved: ok [gemini-4-argon]", output.getvalue())
            pool = orch.load_file(assets)["providers"][0]
            self.assertNotIn("used_percent", pool)
            self.assertNotIn("window", pool)
            self.assertEqual({g["name"]: g["status"] for g in pool["groups"]},
                             {"Sampled": "exhausted", "Unobserved": "ok"})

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

                def probe(provider=provider, result=result, assets_path=assets_path):
                    with mock.patch.object(orch, f"probe_{provider}", return_value=(result, None)):
                        return _run(orch.probe, _probe(assets_path, provider=provider))

                def persisted(assets_path=assets_path, group=group):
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


if __name__ == "__main__":
    unittest.main()
