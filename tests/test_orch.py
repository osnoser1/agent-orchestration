import argparse
import contextlib
import concurrent.futures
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
import threading
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)
from tests._isolation import isolate_module as setUpModule, run_cli  # noqa: E402

SCRIPTS_DIR = os.path.join(REPO_ROOT, "skills", "agent-orchestration", "scripts")
ORCH = os.path.join(SCRIPTS_DIR, "orch.py")
CATALOG_PATH = os.path.join(REPO_ROOT, "skills", "agent-orchestration", "catalog.yaml")
FIXTURE_PATH = os.path.join(REPO_ROOT, "tests", "fixtures", "agy-usage-sample.json")

sys.path.insert(0, SCRIPTS_DIR)
import orch  # noqa: E402


def _assert_none_due(tc, text):
    """`followups` with nothing due prints only its closing `action:` line."""
    lines = text.strip().splitlines()
    tc.assertEqual(len(lines), 1, text)
    tc.assertTrue(lines[0].startswith("action: no follow-up is due"), text)


def _Args(**kw):
    """CLI-argument stand-in. These tests assert the detailed (`--full`) output; compact output is covered in test_output_contract.py."""
    kw.setdefault("full", True)
    return mock.Mock(**kw)


class TestAntigravityGroupQuota(unittest.TestCase):
    def setUp(self):
        with open(FIXTURE_PATH, encoding="utf-8") as fh:
            self.fixture = json.load(fh)
        self.catalog = orch.load_file(CATALOG_PATH)
        self.now = orch.get_now("2026-11-20T21:00:00Z")

    def test_parse_fixture_groups_and_model_mapping(self):
        result, err = orch.parse_antigravity_usage(self.fixture, self.now, catalog=self.catalog)
        self.assertIsNone(err)
        groups = {g["name"]: g for g in result["groups"]}
        self.assertEqual(
            set(groups.keys()),
            {"Gemini Models", "Claude and GPT models", "Gemini 4 Argon"},
        )

        # Gemini Models: weekly 47.36% remaining -> 52.6% used; 5h 75.53% remaining -> 24.5% used.
        # Most constraining active bucket is weekly (7d).
        gemini = groups["Gemini Models"]
        self.assertEqual(gemini["used_percent"], 52.6)
        self.assertEqual(gemini["window"], "7d")
        self.assertEqual(gemini["resets_at"], "2026-11-26T15:58:04+00:00")
        self.assertEqual(
            gemini["models"],
            ["gemini-4-neon", "gemini-4-hydrogen", "gemini-pro-orchestrator-neon", "gemini-3-8-flash"],
        )

        # Claude and GPT models: weekly 0% remaining -> 100% used; 5h disabled -> skipped.
        cg = groups["Claude and GPT models"]
        self.assertEqual(cg["used_percent"], 100)
        self.assertEqual(cg["window"], "7d")
        self.assertEqual(cg["resets_at"], "2026-11-27T15:59:36+00:00")
        self.assertEqual(
            cg["models"],
            ["claude-opus-5-5", "claude-sonnet-5-5", "gpt-oss-120b"],
        )

        # Gemini 4 Argon: standalone group matched by group name -> gemini-4-argon, 0% used.
        argon = groups["Gemini 4 Argon"]
        self.assertEqual(argon["used_percent"], 0)
        self.assertEqual(argon["window"], "7d")
        self.assertEqual(argon["resets_at"], "2026-11-27T21:23:09+00:00")
        self.assertEqual(argon["models"], ["gemini-4-argon"])

        # All fixture model names (including "Orchestrator (Neon)") map cleanly to catalog ids.
        self.assertEqual(result["unmatched"], [])

    def test_disabled_5h_bucket_ignored_even_when_higher_usage(self):
        data = copy.deepcopy(self.fixture)
        # Set weekly to 60% remaining (40% used), keep 5h disabled with 0.01 remaining (99% used).
        cg_buckets = data["command"]["data"]["groups"][1]["buckets"]
        cg_buckets[0]["remaining_fraction"] = 0.6
        cg_buckets[1]["disabled"] = True
        cg_buckets[1]["remaining_fraction"] = 0.01

        result, err = orch.parse_antigravity_usage(data, self.now, catalog=self.catalog)
        self.assertIsNone(err)
        cg = next(g for g in result["groups"] if g["name"] == "Claude and GPT models")
        self.assertEqual(cg["used_percent"], 40)
        self.assertEqual(cg["window"], "7d")

    def test_expired_bucket_reset_skipped(self):
        # At 2026-11-21T02:00:00Z, gemini-5h (2026-11-21T01:46:21Z) has expired, weekly still active.
        data = copy.deepcopy(self.fixture)
        # Make 5h bucket 99% used (would normally win), but expired relative to later_now.
        data["command"]["data"]["groups"][0]["buckets"][1]["remaining_fraction"] = 0.01
        later_now = orch.get_now("2026-11-21T02:00:00Z")

        result, err = orch.parse_antigravity_usage(data, later_now, catalog=self.catalog)
        self.assertIsNone(err)
        gemini = next(g for g in result["groups"] if g["name"] == "Gemini Models")
        self.assertEqual(gemini["used_percent"], 52.6)
        self.assertEqual(gemini["window"], "7d")

        # Past ALL reset times -> every group reports 0% / reset.
        far_future = orch.get_now("2026-12-01T00:00:00Z")
        result_future, err = orch.parse_antigravity_usage(self.fixture, far_future, catalog=self.catalog)
        self.assertIsNone(err)
        for g in result_future["groups"]:
            self.assertEqual(g["used_percent"], 0)
            self.assertEqual(g["window"], "reset")
            self.assertIsNone(g["resets_at"])

    def test_probe_persists_groups_and_best_provider_status(self):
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
                args=["agy", "-p", "/usage", "--output-format", "json"],
                returncode=0,
                stdout=json.dumps(self.fixture),
                stderr="",
            )
            args = _Args(
                assets=assets_path,
                catalog=CATALOG_PATH,
                now="2026-11-20T21:00:00Z",
                provider="antigravity",
                low_threshold=None,
            )
            buf = io.StringIO()
            with mock.patch("shutil.which", return_value="/usr/bin/agy"), mock.patch(
                "subprocess.run", return_value=fake_proc
            ), contextlib.redirect_stdout(buf):
                rc = orch.probe(args)

            self.assertEqual(rc, 0)
            out = buf.getvalue()
            self.assertIn("antigravity: ok (2/3 groups usable)", out)
            self.assertIn("group Gemini Models: ok (52.6% of 7d", out)
            self.assertIn("group Claude and GPT models: exhausted (100% of 7d", out)
            self.assertIn("group Gemini 4 Argon: ok (0% of 7d", out)
            self.assertNotIn("unmatched model names", out)

            # Verify persisted YAML round-trips cleanly and passes orch.py check.
            loaded = orch.load_file(assets_path)
            ag = loaded["providers"][0]
            self.assertEqual(ag["status"], "ok")
            self.assertEqual(ag["policy"], "spend-first")
            self.assertEqual(len(ag["groups"]), 3)
            by_name = {g["name"]: g for g in ag["groups"]}
            self.assertEqual(by_name["Claude and GPT models"]["status"], "exhausted")
            self.assertEqual(by_name["Gemini Models"]["status"], "ok")
            self.assertEqual(by_name["Gemini 4 Argon"]["status"], "ok")
            self.assertIn("gemini-pro-orchestrator-neon", by_name["Gemini Models"]["models"])

            check_args = _Args(assets=assets_path, catalog=CATALOG_PATH)
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(orch.check(check_args), 0)

    def test_select_excludes_exhausted_group_and_picks_gemini_4_neon(self):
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
                    "  - id: claude\n"
                    "    policy: preserve\n"
                    "    status: ok\n"
                )

            fake_proc = subprocess.CompletedProcess(
                args=["agy"], returncode=0, stdout=json.dumps(self.fixture), stderr=""
            )
            probe_args = _Args(
                assets=assets_path,
                catalog=CATALOG_PATH,
                now="2026-11-23T21:00:00Z",
                provider="antigravity",
                low_threshold=None,
            )
            with mock.patch("shutil.which", return_value="/usr/bin/agy"), mock.patch(
                "subprocess.run", return_value=fake_proc
            ), contextlib.redirect_stdout(io.StringIO()):
                orch.probe(probe_args)

            # select --complexity hard --risk high (T4 >= 57) with antigravity models + claude fallback
            sel_args = _Args(
                assets=assets_path,
                catalog=CATALOG_PATH,
                now="2026-11-23T21:00:00Z",
                complexity="hard",
                risk="high",
                available="antigravity:claude-opus-5-5,antigravity:gemini-4-neon,antigravity:gemini-4-argon,claude:claude-opus-5-5",
                ui=False,
                fail_on_low=False,
            )
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = orch.select(sel_args)
            self.assertEqual(rc, 0)
            out = buf.getvalue()
            self.assertIn("implementer: antigravity / gemini-4-neon @ high", out)
            self.assertIn("reviewer (T4, different family): claude / claude-opus-5-5 @ xhigh", out)
            self.assertIn("antigravity:claude-opus-5-5: group Claude and GPT models exhausted", out)

            # Even with --ui (which prefers Anthropic), antigravity:claude-opus-5-5 is excluded.
            sel_ui = _Args(**{**sel_args.__dict__, "ui": True, "available": "antigravity:claude-opus-5-5,antigravity:gemini-4-neon"})
            buf_ui = io.StringIO()
            with contextlib.redirect_stdout(buf_ui):
                rc_ui = orch.select(sel_ui)
            self.assertEqual(rc_ui, 0)
            self.assertIn("implementer: antigravity / gemini-4-neon @ high", buf_ui.getvalue())

            # After the Claude/GPT group reset passes, antigravity:claude-opus-5-5 becomes eligible again.
            sel_after = _Args(
                **{
                    **sel_args.__dict__,
                    "now": "2026-11-28T00:00:00Z",
                    "ui": True,
                    "available": "antigravity:claude-opus-5-5,antigravity:gemini-4-neon",
                }
            )
            buf_after = io.StringIO()
            with contextlib.redirect_stdout(buf_after):
                rc_after = orch.select(sel_after)
            self.assertEqual(rc_after, 0)
            self.assertIn("implementer: antigravity / claude-opus-5-5 @ xhigh", buf_after.getvalue())

    def test_low_status_applies_per_group(self):
        with tempfile.TemporaryDirectory() as tmp:
            assets_path = os.path.join(tmp, "assets.yaml")
            with open(assets_path, "w", encoding="utf-8") as fh:
                fh.write(
                    "version: 1\n"
                    "providers:\n"
                    "  - id: antigravity\n"
                    "    policy: normal\n"
                    "    status: ok\n"
                    "    groups:\n"
                    '      - name: "Gemini Models"\n'
                    "        models: [gemini-4-neon, gemini-4-hydrogen]\n"
                    "        status: low\n"
                    "        used_percent: 90\n"
                    "        window: 7d\n"
                    "        resets_at: 2026-11-26T15:58:04+00:00\n"
                    '      - name: "Gemini 4 Argon"\n'
                    "        models: [gemini-4-argon]\n"
                    "        status: ok\n"
                    "        used_percent: 10\n"
                    "        window: 7d\n"
                    "        resets_at: 2026-11-27T21:23:09+00:00\n"
                )

            # T3 (hard/low, >=50): gemini-4-argon (ok, score 51) beats gemini-4-neon (low, score 55).
            sel_args = _Args(
                assets=assets_path,
                catalog=CATALOG_PATH,
                now="2026-11-20T21:00:00Z",
                complexity="hard",
                risk="low",
                available="antigravity:gemini-4-neon,antigravity:gemini-4-argon",
                ui=False,
                fail_on_low=False,
            )
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = orch.select(sel_args)
            self.assertEqual(rc, 0)
            self.assertIn("implementer: antigravity / gemini-4-argon @ high", buf.getvalue())

            # With --fail-on-low, gemini-4-neon alone is blocked (exit 3), while gemini-4-argon succeeds (exit 0).
            sel_blocked = _Args(**{**sel_args.__dict__, "available": "antigravity:gemini-4-neon", "fail_on_low": True})
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(orch.select(sel_blocked), 3)

            sel_ok = _Args(**{**sel_args.__dict__, "available": "antigravity:gemini-4-argon", "fail_on_low": True})
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(orch.select(sel_ok), 0)

    def test_low_group_penalized_below_ok_provider_even_with_higher_policy(self):
        with tempfile.TemporaryDirectory() as tmp:
            assets_path = os.path.join(tmp, "assets.yaml")
            with open(assets_path, "w", encoding="utf-8") as fh:
                fh.write(
                    "version: 1\n"
                    "providers:\n"
                    "  - id: antigravity\n"
                    "    policy: spend-first\n"
                    "    status: ok\n"
                    "    groups:\n"
                    '      - name: "Gemini Models"\n'
                    "        models: [gemini-4-neon]\n"
                    "        status: low\n"
                    "        used_percent: 90\n"
                    "        window: 7d\n"
                    "        resets_at: 2026-11-26T15:58:04+00:00\n"
                    "  - id: codex\n"
                    "    policy: normal\n"
                    "    status: ok\n"
                )
            sel_args = _Args(
                assets=assets_path,
                catalog=CATALOG_PATH,
                now="2026-11-20T21:00:00Z",
                complexity="hard",
                risk="low",
                available="antigravity:gemini-4-neon,codex:gpt-6-2-sol",
                ui=False,
                fail_on_low=False,
            )
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = orch.select(sel_args)
            self.assertEqual(rc, 0)
            self.assertIn("implementer: codex / gpt-6-2-sol @ medium", buf.getvalue())

    def test_all_groups_exhausted_sets_provider_exhausted_and_reprobe_overwrites(self):
        data = copy.deepcopy(self.fixture)
        for g in data["command"]["data"]["groups"]:
            for b in g["buckets"]:
                if not b.get("disabled"):
                    b["remaining_fraction"] = 0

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

            fake_all_exhausted = subprocess.CompletedProcess(
                args=["agy"], returncode=0, stdout=json.dumps(data), stderr=""
            )
            probe_args = _Args(
                assets=assets_path,
                catalog=CATALOG_PATH,
                now="2026-11-20T21:00:00Z",
                provider="antigravity",
                low_threshold=None,
            )
            buf = io.StringIO()
            with mock.patch("shutil.which", return_value="/usr/bin/agy"), mock.patch(
                "subprocess.run", return_value=fake_all_exhausted
            ), contextlib.redirect_stdout(buf):
                rc = orch.probe(probe_args)
            self.assertEqual(rc, 4)
            self.assertIn("antigravity: exhausted (0/3 groups usable", buf.getvalue())

            loaded = orch.load_file(assets_path)
            ag = loaded["providers"][0]
            self.assertEqual(ag["status"], "exhausted")
            # Earliest reset among the exhausted groups (gemini-5h is 2026-11-21T01:46:21+00:00,
            # while Gemini Models most constraining tie-break picks weekly 2026-11-26 since both 100% -> latest reset).
            self.assertEqual(ag["exhausted_until"], "2026-11-26T15:58:04+00:00")

            # Re-probing with the normal fixture replaces the groups block cleanly and clears exhaustion.
            fake_ok = subprocess.CompletedProcess(
                args=["agy"], returncode=0, stdout=json.dumps(self.fixture), stderr=""
            )
            with mock.patch("shutil.which", return_value="/usr/bin/agy"), mock.patch(
                "subprocess.run", return_value=fake_ok
            ), contextlib.redirect_stdout(io.StringIO()):
                rc2 = orch.probe(probe_args)
            self.assertEqual(rc2, 0)
            loaded2 = orch.load_file(assets_path)
            ag2 = loaded2["providers"][0]
            self.assertEqual(ag2["status"], "ok")
            self.assertNotIn("exhausted_until", ag2)
            self.assertEqual(len(ag2["groups"]), 3)

    def test_provider_without_groups_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            assets_path = os.path.join(tmp, "assets.yaml")
            with open(assets_path, "w", encoding="utf-8") as fh:
                fh.write(
                    "version: 1\n"
                    "providers:\n"
                    "  - id: claude\n"
                    "    policy: normal\n"
                    "    status: exhausted\n"
                    "    exhausted_until: 2026-11-25T00:00:00+00:00\n"
                    "  - id: codex\n"
                    "    policy: normal\n"
                    "    status: ok\n"
                )
            sel_args = _Args(
                assets=assets_path,
                catalog=CATALOG_PATH,
                now="2026-11-20T21:00:00Z",
                complexity="hard",
                risk="low",
                available="claude:claude-opus-5-5,codex:gpt-6-2-sol",
                ui=False,
                fail_on_low=False,
            )
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = orch.select(sel_args)
            self.assertEqual(rc, 0)
            out = buf.getvalue()
            self.assertIn("implementer: codex / gpt-6-2-sol @ medium", out)
            self.assertIn("claude:claude-opus-5-5: provider exhausted", out)


class TestUiAndPreferredFallback(unittest.TestCase):
    def _write_anthropic_exhausted_assets(self, path, ui_fallback=None):
        pref_line = f"  ui_fallback: {ui_fallback}\n" if ui_fallback else ""
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(
                "# user comment preserved\n"
                "version: 1\n"
                "updated: 2026-11-20T09:00:00+00:00\n"
                "preferences:\n"
                "  pay_per_use: never\n"
                f"{pref_line}"
                "providers:\n"
                "  - id: claude\n"
                "    policy: preserve\n"
                "    status: exhausted\n"
                "    exhausted_until: 2026-11-23T08:00:00+00:00\n"
                "  - id: antigravity\n"
                "    policy: spend-first\n"
                "    status: ok\n"
                "    groups:\n"
                '      - name: "Gemini Models"\n'
                "        models: [gemini-4-neon, gemini-4-hydrogen]\n"
                "        status: ok\n"
                "        used_percent: 30\n"
                "        window: 7d\n"
                "        resets_at: 2026-11-26T15:58:04+00:00\n"
                '      - name: "Claude and GPT models"\n'
                "        models: [claude-opus-5-5, claude-sonnet-5-5]\n"
                "        status: exhausted\n"
                "        used_percent: 100\n"
                "        window: 7d\n"
                "        resets_at: 2026-11-27T15:59:36+00:00\n"
                "  - id: codex\n"
                "    policy: normal\n"
                "    status: ok\n"
            )

    def test_ui_fallback_proceed_marks_provisional_and_records_followup(self):
        with tempfile.TemporaryDirectory() as tmp:
            assets_path = os.path.join(tmp, "assets.yaml")
            self._write_anthropic_exhausted_assets(assets_path)  # default is proceed

            sel_args = _Args(
                assets=assets_path,
                catalog=CATALOG_PATH,
                now="2026-11-20T21:00:00Z",
                complexity="standard",
                risk="low",
                available="claude:claude-sonnet-5-5,antigravity:claude-sonnet-5-5,antigravity:gemini-4-neon,codex:gpt-6-2-sol",
                ui=True,
                fail_on_low=False,
                prefer_family=None,
                fallback=None,
                ref="PR #42",
            )
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = orch.select(sel_args)
            self.assertEqual(rc, 0)
            out = buf.getvalue()
            self.assertIn("[provisional]", out)
            self.assertIn("2026-11-23T08:00:00+00:00", out)
            self.assertIn("implementer: antigravity / gemini-4-neon @ low", out)

            loaded = orch.load_file(assets_path)
            followups = loaded.get("followups") or []
            self.assertEqual(len(followups), 1)
            self.assertEqual(
                followups[0],
                {
                    "kind": "ui-review",
                    "ref": "PR #42",
                    "recorded_at": "2026-11-20T21:00:00+00:00",
                    "needs": "ui-ux-review",
                    "after": "2026-11-23T08:00:00+00:00",
                },
            )
            # Comment preserved
            with open(assets_path, encoding="utf-8") as fh:
                self.assertIn("# user comment preserved", fh.read())

            # Re-running with same ref does not duplicate
            with contextlib.redirect_stdout(io.StringIO()):
                orch.select(sel_args)
            self.assertEqual(len(orch.load_file(assets_path).get("followups") or []), 1)

    def test_ui_fallback_defer_reports_earliest_reset(self):
        with tempfile.TemporaryDirectory() as tmp:
            assets_path = os.path.join(tmp, "assets.yaml")
            self._write_anthropic_exhausted_assets(assets_path, ui_fallback="defer")

            sel_args = _Args(
                assets=assets_path,
                catalog=CATALOG_PATH,
                now="2026-11-20T21:00:00Z",
                complexity="standard",
                risk="low",
                available="claude:claude-sonnet-5-5,antigravity:claude-sonnet-5-5,antigravity:gemini-4-neon",
                ui=True,
                fail_on_low=False,
                prefer_family=None,
                fallback=None,
                ref="PR #43",
            )
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = orch.select(sel_args)
            self.assertEqual(rc, 3)
            out = buf.getvalue()
            self.assertIn("DEFER", out)
            self.assertIn("2026-11-23T08:00:00+00:00", out)
            self.assertFalse(orch.load_file(assets_path).get("followups"))

    def test_ui_fallback_ask_prompts_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            assets_path = os.path.join(tmp, "assets.yaml")
            self._write_anthropic_exhausted_assets(assets_path, ui_fallback="ask")

            sel_args = _Args(
                assets=assets_path,
                catalog=CATALOG_PATH,
                now="2026-11-20T21:00:00Z",
                complexity="standard",
                risk="low",
                available="claude:claude-sonnet-5-5,antigravity:gemini-4-neon",
                ui=True,
                fail_on_low=False,
                prefer_family=None,
                fallback=None,
                ref="PR #44",
            )
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = orch.select(sel_args)
            self.assertEqual(rc, 3)
            out = buf.getvalue()
            self.assertIn("ASK", out)
            self.assertIn("2026-11-23T08:00:00+00:00", out)
            self.assertIn("antigravity / gemini-4-neon @ low", out)
            self.assertFalse(orch.load_file(assets_path).get("followups"))

    def test_generic_prefer_family_applies_same_fallback_rules(self):
        with tempfile.TemporaryDirectory() as tmp:
            assets_path = os.path.join(tmp, "assets.yaml")
            with open(assets_path, "w", encoding="utf-8") as fh:
                fh.write(
                    "version: 1\n"
                    "preferences:\n"
                    "  ui_fallback: defer\n"
                    "providers:\n"
                    "  - id: codex\n"
                    "    policy: normal\n"
                    "    status: exhausted\n"
                    "    exhausted_until: 2026-11-22T12:00:00+00:00\n"
                    "  - id: antigravity\n"
                    "    policy: normal\n"
                    "    status: ok\n"
                )
            base = dict(
                assets=assets_path,
                catalog=CATALOG_PATH,
                now="2026-11-20T21:00:00Z",
                complexity="standard",
                risk="low",
                available="codex:gpt-6-2-sol,antigravity:gemini-4-neon",
                ui=False,
                fail_on_low=False,
                prefer_family="openai",
                fallback=None,
                ref="branch-api",
            )
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = orch.select(_Args(**base))
            self.assertEqual(rc, 3)
            self.assertIn("DEFER", buf.getvalue())
            self.assertIn("openai", buf.getvalue())
            self.assertIn("2026-11-22T12:00:00+00:00", buf.getvalue())

            # Override to proceed -> provisional + follow-up with needs: openai
            buf_p = io.StringIO()
            with contextlib.redirect_stdout(buf_p):
                rc_p = orch.select(_Args(**{**base, "fallback": "proceed"}))
            self.assertEqual(rc_p, 0)
            self.assertIn("[provisional]", buf_p.getvalue())
            fus = orch.load_file(assets_path).get("followups") or []
            self.assertEqual(len(fus), 1)
            self.assertEqual(fus[0]["needs"], "openai")
            self.assertEqual(fus[0]["ref"], "branch-api")

    def test_followup_reported_due_after_reset_and_cleared_with_done(self):
        with tempfile.TemporaryDirectory() as tmp:
            assets_path = os.path.join(tmp, "assets.yaml")
            self._write_anthropic_exhausted_assets(assets_path, ui_fallback="proceed")

            # Record follow-up while Anthropic is exhausted
            sel_args = _Args(
                assets=assets_path,
                catalog=CATALOG_PATH,
                now="2026-11-20T21:00:00Z",
                complexity="standard",
                risk="low",
                available="claude:claude-sonnet-5-5,antigravity:gemini-4-neon",
                ui=True,
                fail_on_low=False,
                prefer_family=None,
                fallback=None,
                ref="PR #99",
            )
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(orch.select(sel_args), 0)

            # Before reset: followups --due reports none due
            fu_before = _Args(
                assets=assets_path,
                catalog=CATALOG_PATH,
                now="2026-11-21T00:00:00Z",
                available=None,
                due=True,
                add=False,
                done=None,
            )
            buf_before = io.StringIO()
            with contextlib.redirect_stdout(buf_before):
                rc = orch.followups_cmd(fu_before)
            self.assertEqual(rc, 0)
            self.assertNotIn("PR #99", buf_before.getvalue())

            # After claude resets (2026-11-23T08:00:00+00:00) without discovery:
            # probe and followups --due report pending (not due) because no --available was passed.
            probe_after = _Args(
                assets=assets_path,
                catalog=CATALOG_PATH,
                now="2026-11-23T09:00:00Z",
                provider=None,
                low_threshold=None,
                available=None,
            )
            buf_probe = io.StringIO()
            with mock.patch("orch._infer_probe", return_value=None), contextlib.redirect_stdout(buf_probe):
                orch.probe(probe_after)
            out_probe = buf_probe.getvalue()
            self.assertIn("pending: needs ui-ux-review", out_probe)
            self.assertNotIn("followup due", out_probe)
            self.assertIn("PR #99", out_probe)
            self.assertIn("claude", out_probe)

            fu_after_nodisc = _Args(**{**fu_before.__dict__, "now": "2026-11-23T09:00:00Z", "available": None})
            buf_after_nodisc = io.StringIO()
            with contextlib.redirect_stdout(buf_after_nodisc):
                orch.followups_cmd(fu_after_nodisc)
            self.assertIn("pending: needs ui-ux-review", buf_after_nodisc.getvalue())
            self.assertNotIn("followup due", buf_after_nodisc.getvalue())
            self.assertIn("PR #99", buf_after_nodisc.getvalue())

            # With discovery excluding Claude: not due in probe or followups --due
            probe_other = _Args(**{**probe_after.__dict__, "available": "antigravity:gemini-4-neon"})
            buf_probe_other = io.StringIO()
            with mock.patch("orch._infer_probe", return_value=None), contextlib.redirect_stdout(buf_probe_other):
                orch.probe(probe_other)
            self.assertNotIn("followup due", buf_probe_other.getvalue())

            fu_other = _Args(**{**fu_after_nodisc.__dict__, "available": "antigravity:gemini-4-neon"})
            buf_fu_other = io.StringIO()
            with contextlib.redirect_stdout(buf_fu_other):
                orch.followups_cmd(fu_other)
            self.assertNotIn("followup due", buf_fu_other.getvalue())

            # With discovery including Claude: both probe and followups --due report it due
            probe_with_claude = _Args(
                **{**probe_after.__dict__, "available": "claude:claude-sonnet-5-5,antigravity:gemini-4-neon"}
            )
            buf_probe_claude = io.StringIO()
            with mock.patch("orch._infer_probe", return_value=None), contextlib.redirect_stdout(buf_probe_claude):
                orch.probe(probe_with_claude)
            self.assertIn("followup due", buf_probe_claude.getvalue())
            self.assertIn("PR #99", buf_probe_claude.getvalue())
            self.assertIn("claude", buf_probe_claude.getvalue())

            fu_after = _Args(
                **{**fu_after_nodisc.__dict__, "available": "claude:claude-sonnet-5-5,antigravity:gemini-4-neon"}
            )
            buf_after = io.StringIO()
            with contextlib.redirect_stdout(buf_after):
                orch.followups_cmd(fu_after)
            self.assertIn("followup due", buf_after.getvalue())
            self.assertIn("PR #99", buf_after.getvalue())

            # Mark done -> removed from assets.yaml
            fu_done = _Args(**{**fu_after.__dict__, "done": "PR #99", "due": False})
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(orch.followups_cmd(fu_done), 0)
            self.assertFalse(orch.load_file(assets_path).get("followups"))

    def test_not_offered_repro_proceeds_with_note_no_reset_no_followup_no_due(self):
        example_assets = os.path.join(REPO_ROOT, "skills", "agent-orchestration", "assets", "assets.example.yaml")
        with tempfile.TemporaryDirectory() as tmp:
            assets_path = os.path.join(tmp, "a.yaml")
            with open(example_assets, encoding="utf-8") as src, open(assets_path, "w", encoding="utf-8") as dst:
                dst.write(src.read())

            for mode in (None, "proceed", "defer", "ask"):
                sel_args = _Args(
                    assets=assets_path,
                    catalog=CATALOG_PATH,
                    now="2026-11-20T21:00:00Z",
                    complexity="standard",
                    risk="medium",
                    available="codex:gpt-6-2-sol,antigravity:gemini-4-neon",
                    ui=True,
                    fail_on_low=False,
                    prefer_family=None,
                    fallback=mode,
                    ref="demo",
                )
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    rc = orch.select(sel_args)
                self.assertEqual(rc, 0, msg=f"mode={mode} should never block when preferred family is not offered here")
                out = buf.getvalue()
                self.assertIn("[note]", out)
                self.assertIn("unavailable in this harness", out)
                self.assertNotIn("[provisional]", out)
                self.assertNotIn("DEFER", out)
                self.assertNotIn("ASK", out)
                self.assertNotIn("2026-12-02", out)
                self.assertNotIn("earliest reset", out)
                self.assertNotIn("followup recorded", out)
                self.assertNotIn("followup due", out)
                self.assertIn("implementer: codex / gpt-6-2-sol @ low", out)
                self.assertFalse(orch.load_file(assets_path).get("followups"))

    def test_not_offered_without_assets_account_or_with_prefer_family_never_blocks(self):
        with tempfile.TemporaryDirectory() as tmp:
            assets_path = os.path.join(tmp, "codex-only.yaml")
            with open(assets_path, "w", encoding="utf-8") as fh:
                fh.write(
                    "version: 1\n"
                    "preferences:\n"
                    "  ui_fallback: defer\n"
                    "providers:\n"
                    "  - id: codex\n"
                    "    policy: normal\n"
                    "    status: ok\n"
                    "  - id: anthropic-api\n"
                    "    policy: avoid\n"
                    "    pay_per_use: true\n"
                    "    status: ok\n"
                )

            for mode in (None, "proceed", "defer", "ask"):
                sel_args = _Args(
                    assets=assets_path,
                    catalog=CATALOG_PATH,
                    now="2026-11-20T21:00:00Z",
                    complexity="standard",
                    risk="medium",
                    available="codex:gpt-6-2-sol",
                    ui=True,
                    fail_on_low=False,
                    prefer_family=None,
                    fallback=mode,
                    ref="codex-ui",
                )
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    rc = orch.select(sel_args)
                self.assertEqual(rc, 0, msg=f"mode={mode} should never block")
                out = buf.getvalue()
                self.assertIn("[note]", out)
                self.assertIn("unavailable in this harness", out)
                self.assertNotIn("[provisional]", out)
                self.assertNotIn("DEFER", out)
                self.assertNotIn("ASK", out)
                self.assertNotIn("followup recorded", out)
                self.assertIn("implementer: codex / gpt-6-2-sol @ low", out)
                self.assertFalse(orch.load_file(assets_path).get("followups"))

            # Repo --prefer-family absent from this harness also proceeds with a note and no follow-up
            sel_pf = _Args(
                assets=assets_path,
                catalog=CATALOG_PATH,
                now="2026-11-20T21:00:00Z",
                complexity="standard",
                risk="low",
                available="codex:gpt-6-2-sol",
                ui=False,
                fail_on_low=False,
                prefer_family="anthropic",
                fallback="defer",
                ref="codex-pf",
            )
            buf_pf = io.StringIO()
            with contextlib.redirect_stdout(buf_pf):
                rc_pf = orch.select(sel_pf)
            self.assertEqual(rc_pf, 0)
            self.assertIn("[note]", buf_pf.getvalue())
            self.assertNotIn("anthropic", buf_pf.getvalue())
            self.assertNotIn("[provisional]", buf_pf.getvalue())
            self.assertFalse(orch.load_file(assets_path).get("followups"))

            # When a local model carries matching strengths (e.g. ui-ux-review), it satisfies --ui directly
            local_cat = os.path.join(tmp, "catalog.local.yaml")
            with open(local_cat, "w", encoding="utf-8") as fh:
                fh.write(
                    "models:\n"
                    "  - id: gpt-6-1-terra\n"
                    "    name: GPT-6.1 Terra\n"
                    "    family: openai\n"
                    "    cost: normal\n"
                    "    rating: rated\n"
                    "    scores: {high: 42.43}\n"
                    "    source: aa-v5.0.1\n"
                    "    strengths: [general-coding, ui-ux-review]\n"
                )
            sel_strength = _Args(
                assets=assets_path,
                catalog=CATALOG_PATH,
                now="2026-11-20T21:00:00Z",
                complexity="standard",
                risk="low",
                available="codex:gpt-6-2-sol,codex:gpt-6-1-terra",
                ui=True,
                fail_on_low=False,
                prefer_family=None,
                fallback="defer",
                ref="codex-strength",
            )
            buf_str = io.StringIO()
            with contextlib.redirect_stdout(buf_str):
                rc_str = orch.select(sel_strength)
            self.assertEqual(rc_str, 0)
            self.assertIn("implementer: codex / gpt-6-1-terra @ high", buf_str.getvalue())
            self.assertNotIn("not offered", buf_str.getvalue())
            self.assertNotIn("[provisional]", buf_str.getvalue())

    def test_exhausted_reset_time_ignores_unoffered_providers(self):
        with tempfile.TemporaryDirectory() as tmp:
            assets_path = os.path.join(tmp, "assets.yaml")
            self._write_anthropic_exhausted_assets(assets_path, ui_fallback="proceed")
            # Offer ONLY antigravity:claude-sonnet-5-5 (resets 2026-11-27), NOT claude (resets 2026-11-23).
            sel_args = _Args(
                assets=assets_path,
                catalog=CATALOG_PATH,
                now="2026-11-20T21:00:00Z",
                complexity="standard",
                risk="low",
                available="antigravity:claude-sonnet-5-5,antigravity:gemini-4-neon",
                ui=True,
                fail_on_low=False,
                prefer_family=None,
                fallback=None,
                ref="PR #101",
            )
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = orch.select(sel_args)
            self.assertEqual(rc, 0)
            out = buf.getvalue()
            self.assertIn("2026-11-27T15:59:36+00:00", out)
            self.assertNotIn("2026-11-23T08:00:00+00:00", out)
            fus = orch.load_file(assets_path).get("followups") or []
            self.assertEqual(fus[0]["after"], "2026-11-27T15:59:36+00:00")

            # Recorded follow-up is NOT due in a harness that does not offer Claude even after reset
            sel_other = _Args(
                **{
                    **sel_args.__dict__,
                    "now": "2026-11-28T00:00:00Z",
                    "available": "antigravity:gemini-4-neon",
                    "ui": False,
                }
            )
            buf_other = io.StringIO()
            with contextlib.redirect_stdout(buf_other):
                self.assertEqual(orch.select(sel_other), 0)
            self.assertNotIn("followup due", buf_other.getvalue())

            # It IS due once discovery includes a usable Claude model after reset
            sel_due = _Args(
                **{
                    **sel_args.__dict__,
                    "now": "2026-11-28T00:00:00Z",
                    "available": "antigravity:claude-sonnet-5-5,antigravity:gemini-4-neon",
                    "ui": False,
                }
            )
            buf_due = io.StringIO()
            with contextlib.redirect_stdout(buf_due):
                self.assertEqual(orch.select(sel_due), 0)
            self.assertIn("followup due", buf_due.getvalue())
            self.assertIn("PR #101", buf_due.getvalue())


class TestDecisionLedger(unittest.TestCase):
    def test_log_appends_jsonl_next_to_assets_and_strips_repo_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            assets_path = os.path.join(tmp, "assets.yaml")
            ledger_path = os.path.join(tmp, "ledger.jsonl")

            sel_log = _Args(
                assets=assets_path,
                ledger=None,
                now="2026-11-20T21:00:00Z",
                event="select",
                complexity="hard",
                risk="high",
                ui=True,
                provider="antigravity",
                model="gemini-4-neon",
                effort="high",
                reviewer="claude/claude-opus-5-5@xhigh",
                outcome=None,
                findings=None,
                repo="/home/someone/private/demo-app/",
                provisional=True,
            )
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(orch.log_cmd(sel_log), 0)

            done_log = _Args(
                assets=assets_path,
                ledger=None,
                now="2026-11-20T21:30:00Z",
                event=None,
                complexity="hard",
                risk="high",
                ui=True,
                provider="antigravity",
                model="gemini-4-neon",
                effort="high",
                reviewer="claude/claude-opus-5-5@xhigh",
                outcome="ok",
                findings=2,
                repo="/home/someone/private/demo-app",
                provisional=False,
            )
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(orch.log_cmd(done_log), 0)

            self.assertTrue(os.path.isfile(ledger_path))
            with open(ledger_path, encoding="utf-8") as fh:
                raw = fh.read()
            self.assertNotIn("/home/someone/private", raw)
            rows = [json.loads(line) for line in raw.strip().splitlines()]
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0]["event"], "select")
            self.assertEqual(rows[0]["repo"], "demo-app")
            self.assertEqual(rows[0]["surface"], "subagent")
            self.assertEqual(rows[0]["ui"], True)
            self.assertEqual(rows[0]["provisional"], True)
            self.assertIsNone(rows[0]["outcome"])
            self.assertEqual(rows[1]["event"], "complete")
            self.assertEqual(rows[1]["outcome"], "ok")
            self.assertEqual(rows[1]["findings"], 2)
            self.assertEqual(rows[1]["reviewer"], "claude/claude-opus-5-5@xhigh")

    def test_log_follows_env_assets_override_and_records_surface(self):
        with tempfile.TemporaryDirectory() as tmp:
            assets_path = os.path.join(tmp, "custom-assets.yaml")
            expected_ledger = os.path.join(tmp, "ledger.jsonl")
            args = _Args(
                assets=None,
                ledger=None,
                now="2026-11-20T21:00:00Z",
                event=None,
                complexity="standard",
                risk="low",
                ui=False,
                surface="conversation",
                provider="codex",
                model="gpt-6-2-sol",
                effort="low",
                reviewer=None,
                outcome="rework",
                findings=1,
                repo="sample-repo",
                provisional=False,
            )
            with mock.patch.dict(os.environ, {"AGENT_ORCHESTRATION_ASSETS": assets_path}):
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(orch.log_cmd(args), 0)
            self.assertTrue(os.path.isfile(expected_ledger))
            with open(expected_ledger, encoding="utf-8") as fh:
                row = json.loads(fh.read().strip())
            self.assertEqual(row["outcome"], "rework")
            self.assertEqual(row["surface"], "conversation")


class TestCheckExtensions(unittest.TestCase):
    def test_check_validates_ui_fallback_new_conversations_and_followups(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = os.path.join(tmp, "bad.yaml")
            with open(bad, "w", encoding="utf-8") as fh:
                fh.write(
                    "version: 1\n"
                    "preferences:\n"
                    "  ui_fallback: maybe\n"
                    "  new_conversations: always\n"
                    "providers: []\n"
                )
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = orch.check(_Args(assets=bad, catalog=CATALOG_PATH, now="2026-11-20T21:00:00Z", lockfile=""))
            self.assertEqual(rc, 1)
            self.assertIn("ui_fallback", buf.getvalue())
            self.assertIn("new_conversations", buf.getvalue())

            good = os.path.join(tmp, "good.yaml")
            with open(good, "w", encoding="utf-8") as fh:
                fh.write(
                    "version: 1\n"
                    "preferences:\n"
                    "  ui_fallback: ask\n"
                    "  new_conversations: allow\n"
                    "providers: []\n"
                    "followups:\n"
                    "  - kind: ui-review\n"
                    '    ref: "PR #1"\n'
                    "    needs: ui-ux-review\n"
                    "    after: 2026-11-23T08:00:00+00:00\n"
                )
            buf2 = io.StringIO()
            with contextlib.redirect_stdout(buf2):
                rc2 = orch.check(_Args(assets=good, catalog=CATALOG_PATH, now="2026-11-20T21:00:00Z", lockfile=""))
            self.assertEqual(rc2, 0)

    def test_check_suggests_update_when_lockfile_stale(self):
        with tempfile.TemporaryDirectory() as tmp:
            assets_path = os.path.join(tmp, "assets.yaml")
            with open(assets_path, "w", encoding="utf-8") as fh:
                fh.write("version: 1\nproviders: []\n")
            lock_path = os.path.join(tmp, ".skill-lock.json")
            with open(lock_path, "w", encoding="utf-8") as fh:
                json.dump(
                    {
                        "version": 3,
                        "skills": {
                            "agent-orchestration": {
                                "source": "osnoser1/agent-orchestration",
                                "updatedAt": "2026-11-01T12:00:00Z",
                            }
                        },
                    },
                    fh,
                )
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = orch.check(
                    _Args(assets=assets_path, catalog=CATALOG_PATH, now="2026-11-20T21:00:00Z", lockfile=lock_path)
                )
            self.assertEqual(rc, 0)
            self.assertIn("npx skills update agent-orchestration", buf.getvalue())

            # Fresh lockfile -> no update suggestion
            with open(lock_path, "w", encoding="utf-8") as fh:
                json.dump(
                    {
                        "version": 3,
                        "skills": {
                            "agent-orchestration": {
                                "source": "osnoser1/agent-orchestration",
                                "updatedAt": "2026-11-19T12:00:00Z",
                            }
                        },
                    },
                    fh,
                )
            buf_fresh = io.StringIO()
            with contextlib.redirect_stdout(buf_fresh):
                rc_fresh = orch.check(
                    _Args(assets=assets_path, catalog=CATALOG_PATH, now="2026-11-20T21:00:00Z", lockfile=lock_path)
                )
            self.assertEqual(rc_fresh, 0)
            self.assertNotIn("npx skills update", buf_fresh.getvalue())


class TestCheckAvailable(unittest.TestCase):
    ASSETS = (
        "version: 1\n"
        "providers:\n"
        "  - id: claude\n"
        "  - id: codex\n"
        "  - id: antigravity\n"
        "followups:\n"
        "  - kind: resume\n"
        '    ref: "batch-a"\n'
        "    needs: provider:codex/hard\n"
        "  - kind: resume\n"
        '    ref: "batch-b"\n'
        "    needs: provider:claude/claude-sonnet-5-5\n"
        "  - kind: resume\n"
        '    ref: "batch-c"\n'
        "    needs: hard\n"
    )
    LOCAL = (
        "models:\n"
        "  - id: local-model-x\n"
        "    name: Local X\n"
        "    family: local\n"
        "    cost: cheap\n"
        "    rating: unrated\n"
    )

    def _check(self, tmp, **kw):
        assets = os.path.join(tmp, "assets.yaml")
        _write(assets, self.ASSETS)
        _write(os.path.join(tmp, "catalog.local.yaml"), self.LOCAL)
        args = _Args(assets=assets, catalog=CATALOG_PATH, now="2026-11-20T21:00:00Z", lockfile="", **kw)
        return _run(orch.check, args)

    def test_notes_unavailable_providers_local_models_and_followup_needs(self):
        with tempfile.TemporaryDirectory() as tmp:
            rc, out = self._check(tmp, available="claude:claude-opus-5-5")
        self.assertEqual(rc, 0)
        self.assertIn("ok: catalog and assets valid", out)
        self.assertIn("[note] assets provider codex has no available model", out)
        self.assertIn("[note] assets provider antigravity has no available model", out)
        self.assertNotIn("assets provider claude has no", out)
        self.assertIn("[note] catalog.local.yaml model local-model-x is not in the available list", out)
        self.assertIn("[note] followup batch-a needs provider:codex/hard", out)
        self.assertIn("[note] followup batch-b needs provider:claude/claude-sonnet-5-5", out)
        self.assertNotIn("followup batch-c", out)

    def test_no_notes_when_everything_is_available(self):
        with tempfile.TemporaryDirectory() as tmp:
            rc, out = self._check(
                tmp,
                available="claude:claude-sonnet-5-5, codex:gpt-6-2-sol,antigravity:gemini-4-neon,x:local-model-x",
            )
        self.assertEqual(rc, 0)
        self.assertNotIn("[note] assets provider", out)
        self.assertNotIn("catalog.local.yaml model", out)
        self.assertNotIn("[note] followup", out)

    def test_three_part_group_needs(self):
        with tempfile.TemporaryDirectory() as tmp:
            assets = os.path.join(tmp, "assets.yaml")
            _write(
                assets,
                "version: 1\nproviders:\n  - id: antigravity\n  - id: claude\nfollowups:\n"
                '  - {kind: resume, ref: "g-missing", needs: "provider:antigravity/Gemini Models/hard"}\n'
                '  - {kind: resume, ref: "g-present", needs: "provider:claude/Pool/hard"}\n'
                '  - {kind: resume, ref: "g-model", needs: "provider:claude/Pool/claude-opus-5-5"}\n',
            )
            args = _Args(
                assets=assets, catalog=CATALOG_PATH, now="2026-11-20T21:00:00Z", lockfile="",
                available="claude:claude-sonnet-5-5",
            )
            rc, out = _run(orch.check, args)
        self.assertEqual(rc, 0)
        self.assertIn("[note] followup g-missing needs provider:antigravity/Gemini Models/hard", out)
        self.assertNotIn("g-present", out)
        self.assertIn("[note] followup g-model needs provider:claude/Pool/claude-opus-5-5", out)

    def test_aliases_and_display_names_resolve(self):
        with tempfile.TemporaryDirectory() as tmp:
            assets = os.path.join(tmp, "assets.yaml")
            _write(
                assets,
                "version: 1\nproviders:\n  - id: antigravity\nfollowups:\n"
                '  - {kind: resume, ref: "by-id", needs: "provider:antigravity/gemini-pro-orchestrator-neon"}\n'
                '  - {kind: resume, ref: "bare", needs: "gemini-pro-orchestrator-neon"}\n',
            )
            _write(
                os.path.join(tmp, "catalog.local.yaml"),
                "models:\n  - id: gemini-pro-orchestrator-neon\n    name: Orchestrator (Neon)\n"
                "    aliases: [gemini-4-orchestrator-neon]\n    family: google\n    cost: normal\n    rating: unrated\n",
            )
            args = _Args(
                assets=assets, catalog=CATALOG_PATH, now="2026-11-20T21:00:00Z", lockfile="",
                available="antigravity:gemini-4-orchestrator-neon",
            )
            rc, out = _run(orch.check, args)
        self.assertEqual(rc, 0)
        self.assertNotIn("[note]", out)

    def test_malformed_pair_is_noted_and_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            rc, out = self._check(tmp, available="claude-opus-5-5,claude:claude-opus-5-5,:x")
        self.assertEqual(rc, 0)
        self.assertIn("[note] --available entry claude-opus-5-5 is not provider:model; ignored", out)
        self.assertIn("[note] --available entry :x is not provider:model; ignored", out)
        self.assertNotIn("assets provider claude has no", out)

    def test_missing_assets_file_still_notes_malformed_pairs(self):
        with tempfile.TemporaryDirectory() as tmp:
            args = _Args(
                assets=os.path.join(tmp, "absent.yaml"), catalog=CATALOG_PATH, now="2026-11-20T21:00:00Z",
                lockfile="", available="oops",
            )
            rc, out = _run(orch.check, args)
        self.assertEqual(rc, 0)
        self.assertIn("no assets file", out)
        self.assertIn("[note] --available entry oops is not provider:model; ignored", out)

    def test_without_flag_behaviour_is_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            rc, out = self._check(tmp)
        self.assertEqual(rc, 0)
        self.assertEqual(out.strip(), "ok: catalog and assets valid")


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


class TestReviewerFallbackOrder(unittest.TestCase):
    """select always names a reviewer when any non-excluded model exists (references/review.md)."""

    def _select(self, available, complexity="standard", risk="low", assets_text=None, implementer=None):
        with tempfile.TemporaryDirectory() as tmp:
            assets_path = os.path.join(tmp, "assets.yaml")
            if assets_text is not None:
                with open(assets_path, "w", encoding="utf-8") as fh:
                    fh.write(assets_text)
            args = _Args(
                assets=assets_path,
                catalog=CATALOG_PATH,
                now="2026-11-20T21:00:00Z",
                complexity=complexity,
                risk=risk,
                available=available,
                ui=False,
                fail_on_low=False,
                implementer=implementer,
            )
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = orch.select(args)
            return rc, buf.getvalue()

    def test_stage1_different_family_meeting_tier_has_no_degradation_note(self):
        rc, out = self._select("codex:gpt-6-2-sol,claude:claude-sonnet-5-5")
        self.assertEqual(rc, 0)
        self.assertIn("reviewer (T2, different family): claude / claude-sonnet-5-5", out)
        self.assertNotIn("reviewer degraded", out)

    def test_stage4_different_family_below_tier_picks_best_score_and_notes(self):
        rc, out = self._select(
            "codex:gpt-6-2-sol,claude:claude-haiku-5-5,claude:claude-sonnet-5-5",
            risk="high",
        )
        self.assertEqual(rc, 0)
        self.assertIn("implementer: codex / gpt-6-2-sol", out)
        self.assertIn("reviewer (T4, different family, below tier): claude / claude-sonnet-5-5 @ xhigh", out)
        self.assertIn("[note] reviewer degraded: no candidate meets T4", out)

    def test_stage2_same_family_meeting_tier(self):
        rc, out = self._select("claude:claude-opus-5-5,claude:claude-sonnet-5-5")
        self.assertEqual(rc, 0)
        self.assertIn("implementer: claude / claude-sonnet-5-5", out)
        self.assertIn("reviewer (T2, same family, different model, fresh context): claude / claude-opus-5-5", out)
        self.assertNotIn("reviewer degraded", out)
        self.assertNotIn("below tier", out)

    def test_same_family_meeting_tier_beats_different_family_below_tier(self):
        rc, out = self._select("claude:claude-opus-5-5,claude:claude-sonnet-5-5,codex:gpt-6-luna")
        self.assertEqual(rc, 0)
        self.assertIn("implementer: claude / claude-sonnet-5-5", out)
        self.assertIn("reviewer (T2, same family, different model, fresh context): claude / claude-opus-5-5", out)
        self.assertNotIn("gpt-6-luna @", out.split("reviewer (", 1)[1].splitlines()[0])

    def test_different_family_below_tier_beats_same_family_below_tier(self):
        rc, out = self._select(
            "claude:claude-opus-5-5,claude:claude-sonnet-5-5,codex:gpt-6-1-terra", risk="high",
            assets_text="preferences: {tier_floors: {T4: 60}}"
        )
        self.assertEqual(rc, 0)
        self.assertIn("implementer: claude / claude-opus-5-5 @ high", out)
        self.assertIn("reviewer (T4, different family, below tier): codex / gpt-6-1-terra @ xhigh", out)

    def test_stage5_picks_best_same_family_score_when_nothing_meets(self):
        rc, out = self._select(
            "claude:claude-opus-5-5,claude:claude-sonnet-5-5", risk="high",
            assets_text="preferences: {tier_floors: {T4: 60}}",
        )
        self.assertEqual(rc, 0)
        self.assertIn("implementer: claude / claude-opus-5-5 @ high", out)
        self.assertIn("reviewer (T4, same model, fresh conversation, below tier): claude / claude-opus-5-5 @ xhigh", out)
        self.assertNotIn("reviewer degraded", out)

    def test_stage3_same_model_fresh_conversation_when_single_model(self):
        rc, out = self._select("codex:gpt-6-2-sol")
        self.assertEqual(rc, 0)
        self.assertIn("reviewer (T2, same model, fresh conversation): codex / gpt-6-2-sol", out)
        self.assertNotIn("reviewer degraded", out)

    def test_emergency_pay_per_use_and_exhausted_stay_excluded(self):
        assets = (
            "version: 1\n"
            "providers:\n"
            "  - id: claude\n"
            "    status: exhausted\n"
            "    exhausted_until: 2026-11-23T08:00:00+00:00\n"
            "  - id: api\n"
            "    pay_per_use: true\n"
            "  - id: codex\n"
            "    status: ok\n"
        )
        rc, out = self._select(
            "codex:gpt-6-2-sol,claude:claude-sonnet-5-5,api:gemini-4-neon,codex:gpt-6-2-astra",
            assets_text=assets,
        )
        self.assertEqual(rc, 0)
        self.assertIn("reviewer (T2, same model, fresh conversation): codex / gpt-6-2-sol", out)
        self.assertNotIn("reviewer (T2, different family", out)

    def test_implementer_flag_ranks_reviewer_against_the_model_that_ran(self):
        rc, out = self._select(
            "claude:claude-opus-5-5,codex:gpt-6-2-sol",
            complexity="hard",
            implementer="claude-opus-5-5",
        )
        self.assertEqual(rc, 0)
        self.assertIn("implementer (given): anthropic / claude-opus-5-5", out)
        self.assertIn("reviewer (T3, different family): codex / gpt-6-2-sol", out)

    def test_implementer_flag_falls_back_when_other_family_exhausted(self):
        assets = (
            "version: 1\n"
            "providers:\n"
            "  - id: codex\n"
            "    status: exhausted\n"
            "    exhausted_until: 2026-11-23T08:00:00+00:00\n"
            "  - id: claude\n"
            "    status: ok\n"
        )
        rc, out = self._select(
            "claude:claude-opus-5-5,claude:claude-sonnet-5-5,codex:gpt-6-2-sol",
            assets_text=assets,
            implementer="claude-opus-5-5",
        )
        self.assertEqual(rc, 0)
        self.assertIn("reviewer (T2, same family, different model, fresh context): claude / claude-sonnet-5-5", out)

    def test_implementer_flag_reports_no_reviewer_when_everything_is_exhausted(self):
        assets = (
            "version: 1\n"
            "providers:\n"
            "  - id: claude\n"
            "    status: exhausted\n"
            "    exhausted_until: 2026-11-23T08:00:00+00:00\n"
        )
        rc, out = self._select("claude:claude-opus-5-5", assets_text=assets, implementer="claude-opus-5-5")
        self.assertEqual(rc, 4)
        self.assertIn("NO REVIEWER", out)

    def test_implementer_flag_rejects_unknown_model(self):
        rc, out = self._select("codex:gpt-6-2-sol", implementer="not-a-model")
        self.assertEqual(rc, 1)
        self.assertIn("not in catalog", out)


class TestSupervisionAndCheckpointsExtensions(unittest.TestCase):
    def setUp(self):
        self.catalog = orch.load_file(CATALOG_PATH)

    def test_catalog_includes_antigravity_orchestrator_neon_and_argon_unrated(self):
        by_id = {m["id"]: m for m in self.catalog.get("models") or []}
        self.assertIn("gemini-pro-orchestrator-neon", by_id)
        self.assertIn("gemini-pro-orchestrator-g1-pro", by_id)

        neon = by_id["gemini-pro-orchestrator-neon"]
        self.assertEqual(neon["name"], "Orchestrator (Neon)")
        self.assertEqual(neon["family"], "google")
        self.assertEqual(neon["rating"], "unrated")
        self.assertIn("subagents", neon.get("notes", ""))
        self.assertIn("Orchestrator (Neon)", neon.get("aliases") or [])

        argon = by_id["gemini-pro-orchestrator-g1-pro"]
        self.assertEqual(argon["name"], "Orchestrator (Argon)")
        self.assertEqual(argon["family"], "google")
        self.assertEqual(argon["rating"], "unrated")
        self.assertIn("subagents", argon.get("notes", ""))
        self.assertIn("Orchestrator (Argon)", argon.get("aliases") or [])

        name_map = orch._catalog_name_map(self.catalog)
        self.assertEqual(name_map.get(orch.norm("Orchestrator (Neon)")), "gemini-pro-orchestrator-neon")
        self.assertEqual(name_map.get(orch.norm("Orchestrator (Argon)")), "gemini-pro-orchestrator-g1-pro")
        self.assertEqual(name_map.get(orch.norm("gemini-pro-orchestrator-argon")), "gemini-pro-orchestrator-g1-pro")

    def test_check_validates_catalog_aliases_and_rejects_bare_provider_followup(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad_cat = os.path.join(tmp, "bad_catalog.yaml")
            with open(bad_cat, "w", encoding="utf-8") as fh:
                fh.write(
                    "version: 1\n"
                    "models:\n"
                    "  - id: test-model\n"
                    "    name: Test Model\n"
                    "    family: google\n"
                    "    cost: normal\n"
                    "    rating: unrated\n"
                    "    aliases: not-a-list\n"
                )
            bad_assets = os.path.join(tmp, "bad_assets.yaml")
            with open(bad_assets, "w", encoding="utf-8") as fh:
                fh.write(
                    "version: 1\n"
                    "providers: []\n"
                    "followups:\n"
                    "  - kind: resume\n"
                    '    ref: "b1"\n'
                    "    needs: provider:claude-extra\n"
                )
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = orch.check(_Args(assets=bad_assets, catalog=bad_cat, now="2026-11-20T21:00:00Z", lockfile=""))
            self.assertEqual(rc, 1)
            self.assertIn("aliases", buf.getvalue())
            self.assertIn("provider:claude-extra", buf.getvalue())

    def test_check_validates_design_checkpoints_and_evidence_preferences(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = os.path.join(tmp, "bad.yaml")
            with open(bad, "w", encoding="utf-8") as fh:
                fh.write(
                    "version: 1\n"
                    "preferences:\n"
                    "  design_checkpoints: auto\n"
                    "  evidence: true\n"
                    "providers: []\n"
                )
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = orch.check(_Args(assets=bad, catalog=CATALOG_PATH, now="2026-11-20T21:00:00Z", lockfile=""))
            self.assertEqual(rc, 1)
            self.assertIn("design_checkpoints", buf.getvalue())
            self.assertIn("evidence", buf.getvalue())

            good = os.path.join(tmp, "good.yaml")
            with open(good, "w", encoding="utf-8") as fh:
                fh.write(
                    "version: 1\n"
                    "preferences:\n"
                    "  design_checkpoints: delegate\n"
                    '  evidence: "red-green tests; skip recordings unless UI task"\n'
                    "providers: []\n"
                )
            buf2 = io.StringIO()
            with contextlib.redirect_stdout(buf2):
                rc2 = orch.check(_Args(assets=good, catalog=CATALOG_PATH, now="2026-11-20T21:00:00Z", lockfile=""))
            self.assertEqual(rc2, 0)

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


class TestBelowTierStaging(unittest.TestCase):
    def _write_grouped_below_tier_assets(self, path, below_tier=None):
        pref_block = f"preferences:\n  below_tier: {below_tier}\n" if below_tier else ""
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(
                "version: 1\n"
                f"{pref_block}"
                "providers:\n"
                "  - id: antigravity\n"
                "    policy: spend-first\n"
                "    status: ok\n"
                "    groups:\n"
                '      - name: "Gemini Models"\n'
                "        models: [gemini-4-neon, gemini-4-hydrogen]\n"
                "        status: exhausted\n"
                "        used_percent: 100\n"
                "        window: 5h\n"
                "        resets_at: 2026-11-21T00:13:07+00:00\n"
                "        exhausted_until: 2026-11-21T00:13:07+00:00\n"
                '      - name: "Claude and GPT models"\n'
                "        models: [claude-opus-5-5, claude-sonnet-5-5]\n"
                "        status: exhausted\n"
                "        used_percent: 100\n"
                "        window: 7d\n"
                "        resets_at: 2026-11-27T15:59:36+00:00\n"
                "        exhausted_until: 2026-11-27T15:59:36+00:00\n"
                '      - name: "Gemini 4 Argon"\n'
                "        models: [gemini-4-argon]\n"
                "        status: ok\n"
                "        used_percent: 0\n"
                "        window: 7d\n"
                "        resets_at: 2026-11-27T21:23:09+00:00\n"
            )

    def _write_multi_provider_below_tier_assets(self, path, below_tier=None):
        pref_block = f"preferences:\n  below_tier: {below_tier}\n" if below_tier else ""
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(
                "version: 1\n"
                f"{pref_block}"
                "providers:\n"
                "  - id: claude\n"
                "    policy: normal\n"
                "    status: exhausted\n"
                "    exhausted_until: 2026-11-23T08:00:00+00:00\n"
                "  - id: codex\n"
                "    policy: normal\n"
                "    status: ok\n"
            )

    def test_check_validates_below_tier_preference(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = os.path.join(tmp, "bad.yaml")
            with open(bad, "w", encoding="utf-8") as fh:
                fh.write("version: 1\npreferences:\n  below_tier: skip\nproviders: []\n")
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = orch.check(_Args(assets=bad, catalog=CATALOG_PATH, now="2026-11-20T21:00:00Z", lockfile=""))
            self.assertEqual(rc, 1)
            self.assertIn("preferences.below_tier", buf.getvalue())

            for valid in ("stage", "wait", "proceed"):
                good = os.path.join(tmp, f"good-{valid}.yaml")
                with open(good, "w", encoding="utf-8") as fh:
                    fh.write(f"version: 1\npreferences:\n  below_tier: {valid}\nproviders: []\n")
                buf_ok = io.StringIO()
                with contextlib.redirect_stdout(buf_ok):
                    rc_ok = orch.check(
                        _Args(assets=good, catalog=CATALOG_PATH, now="2026-11-20T21:00:00Z", lockfile="")
                    )
                self.assertEqual(rc_ok, 0)

    def test_stage_default_grouped_provider_reports_staged_plan_and_group_scoped_resume(self):
        with tempfile.TemporaryDirectory() as tmp:
            assets_path = os.path.join(tmp, "assets.yaml")
            self._write_grouped_below_tier_assets(assets_path)  # default is stage

            sel_args = _Args(
                assets=assets_path,
                catalog=CATALOG_PATH,
                now="2026-11-20T21:00:00Z",
                complexity="hard",
                risk="high",
                available="antigravity:gemini-4-neon,antigravity:gemini-4-argon",
                ui=False,
                fail_on_low=False,
                prefer_family=None,
                fallback=None,
                below_tier=None,
                ref="task-staged-group",
                implementer=None,
            )
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = orch.select(sel_args)
            self.assertEqual(rc, 0)
            out = buf.getvalue()
            self.assertNotIn("NO CANDIDATE", out)
            self.assertIn("STAGE (below_tier=stage)", out)
            self.assertIn("phase 1", out)
            self.assertIn("antigravity / gemini-4-argon @ high (score 51", out)
            self.assertIn("phase 2", out)
            self.assertIn("switch same child in place to antigravity / gemini-4-neon @ high", out)
            self.assertIn("2026-11-21T00:15:07+00:00", out)
            self.assertIn("high-risk work under stage takes a reviewer meeting T4", out)

            fus = orch.load_file(assets_path).get("followups") or []
            self.assertEqual(len(fus), 1)
            self.assertEqual(
                fus[0],
                {
                    "kind": "resume",
                    "ref": "task-staged-group",
                    "recorded_at": "2026-11-20T21:00:00+00:00",
                    "needs": "provider:antigravity/Gemini Models/T4",
                    "after": "2026-11-21T00:15:07+00:00",
                    "on_recovery": True,
                },
            )

            # Before Gemini Models resets: not due even though Gemini 4 Argon is ok
            fu_before = _Args(
                assets=assets_path,
                catalog=CATALOG_PATH,
                now="2026-11-20T22:00:00Z",
                available="antigravity:claude-opus-5-5,antigravity:gemini-4-neon,antigravity:gemini-4-argon",
                due=True,
                add=False,
                done=None,
            )
            buf_before = io.StringIO()
            with contextlib.redirect_stdout(buf_before):
                self.assertEqual(orch.followups_cmd(fu_before), 0)
            _assert_none_due(self, buf_before.getvalue())

            # After Gemini Models resets at 2026-11-21T00:13:07+00:00: follow-up is due via antigravity (Gemini Models)
            fu_after = _Args(**{**fu_before.__dict__, "now": "2026-11-21T00:16:00Z"})
            buf_after = io.StringIO()
            with contextlib.redirect_stdout(buf_after):
                self.assertEqual(orch.followups_cmd(fu_after), 0)
            self.assertIn(
                "followup due: [resume] task-staged-group (needs provider:antigravity/Gemini Models/T4; usable via antigravity (Gemini Models))",
                buf_after.getvalue(),
            )

    def test_stage_non_grouped_provider_records_tier_need_and_blocks_high_risk_below_tier_reviewer(self):
        with tempfile.TemporaryDirectory() as tmp:
            assets_path = os.path.join(tmp, "assets.yaml")
            self._write_multi_provider_below_tier_assets(assets_path, below_tier="stage")

            sel_args = _Args(
                assets=assets_path,
                catalog=CATALOG_PATH,
                now="2026-11-20T21:00:00Z",
                complexity="hard",
                risk="high",
                available="claude:claude-opus-5-5,codex:gpt-6-2-sol",
                ui=False,
                fail_on_low=False,
                prefer_family=None,
                fallback=None,
                below_tier=None,
                ref="task-staged-multi",
                implementer=None,
            )
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = orch.select(sel_args)
            self.assertEqual(rc, 0)
            out = buf.getvalue()
            self.assertNotIn("NO CANDIDATE", out)
            self.assertIn("STAGE (below_tier=stage)", out)
            self.assertIn("codex / gpt-6-2-sol @ xhigh (score 55.74", out)
            self.assertIn("switch same child in place to claude / claude-opus-5-5 @ xhigh", out)

            fus = orch.load_file(assets_path).get("followups") or []
            self.assertEqual(len(fus), 1)
            self.assertEqual(
                fus[0],
                {
                    "kind": "resume",
                    "ref": "task-staged-multi",
                    "recorded_at": "2026-11-20T21:00:00+00:00",
                    "needs": "T4",
                    "after": "2026-11-23T08:02:00+00:00",
                    "on_recovery": True,
                },
            )

            # At reviewer step (--implementer), below-tier reviewer is disallowed for high-risk work under stage
            rev_args = _Args(**{**sel_args.__dict__, "implementer": "gpt-6-2-sol", "ref": "rev-staged"})
            buf_rev = io.StringIO()
            with contextlib.redirect_stdout(buf_rev):
                rc_rev = orch.select(rev_args)
            self.assertEqual(rc_rev, 4)
            self.assertIn("NO REVIEWER", buf_rev.getvalue())
            self.assertIn("high-risk work under below_tier=stage takes a reviewer meeting T4", buf_rev.getvalue())

    def test_wait_mode_preserves_no_candidate_and_schedule_resume(self):
        with tempfile.TemporaryDirectory() as tmp:
            assets_path = os.path.join(tmp, "assets.yaml")
            self._write_grouped_below_tier_assets(assets_path, below_tier="wait")

            sel_args = _Args(
                assets=assets_path,
                catalog=CATALOG_PATH,
                now="2026-11-20T21:00:00Z",
                complexity="hard",
                risk="high",
                available="antigravity:gemini-4-neon,antigravity:gemini-4-argon",
                ui=False,
                fail_on_low=False,
                prefer_family=None,
                fallback=None,
                below_tier=None,
                ref="task-wait-group",
                implementer=None,
            )
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = orch.select(sel_args)
            self.assertEqual(rc, 4)
            out = buf.getvalue()
            self.assertIn("NO CANDIDATE", out)
            self.assertIn("SCHEDULE_RESUME", out)
            fus = orch.load_file(assets_path).get("followups") or []
            self.assertEqual(len(fus), 1)
            self.assertEqual(
                fus[0],
                {
                    "kind": "resume",
                    "ref": "task-wait-group",
                    "recorded_at": "2026-11-20T21:00:00+00:00",
                    "needs": "provider:antigravity/Gemini Models/T4",
                    "after": "2026-11-21T00:15:07+00:00",
                    "on_recovery": True,
                },
            )

    def test_proceed_mode_runs_all_phases_provisionally_and_records_tier_followup(self):
        with tempfile.TemporaryDirectory() as tmp:
            assets_path = os.path.join(tmp, "assets.yaml")
            self._write_grouped_below_tier_assets(assets_path, below_tier="proceed")

            sel_args = _Args(
                assets=assets_path,
                catalog=CATALOG_PATH,
                now="2026-11-20T21:00:00Z",
                complexity="hard",
                risk="high",
                available="antigravity:gemini-4-neon,antigravity:gemini-4-argon",
                ui=False,
                fail_on_low=False,
                prefer_family=None,
                fallback=None,
                below_tier=None,
                ref="task-proceed-group",
                implementer=None,
            )
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = orch.select(sel_args)
            self.assertEqual(rc, 0)
            out = buf.getvalue()
            self.assertNotIn("NO CANDIDATE", out)
            self.assertIn("[provisional] (below_tier=proceed)", out)
            self.assertIn("implementer: antigravity / gemini-4-argon @ high (score 51", out)
            self.assertIn("high-risk work under proceed takes a reviewer meeting T4", out)
            self.assertNotIn("same model, fresh conversation", out)

            fus = orch.load_file(assets_path).get("followups") or []
            self.assertEqual(len(fus), 1)
            self.assertEqual(
                fus[0],
                {
                    "kind": "resume",
                    "ref": "task-proceed-group",
                    "recorded_at": "2026-11-20T21:00:00+00:00",
                    "needs": "provider:antigravity/Gemini Models/T4",
                    "after": "2026-11-21T00:15:07+00:00",
                    "on_recovery": True,
                },
            )


    def _sel_args(self, assets_path, available, **kw):
        base = dict(
            assets=assets_path,
            catalog=CATALOG_PATH,
            now="2026-11-20T21:00:00Z",
            complexity="hard",
            risk="high",
            available=available,
            ui=False,
            fail_on_low=False,
            prefer_family=None,
            fallback=None,
            below_tier=None,
            ref=None,
            implementer=None,
        )
        base.update(kw)
        return _Args(**base)

    def test_stage_without_any_tier_meeting_model_offered_keeps_no_tier_match(self):
        # Staging needs a tier-meeting target waiting on quota; with none offered, select stays exit 2.
        with tempfile.TemporaryDirectory() as tmp:
            assets_path = os.path.join(tmp, "assets.yaml")
            self._write_multi_provider_below_tier_assets(assets_path, below_tier="stage")
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = orch.select(self._sel_args(assets_path, "codex:gpt-6-2-sol", ref="task-no-target"))
            self.assertEqual(rc, 2)
            self.assertIn("NO CANDIDATE", buf.getvalue())
            self.assertNotIn("STAGE", buf.getvalue())
            self.assertEqual(orch.load_file(assets_path).get("followups") or [], [])

    def test_stage_high_risk_reviewer_degrades_when_no_reviewer_tier_model_is_waiting(self):
        # Nothing at the reviewer tier is exhausted, so there is nothing to wait for: fallback order applies.
        with tempfile.TemporaryDirectory() as tmp:
            assets_path = os.path.join(tmp, "assets.yaml")
            self._write_multi_provider_below_tier_assets(assets_path, below_tier="stage")
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = orch.select(
                    self._sel_args(assets_path, "codex:gpt-6-2-sol", implementer="gpt-6-2-sol", ref="rev-none")
                )
            self.assertEqual(rc, 0)
            self.assertNotIn("NO REVIEWER", buf.getvalue())
            self.assertNotIn("reviewer degraded", buf.getvalue())

    def test_proceed_followup_is_deduplicated_per_ref(self):
        with tempfile.TemporaryDirectory() as tmp:
            assets_path = os.path.join(tmp, "assets.yaml")
            self._write_grouped_below_tier_assets(assets_path, below_tier="proceed")
            args = self._sel_args(
                assets_path, "antigravity:gemini-4-neon,antigravity:gemini-4-argon", ref="task-proceed-dup"
            )
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(orch.select(args), 0)
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                self.assertEqual(orch.select(args), 0)
            self.assertIn("followup already scheduled: [resume] task-proceed-dup", buf.getvalue())
            self.assertEqual(len(orch.load_file(assets_path).get("followups") or []), 1)

    def test_model_specific_limit_keeps_same_pool_models_usable(self):
        # A per-model cap (exhaust --model on an ungrouped provider) locks only that model; the rest of
        # the account's pool stays a valid fallback, and stage upgrades within the same pool at the boundary.
        with tempfile.TemporaryDirectory() as tmp:
            assets_path = os.path.join(tmp, "assets.yaml")
            with open(assets_path, "w", encoding="utf-8") as fh:
                fh.write("version: 1\nproviders:\n  - id: claude\n    policy: normal\n    status: ok\n")
            ex = _Args(
                assets=assets_path,
                catalog=CATALOG_PATH,
                now="2026-11-20T21:00:00Z",
                provider="claude",
                message="You've hit your weekly limit for Opus · resets Nov 23, 8am (UTC)",
                group=None,
                model="claude-opus-5-5",
            )
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(orch.exhaust(ex), 0)
            avail = "claude:claude-opus-5-5,claude:claude-sonnet-5-5"

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = orch.select(self._sel_args(assets_path, avail, complexity="standard", risk="low"))
            self.assertEqual(rc, 0)
            self.assertIn("implementer: claude / claude-sonnet-5-5", buf.getvalue())

            buf_stage = io.StringIO()
            with contextlib.redirect_stdout(buf_stage):
                rc_stage = orch.select(self._sel_args(assets_path, avail, risk="medium", ref="task-same-pool"))
            self.assertEqual(rc_stage, 0)
            out = buf_stage.getvalue()
            self.assertIn("(phase 1, low-risk only", out)
            self.assertIn("claude / claude-sonnet-5-5", out)
            self.assertIn("switch same child in place to claude / claude-opus-5-5", out)
            self.assertIn("select when the review step starts in phase 2", out)
            fus = orch.load_file(assets_path).get("followups") or []
            self.assertEqual(fus[0]["needs"], "provider:claude/claude-opus-5-5/T3")
            self.assertEqual(fus[0]["after"], "2026-11-23T08:02:00+00:00")


def _run(fn, args):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = fn(args)
    return rc, buf.getvalue()


def _write(path, text):
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


def _sel(assets_path, available, **kw):
    base = dict(
        assets=assets_path,
        catalog=CATALOG_PATH,
        now="2026-11-20T21:00:00Z",
        complexity="hard",
        risk="high",
        available=available,
        ui=False,
        fail_on_low=False,
        prefer_family=None,
        fallback=None,
        below_tier=None,
        ref=None,
        implementer=None,
    )
    base.update(kw)
    return _Args(**base)


def _exh(assets_path, provider, message, group=None, model=None, now="2026-11-20T21:00:00Z"):
    return _Args(
        assets=assets_path, catalog=CATALOG_PATH, now=now, provider=provider, message=message, group=group, model=model
    )


def _fu(assets_path, now="2026-11-20T21:00:00Z", **kw):
    base = dict(
        assets=assets_path, catalog=CATALOG_PATH, now=now, available=None, due=False, add=False, done=None,
        kind=None, ref=None, needs=None, after=None, on_recovery=False,
    )
    base.update(kw)
    return _Args(**base)


def _probe(assets_path, now="2026-11-20T21:00:00Z", provider=None, init=False):
    return _Args(
        assets=assets_path, catalog=CATALOG_PATH, now=now, provider=provider,
        low_threshold=None, exhausted_threshold=None, available=None, init=init,
    )


GROUPED_AG = (
    "  - id: antigravity\n"
    "    policy: spend-first\n"
    "    status: {pst}\n"
    "{pextra}"
    "    groups:\n"
    '      - name: "Gemini Models"\n'
    "        models: [gemini-4-neon, gemini-4-hydrogen]\n"
    "        status: {gem}\n"
    "        used_percent: {gem_pct}\n"
    "        window: 7d\n"
    "        resets_at: 2026-11-21T00:13:07+00:00\n"
    '      - name: "Claude and GPT models"\n'
    "        models: [claude-opus-5-5, claude-sonnet-5-5]\n"
    "        status: exhausted\n"
    "        used_percent: 100\n"
    "        window: 7d\n"
    "        resets_at: 2026-11-27T15:59:36+00:00\n"
    "        exhausted_until: 2026-11-27T15:59:36+00:00\n"
    '      - name: "Gemini 4 Argon"\n'
    "        models: [gemini-4-argon]\n"
    "        status: {arg}\n"
    "        used_percent: {arg_pct}\n"
    "        window: 7d\n"
    "        resets_at: 2026-11-27T21:23:09+00:00\n"
)


def _grouped_ag(pst="ok", pextra="", gem="ok", gem_pct=10, arg="ok", arg_pct=0):
    return GROUPED_AG.format(pst=pst, pextra=pextra, gem=gem, gem_pct=gem_pct, arg=arg, arg_pct=arg_pct)


class TestAuditBlocking(unittest.TestCase):
    """Red→green repros for the cross-family scenario audit of v0.5.0 (blocking items 1-7)."""

    def setUp(self):
        with open(FIXTURE_PATH, encoding="utf-8") as fh:
            self.fixture = json.load(fh)

    # B1: stale provider-level exhaustion on grouped providers
    def test_b1_exhaust_without_group_on_grouped_provider_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            ap = os.path.join(tmp, "assets.yaml")
            _write(ap, "version: 1\nproviders:\n" + _grouped_ag())
            rc, out = _run(orch.exhaust, _exh(ap, "antigravity", "Individual quota reached. Resets in 3h13m7s."))
            self.assertEqual(rc, 1)
            self.assertIn("--model", out)
            self.assertIn("Gemini Models", out)
            self.assertEqual(orch.load_file(ap)["providers"][0]["status"], "ok")

    def test_b1_probe_clears_provider_lock_when_a_previously_exhausted_group_recovers(self):
        with tempfile.TemporaryDirectory() as tmp:
            ap = os.path.join(tmp, "assets.yaml")
            extra = (
                "    probe: {kind: antigravity}\n"
                "    exhausted_until: 2026-11-21T03:00:00+00:00\n"
                '    status_note: "Individual quota reached"\n'
            )
            _write(ap, "version: 1\nproviders:\n" + _grouped_ag(pst="exhausted", pextra=extra, gem="exhausted", gem_pct=100))
            fake = subprocess.CompletedProcess(args=["agy"], returncode=0, stdout=json.dumps(self.fixture), stderr="")
            with mock.patch("shutil.which", return_value="/usr/bin/agy"), mock.patch("subprocess.run", return_value=fake):
                rc, out = _run(orch.probe, _probe(ap, now="2026-11-20T21:05:00Z", provider="antigravity"))
            self.assertEqual(rc, 0, out)
            self.assertIn("antigravity: ok (2/3 groups usable)", out)
            ag = orch.load_file(ap)["providers"][0]
            self.assertEqual(ag["status"], "ok")
            self.assertNotIn("exhausted_until", ag)
            rc_sel, sel_out = _run(orch.select, _sel(ap, "antigravity:gemini-4-neon", now="2026-11-20T21:05:00Z"))
            self.assertEqual(rc_sel, 0, sel_out)
            self.assertNotIn("provider exhausted", sel_out)

    def test_b1_ui_preference_counts_provider_exhaustion_on_grouped_provider(self):
        with tempfile.TemporaryDirectory() as tmp:
            ap = os.path.join(tmp, "assets.yaml")
            extra = "    exhausted_until: 2026-11-21T03:00:00+00:00\n"
            _write(
                ap,
                "version: 1\nproviders:\n"
                + _grouped_ag(pst="exhausted", pextra=extra).replace(
                    "models: [claude-opus-5-5, claude-sonnet-5-5]\n        status: exhausted",
                    "models: [claude-opus-5-5, claude-sonnet-5-5]\n        status: ok",
                )
                + "  - id: codex\n    status: ok\n",
            )
            rc, out = _run(
                orch.select,
                _sel(ap, "antigravity:claude-sonnet-5-5,codex:gpt-6-2-sol", complexity="standard", risk="low", ui=True),
            )
            self.assertEqual(rc, 0, out)
            self.assertNotIn("not offered", out)
            self.assertIn("[provisional] preferred ui-ux-review exhausted", out)

    # B2: high-risk stage reviewer must use a tier-meeting same-model review before waiting
    def test_b2_stage_high_risk_reviewer_prefers_tier_meeting_same_model_over_waiting(self):
        with tempfile.TemporaryDirectory() as tmp:
            ap = os.path.join(tmp, "assets.yaml")
            _write(
                ap,
                "version: 1\npreferences:\n  below_tier: stage\nproviders:\n"
                "  - id: antigravity\n    status: ok\n"
                "  - id: claude\n    status: exhausted\n    exhausted_until: 2026-11-23T08:00:00+00:00\n"
                "  - id: codex\n    status: ok\n",
            )
            avail = "antigravity:gemini-4-neon,claude:claude-opus-5-5,codex:gpt-6-2-sol"
            rc, out = _run(orch.select, _sel(ap, avail, implementer="gemini-4-neon", ref="rev-high-1"))
            self.assertEqual(rc, 0, out)
            self.assertIn("same model, fresh conversation): antigravity / gemini-4-neon", out)
            self.assertNotIn("NO REVIEWER", out)
            self.assertEqual(orch.load_file(ap).get("followups") or [],
                             [{"kind": "preferred-review", "ref": "rev-high-1", "needs": "!google/T4",
                  "recorded_at": "2026-11-20T21:00:00+00:00"}])

    # B3: group-scoped needs only when every exhausted target sits in ONE (provider, group)
    def test_b3_needs_stays_tier_wide_when_targets_span_two_groups_of_one_provider(self):
        with tempfile.TemporaryDirectory() as tmp:
            ap = os.path.join(tmp, "assets.yaml")
            _write(ap, "version: 1\nproviders:\n" + _grouped_ag(gem="exhausted", gem_pct=100).replace(
                "resets_at: 2026-11-21T00:13:07+00:00\n",
                "resets_at: 2026-11-21T00:13:07+00:00\n        exhausted_until: 2026-11-21T00:13:07+00:00\n",
            ))
            avail = "antigravity:claude-opus-5-5,antigravity:gemini-4-neon,antigravity:gemini-4-argon"
            rc, out = _run(orch.select, _sel(ap, avail, ref="task-two-groups"))
            self.assertEqual(rc, 0, out)
            fus = orch.load_file(ap).get("followups") or []
            self.assertEqual(fus[0]["needs"], "T4")

    # B4: an expired provider lockout clears exactly once while its groups stay exhausted
    def test_b4_expired_provider_lock_clears_once_when_groups_stay_exhausted(self):
        with tempfile.TemporaryDirectory() as tmp:
            ap = os.path.join(tmp, "assets.yaml")
            extra = (
                "    exhausted_until: 2026-11-20T20:00:00+00:00\n"
                '    status_note: "quota reached"\n'
            )
            text = "version: 1\nproviders:\n" + _grouped_ag(pst="exhausted", pextra=extra, gem="exhausted", gem_pct=100, arg="exhausted", arg_pct=100)
            text = text.replace(
                "resets_at: 2026-11-21T00:13:07+00:00\n",
                "resets_at: 2026-11-21T00:13:07+00:00\n        exhausted_until: 2026-11-21T00:13:07+00:00\n",
            ).replace(
                "resets_at: 2026-11-27T21:23:09+00:00\n",
                "resets_at: 2026-11-27T21:23:09+00:00\n        exhausted_until: 2026-11-27T21:23:09+00:00\n",
            )
            _write(ap, text)
            _, first = _run(orch.probe, _probe(ap, provider="none"))
            _, second = _run(orch.probe, _probe(ap, provider="none"))
            self.assertIn("antigravity: expired lockout cleared", first)
            self.assertNotIn("expired lockout cleared", second)
            ag = orch.load_file(ap)["providers"][0]
            self.assertEqual(ag["status"], "exhausted")
            self.assertEqual(ag["exhausted_until"], "2026-11-21T00:13:07+00:00")
            self.assertNotIn("status_note", ag)

    # B5: mid-review, every reviewer exhausted -> SCHEDULE_RESUME + resume follow-up
    def test_b5_reviewer_step_with_all_exhausted_schedules_resume(self):
        with tempfile.TemporaryDirectory() as tmp:
            ap = os.path.join(tmp, "assets.yaml")
            _write(
                ap,
                "version: 1\nproviders:\n"
                "  - id: claude\n    status: exhausted\n    exhausted_until: 2026-11-23T08:00:00+00:00\n"
                "  - id: codex\n    status: exhausted\n    exhausted_until: 2026-11-22T08:00:00+00:00\n",
            )
            rc, out = _run(
                orch.select,
                _sel(ap, "claude:claude-opus-5-5,codex:gpt-6-2-sol", risk="low", implementer="claude-opus-5-5", ref="rev-child-1"),
            )
            self.assertEqual(rc, 4)
            self.assertIn("NO REVIEWER", out)
            self.assertIn("SCHEDULE_RESUME", out)
            self.assertIn("2026-11-22T08:02:00+00:00", out)
            fus = orch.load_file(ap).get("followups") or []
            self.assertEqual(
                fus, [{"kind": "resume", "ref": "rev-child-1", "needs": "T3", "after": "2026-11-22T08:02:00+00:00", "on_recovery": True,
                  "recorded_at": "2026-11-20T21:00:00+00:00"}]
            )

    # B6: the staged plan states the per-(harness, provider) continue rule and the scheduler fallback
    def test_b6_stage_plan_names_verified_pairs_and_no_scheduler_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            ap = os.path.join(tmp, "assets.yaml")
            _write(
                ap,
                "version: 1\nproviders:\n"
                "  - id: claude\n    status: exhausted\n    exhausted_until: 2026-11-23T08:00:00+00:00\n"
                "  - id: codex\n    status: ok\n",
            )
            rc, out = _run(orch.select, _sel(ap, "claude:claude-opus-5-5,codex:gpt-6-2-sol", ref="t-b6"))
            self.assertEqual(rc, 0, out)
            self.assertIn("verified or observed (harness, provider) pair", out)
            self.assertIn("without a scheduler", out)
            self.assertIn("defer the new Phase 2 child", out)

    # B7: a second per-model cap on an ungrouped provider
    def test_b7_second_model_cap_on_ungrouped_provider_appends_a_group(self):
        with tempfile.TemporaryDirectory() as tmp:
            ap = os.path.join(tmp, "assets.yaml")
            _write(ap, "version: 1\nproviders:\n  - id: claude\n    status: ok\n")
            rc1, _ = _run(orch.exhaust, _exh(ap, "claude", "Opus limit · resets Nov 23, 8am (UTC)", model="claude-opus-5-5"))
            rc2, out2 = _run(orch.exhaust, _exh(ap, "claude", "Sonnet limit · resets Nov 22, 8am (UTC)", model="claude-sonnet-5-5"))
            self.assertEqual((rc1, rc2), (0, 0), out2)
            cl = orch.load_file(ap)["providers"][0]
            self.assertEqual(cl["status"], "ok")
            self.assertEqual({g["name"] for g in cl["groups"]}, {"claude-opus-5-5", "claude-sonnet-5-5"})
            avail = "claude:claude-opus-5-5,claude:claude-sonnet-5-5,claude:claude-haiku-5-5"
            rc, out = _run(orch.select, _sel(ap, avail, complexity="trivial", risk="low"))
            self.assertEqual(rc, 0, out)
            self.assertIn("implementer: claude / claude-haiku-5-5", out)
            # Pending follow-ups still see the uncapped model of that provider.
            _run(orch.followups_cmd, _fu(ap, add=True, kind="resume", ref="r-anth", needs="anthropic"))
            _, pend = _run(orch.followups_cmd, _fu(ap))
            self.assertIn("usable in assets via claude", pend)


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

    def test_f3_check_handles_missing_assets_and_validates_pay_per_use(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = os.path.join(tmp, "missing.yaml")
            rc, out = _run(orch.check, _Args(assets=missing, catalog=CATALOG_PATH, now="2026-11-20T21:00:00Z", lockfile=""))
            self.assertEqual(rc, 0, out)
            self.assertIn("no assets file", out)
            bad = os.path.join(tmp, "bad.yaml")
            _write(bad, "version: 1\npreferences:\n  pay_per_use: bogus\nproviders: []\n")
            rc_bad, out_bad = _run(orch.check, _Args(assets=bad, catalog=CATALOG_PATH, now="2026-11-20T21:00:00Z", lockfile=""))
            self.assertEqual(rc_bad, 1)
            self.assertIn("preferences.pay_per_use", out_bad)
            _write(bad, "version: 1\npreferences:\n  usage_cache_ttl_seconds: -1\nproviders: []\n")
            rc_ttl, out_ttl = _run(orch.check, _Args(assets=bad, catalog=CATALOG_PATH, now="2026-11-20T21:00:00Z", lockfile=""))
            self.assertEqual(rc_ttl, 1)
            self.assertIn("preferences.usage_cache_ttl_seconds", out_ttl)

    def test_f3_wait_records_resume_without_ref_and_with_unknown_reset(self):
        with tempfile.TemporaryDirectory() as tmp:
            ap = os.path.join(tmp, "assets.yaml")
            _write(ap, "version: 1\npreferences:\n  below_tier: wait\nproviders:\n  - id: claude\n    status: exhausted\n")
            rc, out = _run(orch.select, _sel(ap, "claude:claude-opus-5-5"))
            self.assertEqual(rc, 4, out)
            self.assertIn("reset time unknown", out)
            self.assertEqual(orch.load_file(ap)["followups"], [{"kind": "resume", "ref": "current-task", "needs": "T4", "on_recovery": True,
                  "recorded_at": "2026-11-20T21:00:00+00:00"}])

    def test_f4_check_requires_numeric_scores_for_estimated_rating(self):
        with tempfile.TemporaryDirectory() as tmp:
            cat = orch.load_file(CATALOG_PATH)
            ap = os.path.join(tmp, "assets.yaml")
            _write(ap, "version: 1\nproviders: []\n")
            _write(
                os.path.join(tmp, "catalog.local.yaml"),
                "models:\n  - id: new-model-x\n    name: New Model X\n    family: openai\n    cost: normal\n    rating: estimated\n",
            )
            rc, out = _run(orch.check, _Args(assets=ap, catalog=CATALOG_PATH, now="2026-11-20T21:00:00Z", lockfile=""))
            self.assertEqual(rc, 1, out)
            self.assertIn("new-model-x: estimated needs numeric scores", out)
            self.assertTrue(cat["models"])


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


class TestQuotaPace(unittest.TestCase):
    NOW = "2026-11-20T21:00:00Z"
    MODEL = "claude-opus-5-5"
    RESERVE = {"id": "provider-a", "policy": "preserve", "status": "ok",
               "window": "7d", "used_percent": 43, "resets_at": "2026-11-27T02:31:00Z", "observed_at": NOW}
    EXTRA = {"id": "subscription-b", "policy": "spend-first", "status": "exhausted",
             "window": "daily", "used_percent": 100, "resets_at": "2026-11-20T22:00:00Z", "observed_at": NOW}

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.assets = os.path.join(tmp.name, "assets.yaml")

    def select(self, *pools, reviewer=False, fail_on_low=False, command="select", command_args=(), pairs=None,
               now=None, complexity="hard", full=False, preferences=None):
        now = now or self.NOW
        _write(self.assets, f"version: 1\npreferences: {json.dumps(preferences or {})}\nproviders:\n")
        for pool in pools:
            fields = {k: str(v).lower() if isinstance(v, bool) else v for k, v in pool.items() if k != "id"}
            orch.edit_provider(self.assets, pool["id"], fields, now=orch.get_now(now))
        args = [command, *command_args, "--complexity", complexity, "--risk", "medium", "--ref", "step-1",
                "--assets", self.assets, "--now", now, "--available",
                ",".join(pairs or [f"{p['id']}:{self.MODEL}" for p in pools])]
        if reviewer:
            args += ["--role", "reviewer", "--implementer", "gpt-6.2-sol"]
        if fail_on_low:
            args.append("--fail-on-low")
        if full:
            args.append("--full")
        a = orch.build_parser().parse_args(args)
        return _run({"select": orch.select, "defer": orch.defer_cmd, "exhaust": orch.exhaust}[command], a)

    def test_one_over_pace_pool_stays_usable_with_a_note(self):
        rc, out = self.select(self.RESERVE, fail_on_low=True)
        self.assertEqual(rc, 0, out)
        self.assertIn("over pace: 43% used, 11% of 7d elapsed", out)
        self.assertIn("action: dispatch provider-a/", out)

    def test_lower_usage_over_pace_pool_ranks_below_healthy_pool(self):
        fast = {**self.RESERVE, "policy": "normal"}
        healthy = {**self.EXTRA, "policy": "preserve", "status": "ok", "used_percent": 50}
        for reviewer in (False, True):
            with self.subTest(reviewer=reviewer):
                rc, out = self.select(fast, healthy, reviewer=reviewer)
                self.assertEqual(rc, 0, out)
                self.assertIn("over pace", out)
                self.assertRegex(out, r"action: dispatch (reviewer )?subscription-b/")

    def test_over_pace_spend_first_and_ending_pools_precede_healthy_reserve(self):
        reserve = {**self.RESERVE, "used_percent": 10}
        windows = [
            {"window": "5h", "used_percent": 40, "resets_at": "2026-11-21T01:00:00Z", "observed_at": self.NOW},
            {"window": "7d", "used_percent": 10, "resets_at": reserve["resets_at"], "observed_at": self.NOW},
        ]
        for policy in ("spend-first", "ending"):
            for reviewer in (False, True):
                with self.subTest(policy=policy, reviewer=reviewer):
                    spend = {"id": "subscription-b", "policy": policy, "status": "ok", "windows": windows}
                    rc, out = self.select(reserve, spend, reviewer=reviewer)
                    self.assertEqual(rc, 0, out)
                    self.assertRegex(out, r"action: dispatch (reviewer )?subscription-b/")
                    self.assertNotIn("over pace", out)
        rc, out = self.select(reserve, {**spend, "policy": "spend-first", "status": "low"})
        self.assertEqual(rc, 0, out)
        self.assertIn("action: dispatch provider-a/", out)

    def test_missing_window_data_keeps_the_sole_reserve_usable_without_a_note(self):
        for omit in ("window", "resets_at", "used_percent", "observed_at"):
            with self.subTest(omit=omit):
                rc, out = self.select({k: v for k, v in self.RESERVE.items() if k != omit})
                self.assertEqual(rc, 0, out)
                self.assertNotIn("pace unavailable", out)
                self.assertIn("action: dispatch provider-a/", out)

    def test_missing_pace_is_visible_only_for_the_pick_or_with_full_detail(self):
        reserve = {"id": "provider-a", "policy": "preserve"}
        normal = {"id": "provider-c", "policy": "normal"}
        for reviewer in (False, True):
            with self.subTest(reviewer=reviewer):
                rc, out = self.select(reserve, normal, reviewer=reviewer)
                self.assertEqual(rc, 0, out)
                self.assertNotIn("pace unavailable", out)
                rc, out = self.select(reserve, normal, reviewer=reviewer, full=True)
                self.assertEqual(rc, 0, out)
                self.assertEqual(out.count("pace unavailable"), 2, out)
                for full in (False, True):
                    rc, out = self.select(reserve, reviewer=reviewer, full=full)
                    self.assertEqual(rc, 0, out)
                    self.assertNotIn("pace unavailable", out)
                for full in (False, True):
                    rc, out = self.select(reserve, self.EXTRA, reviewer=reviewer, full=full)
                    self.assertEqual(rc, 0, out)
                    self.assertEqual(out.count("pace unavailable"), 1, out)

    def test_below_t3_omits_over_pace_notes_even_with_full_detail(self):
        for reviewer in (False, True):
            with self.subTest(reviewer=reviewer):
                rc, out = self.select(self.RESERVE, reviewer=reviewer, complexity="standard", full=True)
                self.assertEqual(rc, 0, out)
                self.assertNotIn("over pace", out)

    def test_samples_outside_a_current_window_do_not_rank_or_queue(self):
        changes = (
            {"observed_at": "2026-11-20T02:30:59Z"},
            {"observed_at": "2026-11-20T21:00:01Z"},
            {"resets_at": self.NOW},
            {"window": "rolling"},
        )
        for change in changes:
            with self.subTest(change=change):
                rc, out = self.select({**self.RESERVE, **change}, self.EXTRA)
                self.assertEqual(rc, 0, out)
                self.assertIn("pace unavailable", out)
                self.assertNotIn("over pace", out)
                self.assertIn("action: dispatch provider-a/", out)
    def test_weekly_sample_affects_pace_when_short_sample_predates_its_window(self):
        reserve = {**self.RESERVE, "windows": [
            {"window": "5h", "used_percent": 90, "resets_at": "2026-11-21T01:00:00Z", "observed_at": "2026-11-20T19:59:59Z"},
            {k: self.RESERVE[k] for k in ("window", "used_percent", "resets_at", "observed_at")}
            | {"observed_at": "2026-11-20T03:00:00Z"},
        ]}
        rc, out = self.select(reserve)
        self.assertEqual(rc, 0, out)
        self.assertIn("over pace: 43% used, 11% of 7d elapsed", out)
        self.assertNotIn("90% used", out)

    def test_idle_codex_rollout_retains_its_current_window_pace(self):
        session = os.path.join(os.path.dirname(self.assets), "sessions", "2026", "11", "20")
        os.makedirs(session)
        observed = "2026-11-20T08:00:00+00:00"
        _write(os.path.join(session, "rollout-demo.jsonl"), json.dumps({
            "timestamp": observed, "payload": {"type": "token_count", "rate_limits": {"primary": {
                "window_minutes": 10080, "used_percent": 43, "resets_at": self.RESERVE["resets_at"],
            }}},
        }) + "\n")
        usage, note = orch.probe_codex({"codex_home": os.path.dirname(self.assets)}, orch.get_now(self.NOW))
        self.assertIsNone(note)
        self.assertEqual(usage["windows"][0]["observed_at"], observed)
        rc, out = self.select({"id": "provider-a", "policy": "normal", **usage})
        self.assertEqual(rc, 0, out)
        self.assertIn("over pace: 43% used, 11% of 7d elapsed", out)

    def test_token_and_cost_estimates_are_not_quota_samples(self):
        session = os.path.join(os.path.dirname(self.assets), "sessions", "2026", "11", "20")
        os.makedirs(session)
        _write(os.path.join(session, "rollout-demo.jsonl"), json.dumps({
            "timestamp": self.NOW, "payload": {"type": "token_count", "tokens": 25000, "estimated_cost": 43},
        }) + "\n")
        usage, note = orch.probe_codex({"codex_home": os.path.dirname(self.assets)}, orch.get_now(self.NOW))
        self.assertIsNone(usage)
        self.assertIn("no active rate-limit window", note)

    def test_manual_reset_pool_skips_both_ranking_penalties(self):
        reset = {**self.RESERVE, "policy": "spend-first", "status": "low", "used_percent": 85, "manual_reset": True}
        healthy = {**self.EXTRA, "policy": "normal", "status": "ok", "used_percent": 50}
        rc, out = self.select(reset, healthy)
        self.assertEqual(rc, 0, out)
        self.assertNotIn("over pace", out)
        self.assertIn("action: dispatch provider-a/", out)

    def test_exactly_on_pace_and_exactly_at_the_margin_are_healthy(self):
        for used in (50, 75):
            with self.subTest(used=used):
                on_pace = {**self.RESERVE, "policy": "spend-first", "used_percent": used, "window": "monthly",
                           "resets_at": "2026-12-05T21:00:00Z"}
                healthy = {**self.EXTRA, "policy": "normal", "status": "ok", "used_percent": 50}
                rc, out = self.select(on_pace, healthy)
                self.assertEqual(rc, 0, out)
                self.assertNotIn("over pace", out)
                self.assertIn("action: dispatch provider-a/", out)

    def test_monthly_pace_uses_the_length_of_the_calendar_month(self):
        now = "2026-07-01T12:00:00Z"
        monthly = {**self.RESERVE, "window": "monthly", "used_percent": 35,
                   "resets_at": "2026-08-01T00:00:00Z", "observed_at": now}
        rc, out = self.select(monthly, now=now)
        self.assertEqual(rc, 0, out)
        self.assertIn("over pace: 35% used, 2% of monthly elapsed", out)

    def test_short_reset_queues_only_this_step_and_records_its_target(self):
        for reviewer, command in ((False, "select"), (True, "select"), (False, "defer")):
            with self.subTest(reviewer=reviewer, command=command):
                rc, out = self.select(self.RESERVE, self.EXTRA, reviewer=reviewer, command=command, now="2026-11-20T21:16:00Z")
                self.assertEqual(rc, 0, out)
                self.assertIn("action: queue only this step until 2026-11-20T22:02:00+00:00", out)
                self.assertIn("schedule a retry and continue other work", out)
                (resume,) = orch.load_file(self.assets)["followups"]
                self.assertEqual((resume["ref"], resume["needs"], resume["after"]),
                                 ("step-1", f"provider:subscription-b/{self.MODEL}", "2026-11-20T22:02:00+00:00"))

    def test_time_only_reset_with_zone(self):
        cases = (
            ("2026-12-03T07:59:00Z", "resets 3am (America/Bogota)", "2026-12-03T08:00:00+00:00"),
            ("2026-11-20T20:50:00Z", "reset at 4pm (America/Bogota)", "2026-11-20T21:00:00+00:00"),
            ("2026-12-03T08:29:00Z", "resets 3:40am (America/Bogota)", "2026-12-03T08:40:00+00:00"),
            ("2026-12-03T08:41:00Z", "resets 3:40am (America/Bogota)", "2026-12-04T08:40:00+00:00"),
            ("2026-12-03T08:29:00Z", "resets Dec 3, 3:40am (America/Bogota)", "2026-12-03T08:40:00+00:00"),
            ("2026-03-08T07:30:00Z", "resets 2:30am (America/New_York)", "2026-03-09T06:30:00+00:00"),
            ("2026-03-08T06:00:00Z", "resets 2:30am (America/New_York)", "2026-03-08T07:00:00+00:00"),
            ("2026-11-01T04:00:00Z", "resets 1:30am (America/New_York)", "2026-11-01T05:30:00+00:00"),
            ("2026-11-01T05:45:00Z", "resets 1:30am (America/New_York)", "2026-11-01T06:30:00+00:00"),
        )
        for now, message, expected in cases:
            with self.subTest(message=message, now=now):
                self.assertEqual(orch.parse_reset(message, orch.get_now(now)).astimezone(orch.timezone.utc).isoformat(), expected)
        self.assertIsNone(orch.parse_reset("resets 3:40am (Invalid/Zone)", orch.get_now(cases[0][0])))

    def test_configured_zone_for_time_only_reset(self):
        cases = (
            ("2026-12-03T08:29:00Z", "try again at 3:40 AM", "2026-12-03T08:40:00+00:00", "Etc/GMT+5"),
            ("2026-12-03T08:29:00Z", "resets 3:40am\nUpgrade", "2026-12-03T08:40:00+00:00", "Etc/GMT+5"),
            ("2026-12-03T08:29:00Z", "resets 3:40am · upgrade", "2026-12-03T08:40:00+00:00", "Etc/GMT+5"),
            ("2026-12-03T08:41:00Z", "resets 3:40am", "2026-12-04T08:40:00+00:00", "Etc/GMT+5"),
            ("2026-12-03T08:29:00Z", "resets Dec 3, 9 AM", "2026-12-03T09:00:00+00:00", "Etc/GMT+5"),
            ("2026-12-03T08:29:00Z", "resets 9am (UTC)", "2026-12-03T09:00:00+00:00", "Etc/GMT+5"),
            ("2026-03-08T06:00:00Z", "resets 2:30am", "2026-03-08T07:00:00+00:00", "America/New_York"),
            ("2026-11-01T05:45:00Z", "resets 1:30am", "2026-11-01T06:30:00+00:00", "America/New_York"),
            ("2026-12-03T08:29:00Z", "resets 3:40am", None, None),
            ("2026-12-03T08:29:00Z", "resets 3:40am", None, "Invalid/Zone"),
            ("2026-12-03T08:29:00Z", "resets 3:40am (Invalid/Zone)", None, "UTC"),
        )
        for now, message, expected, zone in cases:
            with self.subTest(message=message, now=now, zone=zone):
                reset = orch.parse_reset(message, orch.get_now(now), time_zone=zone)
                self.assertEqual(reset.astimezone(orch.timezone.utc).isoformat() if reset else None, expected)

    def test_confirmed_limit_without_sample_queues_instead_of_reserve(self):
        reserve = {**self.RESERVE, "observed_at": "2026-11-20T08:00:00Z"}
        for policy in ("normal", "spend-first", "preserve"):
            for reviewer in (False, True):
                pool = {"id": "subscription-b", "policy": policy, "status": "ok"}
                rc, out = self.select(reserve, pool, reviewer=reviewer, command="exhaust",
                                      command_args=(pool["id"], "resets 4:10pm (America/Bogota)"),
                                      now="2026-11-20T21:00:00Z")
                self.assertEqual(rc, 0, out)
                self.assertIn("action: queue only this step until 2026-11-20T16:12:00-05:00", out)

    def test_hour_only_confirmed_limit_and_healthy_reserve(self):
        pool = {"id": "subscription-b", "policy": "normal", "status": "ok"}
        for used, expected in ((43, "queue only this step"), (1, "dispatch provider-a")):
            with self.subTest(used=used):
                reserve = {**self.RESERVE, "used_percent": used, "observed_at": "2026-11-20T08:00:00Z"}
                rc, out = self.select(reserve, pool, command="exhaust",
                                      command_args=(pool["id"], "resets 4pm (America/Bogota)"),
                                      now="2026-11-20T20:50:00Z")
                self.assertEqual(rc, 0, out)
                self.assertIn("action: " + expected, out)
                if used == 43:
                    self.assertIn("until 2026-11-20T16:02:00-05:00", out)

    def test_confirmed_limit_with_missing_reserve_usage_and_fallback(self):
        reserve = {"id": "provider-a", "policy": "preserve", "status": "ok"}
        pool = {"id": "subscription-b", "policy": "normal", "status": "ok"}
        for message, expected in (("resets 4:10pm (America/Bogota)", "queue only this step"),
                                  ("resets 7:10pm (America/Bogota)", "dispatch provider-a"),
                                  ("quota reached without a reset", "dispatch provider-a"),
                                  ("resets 4:10pm (Invalid/Zone)", "dispatch provider-a")):
            with self.subTest(message=message):
                rc, out = self.select(reserve, pool, command="exhaust", command_args=(pool["id"], message))
                self.assertEqual(rc, 0, out)
                self.assertIn("action: " + expected, out)

    def test_confirmed_limit_matches_a_window_and_queues_this_step(self):
        first = {"window": "5h", "status": "ok", "used_percent": 70, "resets_at": "2026-11-20T22:00:37Z",
                 "observed_at": "2026-11-20T20:35:00Z"}
        second = {"window": "7d", "status": "ok", "used_percent": 30, "resets_at": "2026-11-24T21:00:00Z",
                  "observed_at": "2026-11-20T20:35:00Z"}
        reserve = {**self.RESERVE, "observed_at": "2026-11-20T08:00:00Z"}
        spend = {"id": "subscription-b", "policy": "spend-first", "status": "ok", "windows": [first, second]}
        for grouped in (False, True):
            with self.subTest(grouped=grouped):
                pool = spend if not grouped else {
                    "id": spend["id"], "policy": spend["policy"], "groups": [{"name": "Team", "models": [self.MODEL],
                                                                              "windows": spend["windows"]}],
                }
                args = (spend["id"], "Quota reached · resets Nov 20, 10pm (UTC)")
                if grouped:
                    args += ("--group", "Team")
                rc, out = self.select(reserve, pool, command="exhaust", command_args=args, now="2026-11-20T20:40:00Z")
                self.assertEqual(rc, 0, out)
                self.assertIn("action: queue only this step until 2026-11-20T22:02:37+00:00", out)
                saved_pool = orch.load_file(self.assets)["providers"][1]
                scope = saved_pool["groups"][0] if grouped else saved_pool
                self.assertEqual(scope["windows"], [{**first, "status": "exhausted"}, second])

    def test_late_relative_limit_uses_only_an_unambiguous_active_reset(self):
        first = {"window": "5h", "status": "ok", "used_percent": 70, "resets_at": "2026-11-20T22:00:00Z"}
        other = {"window": "1d", "status": "ok", "used_percent": 30, "resets_at": "2026-11-20T22:09:00Z"}
        reserve = {**self.RESERVE, "observed_at": "2026-11-20T08:00:00Z"}
        for grouped in (False, True):
            for read_at, message, samples, match in (
                ("20:40", "Try again in 1 hour 20 minutes.", [first], True),
                ("20:50", "Try again in 1 hour 20 minutes.", [first], True),
                ("20:50", "Try again in 1 hour 20 minutes.", [first, other], False),
                ("20:50", "Resets at 2026-11-20T22:10:00Z.", [first], False),
                ("20:50", "Try again in 2 hours 11 minutes.", [first], False),
            ):
                with self.subTest(grouped=grouped, read_at=read_at, message=message, samples=samples):
                    pool = {"id": "subscription-b", "policy": "spend-first"}
                    pool.update({"groups": [{"name": "Team", "models": [self.MODEL], "windows": samples}]}
                                if grouped else {"windows": samples})
                    args = (pool["id"], message, *(("--group", "Team") if grouped else ()))
                    now = f"2026-11-20T{read_at}:00Z"
                    rc, out = self.select(reserve, pool, command="exhaust", command_args=args, now=now)
                    self.assertEqual(rc, 0, out)
                    saved = orch.load_file(self.assets)
                    scope = saved["providers"][1]
                    if grouped:
                        scope = scope["groups"][0]
                    if match:
                        self.assertEqual(scope["exhausted_until"], "2026-11-20T22:00:00+00:00")
                        self.assertEqual(scope["windows"][0]["status"], "exhausted")
                        self.assertIn("action: queue only this step until 2026-11-20T22:02:00+00:00", out)
                    else:
                        reset = orch.parse_reset(message, orch.get_now(now))
                        self.assertEqual(scope["exhausted_until"], reset.isoformat())
                        self.assertEqual(scope["windows"], samples)
                        if reset - orch.get_now(now) <= orch.SHORT_RESET_WAIT:
                            self.assertIn("action: queue only this step", out)
                        else:
                            self.assertIn("action: dispatch provider-a/", out)

    def test_relative_reset_lag_is_configurable(self):
        pool = {**self.EXTRA, "status": "ok", "used_percent": 70}
        for lag, deadline in ((0, "22:10:00"), (9, "22:10:00"), (10, "22:00:00")):
            with self.subTest(lag=lag):
                rc, out = self.select(pool, command="exhaust",
                                      command_args=(pool["id"], "Try again in 1 hour 20 minutes."),
                                      now="2026-11-20T20:50:00Z", preferences={"relative_reset_lag_minutes": lag})
                self.assertEqual(rc, 4, out)
                self.assertIn(f"exhausted until 2026-11-20T{deadline}+00:00", out)

    def test_a_later_binding_window_keeps_the_reserve_available_now(self):
        extra = {**self.EXTRA, "windows": [
            {k: self.EXTRA[k] for k in ("status", "window", "used_percent", "resets_at")},
            {"status": "exhausted", "window": "7d", "used_percent": 99, "resets_at": "2026-11-25T15:00:00Z"},
        ]}
        rc, out = self.select(self.RESERVE, extra)
        self.assertEqual(rc, 0, out)
        self.assertIn("action: dispatch provider-a/", out)
        self.assertNotIn("followups", orch.load_file(self.assets))

    def test_other_tier_meeting_offers_keep_the_step_running(self):
        healthy = {"id": "provider-c", "status": "ok"}
        offers = [f"provider-a:{self.MODEL}", f"subscription-b:{self.MODEL}", "provider-c:gpt-6.2-sol"]
        rc, out = self.select(self.RESERVE, self.EXTRA, healthy, pairs=offers)
        self.assertEqual(rc, 0, out)
        self.assertIn("action: dispatch provider-c/", out)

    def test_earliest_short_reset_works_for_more_than_two_pools_and_group_windows(self):
        group = {"name": "Team", "models": [self.MODEL], "status": "exhausted", "windows": [
            {"status": "ok", "window": "7d", "used_percent": 12, "resets_at": "2026-11-25T15:00:00Z", "observed_at": self.NOW},
            {"status": "exhausted", "window": "2h", "used_percent": 100, "resets_at": "2026-11-20T21:30:00Z", "observed_at": self.NOW},
        ]}
        sooner = {"id": "provider-c", "policy": "spend-first", "status": "ok", "groups": [group]}
        rc, out = self.select(self.RESERVE, self.EXTRA, sooner)
        self.assertEqual(rc, 0, out)
        self.assertIn("action: queue only this step until 2026-11-20T21:32:00+00:00 (short quota reset for provider-c)", out)
        self.assertEqual(orch.load_file(self.assets)["providers"][2]["groups"], [group])


CLAUDE_EXHAUSTED = (
    "version: 1\nproviders:\n"
    "  - id: claude\n    status: exhausted\n    exhausted_until: 2026-11-23T08:00:00+00:00\n"
    "  - id: codex\n    status: ok\n"
)
CLAUDE_LOW_API = (
    "version: 1\nproviders:\n"
    "  - id: claude\n    status: low\n    used_percent: 90\n    resets: 2026-11-22T00:00:00+00:00\n"
    "  - id: api\n    pay_per_use: true\n"
)


class TestSelectActionLine(unittest.TestCase):
    """Every `select` outcome ends in one `action:` line (SKILL.md Steps 3 and 7); exit codes are unchanged."""

    def sel(self, assets_text, available, rc_expected, action, **kw):
        with tempfile.TemporaryDirectory() as tmp:
            ap = os.path.join(tmp, "assets.yaml")
            _write(ap, assets_text)
            rc, out = _run(orch.select, _sel(ap, available, **kw))
        self.assertEqual(rc, rc_expected, out)
        lines = out.rstrip("\n").split("\n")
        self.assertEqual(lines[-1], action, out)
        self.assertEqual(sum(1 for x in lines if x.startswith("action: ")), 1, out)

    def test_exit0_dispatches_now(self):
        self.sel(
            CLAUDE_EXHAUSTED, "claude:claude-opus-5-5,codex:gpt-6-2-sol", 0,
            "action: dispatch codex/gpt-6-2-sol @ medium (service_tier=default) now; choose the reviewer when its step starts",
            complexity="hard", risk="medium",
        )

    def test_exit0_low_pool_still_dispatches(self):
        self.sel(
            CLAUDE_LOW_API, "claude:claude-opus-5-5", 0,
            "action: dispatch claude/claude-opus-5-5 @ high (service_tier=default) now; choose the reviewer when its step starts",
            complexity="hard", risk="medium",
        )

    def test_stage_plan(self):
        self.sel(
            CLAUDE_EXHAUSTED, "claude:claude-opus-5-5,codex:gpt-6-2-sol", 0,
            "action: stage: dispatch Phase 1 codex/gpt-6-2-sol @ xhigh (service_tier=default) now; switch to claude/claude-opus-5-5 @ xhigh "
            "at the Phase 1 boundary (earliest reset 2026-11-23T08:00:00+00:00), with a resume double check at 2026-11-23T08:02:00+00:00",
            ref="a-stage",
        )

    def test_proceed_below_tier_is_provisional(self):
        self.sel(
            CLAUDE_EXHAUSTED, "claude:claude-opus-5-5,codex:gpt-6-2-sol", 0,
            "action: dispatch codex/gpt-6-2-sol @ xhigh (service_tier=default) now (below T4); choose the reviewer when its step starts; "
            "mark it provisional (log --provisional)",
            below_tier="proceed", ref="a-proceed",
        )

    def _ui(self, mode, rc, action):
        with tempfile.TemporaryDirectory() as tmp:
            ap = os.path.join(tmp, "assets.yaml")
            TestUiAndPreferredFallback._write_anthropic_exhausted_assets(None, ap, mode)
            avail = "claude:claude-sonnet-5-5,antigravity:claude-sonnet-5-5,antigravity:gemini-4-neon,codex:gpt-6-2-sol"
            got, out = _run(orch.select, _sel(ap, avail, complexity="standard", risk="low", ui=True, ref="a-ui"))
        self.assertEqual(got, rc, out)
        self.assertEqual(out.rstrip("\n").split("\n")[-1], action, out)

    def test_ui_fallback_defer_holds(self):
        self._ui(
            "defer", 3,
            "action: hold until 2026-11-23T08:02:00+00:00 (preferred ui-ux-review exhausted); "
            "record a resume follow-up",
        )

    def test_ui_fallback_ask_asks_once(self):
        self._ui(
            "ask", 3,
            "action: ask the user once (preferred ui-ux-review exhausted: proceed provisionally with "
            "antigravity/gemini-4-neon @ low (service_tier=default) and queue a follow-up review, or wait until 2026-11-23T08:02:00+00:00)",
        )

    def test_ui_fallback_proceed_dispatches(self):
        self._ui(
            "proceed", 0,
            "action: dispatch antigravity/gemini-4-neon @ low (service_tier=default) now; choose the reviewer when its step starts; "
            "mark it provisional (log --provisional)",
        )

    def test_exit3_fail_on_low_reruns_without_it_and_never_holds(self):
        self.sel(
            CLAUDE_LOW_API, "claude:claude-opus-5-5", 3,
            "action: rerun select without --fail-on-low and dispatch its candidate "
            "(hold only if the user asked to preserve this pool)",
            complexity="hard", risk="medium", fail_on_low=True,
        )

    ASK_LINE = "action: ask the user once (only emergency or pay-per-use models remain, and spending them needs approval)"
    NONE_LINE = "action: no usable model: report to the user (pay-per-use under `never` and `policy: avoid` stay excluded)"

    def test_exit3_pay_per_use_under_ask_asks_the_user(self):
        self.sel(
            "version: 1\npreferences:\n  pay_per_use: ask\nproviders:\n  - id: api\n    pay_per_use: true\n",
            "api:claude-opus-5-5", 3, self.ASK_LINE, complexity="hard", risk="medium",
        )

    def test_exit3_emergency_model_asks_the_user(self):
        self.sel(CLAUDE_LOW_API, "claude:claude-fable-5-2", 3, self.ASK_LINE, complexity="hard", risk="medium")

    def test_exit3_pay_per_use_under_never_stays_excluded(self):
        self.sel(CLAUDE_LOW_API, "api:claude-opus-5-5", 3, self.NONE_LINE, complexity="hard", risk="medium")

    def test_exit3_avoid_policy_stays_excluded_even_under_ask(self):
        self.sel(
            "version: 1\npreferences:\n  pay_per_use: ask\nproviders:\n  - id: api\n    pay_per_use: true\n    policy: avoid\n",
            "api:claude-opus-5-5", 3, self.NONE_LINE, complexity="hard", risk="medium",
        )

    def test_exit4_all_tier_models_exhausted_holds_until_reset_plus_margin(self):
        self.sel(
            CLAUDE_EXHAUSTED, "claude:claude-opus-5-5", 4,
            "action: hold until 2026-11-23T08:02:00+00:00; follow-up recorded: schedule its wakeup",
            ref="a-hold",
        )

    def test_exit2_no_tier_match_without_a_research_note_asks_the_user(self):
        self.sel(CLAUDE_EXHAUSTED, "codex:gpt-6-2-sol", 2, "action: no tier match: ask the user", ref="a-none")

    def test_exit2_unrated_model_names_the_research_workflow(self):
        self.sel(
            CLAUDE_EXHAUSTED, "codex:gpt-6-2-sol,foo:unratedmodel", 2,
            "action: no tier match: run references/research-unrated.md or ask the user", ref="a-none",
        )

    def test_exhausted_pool_that_cannot_meet_the_tier_is_exit2_not_an_indefinite_hold(self):
        assets = "version: 1\nproviders:\n  - id: claude\n    status: exhausted\n    exhausted_until: 2026-11-23T08:00:00+00:00\n"
        self.sel(
            assets, "claude:claude-haiku-5-5,foo:unratedmodel", 2,
            "action: no tier match: run references/research-unrated.md or ask the user",
            complexity="frontier", ref="a-frontier",
        )
        self.sel(
            assets, "claude:claude-haiku-5-5", 2, "action: no tier match: ask the user",
            complexity="frontier", ref="a-frontier",
        )

    def test_reviewer_dispatches_now(self):
        self.sel(
            CLAUDE_EXHAUSTED.replace("exhausted", "ok"), "claude:claude-opus-5-5,codex:gpt-6-2-sol", 0,
            "action: dispatch reviewer codex/gpt-6-2-sol @ medium (service_tier=default) now",
            complexity="hard", risk="medium", implementer="claude-opus-5-5",
        )

    def test_degraded_reviewer_is_reported(self):
        self.sel(
            CLAUDE_EXHAUSTED, "claude:claude-opus-5-5,codex:gpt-6-2-sol", 0,
            "action: dispatch reviewer codex/gpt-6-2-sol @ high (service_tier=default) now; use a fresh review context; state the reviewer degradation in the report",
            complexity="hard", risk="medium", implementer="gpt-6-2-sol",
        )

    def test_high_risk_no_reviewer_waits_for_the_tier(self):
        self.sel(
            CLAUDE_EXHAUSTED, "claude:claude-opus-5-5,codex:gpt-6-2-sol", 4,
            "action: hold the review until 2026-11-23T08:02:00+00:00; follow-up recorded: schedule its wakeup",
            implementer="gpt-6-2-sol", ref="a-rev-wait",
        )

    def test_high_risk_proceed_implementer_step_holds_reviewer_and_keeps_provisional_impl(self):
        assets = (
            "version: 1\npreferences:\n  below_tier: proceed\nproviders:\n"
            "  - id: claude\n    status: exhausted\n    exhausted_until: 2026-11-23T08:00:00+00:00\n"
            "  - id: antigravity\n    status: ok\n"
        )
        avail = "claude:claude-opus-5-5,claude:claude-sonnet-5-5,antigravity:gemini-4-hydrogen"
        with tempfile.TemporaryDirectory() as tmp:
            ap = os.path.join(tmp, "assets.yaml")
            _write(ap, assets)
            got, out = _run(
                orch.select,
                _sel(
                    ap, avail, complexity="hard", risk="high",
                    below_tier="proceed", now="2026-11-21T20:00:00Z", ref="sim",
                ),
            )
            self.assertEqual(got, 0, out)
            self.assertIn("implementer: antigravity / gemini-4-hydrogen @ xhigh", out)
            self.assertIn("reviewer (T4): high-risk work under proceed takes a reviewer meeting T4", out)
            self.assertNotIn("same model, fresh conversation", out)
            self.assertEqual(
                out.rstrip("\n").split("\n")[-1],
                "action: dispatch antigravity/gemini-4-hydrogen @ xhigh (service_tier=default) now (below T4); "
                "choose the reviewer when its step starts; mark it provisional (log --provisional)",
            )

    def test_high_risk_proceed_reviewer_step_waits_for_tier_reviewer(self):
        assets = (
            "version: 1\npreferences:\n  below_tier: proceed\nproviders:\n"
            "  - id: claude\n    status: exhausted\n    exhausted_until: 2026-11-23T08:00:00+00:00\n"
            "  - id: antigravity\n    status: ok\n"
        )
        avail = "claude:claude-opus-5-5,claude:claude-sonnet-5-5,antigravity:gemini-4-hydrogen"
        with tempfile.TemporaryDirectory() as tmp:
            ap = os.path.join(tmp, "assets.yaml")
            _write(ap, assets)
            got, out = _run(
                orch.select,
                _sel(
                    ap, avail, complexity="hard", risk="high",
                    below_tier="proceed", now="2026-11-21T20:00:00Z",
                    ref="sim", implementer="gemini-4-hydrogen",
                ),
            )
            self.assertEqual(got, 4, out)
            self.assertIn("NO REVIEWER: high-risk work under below_tier=proceed takes a reviewer meeting T4", out)
            self.assertEqual(
                out.rstrip("\n").split("\n")[-1],
                "action: hold the review until 2026-11-23T08:02:00+00:00; follow-up recorded: schedule its wakeup",
            )
            fus = orch.load_file(ap).get("followups") or []
            self.assertEqual(len(fus), 1)
            self.assertEqual(fus[0]["kind"], "resume")
            self.assertEqual(fus[0]["ref"], "sim")
            self.assertEqual(fus[0]["needs"], "T4")
            self.assertEqual(fus[0]["after"], "2026-11-23T08:02:00+00:00")

    def test_high_risk_proceed_reviewer_step_picks_usable_rt_reviewer(self):
        assets = (
            "version: 1\npreferences:\n  below_tier: proceed\nproviders:\n"
            "  - id: claude\n    status: ok\n"
            "  - id: antigravity\n    status: ok\n"
        )
        avail = "claude:claude-opus-5-5,antigravity:gemini-4-hydrogen"
        self.sel(
            assets, avail, 0,
            "action: dispatch reviewer claude/claude-opus-5-5 @ xhigh (service_tier=default) now",
            complexity="hard", risk="high", below_tier="proceed",
            now="2026-11-21T20:00:00Z", implementer="gemini-4-hydrogen",
        )

    def test_medium_risk_proceed_reviewer_step_keeps_fallback_order(self):
        assets = (
            "version: 1\npreferences:\n  below_tier: proceed\nproviders:\n"
            "  - id: claude\n    status: exhausted\n    exhausted_until: 2026-11-23T08:00:00+00:00\n"
            "  - id: antigravity\n    status: ok\n"
        )
        avail = "claude:claude-opus-5-5,claude:claude-sonnet-5-5,antigravity:gemini-4-hydrogen"
        self.sel(
            assets, avail, 0,
            "action: dispatch reviewer antigravity/gemini-4-hydrogen @ xhigh (service_tier=default) now; use a fresh review context; state the reviewer degradation in the report",
            complexity="hard", risk="medium", below_tier="proceed",
            now="2026-11-21T20:00:00Z", implementer="gemini-4-hydrogen",
        )

    def test_high_risk_proceed_tier_meeting_implementer_uses_fallback_reviewer(self):
        assets = (
            "version: 1\npreferences:\n  below_tier: proceed\nproviders:\n"
            "  - id: claude\n    status: exhausted\n    exhausted_until: 2026-11-23T08:00:00+00:00\n"
            "  - id: antigravity\n    status: ok\n"
        )
        avail = "claude:claude-opus-5-5,claude:claude-sonnet-5-5,antigravity:gemini-4-hydrogen"
        self.sel(
            assets, avail, 0,
            "action: dispatch reviewer antigravity/gemini-4-hydrogen @ xhigh (service_tier=default) now; use a fresh review context; state the reviewer degradation in the report; "
            "a cross-family re-review follow-up was recorded",
            complexity="standard", risk="high", below_tier="proceed",
            now="2026-11-21T20:00:00Z", implementer="gemini-4-hydrogen",
        )

    def test_high_risk_proceed_upgrades_followup_from_t3_to_t4_and_uses_in_place_action(self):
        assets = (
            "version: 1\npreferences:\n  below_tier: proceed\nproviders:\n"
            "  - id: claude\n    status: exhausted\n    exhausted_until: 2026-11-23T08:00:00+00:00\n"
            "  - id: antigravity\n    status: ok\n"
        )
        avail = "claude:claude-opus-5-5,claude:claude-sonnet-5-5,antigravity:gemini-3-8-flash"
        with tempfile.TemporaryDirectory() as tmp:
            ap = os.path.join(tmp, "assets.yaml")
            _write(ap, assets)
            got1, out1 = _run(
                orch.select,
                _sel(
                    ap, avail, complexity="standard", risk="high",
                    below_tier="proceed", now="2026-11-21T20:00:00Z", ref="sim",
                ),
            )
            self.assertEqual(got1, 0, out1)
            self.assertIn("followup recorded: [resume] sim (needs T3, after 2026-11-23T08:02:00+00:00)", out1)

            got2, out2 = _run(
                orch.select,
                _sel(
                    ap, avail, complexity="standard", risk="high",
                    below_tier="proceed", now="2026-11-21T20:00:00Z",
                    ref="sim", implementer="gemini-3-8-flash",
                ),
            )
            self.assertEqual(got2, 4, out2)
            self.assertIn("followup updated: [resume] sim (needs T4, after 2026-11-23T08:02:00+00:00); reschedule its wakeup", out2)
            self.assertEqual(
                out2.rstrip("\n").split("\n")[-1],
                "action: hold the review until 2026-11-23T08:02:00+00:00; follow-up in place: schedule its wakeup",
            )
            fus = orch.load_file(ap).get("followups") or []
            self.assertEqual(len(fus), 1)
            self.assertEqual(fus[0]["needs"], "T4")

    def test_no_reviewer_exhausted_holds_the_review(self):
        self.sel(
            CLAUDE_EXHAUSTED, "claude:claude-opus-5-5", 4,
            "action: hold the review until 2026-11-23T08:02:00+00:00; follow-up recorded: schedule its wakeup",
            complexity="hard", risk="medium", implementer="claude-opus-5-5", ref="a-rev-none",
        )

    def test_no_reviewer_low_pool_reruns_without_fail_on_low(self):
        self.sel(
            CLAUDE_LOW_API, "claude:claude-opus-5-5", 3,
            "action: rerun select without --fail-on-low and dispatch its reviewer "
            "(hold only if the user asked to preserve this pool)",
            complexity="hard", risk="medium", implementer="claude-opus-5-5", fail_on_low=True,
        )

    def test_no_reviewer_gated_splits_by_cause(self):
        self.sel(
            "version: 1\npreferences:\n  pay_per_use: ask\nproviders:\n  - id: api\n    pay_per_use: true\n",
            "api:claude-opus-5-5", 3, self.ASK_LINE,
            complexity="hard", risk="medium", implementer="claude-opus-5-5",
        )
        self.sel(
            CLAUDE_LOW_API, "api:claude-opus-5-5", 3, self.NONE_LINE,
            complexity="hard", risk="medium", implementer="claude-opus-5-5",
        )

    def test_no_reviewer_no_tier_match(self):
        self.sel(
            CLAUDE_LOW_API, "foo:x", 2,
            "action: no tier match: run references/research-unrated.md or ask the user",
            complexity="hard", risk="medium", implementer="claude-opus-5-5",
        )

    def test_unknown_implementer_asks_for_a_fix(self):
        self.sel(
            CLAUDE_LOW_API, "codex:gpt-6-2-sol", 1,
            "action: fix --implementer (model is not in catalog); pass the implementing model's catalog ID and rerun select",
            implementer="nope",
        )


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


GIT_CFG = ["-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false", "-c", "user.name=T", "-c", "user.email=t@example.com"]


def _git(root, *argv):
    p = subprocess.run(["git", *GIT_CFG, *argv], cwd=root, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
    assert p.returncode == 0, p.stdout
    return p.stdout


def _scope(root, **kw):
    base = dict(repo=root, base="main", max_files=None, max_lines=None, expect=None, full=True)
    base.update(kw)
    rc, out = _run(orch.scope_cmd, _Args(**base))
    lines = out.rstrip("\n").split("\n")
    return rc, {k: v for k, _, v in (ln.partition(": ") for ln in lines)}, lines


def _hist(ledger, assets=None, ref=None, last=None, full=True, role=None):
    return _Args(ledger=ledger, assets=assets, ref=ref, last=last, now="2026-11-20T21:00:00Z", full=full, role=role)


class TestHistoryCommand(unittest.TestCase):
    """`orch.py history` answers which-model / which-reviewer / outcome / follow-up questions from the ledger and assets."""

    ENTRIES = [
        {"event": "select", "ref": "PR-1", "provider": "claude", "model": "claude-opus-5-5", "effort": "high", "reviewer": None, "provisional": True},
        {"event": "select", "provider": "codex", "model": "gpt-6-2-sol", "effort": "low"},  # no ref: not listed, counted
        {"event": "complete", "ref": "PR-1", "provider": "claude", "model": "claude-opus-5-5", "effort": "high",
         "reviewer": "codex:gpt-6-2-sol", "outcome": "ok", "findings": 2},
        {"event": "select", "ref": "PR-2", "provider": "codex", "model": "gpt-6-2-sol", "effort": "high", "reviewer": None},
        {"event": "complete", "ref": "PR-2", "provider": "codex", "model": "gpt-6-2-sol", "effort": "high", "outcome": "failed",
         "failure_class": "context-cap"},
    ]

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ledger = os.path.join(tmp.name, "ledger.jsonl")
        self.assets = os.path.join(tmp.name, "assets.yaml")
        self.write_ledger(self.ENTRIES)
        _write(self.assets, "version: 1\nproviders:\n  - id: claude\nfollowups:\n  - kind: resume\n    ref: PR-2\n    needs: T3\n"
                            "  - kind: ui-review\n    ref: PR-9\n    needs: any\n")

    def write_ledger(self, entries):
        _write(self.ledger, "".join(json.dumps(e) + "\n" for e in entries) + "not json\n[1]\n")

    def history(self, **kw):
        rc, out = _run(orch.history_cmd, _hist(self.ledger, **{"assets": self.assets, **kw}))
        return rc, out.rstrip("\n").split("\n")

    def test_one_line_per_ref_most_recent_first_with_a_summary(self):
        rc, lines = self.history()
        self.assertEqual(rc, 0)
        self.assertEqual(lines, [
            "PR-2: codex:gpt-6-2-sol @ high; reviewer none; failed (context-cap); pending resume",
            "PR-1: claude:claude-opus-5-5 @ high; reviewer codex:gpt-6-2-sol; ok, 2 finding(s); provisional",
            "PR-9: no ledger entry; pending ui-review",
            "ok: 3 ref(s); 2 pending follow-up(s); 1 ledger entry has no ref (log with --ref to track them)",
        ])

    def test_other_role_select_keeps_the_implementer_attempt(self):
        self.write_ledger([
            {"event": "select", "ref": "PR-42", "provider": "claude", "model": "claude-opus-5-5", "effort": "high"},
            {"event": "complete", "ref": "PR-42", "provider": "claude", "model": "claude-opus-5-5", "effort": "high",
             "outcome": "ok", "findings": 1},
            {"event": "select", "ref": "PR-42", "role": "reviewer", "provider": "codex", "model": "gpt-6-2-sol", "effort": "high"},
        ])
        _, lines = self.history(ref="PR-42")
        self.assertEqual(lines, [
            "PR-42: codex:gpt-6-2-sol @ high; reviewer none; open; role reviewer",
            "PR-42: claude:claude-opus-5-5 @ high; reviewer none; ok, 1 finding(s)",
            "ok: 1 ref(s); 0 pending follow-up(s)",
        ])
        _, lines = self.history(ref="PR-42", role="implementer")
        self.assertEqual(lines[0], "PR-42: claude:claude-opus-5-5 @ high; reviewer none; ok, 1 finding(s)")
        self.assertEqual(lines[-1], "ok: 1 ref(s); 0 pending follow-up(s)")

    def test_last_counts_refs_not_role_lines(self):
        self.write_ledger([
            {"event": "select", "ref": "PR-41", "provider": "codex", "model": "gpt-6-2-sol", "effort": "low"},
            {"event": "select", "ref": "PR-42", "provider": "claude", "model": "claude-opus-5-5", "effort": "high"},
            {"event": "select", "ref": "PR-42", "role": "reviewer", "provider": "codex", "model": "gpt-6-2-sol", "effort": "high"},
        ])
        _, lines = self.history(last=1)
        self.assertEqual([l.split(";")[0] for l in lines[:-1]], ["PR-42: codex:gpt-6-2-sol @ high", "PR-42: claude:claude-opus-5-5 @ high"])
        self.assertTrue(lines[-1].startswith("ok: 1 ref(s);"))
        _, lines = self.history(last=2)
        self.assertEqual(len(lines) - 1, 3)
        self.assertTrue(lines[-1].startswith("ok: 2 ref(s);"))

    def test_ref_filter_and_last(self):
        _, lines = self.history(ref="PR-1")
        self.assertEqual([l.split(":")[0] for l in lines], ["PR-1", "ok"])
        self.assertEqual(lines[-1], "ok: 1 ref(s); 0 pending follow-up(s)")
        _, lines = self.history(last=1)
        self.assertEqual(lines[0].split(":")[0], "PR-2")
        self.assertEqual(lines[-1].split(";")[0], "ok: 1 ref(s)")

    def test_open_item_has_no_outcome_yet(self):
        self.write_ledger(self.ENTRIES[:1])
        _, lines = self.history()
        self.assertEqual(lines[0], "PR-1: claude:claude-opus-5-5 @ high; reviewer none; open; provisional")

    def test_a_new_select_starts_a_clean_attempt(self):
        retry = {"event": "select", "ref": "PR-2", "provider": "claude", "model": "claude-sonnet-5-5", "effort": "low"}
        self.write_ledger(self.ENTRIES + [retry])
        _, lines = self.history(ref="PR-2")
        self.assertEqual(lines[0], "PR-2: claude:claude-sonnet-5-5 @ low; reviewer none; open; pending resume")
        self.write_ledger(self.ENTRIES + [dict(retry, reviewer="codex:gpt-6-2-sol")])  # a select may carry its own reviewer
        self.assertIn("reviewer codex:gpt-6-2-sol; open", self.history(ref="PR-2")[1][0])

    def test_last_counts_pending_follow_ups_only_for_the_shown_refs(self):
        _, lines = self.history(last=1)  # PR-2 only; PR-9's follow-up is not shown
        self.assertEqual(lines[-1], "ok: 1 ref(s); 1 pending follow-up(s); 1 ledger entry has no ref (log with --ref to track them)")

    def test_ledger_refs_are_cleaned_when_read(self):
        self.write_ledger([{"event": "select", "ref": "/home/someone/work/PR-1", "provider": "p", "model": "m", "effort": "high"}])
        _, lines = self.history()
        self.assertTrue(lines[0].startswith("PR-1: p:m @ high"), lines)
        self.assertNotIn("/home", "\n".join(lines))

    def test_provisional_flag_help_says_when_to_use_it(self):
        sub = next(a for a in orch.build_parser()._actions if a.dest == "cmd").choices["log"]
        text = next(a.help for a in sub._actions if "--provisional" in a.option_strings)
        self.assertIn("below the required tier", text)

    def test_unknown_ref_is_an_error_with_an_action(self):
        rc, lines = self.history(ref="PR-404")
        self.assertEqual(rc, 1)
        self.assertEqual(lines[0], "error: no ledger entry or follow-up for ref PR-404")
        self.assertRegex(lines[-1], r"^error: 1 problem\(s\); action: ")

    def test_missing_ledger_and_assets_is_an_empty_ok(self):
        with tempfile.TemporaryDirectory() as tmp:
            rc, out = _run(orch.history_cmd, _hist(os.path.join(tmp, "none.jsonl"), assets=os.path.join(tmp, "none.yaml")))
        self.assertEqual((rc, out), (0, "ok: 0 ref(s); 0 pending follow-up(s)\n"))

    def test_compact_caps_the_list_and_full_shows_all(self):
        self.write_ledger([{"event": "select", "ref": "item-%02d" % i, "provider": "p", "model": "m", "effort": "high"} for i in range(25)])
        _, lines = self.history(full=False)
        self.assertEqual(len(lines), 12)  # 10 refs, the `… N more` line, the summary
        self.assertEqual(lines[10], "… 17 more (rerun with --full)")
        _, lines = self.history(full=True)
        self.assertEqual(len(lines), 28)  # 25 refs, the PR-2 and PR-9 follow-ups (no ledger entry), then the summary

    def test_ledger_privacy_paths_in_refs_are_already_stripped(self):
        self.write_ledger([{"event": "select", "ref": "PR-1", "provider": "p", "model": "m", "effort": "high"}])
        _, lines = self.history(ref="/home/someone/work/PR-1")
        self.assertTrue(lines[0].startswith("PR-1: "), lines)


class TestScopeCommand(unittest.TestCase):
    """`orch.py scope` compares the diff to the brief's budget and flags manifests and strays."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        _git(self.root, "init", "-q", "-b", "main")
        self.put("src/app.py", "print(1)\n")
        self.put(".gitignore", "ignored/\n")
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-q", "-m", "base")
        _git(self.root, "checkout", "-q", "-b", "feature")

    def put(self, rel, text):
        path = os.path.join(self.root, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)

    def test_compact_output_labels_each_flagged_file_and_caps_the_list(self):
        for rel in ("package.json", "x.orig", "src/ok.py", "other/a.py"):
            self.put(rel, "1\n")
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-q", "-m", "w")
        base = dict(repo=self.root, base="main", max_files=None, max_lines=None, expect=["src/**"], full=False)
        rc, out = _run(orch.scope_cmd, _Args(**base))
        lines = out.rstrip("\n").split("\n")
        self.assertEqual((rc, len(lines)), (0, 1), out)
        self.assertIn("other/a.py (outside)", lines[0])
        self.assertIn("package.json (manifest, outside)", lines[0])
        self.assertIn("x.orig (outside, stray)", lines[0])
        self.assertNotIn("src/ok.py", lines[0])
        self.assertNotIn("more (rerun", lines[0])
        for i in range(8):
            self.put("other/f%d.py" % i, "1\n")
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-q", "-m", "more")
        _, out = _run(orch.scope_cmd, _Args(**base))
        self.assertIn("\u2026 6 more (rerun with --full)", out)

    def test_clean_diff_within_budget_is_ok(self):
        self.put("src/app.py", "print(1)\nprint(2)\n")
        self.put("src/new.py", "a\nb\nc\n")
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-q", "-m", "work")
        rc, f, lines = _scope(self.root, max_files=3, max_lines=10, expect=["src/**"])
        self.assertEqual(rc, 0)
        self.assertEqual((f["files"], f["lines"]), ("2/3", "4/10"))
        self.assertEqual((f["manifests/lockfiles"], f["outside --expect"], f["stray"]), ("none", "none", "none"))
        self.assertEqual(lines[-1], "action: ok")

    def test_counts_committed_staged_unstaged_and_untracked_but_not_ignored(self):
        self.put("src/c.py", "1\n")
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-q", "-m", "w")
        self.put("src/s.py", "1\n2\n")
        _git(self.root, "add", "src/s.py")
        self.put("src/app.py", "print(1)\nprint(3)\n")
        self.put("src/u.py", "x\ny\nz")
        self.put("ignored/skip.py", "nope\n")
        _, f, _ = _scope(self.root)
        self.assertEqual((f["files"], f["lines"]), ("4", "7"))

    def test_manifests_and_lockfiles_are_listed_and_trimmed(self):
        for rel in ("package.json", "web/bun.lock", "bun.lockb", "requirements-dev.txt", "go.sum", "Gemfile.lock", "composer.json", "Cargo.toml"):
            self.put(rel, "{}\n")
        self.put("src/ok.py", "1\n")
        _, f, lines = _scope(self.root)
        self.assertEqual(
            f["manifests/lockfiles"],
            "Cargo.toml, Gemfile.lock, bun.lockb, composer.json, go.sum, package.json, requirements-dev.txt, web/bun.lock",
        )
        self.assertEqual(
            lines[-1],
            "action: trim: ask the implementer to justify or drop: Cargo.toml, Gemfile.lock, bun.lockb, composer.json, "
            "go.sum, package.json, requirements-dev.txt, web/bun.lock",
        )

    def test_files_outside_expect_globs_are_flagged(self):
        self.put("src/app.py", "print(2)\n")
        self.put("src/deep/x.py", "1\n")
        self.put("docs/readme.md", "1\n")
        self.put("top.py", "1\n")
        _, f, lines = _scope(self.root, expect=["src/*.py", "docs/"])
        self.assertEqual(f["outside --expect"], "src/deep/x.py, top.py")
        self.assertEqual(lines[-1], "action: trim: ask the implementer to justify or drop: src/deep/x.py, top.py")
        _, f, lines = _scope(self.root, expect=["src/**", "docs/**", "*.py"])
        self.assertEqual((f["outside --expect"], lines[-1]), ("none", "action: ok"))

    def test_stray_files_are_flagged(self):
        for rel in ("a.orig", "b.rej", "run.log", ".DS_Store", "c.tmp", "scratch/n.py", "pkg/tmp/m.py", "d.bak"):
            self.put(rel, "1\n")
        self.put("src/keep.py", "1\n")
        _, f, lines = _scope(self.root)
        self.assertEqual(f["stray"], ".DS_Store, a.orig, b.rej, c.tmp, d.bak, pkg/tmp/m.py, run.log, scratch/n.py")
        self.assertNotIn("keep.py", lines[-1])
        self.assertTrue(lines[-1].startswith("action: trim: ask the implementer to justify or drop: .DS_Store, a.orig"))

    def test_over_budget_names_the_largest_files(self):
        self.put("src/big.py", "x\n" * 50)
        self.put("src/mid.py", "x\n" * 5)
        self.put("src/small.py", "x\n")
        _, f, lines = _scope(self.root, max_files=2, max_lines=40)
        self.assertEqual((f["files"], f["lines"]), ("3/2", "56/40"))
        self.assertEqual(
            lines[-1],
            "action: trim: ask the implementer to justify or drop: src/big.py, src/mid.py, src/small.py; "
            "over budget: files 3>2, lines 56>40",
        )

    def test_binary_files_count_as_a_file_with_no_lines(self):
        with open(os.path.join(self.root, "img.png"), "wb") as fh:
            fh.write(b"\x89PNG\0\0data\n\n")
        _, f, _ = _scope(self.root)
        self.assertEqual((f["files"], f["lines"]), ("1", "0"))

    def test_pure_rename_is_one_file_with_no_lines(self):
        _git(self.root, "mv", "src/app.py", "src/main.py")
        _, f, lines = _scope(self.root, expect=["src/**"])
        self.assertEqual((f["files"], f["lines"], f["outside --expect"]), ("1", "0", "none"))

    def test_rename_with_an_edit_counts_only_the_edit(self):
        _git(self.root, "mv", "src/app.py", "src/main.py")
        self.put("src/main.py", "print(1)\nprint(2)\n")
        _, f, _ = _scope(self.root)
        self.assertEqual((f["files"], f["lines"]), ("1", "1"))

    def test_bare_expect_path_means_that_file_or_directory(self):
        self.put("src/deep/x.py", "1\n")
        self.put("README.md", "1\n")
        self.put("srcother/y.py", "1\n")
        _, f, _ = _scope(self.root, expect=["src", "README.md"])
        self.assertEqual(f["outside --expect"], "srcother/y.py")

    def test_missing_base_errors_with_an_action(self):
        rc, f, lines = _scope(self.root, base="origin/nope")
        self.assertEqual(rc, 1)
        self.assertIn("cannot find a merge-base with origin/nope", f["error"])
        self.assertEqual(lines[-1], "action: fix the --base or --repo argument and rerun scope")

    def test_not_a_repository_errors(self):
        with tempfile.TemporaryDirectory() as plain:
            rc, _, lines = _scope(plain)
        self.assertEqual(rc, 1)
        self.assertEqual(lines, ["error: not a git repository", "action: run scope inside the target repo"])


def _run_orch(fn, args):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = fn(args)
    return rc, buf.getvalue()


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

    def test_check_rejects_removed_compat_key(self):
        self.write_assets("version: 1\ncompat:\n  legacy_orchestration_policy: true\n")
        rc, out = _run_orch(
            orch.check,
            _Args(assets=self.assets, catalog=CATALOG_PATH, now="2026-11-20T21:00:00Z", lockfile="", available=None, full=True),
        )
        self.assertEqual(rc, 1)
        self.assertIn("error: assets compat: removed in 0.14.0", out)
        self.assertIn("delete the key", out)


class TestSelectIdFormats(unittest.TestCase):
    """select accepts the ids discovery and its own output use, and rejects malformed --available before ranking."""

    AVAIL = "codex:gpt-6.2-sol,claudeAgent:claude-opus-5-5,claudeAgent:claude-sonnet-5-5,claudeAgent:claude-fable-5-2"

    def setUp(self):
        self.catalog = orch.load_file(CATALOG_PATH)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.assets = os.path.join(self.tmp.name, "assets.yaml")
        with open(self.assets, "w", encoding="utf-8") as fh:
            fh.write("providers:\n  - id: codex\n    status: exhausted\n    exhausted_until: 2026-11-24T10:00:00Z\n")

    def select(self, available, implementer=None, catalog=None, complexity="standard", ui=False, prefer_family=None):
        args = _Args(complexity=complexity, risk="medium", available=available, implementer=implementer, assets=self.assets,
                     now="2026-11-23T14:00:00Z", catalog=catalog, ui=ui, prefer_family=prefer_family, fallback=None, below_tier=None,
                     ref=None, fail_on_low=False, full=False)
        return _run_orch(orch.select, args)

    def test_resolve_implementer_forms(self):
        for given in ("gpt-6.2-sol", "gpt-6-2-sol", "codex:gpt-6.2-sol", "codex/gpt-6-2-sol @ medium", "GPT-6.2 Sol",
                      "gpt-6-2-sol@medium", "codex:gpt-6.2-sol@xhigh"):
            m = orch.resolve_implementer(self.catalog, given)
            self.assertIsNotNone(m, given)
            self.assertEqual(m["id"], "gpt-6-2-sol", given)
        self.assertIsNone(orch.resolve_implementer(self.catalog, "no-such-model"))
        for given in ("codex_provider_b/openai-apikey/gpt-6-luna", "codex_provider_b:openai-apikey/gpt-6-luna"):
            self.assertEqual(orch.resolve_implementer(self.catalog, given)["id"], "gpt-6-luna", given)
        self.assertEqual(orch.resolve_implementer(self.catalog, "antigravity:Orchestrator (Neon) @ high")["id"], "gemini-pro-orchestrator-neon")

    def test_provider_prefixed_implementer_picks_non_emergency_reviewer(self):
        rc, out = self.select(self.AVAIL, implementer="codex:gpt-6.2-sol")
        self.assertEqual(rc, 0, out)
        last = out.strip().splitlines()[-1]
        self.assertEqual(last, "action: dispatch reviewer claudeAgent/claude-sonnet-5-5 @ high (service_tier=default) now")
        self.assertNotIn("fable", last)

    def test_select_dispatches_the_raw_offer_for_each_catalog_spelling(self):
        _write(self.assets, "providers: [{id: pool-a}]\n")
        catalog = os.path.join(self.tmp.name, "catalog.yaml")
        with open(CATALOG_PATH, encoding="utf-8") as source:
            _write(catalog, source.read().replace("name: GPT-6.2 Sol\n", "name: GPT-6.2 Sol\n    aliases: [sample-model]\n"))
        for raw in ("gpt-6-2-sol", "GPT-6.2 Sol", "sample-model", "vendor/gpt-6-2-sol", "vendor/GPT-6.2 Sol",
                    "vendor:gpt-6-2-sol"):
            with self.subTest(raw=raw):
                rc, out = self.select(f"pool-a:{raw}", catalog=catalog)
                self.assertEqual(rc, 0, out)
                separator = ":" if ":" in raw else "/"
                self.assertIn(f"action: dispatch pool-a{separator}{raw} @ ", out)

    def test_ambiguous_model_alias_stays_unresolved_at_each_suffix(self):
        for m in self.catalog["models"]:
            if m["id"] in ("gpt-6-2-sol", "gemini-4-neon"):
                m["aliases"] = ["shared-model"]
        now = orch.get_now("2026-11-23T14:00:00Z")
        for raw in ("shared-model", "vendor/shared-model"):
            with self.subTest(raw=raw):
                pair = f"pool-a:{raw}"
                self.assertIsNone(orch.resolve_implementer(self.catalog, raw))
                rows, notes, _ = orch.candidates(self.catalog, {}, [pair], 40, orch.FLOORS, now)
                self.assertEqual(rows, [])
                self.assertEqual(notes, [f"{pair}: ambiguous catalog model; use an unambiguous catalog id or alias"])
        self.assertEqual(orch.resolve_implementer(self.catalog, "gpt-6-2-sol")["id"], "gpt-6-2-sol")

    def test_catalog_prefers_the_exact_qualified_id_to_its_suffix(self):
        base = next(m for m in self.catalog["models"] if m["id"] == "gpt-6-2-sol")
        self.catalog["models"].append({**base, "id": "vendor/gpt-6-2-sol", "family": "example", "name": "Vendor model"})
        rc = orch.resolve_implementer(self.catalog, "pool-a:vendor/gpt-6-2-sol")
        self.assertEqual(rc["family"], "example")

    def test_ledger_preserves_vendor_routes_and_resolves_effective_identity(self):
        requested = "pool-a:vendor-a/gpt-6-2-sol@low"
        effective = "pool-a:vendor-b/gpt-6-2-sol@low"
        for route in (requested, effective):
            canon = orch._canon_pme(route, self.catalog)
            self.assertEqual(canon, route)
            provider, model = orch._review_effective({"select": {"effective": canon}}, self.catalog)
            self.assertEqual((provider, model["id"]), ("pool-a", "gpt-6-2-sol"))

    def test_shared_effective_model_keeps_each_offer_and_uses_its_own_eligibility(self):
        first, second = "pool-a:vendor/gpt-6-2-sol", "pool-b:GPT-6.2 Sol"
        pools = [{"id": "pool-a", "policy": "spend-first"}, {"id": "pool-b"}]
        now = orch.get_now("2026-11-23T14:00:00Z")
        assets = {"providers": pools}
        rows, _, _ = orch.candidates(self.catalog, assets, [first, second], 40, orch.FLOORS, now)
        self.assertEqual([(r["pair"], r["provider"], r["model"]["id"]) for r in rows],
                         [(first, "pool-a", "gpt-6-2-sol"), (second, "pool-b", "gpt-6-2-sol")])
        future = "2026-11-23T15:00:00+00:00"
        pools[0]["groups"] = [{"name": "Example", "models": ["gpt-6-2-sol"], "window": "5h",
                               "status": "exhausted", "resets_at": future}]
        rows, _, _ = orch.candidates(self.catalog, assets, [first, second], 40, orch.FLOORS, now)
        self.assertEqual([r["pair"] for r in rows], [second])
        self.assertEqual(orch.find_usable_in_available(self.catalog, assets, now, "openai", [first, second]), ["pool-b"])
        self.assertEqual(orch.classify_unmet_preference(self.catalog, assets, [first], "openai", 40, now),
                         ("exhausted", future))
        self.assertEqual(orch.earliest_exhausted_tier_reset(self.catalog, assets, [first, second], 40, now),
                         (True, orch.get_now(future)))
        pools[0].update(pay_per_use=True, groups=[])
        rows, _, _ = orch.candidates(self.catalog, assets, [first, second], 40, orch.FLOORS, now)
        self.assertEqual([r["pair"] for r in rows], [second])

    def test_plain_route_breaks_rank_ties_only_within_the_same_pool(self):
        _write(self.assets, "providers: [{id: pool-a}, {id: pool-b}]\n")
        plain = "pool-a:gpt-6-2-sol"
        qualified = "pool-a:vendor/gpt-6-2-sol"
        other_pool = "pool-b:vendor/gpt-6-2-sol"
        cases = (
            ([qualified, plain], "pool-a/gpt-6-2-sol"),
            ([plain, qualified], "pool-a/gpt-6-2-sol"),
            ([qualified, other_pool, plain], "pool-a/gpt-6-2-sol"),
            ([other_pool, qualified, plain], "pool-b/vendor/gpt-6-2-sol"),
        )
        for offers, dispatch in cases:
            with self.subTest(offers=offers):
                rc, out = self.select(",".join(offers))
                self.assertEqual(rc, 0, out)
                self.assertIn(f"action: dispatch {dispatch} @ ", out)

    def test_quota_health_ranks_before_the_route_tie_breaker(self):
        _write(self.assets, """providers:
  - id: pool-a
    groups:
      - name: Alternate
        models: [vendor/gpt-6-2-sol]
        status: ok
      - name: Primary
        models: [gpt-6-2-sol]
        status: low
""")
        rc, out = self.select("pool-a:gpt-6-2-sol,pool-a:vendor/gpt-6-2-sol", complexity="hard")
        self.assertEqual(rc, 0, out)
        self.assertIn("action: dispatch pool-a/vendor/gpt-6-2-sol @ ", out)

    def test_suffix_only_offer_requires_pool_configuration(self):
        pools = "providers:\n  - id: pool-a\n    policy: preserve\n"
        _write(self.assets, pools)
        reserve, unknown = "pool-a:gpt-6-2-sol", "pool-b:vendor/gpt-6-2-sol"
        for offers in ([unknown, reserve], [reserve, unknown]):
            with self.subTest(offers=offers):
                rc, out = self.select(",".join(offers))
                self.assertEqual(rc, 0, out)
                self.assertIn("action: dispatch pool-a/gpt-6-2-sol @ ", out)
                self.assertIn("declare the provider in assets.yaml", out)
        rc, out = self.select(unknown)
        self.assertEqual(rc, 2, out)
        self.assertNotIn("action: dispatch", out)
        assets, now = orch.load_file(self.assets), orch.get_now("2026-11-23T14:00:00Z")
        self.assertEqual(orch.find_usable_in_available(self.catalog, assets, now, "openai", [unknown]), [])
        rc, out = self.select(unknown + ",pool-b:gpt-6-2-sol")
        self.assertEqual(rc, 0, out)
        self.assertIn("action: dispatch pool-b/gpt-6-2-sol @ ", out)
        _write(self.assets, pools + "  - id: pool-b\n    policy: spend-first\n")
        rc, out = self.select(f"{reserve},{unknown}")
        self.assertEqual(rc, 0, out)
        self.assertIn("action: dispatch pool-b/vendor/gpt-6-2-sol @ ", out)

    def test_configured_implementer_family_ranks_before_spend_policy_except_ui(self):
        good = "pool-a:gpt-6-2-sol,pool-b:claude-opus-5-5"
        below = "pool-a:gpt-6-luna,pool-b:claude-opus-5-5"
        pools = "providers:\n  - id: pool-a\n  - id: pool-b\n    policy: spend-first\n"
        _write(self.assets, pools)
        rc, out = self.select(good)
        self.assertEqual(rc, 0, out)
        self.assertIn("action: dispatch pool-b/", out)

        pref = "preferences: {implementer_family: openai, ui_fallback: ask}\n"
        _write(self.assets, pref + pools)
        for available, options, winner in (
            (good, {}, "pool-a"),
            (good, {"ui": True}, "pool-b"),
            ("pool-a:gpt-6-2-sol,pool-b:gemini-4-neon", {"ui": True}, "pool-b"),
            (good, {"prefer_family": "anthropic"}, "pool-b"),
            (below, {}, "pool-b"),
        ):
            with self.subTest(available=available, options=options):
                rc, out = self.select(available, **options)
                self.assertEqual(rc, 0, out)
                self.assertIn(f"action: dispatch {winner}/", out)
        _write(self.assets, pref + pools.replace("  - id: pool-a\n", "  - id: pool-a\n    status: exhausted\n"))
        rc, out = self.select(good)
        self.assertEqual(rc, 0, out)
        self.assertIn("action: dispatch pool-b/", out)
        self.assertNotIn("provisional", out)

    def test_implementer_family_does_not_override_reviewer_independence(self):
        _write(self.assets, "preferences: {implementer_family: openai}\nproviders: []\n")
        rc, out = self.select("pool-a:gpt-6-2-sol,pool-b:claude-opus-5-5", implementer="gpt-6-2-sol")
        self.assertEqual(rc, 0, out)
        self.assertIn("action: dispatch reviewer pool-b/", out)

    def test_check_validates_the_configured_implementer_family(self):
        args = _Args(assets=self.assets, catalog=CATALOG_PATH, now="2026-11-23T14:00:00Z", lockfile="", full=False)
        for value, expected in (("null", 0), ("OpenAI", 0), ("absent-family", 1), ("true", 1)):
            with self.subTest(value=value):
                _write(self.assets, f"preferences: {{implementer_family: {value}}}\nproviders: []\n")
                rc, out = _run_orch(orch.check, args)
                self.assertEqual(rc, expected, out)
                if expected:
                    self.assertIn("preferences.implementer_family", out)

    def test_bad_available_entries(self):
        good = ["codex:gpt-6.2-sol", "codex: gpt-6.2-sol", "claudeAgent_secondary_01:claude-sonnet-5-5",
                "codex_provider_b:openai-apikey/gpt-6-luna", "ollama:llama3:8b", "antigravity:Orchestrator (Neon)"]
        bad = ["claude-sonnet-5-5", "a:b c:d", ":x", "p:", "claudeAgent:claude-opus-5-5 claude-sonnet-5-5",
               "claudeAgent:claude-opus-5-5;codex:gpt-6.2-sol", "claudeAgent:claude-opus-5-5\ncodex:gpt-6.2-sol",
               "pool-a :vendor/gpt-6-2-sol"]
        self.assertEqual(orch.bad_available_entries(good + bad, self.catalog), bad)

    def test_check_flags_the_same_entries_as_select(self):
        notes = orch.check_available_notes(self.catalog, self.assets, None, "claudeAgent:claude-sonnet-5-5 claudeAgent:claude-opus-5-5")
        self.assertIn("--available entry is not provider:model; ignored", [n[0] for n in notes])

    def test_newline_entry_stays_on_one_line(self):
        rc, out = self.select("claudeAgent:claude-opus-5-5\ncodex:gpt-6.2-sol", implementer="gpt-6.2-sol")
        self.assertEqual(rc, 1, out)
        self.assertEqual(len(out.strip().splitlines()), 2, out)

    def test_malformed_available_errors_before_ranking(self):
        for avail in ("claude-sonnet-5-5,claudeAgent:claude-opus-5-5", "claudeAgent:claude-sonnet-5-5 claudeAgent:claude-opus-5-5"):
            rc, out = self.select(avail, implementer="gpt-6.2-sol")
            self.assertEqual(rc, 1, out)
            self.assertNotIn("research", out)
            self.assertTrue(out.strip().splitlines()[-1].startswith("action: fix --available"), out)


class TestClassifyAndOrchestratorRole(unittest.TestCase):
    """`orch.py classify`, `select --role orchestrator`, `preferences.orchestrator`, `coordinator`, and ledger extensions."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.assets = os.path.join(self.tmp.name, "assets.yaml")
        _write(
            self.assets,
            "version: 1\nproviders:\n"
            "  - id: antigravity\n    policy: normal\n    status: ok\n"
            "  - id: claudeAgent\n    policy: normal\n    status: ok\n"
            "  - id: codex\n    policy: normal\n    status: ok\n",
        )

    def _classify(self, size, uncertainty, deps, consequences, verification, coordination, assets=None, full=False):
        return _run(
            orch.classify_cmd,
            _Args(
                size=size,
                uncertainty=uncertainty,
                deps=deps,
                consequences=consequences,
                verification=verification,
                coordination=coordination,
                assets=assets or self.assets,
                full=full,
            ),
        )

    def _orch_sel(self, available, coordination=2, assets=None, full=False, **kw):
        kw.setdefault("complexity", None)
        kw.setdefault("risk", None)
        return _run(
            orch.select,
            _sel(
                assets or self.assets,
                available,
                role="orchestrator",
                coordination=coordination,
                full=full,
                **kw,
            ),
        )

    def test_explicit_ladder_matches_an_offer_in_its_own_pool(self):
        _write(self.assets, "preferences: {orchestrator: {ladder: [pool-a:gpt-6-2-sol@medium]}}\nproviders: [{id: pool-a}]\n")
        rc, out = self._orch_sel("pool-b:gpt-6-2-sol,pool-a:vendor/gpt-6-2-sol")
        self.assertEqual(rc, 0, out)
        self.assertIn("ladder: pool-a/vendor/gpt-6-2-sol @ medium", out)
        rc, out = self._orch_sel("pool-a:vendor/gpt-6-2-sol,pool-a:alternate/gpt-6-2-sol")
        self.assertEqual(rc, 0, out)
        self.assertIn("configured rung is ambiguous", out)

    def test_classify_exact_output_and_bands(self):
        rc, out = self._classify(2, 1, 2, 1, 1, 2)
        self.assertEqual(rc, 0, out)
        self.assertEqual(
            out.splitlines(),
            [
                "complexity: hard (size 2 + uncertainty 1 + deps 2 + verification 1 = 6)",
                "risk: medium (consequences 1)",
                "orchestrator: T3 (coordination 2)",
                "rubric: size=2,uncertainty=1,deps=2,consequences=1,verification=1,coordination=2",
                "action: select --complexity hard --risk medium for workers and select --role orchestrator --coordination 2 for the orchestrator; pass --rubric <rubric> to log",
            ],
        )
        bands = [
            ((0, 0, 0, 0, 0, 0), "complexity: trivial", "risk: low", "orchestrator: T1"),
            ((0, 1, 0, 0, 0, 0), "complexity: trivial", "risk: low", "orchestrator: T1"),
            ((1, 1, 0, 1, 0, 1), "complexity: standard", "risk: medium", "orchestrator: T2"),
            ((1, 1, 1, 1, 0, 1), "complexity: standard", "risk: medium", "orchestrator: T2"),
            ((1, 1, 1, 2, 1, 2), "complexity: hard", "risk: high", "orchestrator: T3"),
            ((2, 2, 2, 2, 1, 2), "complexity: frontier", "risk: high", "orchestrator: T3"),
            ((2, 2, 2, 2, 2, 2), "complexity: frontier", "risk: high", "orchestrator: T3"),
        ]
        for vals, c_exp, r_exp, o_exp in bands:
            rc2, out2 = self._classify(*vals)
            self.assertEqual(rc2, 0, out2)
            self.assertIn(c_exp, out2)
            self.assertIn(r_exp, out2)
            self.assertIn(o_exp, out2)

    def test_classify_custom_tiers_and_yaml_subset_nested_orchestrator(self):
        ap = os.path.join(self.tmp.name, "custom-orch.yaml")
        _write(
            ap,
            "version: 1\n"
            "preferences:\n"
            "  orchestrator:\n"
            "    tiers: {0: T2, 1: T3, 2: T4}\n"
            "    max_effort: high\n"
            "    defaults: {codex: medium, claude: high}\n"
            "    ladder: [codex:gpt-6-2-sol@medium, claude:claude-opus-5-5@high]\n"
            "    max_escalations: 2\n"
            "providers: []\n",
        )
        loaded = orch.load_file(ap)
        op = loaded["preferences"]["orchestrator"]
        self.assertEqual(op["tiers"], {"0": "T2", "1": "T3", "2": "T4"})
        self.assertEqual(op["defaults"], {"codex": "medium", "claude": "high"})
        self.assertEqual(op["ladder"], ["codex:gpt-6-2-sol@medium", "claude:claude-opus-5-5@high"])
        self.assertEqual(op["max_escalations"], 2)
        rc, out = self._classify(0, 0, 0, 0, 0, 0, assets=ap)
        self.assertEqual(rc, 0, out)
        self.assertIn("orchestrator: T2 (coordination 0)", out)

    def test_select_role_validation_errors(self):
        avail = "codex:gpt-6-2-sol"
        rc1, out1 = _run(orch.select, _sel(self.assets, avail, complexity=None, risk="low", full=False))
        self.assertEqual(rc1, 1, out1)
        self.assertTrue(out1.strip().splitlines()[-1].startswith("action: fill --complexity and --risk from classify"), out1)

        rc2, out2 = self._orch_sel(avail, coordination=None)
        self.assertEqual(rc2, 1, out2)
        self.assertIn("--coordination", out2)

        rc3, out3 = self._orch_sel(avail, coordination=1, implementer="gpt-6-2-sol")
        self.assertEqual(rc3, 1, out3)
        self.assertIn("--implementer", out3)

    def test_select_orchestrator_ladder_coordinator_exclusion_and_provider_switch(self):
        avail = (
            "antigravity:gemini-4-argon,antigravity:gemini-4-neon,"
            "antigravity:gemini-pro-orchestrator-neon,antigravity:gemini-pro-orchestrator-g1-pro,"
            "claudeAgent:claude-opus-5-5"
        )
        rc, out = self._orch_sel(avail, coordination=2, full=False)
        self.assertEqual(rc, 0, out)
        lines = out.strip().splitlines()
        self.assertEqual(lines[0], "orchestrator tier T3 (>= 50; coordination 2)")
        self.assertEqual(  # Argon (confidence low) ranks after Neon on T3+ work and scores below the ladder top
            lines[1],
            "ladder: antigravity/gemini-4-neon @ medium -> antigravity/gemini-4-neon @ high",
        )
        self.assertEqual(
            lines[2],
            "provider switch (phase boundary, ask the user first): claudeAgent/claude-opus-5-5 @ high",
        )
        self.assertIn("note: coordinator mode excluded: adds a second coordinator under yours:", out)
        self.assertIn("antigravity:gemini-pro-orchestrator-neon", out)
        self.assertIn("antigravity:gemini-pro-orchestrator-g1-pro", out)
        self.assertEqual(
            lines[-1],
            "action: launch the orchestrator on antigravity/gemini-4-neon @ medium (service_tier=default); "
            "climb the ladder only on an escalation trigger (references/escalation.md); "
            "ask the user before the provider switch; log it with --role orchestrator --rubric <rubric>",
        )

    def test_select_orchestrator_defaults_max_effort_cap_and_max_escalations(self):
        ap = os.path.join(self.tmp.name, "prefs.yaml")
        _write(
            ap,
            "version: 1\n"
            "preferences:\n"
            "  orchestrator:\n"
            "    max_effort: xhigh\n"
            "    defaults: {codex: high}\n"
            "    max_escalations: 1\n"
            "providers:\n"
            "  - id: codex\n    policy: normal\n    status: ok\n",
        )
        rc, out = self._orch_sel("codex:gpt-6-2-sol", coordination=1, assets=ap, full=False)
        self.assertEqual(rc, 0, out)
        # defaults raises start rung from low (40.55) to high (54.89), and max_effort xhigh is capped to high with a note
        self.assertIn("ladder: codex/gpt-6-2-sol @ high", out)
        self.assertNotIn("@ xhigh", out)
        self.assertIn("max_effort", out)
        self.assertNotIn("provider switch", out)

        # max_escalations: 1 caps same-provider ladder to 2 rungs (1 + 1); T2, where the cheaper Argon starts
        rc2, out2 = self._orch_sel(
            "antigravity:gemini-4-argon,antigravity:gemini-4-neon", coordination=1, assets=ap, full=False
        )
        self.assertEqual(rc2, 0, out2)
        self.assertIn(
            "ladder: antigravity/gemini-4-argon @ high -> antigravity/gemini-4-neon @ medium",
            out2,
        )
        self.assertNotIn("gemini-4-neon @ high", out2)

    def test_select_orchestrator_explicit_ladder_filters_and_falls_back_to_auto(self):
        ap = os.path.join(self.tmp.name, "explicit.yaml")
        _write(
            ap,
            "version: 1\n"
            "preferences:\n"
            "  orchestrator:\n"
            "    ladder: [codex:gpt-6-2-sol@low, codex:gpt-6-2-sol@medium, codex:gpt-6-2-sol@high, antigravity:gemini-4-neon@high, missing:m@high]\n"
            "providers:\n"
            "  - id: codex\n    status: ok\n"
            "  - id: antigravity\n    status: ok\n",
        )
        # At coordination 2 (T3 >= 50), sol@low (40.55) is below floor, missing:m@high is not in --available
        rc, out = self._orch_sel("codex:gpt-6-2-sol,antigravity:gemini-4-neon", coordination=2, assets=ap, full=False)
        self.assertEqual(rc, 0, out)
        self.assertIn("ladder: codex/gpt-6-2-sol @ medium -> codex/gpt-6-2-sol @ high", out)
        self.assertIn("provider switch (phase boundary, ask the user first): antigravity/gemini-4-neon @ high", out)
        self.assertIn("note:", out)

        # If no explicit ladder entries survive, fall back to auto with a note
        rc2, out2 = self._orch_sel("claudeAgent:claude-opus-5-5", coordination=2, assets=ap, full=False)
        self.assertEqual(rc2, 0, out2)
        self.assertIn("ladder: claudeAgent/claude-opus-5-5 @ high", out2)
        self.assertIn("auto", out2)

    def test_select_orchestrator_no_candidate_stops_without_staging(self):
        ap = os.path.join(self.tmp.name, "exh.yaml")
        _write(
            ap,
            "version: 1\n"
            "providers:\n"
            "  - id: claude\n    status: exhausted\n    exhausted_until: 2026-11-23T08:00:00+00:00\n"
            "  - id: codex\n    status: ok\n",
        )
        # T3 (>=50): claude opus is exhausted, codex gpt-6-luna is below tier -> NO staging, exit 4 hold
        rc, out = self._orch_sel("claude:claude-opus-5-5,codex:gpt-6-luna", coordination=2, assets=ap, ref="orch-1", full=False)
        self.assertEqual(rc, 4, out)
        self.assertNotIn("stage:", out)
        self.assertIn("action: hold until 2026-11-23T08:02:00+00:00", out)
        self.assertIn("followup recorded: [resume] orch-1", out)

        # Gated (emergency only) -> exit 3
        rc3, out3 = self._orch_sel("codex:gpt-6-2-astra", coordination=2, assets=ap, full=False)
        self.assertEqual(rc3, 3, out3)

        # Only below-tier, no exhausted tier-meeting -> exit 2
        rc2, out2 = self._orch_sel("codex:gpt-6-luna", coordination=2, assets=ap, full=False)
        self.assertEqual(rc2, 2, out2)
        self.assertIn("action: no tier match:", out2)

    def test_local_catalog_carries_over_coordinator_flag(self):
        local_cat = os.path.join(self.tmp.name, "catalog.local.yaml")
        _write(
            local_cat,
            "models:\n"
            "  - id: gemini-pro-orchestrator-neon\n"
            "    name: Orchestrator (Neon)\n"
            "    family: google\n"
            "    cost: cheap\n"
            "    rating: estimated\n"
            "    scores: {high: 62}\n"
            "  - id: gemini-pro-orchestrator-g1-pro\n"
            "    name: Orchestrator (Argon)\n"
            "    family: google\n"
            "    cost: cheap\n"
            "    rating: estimated\n"
            "    coordinator: false\n"
            "    scores: {high: 52}\n",
        )
        merged = orch.load_catalog_with_local(CATALOG_PATH, self.assets)
        by_id = {m["id"]: m for m in merged["models"]}
        self.assertTrue(by_id["gemini-pro-orchestrator-neon"].get("coordinator"))
        self.assertFalse(by_id["gemini-pro-orchestrator-g1-pro"].get("coordinator"))

        rc, out = self._orch_sel(
            "antigravity:gemini-pro-orchestrator-neon,antigravity:gemini-pro-orchestrator-g1-pro",
            coordination=2,
            full=False,
        )
        self.assertEqual(rc, 0, out)
        self.assertIn("ladder: antigravity/gemini-pro-orchestrator-g1-pro @ high", out)
        self.assertIn("coordinator mode excluded: adds a second coordinator under yours", out)

    def test_check_validates_orchestrator_prefs_and_catalog_coordinator(self):
        good = os.path.join(self.tmp.name, "good-orch.yaml")
        _write(
            good,
            "version: 1\n"
            "preferences:\n"
            "  orchestrator:\n"
            "    tiers: {0: T1, 1: T2, 2: T3}\n"
            "    max_effort: high\n"
            "    defaults: {codex: medium, claude: high}\n"
            "    ladder: auto\n"
            "    max_escalations: 2\n"
            "providers: []\n",
        )
        rc, out = _run(orch.check, _Args(assets=good, catalog=CATALOG_PATH, now="2026-11-20T21:00:00Z", lockfile=""))
        self.assertEqual(rc, 0, out)

        bad = os.path.join(self.tmp.name, "bad-orch.yaml")
        _write(
            bad,
            "version: 1\n"
            "preferences:\n"
            "  orchestrator:\n"
            "    tiers: {3: T9}\n"
            "    max_effort: xhigh\n"
            "    defaults: {codex: xhigh}\n"
            "    ladder: [bad-entry]\n"
            "    max_escalations: 5\n"
            "providers: []\n",
        )
        rc2, out2 = _run(orch.check, _Args(assets=bad, catalog=CATALOG_PATH, now="2026-11-20T21:00:00Z", lockfile=""))
        self.assertEqual(rc2, 1, out2)
        for token in ("tiers", "max_effort", "defaults", "ladder", "max_escalations"):
            self.assertIn(token, out2)

        bad_cat = os.path.join(self.tmp.name, "bad-cat.yaml")
        _write(
            bad_cat,
            "version: 1\nmodels:\n  - id: m1\n    name: M1\n    family: f\n    cost: normal\n    rating: unrated\n    coordinator: nope\n",
        )
        rc3, out3 = _run(orch.check, _Args(assets=good, catalog=bad_cat, now="2026-11-20T21:00:00Z", lockfile=""))
        self.assertEqual(rc3, 1, out3)
        self.assertIn("coordinator", out3)

    def test_log_role_rubric_requested_effective_mismatch_and_history(self):
        ledger = os.path.join(self.tmp.name, "ledger.jsonl")
        base_log = dict(
            assets=self.assets,
            ledger=ledger,
            now="2026-11-20T21:00:00Z",
            event="select",
            complexity="hard",
            risk="medium",
            ui=False,
            surface="conversation",
            provider="antigravity",
            model="gemini-4-neon",
            effort="high",
            reviewer=None,
            outcome=None,
            findings=None,
            repo="demo",
            provisional=False,
            ref="ORCH-1",
            failure_class=None,
        )
        rc, out = _run(
            orch.log_cmd,
            _Args(
                **base_log,
                role="orchestrator",
                rubric="size=2,uncertainty=1,deps=2,consequences=1,verification=1,coordination=2",
                requested="antigravity:gemini-4-argon@high",
                effective="antigravity:gemini-4-neon@high",
            ),
        )
        self.assertEqual(rc, 0, out)
        lines = out.strip().splitlines()
        self.assertEqual(
            lines[0],
            "warning: effective antigravity:gemini-4-neon@high differs from requested antigravity:gemini-4-argon@high; check the thread settings",
        )
        self.assertTrue(lines[1].startswith("logged select"), out)

        with open(ledger, encoding="utf-8") as fh:
            row = json.loads(fh.read().strip())
        self.assertEqual(row["role"], "orchestrator")
        self.assertEqual(
            row["rubric"],
            {"size": 2, "uncertainty": 1, "deps": 2, "consequences": 1, "verification": 1, "coordination": 2},
        )
        self.assertEqual(row["requested"], "antigravity:gemini-4-argon@high")
        self.assertEqual(row["effective"], "antigravity:gemini-4-neon@high")
        self.assertTrue(row["mismatch"])

        rc_h, out_h = _run(orch.history_cmd, _hist(ledger, assets=self.assets))
        self.assertEqual(rc_h, 0, out_h)
        self.assertIn("role orchestrator", out_h)
        self.assertIn("effective differs", out_h)

        # Implementer role with matching requested/effective omits role label and mismatch
        rc_ok, out_ok = _run(
            orch.log_cmd,
            _Args(
                **{**base_log, "ref": "IMPL-1"},
                role="implementer",
                rubric=None,
                requested="antigravity:gemini-4-neon@high",
                effective="antigravity:gemini-4-neon@high",
            ),
        )
        self.assertEqual(rc_ok, 0, out_ok)
        self.assertNotIn("warning:", out_ok)
        rc_h2, out_h2 = _run(orch.history_cmd, _hist(ledger, assets=self.assets, ref="IMPL-1"))
        self.assertEqual(rc_h2, 0, out_h2)
        self.assertNotIn("role implementer", out_h2)
        self.assertNotIn("effective differs", out_h2)

        # Validation failures
        for bad_kw in (
            {"rubric": "size=2,uncertainty=1"},
            {"rubric": "size=3,uncertainty=1,deps=2,consequences=1,verification=1,coordination=2"},
            {"requested": "no-provider@high"},
            {"effective": "codex:gpt-6-2-sol"},
        ):
            rc_b, _ = _run(orch.log_cmd, _Args(**{**base_log, "role": None, "rubric": None, "requested": None, "effective": None, **bad_kw}))
            self.assertEqual(rc_b, 1, bad_kw)

    def test_non_string_tier_value_does_not_crash(self):
        ap = os.path.join(self.tmp.name, "list-tier.yaml")
        _write(ap, "version: 1\npreferences:\n  orchestrator:\n    tiers: {2: [T3]}\nproviders:\n  - id: codex\n    status: ok\n")
        rc_c, out_c = self._classify(2, 1, 2, 1, 1, 2, assets=ap)
        self.assertEqual(rc_c, 0, out_c)
        self.assertIn("orchestrator: T3 (coordination 2)", out_c)
        rc_s, out_s = self._orch_sel("codex:gpt-6-2-sol", coordination=2, assets=ap)
        self.assertEqual(rc_s, 0, out_s)
        rc_k, out_k = _run(orch.check, _Args(assets=ap, catalog=CATALOG_PATH, now="2026-11-20T21:00:00Z", lockfile=""))
        self.assertEqual(rc_k, 1, out_k)
        self.assertIn("tiers[2]", out_k)

    def test_provider_switch_picks_escalation_or_notes_non_escalation(self):
        # Branch 2 (no other provider exceeds ladder top 54.89): picks opus@high (51.84), not sonnet@high (41.52), and notes non-escalation
        ap = os.path.join(self.tmp.name, "sw.yaml")
        _write(ap, "version: 1\nproviders:\n  - id: codex\n    policy: spend-first\n    status: ok\n  - id: claude\n    policy: normal\n    status: ok\n  - id: antigravity\n    policy: normal\n    status: ok\n")
        rc1, out1 = self._orch_sel("codex:gpt-6-2-sol,claude:claude-sonnet-5-5,claude:claude-opus-5-5", coordination=1, assets=ap)
        self.assertEqual(rc1, 0, out1)
        self.assertIn("provider switch (phase boundary, ask the user first): claude/claude-opus-5-5 @ high", out1)
        self.assertIn("provider switch is not an escalation (score 51.84 <= ladder top 54.89)", out1)

        # Branch 1 (other provider exceeds ladder top 54.89): picks lowest such effort (gemini-4-neon @ medium = 55), no non-escalation note
        rc2, out2 = self._orch_sel("codex:gpt-6-2-sol,antigravity:gemini-4-argon,antigravity:gemini-4-neon", coordination=1, assets=ap)
        self.assertEqual(rc2, 0, out2)
        self.assertIn("provider switch (phase boundary, ask the user first): antigravity/gemini-4-neon @ medium", out2)
        self.assertNotIn("not an escalation", out2)

    def test_explicit_ladder_respects_max_escalations(self):
        ap = os.path.join(self.tmp.name, "exp-cap.yaml")
        _write(
            ap,
            "version: 1\npreferences:\n  orchestrator:\n    max_escalations: 1\n"
            "    ladder: [codex:gpt-6-2-sol@low, codex:gpt-6-2-sol@medium, codex:gpt-6-2-sol@high]\n"
            "providers:\n  - id: codex\n    status: ok\n",
        )
        rc, out = self._orch_sel("codex:gpt-6-2-sol", coordination=1, assets=ap)
        self.assertEqual(rc, 0, out)
        self.assertIn("ladder: codex/gpt-6-2-sol @ low -> codex/gpt-6-2-sol @ medium\n", out)
        self.assertNotIn("@ high", out)

    def test_orchestrator_hold_records_provider_scoped_needs_not_spurious_due(self):
        ap = os.path.join(self.tmp.name, "hold-t4.yaml")
        _write(
            ap,
            "version: 1\npreferences:\n  orchestrator:\n    tiers: {2: T4}\nproviders:\n"
            "  - id: antigravity\n    status: exhausted\n    exhausted_until: 2026-11-23T08:00:00+00:00\n"
            "  - id: claude\n    status: ok\n",
        )
        avail = "antigravity:gemini-4-neon,claude:claude-opus-5-5"
        rc, out = self._orch_sel(avail, coordination=2, assets=ap, ref="orch-t4")
        self.assertEqual(rc, 4, out)
        self.assertIn("needs provider:antigravity/gemini-4-neon", out)
        rc_f, out_f = _run(orch.followups_cmd, _fu(ap, due=True, available=avail, full=False))
        self.assertEqual(rc_f, 0, out_f)
        _assert_none_due(self, out_f)

    def test_log_requested_effective_normalization_and_select_format(self):
        ledger = os.path.join(self.tmp.name, "norm-ledger.jsonl")
        rc, out = _run(
            orch.log_cmd,
            _Args(
                assets=self.assets, ledger=ledger, now="2026-11-20T21:00:00Z", event="select",
                complexity="hard", risk="low", ui=False, surface="conversation",
                provider="claudeAgent", model="claude-opus-5-5", effort="high",
                reviewer=None, outcome=None, findings=None, repo="demo", provisional=False,
                ref="NORM-1", failure_class=None, role=None, rubric=None,
                requested="claudeAgent/claude-opus-5-5 @ high",
                effective="ClaudeAgent:Claude Opus 5.5@HIGH",
            ),
        )
        self.assertEqual(rc, 0, out)
        self.assertIn("warning: effective ClaudeAgent:", out)
        with open(ledger, encoding="utf-8") as fh:
            row = json.loads(fh.read().strip())
        self.assertEqual(row["role"], "implementer")
        self.assertEqual(row["requested"], "claudeAgent:claude-opus-5-5@high")  # the provider id stays verbatim
        self.assertEqual(row["effective"], "ClaudeAgent:claude-opus-5-5@high")
        self.assertTrue(row["mismatch"])  # the provider instance is an exact harness ID

    def test_select_warns_on_ignored_other_role_flags_and_equal_score_rung(self):
        rc1, out1 = self._orch_sel("codex:gpt-6-2-sol", coordination=1, complexity="hard", ui=True, below_tier="wait")
        self.assertEqual(rc1, 0, out1)
        self.assertIn("note: ignored for --role orchestrator: --complexity, --ui, --below-tier", out1)

        rc2, out2 = _run(orch.select, _sel(self.assets, "codex:gpt-6-2-sol", complexity="standard", risk="low", coordination=2, full=False))
        self.assertEqual(rc2, 0, out2)
        self.assertIn("note: ignored for --role implementer: --coordination", out2)

        rc3, out3 = _run(orch.select, _sel(self.assets, "codex:gpt-6-2-sol,claudeAgent:claude-opus-5-5", complexity="standard", risk="low", role="reviewer", implementer="gpt-6-2-sol", coordination=1, full=False))
        self.assertEqual(rc3, 0, out3)
        self.assertIn("note: ignored for --role reviewer: --coordination", out3)

        # A10: equal-score higher effort on start model must not consume a rung
        flat_cat = os.path.join(self.tmp.name, "flat-cat.yaml")
        _write(flat_cat, "version: 1\nindex_versions:\n  v1: {name: v1}\nmodels:\n  - id: flat-m\n    name: Flat\n    family: f\n    cost: normal\n    rating: rated\n    source: v1\n    scores: {medium: 52, high: 52}\n")
        rc4, out4 = self._orch_sel("codex:flat-m", coordination=2, catalog=flat_cat)
        self.assertEqual(rc4, 0, out4)
        self.assertIn("ladder: codex/flat-m @ medium\n", out4)
        self.assertNotIn("@ high", out4)

    def test_role_annex_select_history_and_log_help(self):
        avail = "codex:gpt-6-2-sol,claudeAgent:claude-opus-5-5"
        rc_m, out_m = _run(orch.select, _sel(self.assets, avail, complexity="standard", risk="low", role="reviewer", implementer=None, full=False))
        self.assertEqual(rc_m, 1, out_m)
        self.assertIn("--implementer", out_m)
        rc_b, out_b = _run(orch.select, _sel(self.assets, avail, complexity="standard", risk="low", role="implementer", implementer="gpt-6-2-sol", full=False))
        self.assertEqual(rc_b, 1, out_b)

        ledger = os.path.join(self.tmp.name, "roles.jsonl")
        _write(ledger, "\n".join(json.dumps(e) for e in (
            {"event": "select", "ref": "OLD-1", "provider": "codex", "model": "gpt-6-2-sol", "effort": "medium"},
            {"event": "select", "ref": "ORCH-1", "provider": "antigravity", "model": "gemini-4-neon", "effort": "high", "role": "orchestrator"},
            {"event": "select", "ref": "REV-1", "provider": "claude", "model": "claude-opus-5-5", "effort": "high", "role": "reviewer"},
        )) + "\n")
        rc_o, out_o = _run(orch.history_cmd, _Args(ledger=ledger, assets=self.assets, ref=None, last=None, role="orchestrator", full=False))
        self.assertEqual(rc_o, 0, out_o)
        self.assertIn("ORCH-1:", out_o)
        self.assertNotIn("OLD-1:", out_o)
        rc_i, out_i = _run(orch.history_cmd, _Args(ledger=ledger, assets=self.assets, ref=None, last=None, role="implementer", full=False))
        self.assertEqual(rc_i, 0, out_i)
        self.assertIn("OLD-1:", out_i)
        self.assertNotIn("ORCH-1:", out_i)

        help_out = run_cli(ORCH, "log", "--help", stdout=subprocess.PIPE, universal_newlines=True).stdout
        self.assertLessEqual(len(help_out.splitlines()), 22, help_out)
        self.assertIn("K=N,...", help_out)
        self.assertIn("P:M@E", help_out)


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


class TestLaunchSpec(unittest.TestCase):
    """`orch.py launch <spec>`: validation, effort option keys, harness model ids, headers, overrides, roles, non-dispatch."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.assets = os.path.join(self.tmp.name, "assets.yaml")
        _write(
            self.assets,
            "version: 1\nproviders:\n"
            "  - id: antigravity\n    policy: normal\n    status: ok\n"
            "  - id: claudeAgent\n    policy: normal\n    status: ok\n"
            "  - id: codex\n    policy: spend-first\n    status: ok\n",
        )
        self.brief = os.path.join(self.tmp.name, "brief.md")
        _write(self.brief, "GOAL: Ship the orchestrator launch spec.\n")

    def _launch(self, spec_text, name="task.launch.yaml", available=None, out=None, assets=None, full=False, no_probe=True):
        spec_path = os.path.join(self.tmp.name, name)
        _write(spec_path, spec_text)
        args = _Args(
            available=available,
            no_probe=no_probe,
            out=out,
            assets=assets or self.assets,
            catalog=CATALOG_PATH,
            now="2026-11-20T21:00:00Z",
            full=full,
        )
        args.spec = spec_path
        return _run(orch.launch_cmd, args)

    def test_implementer_launch_uses_family_preference_and_preserves_the_raw_model(self):
        with open(self.assets, encoding="utf-8") as fh:
            existing = fh.read()
        _write(self.assets, existing + "preferences: {implementer_family: anthropic}\n")
        payload = os.path.join(self.tmp.name, "payload.json")
        rc, out = self._launch(
            "role: implementer\nbrief: brief.md\n"
            "rubric: {size: 1, uncertainty: 1, deps: 1, consequences: 0, verification: 1, coordination: 0}\n"
            "available: [codex:gpt-6.2-sol, claudeAgent:vendor/claude-opus-5-5]\n",
            out=payload,
        )
        self.assertEqual(rc, 0, out)
        with open(payload, encoding="utf-8") as fh:
            pick = json.load(fh)["modelSelection"]
        self.assertEqual((pick["instanceId"], pick["model"]), ("claudeAgent", "vendor/claude-opus-5-5"))

    def test_validation_collects_multiple_errors_in_one_run(self):
        bad_spec = (
            "version: 1\n"
            "unknown_top: 123\n"
            "role: reviewer\n"
            "brief: missing-brief.md\n"
            "rubric: {size: 2, uncertainty: 5}\n"
            "ladder: [not-a-pme]\n"
            "available: [codex:gpt-6.2-sol]\n"
            "workspace: {strategy: worktree, children: invalid_child}\n"
            "caps: {max_escalations: 4, max_children_per_pool: -1, budget: {codex: -2}}\n"
        )
        rc, out = self._launch(bad_spec, name="broken.launch.yaml")
        self.assertEqual(rc, 1, out)
        lines = out.strip().splitlines()
        for expected in (
            "unknown_top",
            "brief",
            "rubric",
            "ladder",
            "implementer",
            "workspace.base",
            "workspace.children",
            "caps.max_escalations",
            "caps.max_children_per_pool",
            "caps.budget",
        ):
            self.assertIn(expected, out)
        self.assertIn("error: 10 problem(s); action: fix ", lines[-1])
        self.assertTrue(lines[-1].endswith("action: fix " + os.path.join(self.tmp.name, "broken.launch.yaml") + " and rerun launch"), lines[-1])
        self.assertFalse(os.path.exists(os.path.join(self.tmp.name, "broken.payload.json")))

        # Empty brief file and bad role also flagged
        empty_brief = os.path.join(self.tmp.name, "empty.md")
        _write(empty_brief, "   \n")
        rc2, out2 = self._launch(
            "version: 1\nrole: boss\nbrief: empty.md\n"
            "rubric: {size: 1, uncertainty: 1, deps: 1, consequences: 1, verification: 1, coordination: 1}\n"
            "available: [codex:gpt-6.2-sol]\nworkspace: {strategy: existing_worktree}\n",
            name="bad2.launch.yaml",
        )
        self.assertEqual(rc2, 1, out2)
        self.assertIn("role", out2)
        self.assertIn("empty.md", out2)
        self.assertIn("worktree_path", out2)

    def test_orchestrator_payload_codex_service_tier_harness_id_and_header(self):
        assets_dir = Path(self.tmp.name, "nested worktree " * 8 + "config")
        assets_dir.mkdir()
        self.assets = str(Path(self.assets).rename(assets_dir / "assets.yaml"))
        spec = (
            "version: 1\n"
            "role: orchestrator\n"
            'title: "agent-orchestration: orchestrator role PRs"\n'
            "repo: osnoser1/agent-orchestration\n"
            "brief: brief.md\n"
            "rubric: {size: 2, uncertainty: 1, deps: 2, consequences: 1, verification: 1, coordination: 2}\n"
            "ladder: auto\n"
            "available: [codex:gpt-6.2-sol, claudeAgent:claude-opus-5-5]\n"
            "workspace: {strategy: worktree, base: origin/main, children: shared}\n"
            "caps: {max_escalations: 2, max_children_per_pool: 2, budget: {antigravity: 10, claudeAgent: 4}}\n"
        )
        rc, out = self._launch(spec, name="orch.launch.yaml")
        self.assertEqual(rc, 0, out)
        payload_path = os.path.join(self.tmp.name, "orch.payload.json")
        self.assertTrue(os.path.isfile(payload_path))
        self.assertIn("role: orchestrator · hard/medium · tier T3 (coordination 2)", out)
        self.assertIn("requested: codex:gpt-6.2-sol@medium", out)
        self.assertIn("ladder: codex/gpt-6.2-sol @ medium -> codex/gpt-6.2-sol @ high ; provider switch: claudeAgent/claude-opus-5-5 @ high", out)
        self.assertIn(f"payload: {payload_path}", out)
        self.assertRegex(out, r"log: orch\.py log .*--role orchestrator .*--ref orch-[a-f0-9]{24}")
        self.assertIn("--requested codex:gpt-6.2-sol@medium --effective <P:M@E>", out)
        action = out.strip().splitlines()[-1]
        location = payload_path if payload_path in action else "the payload: path above"
        self.assertLessEqual(len(action), 350, action)
        self.assertEqual(
            action,
            f"action: call t3_thread_launch with the JSON in {location}; then read the new thread's model "
            "(t3_thread_configure with only threadId) and run the log: line above with --effective <P:M@E> filled in",
        )

        # Parse the emitted log: line, fill in <what the thread reports>, and run orch.py log with it
        log_line = next(l for l in out.splitlines() if l.startswith("log: orch.py log "))
        filled = log_line[len("log: orch.py "):].replace("<P:M@E>", "codex:gpt-6.2-sol@medium")
        ledger_path = os.path.join(self.tmp.name, "parsed-ledger.jsonl")
        parsed_log_args = orch.build_parser().parse_args(filled.split() + ["--ledger", ledger_path, "--assets", self.assets, "--now", "2026-11-20T21:00:00Z"])
        rc_l, out_l = _run(orch.log_cmd, parsed_log_args)
        self.assertEqual(rc_l, 0, out_l)
        with open(ledger_path, encoding="utf-8") as fh:
            logged_row = json.loads(fh.read().strip())
        self.assertEqual(logged_row["repo"], "agent-orchestration")
        self.assertEqual(logged_row["role"], "orchestrator")
        self.assertEqual(logged_row["surface"], "conversation")
        self.assertEqual(logged_row["requested"], "codex:gpt-6-2-sol@medium")
        self.assertEqual(logged_row["effective"], "codex:gpt-6-2-sol@medium")

        with open(payload_path, encoding="utf-8") as fh:
            payload = json.load(fh)
        self.assertIn("--ref " + logged_row["ref"], payload["message"])
        self.assertEqual(payload["title"], "agent-orchestration: orchestrator role PRs")
        self.assertEqual(
            payload["modelSelection"],
            {
                "instanceId": "codex",
                "model": "gpt-6.2-sol",
                "options": [
                    {"id": "reasoningEffort", "value": "medium"},
                    {"id": "serviceTier", "value": "default"},
                ],
            },
        )
        self.assertEqual(
            payload["workspaceStrategy"],
            {"type": "worktree", "baseRef": "origin/main", "startFromOrigin": True},
        )
        self.assertEqual(
            payload["clientRequestId"],
            "launch-agent-orchestration-orchestrator-role-prs-codex-gpt-6.2-sol-medium-202611202100",
        )
        msg = payload["message"]
        header, sep, body = msg.partition("\n\n")
        self.assertEqual(sep, "\n\n")
        self.assertEqual(body, "GOAL: Ship the orchestrator launch spec.\n")
        hlines = header.splitlines()
        assets_arg = shlex.quote(self.assets)
        for line in hlines:
            self.assertLessEqual(len(line.replace(f"--assets {assets_arg}", "--assets <path>")), 200, line)
        self.assertEqual(
            hlines,
            [
                "ORCHESTRATOR — repeat this block, updated, at every phase boundary",
                "supervision: run orch.py board --mine <your-thread-id> at each phase boundary and follow its action",
                "model: codex/gpt-6.2-sol @ medium (rung 1 of 2)",
                "ladder: codex/gpt-6.2-sol @ medium -> codex/gpt-6.2-sol @ high",
                "provider switch (phase boundary, ask the user first): claudeAgent/claude-opus-5-5 @ high",
                "escalate on (orch.py escalate): outcome rework | 3+ findings exposing a gap in your brief or plan (references/escalation.md) "
                "(workers: 3+) | a child's STATUS: ESCALATE",
                "escalation cap: at most 2 escalations; never step down mid-phase",
                "caps: children per pool 2; budget antigravity 10, claudeAgent 4",
                "workspace: worktree from origin/main; children shared",
                "SERVICE_TIER: default; native subagents inherit this tier",
                "rubric: size=2,uncertainty=1,deps=2,consequences=1,verification=1,coordination=2 (hard/medium)",
                "verify: compare the provider instance, model, effort, and service tier after launch (references/harnesses.md)",
                "OWNER_LANGUAGE: the owner's message language",
                f"phase close or handback: run orch.py log --role orchestrator --ref {logged_row['ref']} "
                f"--repo agent-orchestration --assets {assets_arg} --outcome <outcome> [--handback]",
                "ledger: log effective effort as @unknown when the harness cannot verify it",
                "completion: handle native notices in the same turn; route non-notifying workers through the snapshot tick",
            ],
        )

    def test_implementer_and_reviewer_option_keys_and_headers(self):
        # Implementer on antigravity -> thought_level, no ladder/switch/escalate lines
        impl_spec = (
            "version: 1\n"
            "role: implementer\n"
            'title: "impl worker"\n'
            "brief: brief.md\n"
            "rubric: {size: 1, uncertainty: 1, deps: 1, consequences: 0, verification: 0, coordination: 0}\n"
            "available: [antigravity:gemini-4-neon]\n"
            "workspace: {strategy: root}\n"
        )
        out_impl = os.path.join(self.tmp.name, "custom-impl.json")
        rc, out = self._launch(impl_spec, name="impl.launch.yaml", out=out_impl)
        self.assertEqual(rc, 0, out)
        with open(out_impl, encoding="utf-8") as fh:
            p_impl = json.load(fh)
        self.assertEqual(
            p_impl["modelSelection"],
            {"instanceId": "antigravity", "model": "gemini-4-neon", "options": [{"id": "thought_level", "value": "low"}]},
        )
        self.assertEqual(p_impl["workspaceStrategy"], {"type": "root"})
        h_impl = p_impl["message"].partition("\n\n")[0].splitlines()
        self.assertEqual(h_impl[0], "IMPLEMENTER — repeat this block, updated, at every phase boundary")
        self.assertEqual(h_impl[1], "model: antigravity/gemini-4-neon @ low")
        for forbidden in ("ladder:", "provider switch", "escalate on:", "caps:"):
            self.assertFalse(any(l.startswith(forbidden) for l in h_impl), h_impl)

        # Reviewer on claudeAgent_secondary_01 -> effort, existing_worktree
        rev_spec = (
            "version: 1\n"
            "role: reviewer\n"
            'title: "cross-family review"\n'
            "brief: brief.md\n"
            "rubric: {size: 2, uncertainty: 1, deps: 1, consequences: 1, verification: 1, coordination: 1}\n"
            "implementer: antigravity:gemini-4-neon\n"
            "available: [antigravity:gemini-4-neon, claudeAgent_secondary_01:claude-opus-5-5]\n"
            "workspace: {strategy: existing_worktree, worktree_path: /tmp/wt}\n"
        )
        rc_r, out_r = self._launch(rev_spec, name="rev.launch.yaml")
        self.assertEqual(rc_r, 0, out_r)
        with open(os.path.join(self.tmp.name, "rev.payload.json"), encoding="utf-8") as fh:
            p_rev = json.load(fh)
        self.assertEqual(
            p_rev["modelSelection"],
            {"instanceId": "claudeAgent_secondary_01", "model": "claude-opus-5-5", "options": [{"id": "effort", "value": "high"}, {"id": "fastMode", "value": False}]},
        )
        self.assertEqual(p_rev["workspaceStrategy"], {"type": "existing_worktree", "worktreePath": "/tmp/wt"})
        h_rev = p_rev["message"].partition("\n\n")[0].splitlines()
        self.assertEqual(h_rev[0], "REVIEWER — repeat this block, updated, at every phase boundary")

        # Unknown provider without effort_key fails with clear error; setting effort_key in assets succeeds
        unk_spec = (
            "version: 1\nrole: implementer\ntitle: unk\nbrief: brief.md\n"
            "rubric: {size: 1, uncertainty: 0, deps: 0, consequences: 0, verification: 0, coordination: 0}\n"
            "available: [customProv:gemini-4-neon]\nworkspace: {strategy: root}\n"
        )
        rc_u, out_u = self._launch(unk_spec, name="unk.launch.yaml")
        self.assertEqual(rc_u, 1, out_u)
        self.assertIn("no effort option key for customProv: set effort_key on it in assets.yaml", out_u)

        ap_custom = os.path.join(self.tmp.name, "custom-assets.yaml")
        _write(ap_custom, "version: 1\nproviders:\n  - id: customProv\n    effort_key: custom_effort\n    status: ok\n")
        rc_u2, out_u2 = self._launch(unk_spec, name="unk.launch.yaml", assets=ap_custom)
        self.assertEqual(rc_u2, 0, out_u2)
        with open(os.path.join(self.tmp.name, "unk.payload.json"), encoding="utf-8") as fh:
            self.assertEqual(json.load(fh)["modelSelection"]["options"], [{"id": "custom_effort", "value": "low"}])

    def test_spec_ladder_and_max_escalations_override_preferences(self):
        ap = os.path.join(self.tmp.name, "prefs-orch.yaml")
        _write(
            ap,
            "version: 1\npreferences:\n  orchestrator:\n"
            "    max_escalations: 2\n"
            "    ladder: [antigravity:gemini-4-argon@high, antigravity:gemini-4-neon@medium, antigravity:gemini-4-neon@high]\n"
            "providers:\n  - id: antigravity\n    status: ok\n  - id: codex\n    status: ok\n",
        )
        spec = (
            "version: 1\nrole: orchestrator\ntitle: override\nbrief: brief.md\n"
            "rubric: {size: 2, uncertainty: 1, deps: 1, consequences: 1, verification: 1, coordination: 2}\n"
            "ladder: [codex:gpt-6.2-sol@medium, codex:gpt-6.2-sol@high, antigravity:gemini-4-neon@high]\n"
            "caps: {max_escalations: 0}\n"
            "workspace: {strategy: worktree, base: main}\n"
        )
        # CLI --available overrides spec available; max_escalations=0 caps same-provider ladder to 1 rung; base=main has startFromOrigin=False
        rc, out = self._launch(
            spec,
            name="ovr.launch.yaml",
            available="codex:gpt-6.2-sol,antigravity:gemini-4-neon",
            assets=ap,
        )
        self.assertEqual(rc, 0, out)
        self.assertIn("requested: codex:gpt-6.2-sol@medium", out)
        self.assertIn("ladder: codex/gpt-6.2-sol @ medium ; provider switch: antigravity/gemini-4-neon @ high", out)
        with open(os.path.join(self.tmp.name, "ovr.payload.json"), encoding="utf-8") as fh:
            payload = json.load(fh)
        self.assertEqual(payload["workspaceStrategy"], {"type": "worktree", "baseRef": "main", "startFromOrigin": False})
        self.assertIn("model: codex/gpt-6.2-sol @ medium (rung 1 of 1)", payload["message"])
        self.assertIn("at most 0 escalations", payload["message"])

    def test_non_dispatch_outcome_exits_3_and_writes_no_payload(self):
        ap_ex = os.path.join(self.tmp.name, "ex-assets.yaml")
        _write(
            ap_ex,
            "version: 1\nproviders:\n"
            "  - id: codex\n    status: exhausted\n    exhausted_until: 2026-11-25T00:00:00+00:00\n",
        )
        spec = (
            "version: 1\nrole: orchestrator\ntitle: blocked\nbrief: brief.md\n"
            "rubric: {size: 2, uncertainty: 1, deps: 2, consequences: 1, verification: 1, coordination: 2}\n"
            "available: [codex:gpt-6.2-sol]\nworkspace: {strategy: root}\n"
        )
        rc, out = self._launch(spec, name="blocked.launch.yaml", assets=ap_ex)
        self.assertEqual(rc, 3, out)
        self.assertIn("action: run select --role orchestrator --coordination 2 --available codex:gpt-6.2-sol and follow its action line; launch only resolves a dispatchable model", out)
        self.assertFalse(os.path.exists(os.path.join(self.tmp.name, "blocked.payload.json")))

        # Implementer that would stage (tier-meeting exhausted, below-tier available) also exits 3 and writes no payload
        impl_stage = (
            "version: 1\nrole: implementer\ntitle: stage-blocked\nbrief: brief.md\n"
            "rubric: {size: 2, uncertainty: 2, deps: 2, consequences: 2, verification: 1, coordination: 0}\n"
            "available: [codex:gpt-6.2-sol, antigravity:gemini-4-argon]\nworkspace: {strategy: root}\n"
        )
        rc2, out2 = self._launch(impl_stage, name="stage.launch.yaml", assets=ap_ex)
        self.assertEqual(rc2, 3, out2)
        self.assertIn("launch only resolves a dispatchable model", out2)
        self.assertFalse(os.path.exists(os.path.join(self.tmp.name, "stage.payload.json")))

    def test_degraded_reviewer_notes_header_and_action(self):
        rev_deg = (
            "version: 1\nrole: reviewer\ntitle: same-model review\nrepo: osnoser1/agent-orchestration\nbrief: brief.md\n"
            "rubric: {size: 1, uncertainty: 1, deps: 1, consequences: 0, verification: 0, coordination: 0}\n"
            "implementer: codex:gpt-6.2-sol\n"
            "available: [codex:gpt-6.2-sol]\nworkspace: {strategy: root}\n"
        )
        rc, out = self._launch(rev_deg, name="deg-rev.launch.yaml")
        self.assertEqual(rc, 0, out)
        self.assertIn("[note] reviewer degraded: no other model meets T2; using the implementer's model in a fresh conversation. State this in the report.", out)
        self.assertTrue(out.strip().splitlines()[-1].endswith("; state the reviewer degradation in the report"), out)
        with open(os.path.join(self.tmp.name, "deg-rev.payload.json"), encoding="utf-8") as fh:
            p_deg = json.load(fh)
        h_deg = p_deg["message"].partition("\n\n")[0].splitlines()
        self.assertTrue(any(l.startswith("reviewer degraded: ") and l.endswith("; state it in the report") for l in h_deg), h_deg)

    def test_no_assets_probe_skip_probe_failure_note_unwritable_out_stale_cleanup_and_ignored_keys(self):
        spec = (
            "version: 1\nrole: implementer\ntitle: worker\nbrief: brief.md\n"
            "rubric: {size: 1, uncertainty: 0, deps: 0, consequences: 0, verification: 0, coordination: 0}\n"
            "ladder: auto\ncaps: {max_escalations: 1}\n"
            "available: [claudeAgent:claude-sonnet-5-5]\nworkspace: {strategy: root}\n"
        )
        # 1. Missing assets file without --no-probe -> skips probe with note, plus notes ignored ladder/max_escalations for implementer
        missing_assets = os.path.join(self.tmp.name, "no-such-assets.yaml")
        rc1, out1 = self._launch(spec, name="w1.launch.yaml", assets=missing_assets, no_probe=False)
        self.assertEqual(rc1, 0, out1)
        self.assertIn("note: no assets file: probe skipped (run orch.py probe --init)", out1)
        self.assertIn("note: ignored for role implementer: caps.max_escalations", out1)  # `ladder: auto` is the default
        self.assertFalse(os.path.exists(missing_assets))

        # 2. Existing assets file whose providers have no probe settings, run WITHOUT --no-probe -> succeeds
        no_probe_cfg_assets = os.path.join(self.tmp.name, "no-probe-cfg.yaml")
        _write(no_probe_cfg_assets, "version: 1\nproviders:\n  - id: claudeAgent\n    status: ok\n")
        rc2, out2 = self._launch(spec, name="w2.launch.yaml", assets=no_probe_cfg_assets, no_probe=False)
        self.assertEqual(rc2, 0, out2)
        self.assertNotIn("probe failed", out2)

        # 3. Probe raises or exits non-zero -> prints note: probe failed (...); resolving on the last known quota
        with mock.patch("orch._probe", side_effect=RuntimeError("boom")):
            rc3, out3 = self._launch(spec, name="w3.launch.yaml", assets=no_probe_cfg_assets, no_probe=False)
        self.assertEqual(rc3, 0, out3)
        self.assertIn("note: probe failed (boom); resolving on the last known quota", out3)

        # 4. --out pointing to a directory -> clean error, exit 1, no traceback
        rc4, out4 = self._launch(spec, name="w4.launch.yaml", out=self.tmp.name)
        self.assertEqual(rc4, 1, out4)
        self.assertIn(f"error: cannot write payload to {self.tmp.name}:", out4)
        self.assertTrue(out4.strip().splitlines()[-1].startswith("error: 1 problem(s); action:"), out4)

        # 4b. A mistyped --out that names the spec itself is never deleted (only launch payload JSON is)
        spec_path = os.path.join(self.tmp.name, "w1.launch.yaml")
        ex_assets0 = os.path.join(self.tmp.name, "ex-only0.yaml")
        _write(ex_assets0, "version: 1\nproviders:\n  - id: claudeAgent\n    status: exhausted\n    exhausted_until: 2026-11-25T00:00:00+00:00\n")
        rc4b, out4b = self._launch(spec, name="w1.launch.yaml", assets=ex_assets0, out=spec_path)
        self.assertEqual(rc4b, 3, out4b)
        self.assertTrue(os.path.isfile(spec_path))
        self.assertNotIn("removed stale payload", out4b)

        # 5. Stale payload at --out is deleted on exit 3 (and on validation error) with a note line
        stale_payload = os.path.join(self.tmp.name, "w1.payload.json")
        self.assertTrue(os.path.isfile(stale_payload))
        ex_assets = os.path.join(self.tmp.name, "ex-only.yaml")
        _write(ex_assets, "version: 1\nproviders:\n  - id: claudeAgent\n    status: exhausted\n    exhausted_until: 2026-11-25T00:00:00+00:00\n")
        rc5, out5 = self._launch(spec, name="w1.launch.yaml", assets=ex_assets)
        self.assertEqual(rc5, 3, out5)
        self.assertFalse(os.path.exists(stale_payload))
        self.assertIn(f"note: removed stale payload {stale_payload}", out5)

        # 6. check rejects bad provider effort_key
        bad_ek = os.path.join(self.tmp.name, "bad-ek.yaml")
        _write(bad_ek, "version: 1\nproviders:\n  - id: customProv\n    effort_key: 123\n")
        rc6, out6 = _run(orch.check, _Args(assets=bad_ek, catalog=CATALOG_PATH, now="2026-11-20T21:00:00Z", lockfile=""))
        self.assertEqual(rc6, 1, out6)
        self.assertIn("effort_key", out6)



class TestQualityEscalation(unittest.TestCase):
    """`orch.py escalate`, `log --unflagged`, `select --role orchestrator --phase`, `history --by`, and their preferences."""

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

    # ---------- log --unflagged ----------
    def test_log_records_unflagged_only_when_given(self):
        args = dict(assets=self.assets, ledger=self.ledger, now="2026-11-20T21:00:00Z", event=None, complexity="hard", risk="high",
                    ui=False, provider="codex", model="gpt-6-2-sol", effort="high", reviewer=None, outcome="ok", findings=4,
                    repo="demo", provisional=False, role="orchestrator", rubric=None, requested=None, effective=None)
        self.assertEqual(_run(orch.log_cmd, _Args(**args, unflagged=3))[0], 0)
        self.assertEqual(_run(orch.log_cmd, _Args(**args))[0], 0)
        rows = self.rows()
        self.assertEqual(rows[0]["unflagged"], 3)
        self.assertNotIn("unflagged", rows[1])

    # ---------- select --role orchestrator --phase ----------
    def phase(self, phase, current, assets=None, avail="antigravity:gemini-4-neon,claudeAgent:claude-opus-5-5", **kw):
        rc, out = _run(orch.select, _sel(assets or self.assets, avail, role="orchestrator", coordination=2, complexity=None,
                                          risk=None, phase=phase, current=current, full=False, **kw))
        return rc, out.rstrip("\n").split("\n")

    def test_phase_effort_off_keeps_the_ladder_output_and_adds_one_note(self):
        rc0, base = self.phase(None, None)
        rc, lines = self.phase("review", "antigravity:gemini-4-neon@medium")
        self.assertEqual((rc0, rc), (0, 0))
        self.assertEqual(lines, base[:-1] + ["note: phase effort is off (preferences.orchestrator.phase_effort); stay on antigravity/gemini-4-neon @ medium", base[-1]])

    def test_phase_effort_on_plan_review_supervise_with_cap_and_floor(self):
        ap = self.prefs("  orchestrator:\n    phase_effort: on\n")
        rc, lines = self.phase("review", "antigravity:gemini-4-neon@medium", assets=ap)
        self.assertEqual(rc, 0, lines)
        self.assertEqual(lines[-2:], ["phase effort: review -> antigravity/gemini-4-neon @ high",
                                      "action: at this phase boundary switch the orchestrator in place to antigravity/gemini-4-neon @ high"])
        self.assertTrue(lines[0].startswith("orchestrator tier T3"), lines)
        rc, lines = self.phase("supervise", "antigravity:gemini-4-neon@medium", assets=ap)
        self.assertEqual(lines[-2:], ["phase effort: supervise -> antigravity/gemini-4-neon @ low",
                                      "action: at this phase boundary switch the orchestrator in place to antigravity/gemini-4-neon @ low"])
        rc, lines = self.phase("plan", "antigravity:gemini-4-neon@medium", assets=ap)
        self.assertEqual(lines[-2:], ["phase effort: plan -> antigravity/gemini-4-neon @ medium", "action: stay on antigravity/gemini-4-neon @ medium"])
        rc, lines = self.phase("review", "antigravity:gemini-4-neon@high", assets=ap)  # xhigh is above max_effort high
        self.assertEqual(lines[-1], "action: stay on antigravity/gemini-4-neon @ high")
        rc, lines = self.phase("supervise", "codex:gpt-6-1-terra@low", assets=ap, avail="codex:gpt-6-1-terra,codex:gpt-6-2-sol")  # never below low
        self.assertEqual(lines[-1], "action: stay on codex/gpt-6-1-terra @ low")
        capped = self.prefs("  orchestrator:\n    phase_effort: on\n    max_effort: medium\n")
        rc, lines = self.phase("review", "antigravity:gemini-4-neon@medium", assets=capped)
        self.assertEqual(lines[-1], "action: stay on antigravity/gemini-4-neon @ medium")

    def test_phase_flags_validation_and_workers_ignore_them(self):
        rc, lines = self.phase("review", None)
        self.assertEqual(rc, 1, lines)
        self.assertTrue(lines[-1].startswith("action: fix --phase/--current"), lines)
        rc, lines = self.phase("review", "not-a-rung")
        self.assertEqual(rc, 1, lines)
        rc, out = _run(orch.select, _sel(self.assets, "codex:gpt-6-2-sol", complexity="standard", risk="low", phase="review",
                                         current="codex:gpt-6-2-sol@high", full=False))
        self.assertEqual(rc, 0, out)
        self.assertIn("note: ignored for --role implementer: --phase, --current", out)

    # ---------- history --by ----------
    def by(self, role="implementer", by="model,effort", full=False, **kw):
        rc, out = _run(orch.history_cmd, _Args(ledger=self.ledger, assets=self.assets, ref=None, last=None, now="2026-11-20T21:00:00Z",
                                               full=full, role=role, by=by, **kw))
        return rc, out.rstrip("\n").split("\n")

    def test_history_by_model_effort_aggregates_attempts(self):
        sol = {"provider": "codex", "model": "gpt-6-2-sol"}
        self.seed(
            {"event": "select", "ref": "PR-1", **sol, "effort": "medium"},
            {"event": "complete", "ref": "PR-1", **sol, "effort": "medium", "outcome": "rework", "findings": 4},
            {"event": "escalate", "ref": "PR-1", "role": "implementer", "from": "codex:gpt-6-2-sol@medium", "to": "codex:gpt-6-2-sol@high", "cause": "rework"},
            {"event": "select", "ref": "PR-1", **sol, "effort": "high"},
            {"event": "complete", "ref": "PR-1", **sol, "effort": "high", "outcome": "ok", "findings": 1},
            {"event": "select", "ref": "PR-2", **sol, "effort": "medium", "role": "implementer"},
            {"event": "complete", "ref": "PR-2", **sol, "effort": "medium", "outcome": "ok", "findings": 0},
            {"event": "select", "ref": "PR-3", "provider": "claude", "model": "Claude Opus 5.5", "effort": "high"},
            {"event": "complete", "ref": "PR-3", "provider": "claude", "model": "claude-opus-5-5", "effort": "high", "outcome": "ok", "findings": 2},
            {"event": "select", "ref": "PR-1", "role": "reviewer", "provider": "claude", "model": "claude-opus-5-5", "effort": "high"},
            {"event": "select", "ref": "PR-1", "role": "orchestrator", "provider": "antigravity", "model": "gemini-4-neon", "effort": "medium"},
            {"event": "complete", "ref": "PR-1", "role": "orchestrator", "provider": "antigravity", "model": "gemini-4-neon", "effort": "medium",
             "outcome": "ok", "findings": 3, "unflagged": 1},
            {"event": "complete", "ref": "PR-4", "provider": "mystery", "model": "m1", "effort": "low", "outcome": "rework"},
        )
        rc, lines = self.by()
        self.assertEqual(rc, 0, lines)
        self.assertEqual(lines, [
            "codex:gpt-6-2-sol@medium: 2 item(s); rework 50%; findings avg 2.0; escalations 1; cost normal",
            "claude:claude-opus-5-5@high: 1 item(s); rework 0%; findings avg 2.0; escalations 0; cost expensive",
            "codex:gpt-6-2-sol@high: 1 item(s); rework 0%; findings avg 1.0; escalations 0; cost normal",
            "mystery:m1@low: 1 item(s); rework 100%; findings avg n/a; escalations 0; cost ?",
            "ok: 4 combination(s) for role implementer",
        ])
        rc, lines = self.by(role="orchestrator")
        self.assertEqual(lines, [
            "antigravity:gemini-4-neon@medium: 1 item(s); rework 0%; findings avg 3.0; unflagged avg 1.0; escalations 0; cost normal",
            "ok: 1 combination(s) for role orchestrator",
        ])

    def test_history_by_caps_and_validates(self):
        self.seed(*({"event": "select", "ref": "item-%02d" % i, "provider": "claude", "model": "m%02d" % i, "effort": "high"} for i in range(15)))
        rc, lines = self.by()
        self.assertEqual(rc, 0, lines)
        self.assertEqual(len(lines), 12)
        self.assertEqual(lines[-2:], ["… 5 more (rerun with --full)", "ok: 15 combination(s) for role implementer"])
        self.assertEqual(len(self.by(full=True)[1]), 16)
        rc, lines = self.by(role=None)
        self.assertEqual(rc, 1, lines)
        self.assertTrue(lines[-1].startswith("error: 1 problem(s); action: rerun history with --role"), lines)
        rc, lines = self.by(by="model")
        self.assertEqual(rc, 1, lines)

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

    def test_launch_header_names_escalate_and_its_configured_thresholds(self):
        cand = {"provider": "codex", "pair": "codex:gpt-6-2-sol", "model": {"id": "gpt-6-2-sol"},
                "effort": "medium", "service_tier": "default"}
        ws = {"present": False}
        line = next(l for l in orch._build_launch_header("orchestrator", cand, [cand], None, 2, {}, ws, "r", "hard", "low", thresholds=(5, 4))
                    if l.startswith("escalate on"))
        self.assertIn("| 4+ findings exposing a gap in your brief or plan (references/escalation.md) (workers: 5+) |", line)
        self.assertIn("escalation cap: at most 2 escalations; never step down mid-phase",
                      orch._build_launch_header("orchestrator", cand, [cand], None, 2, {}, ws, "r", "hard", "low"))

    def test_history_by_rework_rate_effortless_rows_and_catalog(self):
        cat = os.path.join(self.dir, "cat.yaml")
        _write(cat, "index_versions: {aa: 1}\nemergency_efforts: [max]\nmodels:\n"
                    "  - {id: m1, name: M1, family: x, cost: cheap, rating: rated, source: aa, scores: {low: 30}}\n")
        self.seed(
            {"event": "complete", "ref": "PR-1", "provider": "p", "model": "m1", "effort": "low", "outcome": "rework"},
            {"event": "select", "ref": "PR-2", "provider": "p", "model": "m1", "effort": "low"},
            {"event": "complete", "ref": "PR-2", "provider": "p", "model": "m1", "effort": "low", "outcome": "failed"},
            {"event": "complete", "ref": "PR-3", "provider": "p", "model": "m1", "effort": "low", "outcome": "ok"},
            {"event": "select", "ref": "PR-4", "provider": "p", "model": "m1"},
        )
        rc, lines = self.by(catalog=cat)
        self.assertEqual(rc, 0, lines)
        self.assertEqual(lines, [
            "p:m1@low: 3 item(s); rework 50%; findings avg n/a; escalations 0; cost cheap",
            "p:m1@?: 1 item(s); rework n/a; findings avg n/a; escalations 0; cost cheap",
            "ok: 2 combination(s) for role implementer",
        ])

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


class TestLedgerProviderIdsDuplicatesAndAvailableFile(unittest.TestCase):
    """Verbatim provider ids in the ledger, the duplicate-`complete` warning, and `--available @file`."""

    LOG = dict(now="2026-11-20T21:00:00Z", event="select", complexity="hard", risk="low", ui=False, surface="subagent",
               provider="claudeAgent_secondary_01", model="claude-opus-5-5", effort="high", reviewer=None, outcome=None,
               findings=None, repo="demo", provisional=False, ref=None, failure_class=None, role=None, rubric=None,
               requested=None, effective=None)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.assets = os.path.join(self.dir, "assets.yaml")
        self.ledger = os.path.join(self.dir, "ledger.jsonl")
        _write(self.assets, "version: 1\nproviders:\n  - id: claudeAgent_secondary_01\n    status: ok\n  - id: codex\n    status: ok\n")

    def log(self, **kw):
        return _run(orch.log_cmd, _Args(**{**self.LOG, "assets": self.assets, "ledger": self.ledger, "catalog": CATALOG_PATH, **kw}))

    def rows(self):
        with open(self.ledger, encoding="utf-8") as fh:
            return [json.loads(line) for line in fh if line.strip()]

    def cli(self, *args):
        proc = run_cli(ORCH, *args, "--assets", self.assets, "--catalog", CATALOG_PATH, "--now", "2026-11-20T21:00:00Z",
                       capture_output=True, text=True, cwd=self.dir)
        return proc.returncode, proc.stdout

    def avail_file(self, text, name="avail.txt"):
        path = os.path.join(self.dir, name)
        _write(path, text)
        return "@" + path

    # ---------- verbatim provider ids ----------
    def test_requested_effective_keep_the_provider_id_verbatim(self):
        rc, out = self.log(requested="  claudeAgent_secondary_01:Claude Opus 5.5@HIGH ", effective="claudeAgent_secondary_01/claude-opus-5-5 @ high")
        self.assertEqual(rc, 0, out)
        self.assertEqual(out.strip().splitlines(), [f"logged select (demo) -> {self.ledger}"])
        row = self.rows()[0]
        self.assertEqual(row["requested"], "claudeAgent_secondary_01:claude-opus-5-5@high")
        self.assertEqual(row["effective"], "claudeAgent_secondary_01:claude-opus-5-5@high")
        self.assertNotIn("mismatch", row)

    def test_mismatch_compares_exact_provider_instances(self):
        rc, out = self.log(requested="claudeAgent_secondary_01:claude-opus-5-5@high", effective="claudeagent-secondary-01:claude-opus-5-5@high")
        self.assertEqual((rc, "warning:" in out), (0, True), out)
        rc, out = self.log(requested="claudeAgent_secondary_01:claude-opus-5-5@high", effective="claudeAgent:claude-opus-5-5@high")
        self.assertIn("warning: effective claudeAgent:claude-opus-5-5@high differs from requested claudeAgent_secondary_01:claude-opus-5-5@high", out)
        self.assertTrue(self.rows()[-1]["mismatch"])

    def test_escalate_rows_keep_the_provider_id_verbatim(self):
        rc, out = _run(orch.escalate_cmd, _Args(
            assets=self.assets, catalog=CATALOG_PATH, now="2026-11-20T21:00:00Z", ledger=self.ledger, role="implementer", ref="PR-7",
            current="Codex:gpt-6-2-sol@medium", cause="rework", available="Codex:gpt-6-2-sol", findings=None, complexity="standard", risk="low",
            coordination=None, implementer=None, dry_run=False, repo="demo", full=False, approved=False, to=None))
        self.assertEqual(rc, 0, out)
        row = self.rows()[0]
        self.assertEqual((row["from"], row["to"]), ("Codex:gpt-6-2-sol@medium", "Codex:gpt-6-2-sol@high"))

    def test_history_by_groups_old_lowercase_and_new_verbatim_rows(self):
        sol = {"model": "gpt-6-2-sol", "effort": "medium"}
        with open(self.ledger, "w", encoding="utf-8") as fh:
            for e in ({"event": "select", "ref": "A", "provider": "claudeagent-secondary-01", "model": "claude-opus-5-5", "effort": "high"},
                      {"event": "complete", "ref": "A", "provider": "claudeagent-secondary-01", "model": "claude-opus-5-5", "effort": "high", "outcome": "ok", "findings": 1},
                      {"event": "select", "ref": "B", "provider": "claudeAgent_secondary_01", "model": "claude-opus-5-5", "effort": "high"},
                      {"event": "complete", "ref": "B", "provider": "claudeAgent_secondary_01", "model": "claude-opus-5-5", "effort": "high", "outcome": "rework", "findings": 3},
                      {"event": "escalate", "ref": "B", "role": "implementer", "from": "claudeAgent_secondary_01:claude-opus-5-5@high",
                       "to": "claudeAgent_secondary_01:claude-opus-5-5@xhigh", "cause": "rework"},
                      {"event": "select", "ref": "C", "provider": "codex", **sol}):
                fh.write(json.dumps(e) + "\n")
        rc, out = _run(orch.history_cmd, _Args(ledger=self.ledger, assets=self.assets, catalog=CATALOG_PATH, ref=None, last=None,
                                               full=True, role="implementer", by="model,effort"))
        self.assertEqual(rc, 0, out)
        self.assertEqual(out.splitlines(), [
            "claudeAgent_secondary_01:claude-opus-5-5@high: 2 item(s); rework 50%; findings avg 2.0; escalations 1; cost expensive",
            "codex:gpt-6-2-sol@medium: 1 item(s); rework n/a; findings avg n/a; escalations 0; cost normal",
            "ok: 2 combination(s) for role implementer",
        ])

    # ---------- duplicate complete ----------
    def test_second_complete_for_an_attempt_warns_but_logs(self):
        self.log(ref="PR-9")
        self.assertNotIn("warning:", self.log(ref="PR-9", event="complete", outcome="rework")[1])
        rc, out = self.log(ref="PR-9", event="complete", outcome="ok")
        self.assertEqual(rc, 0, out)
        self.assertEqual(out.splitlines(), [
            "warning: PR-9 (implementer) already has a complete for this attempt (outcome rework); history keeps the latest — "
            "log one complete per attempt, after the review gate",
            f"logged complete (demo) -> {self.ledger}",
        ])
        self.assertEqual(len(self.rows()), 3)
        # a role has its own attempt; a new select starts a new attempt; no --ref means nothing to match
        self.log(ref="PR-9", role="reviewer", requested="codex:gpt-6-2-sol@medium", effective="codex:gpt-6-2-sol@medium")
        self.assertNotIn("warning:", self.log(ref="PR-9", event="complete", outcome="ok", role="reviewer")[1])
        self.log(ref="PR-9")
        self.assertNotIn("warning:", self.log(ref="PR-9", event="complete", outcome="ok")[1])
        self.assertNotIn("warning:", self.log(event="complete", outcome="ok")[1])
        self.assertNotIn("warning:", self.log(event="complete", outcome="ok")[1])

    # ---------- --available @file ----------
    def test_available_file_for_select_escalate_and_launch(self):
        avail = self.avail_file("# discovery\ncodex:gpt-6-2-sol, claude:claude-opus-5-5  # inline note\n\n\nantigravity:gemini-4-neon\n")
        rc, out = self.cli("select", "--complexity", "standard", "--risk", "low", "--available", avail)
        self.assertEqual(rc, 0, out)
        self.assertEqual(out.strip().splitlines()[-1], self.cli("select", "--complexity", "standard", "--risk", "low", "--available",
                                                                "codex:gpt-6-2-sol,claude:claude-opus-5-5,antigravity:gemini-4-neon")[1].strip().splitlines()[-1])
        rc, out = self.cli("escalate", "--role", "implementer", "--ref", "PR-1", "--current", "codex:gpt-6-2-sol@medium", "--cause", "rework",
                           "--complexity", "standard", "--risk", "low", "--available", avail, "--ledger", self.ledger)
        self.assertEqual(rc, 0, out)
        self.assertIn("escalate: implementer codex/gpt-6-2-sol @ medium -> ", out)
        _write(os.path.join(self.dir, "brief.md"), "GOAL: ship it.\n")
        _write(os.path.join(self.dir, "t.launch.yaml"),
               "version: 1\nrole: orchestrator\ntitle: t\nrepo: o/r\nbrief: brief.md\n"
               "rubric: {size: 2, uncertainty: 1, deps: 2, consequences: 1, verification: 1, coordination: 2}\nladder: auto\n"
               "workspace: {strategy: worktree, base: origin/main, children: shared}\n")
        rc, out = self.cli("launch", os.path.join(self.dir, "t.launch.yaml"), "--available", avail, "--no-probe")
        self.assertEqual(rc, 0, out)
        self.assertNotIn("available:", out)

    def test_unreadable_available_file_names_the_path(self):
        missing = os.path.join(self.dir, "nope.txt")
        for cmd in (("select", "--complexity", "standard", "--risk", "low"), ("check",)):
            rc, out = self.cli(*cmd, "--available", "@" + missing)
            self.assertEqual(rc, 1, out)
            lines = out.strip().splitlines()
            self.assertEqual(lines[0], f"error: --available file {missing} is not readable")
            self.assertTrue(lines[-1].startswith("error: 1 problem(s); action: fix --available "), lines)
            self.assertTrue(lines[-1].endswith(f"and rerun {cmd[0]}"), lines)


class TestRetroSelectionRules(unittest.TestCase):
    """An individual quota locks one model (C3), weak candidates rank last on T3+ (C2), a degraded high-risk review queues a
    cross-family re-review (C6), and the orchestrator's findings trigger without a same-provider rung continues (C4)."""

    PROVIDERS = (
        "version: 1\nproviders:\n"
        "  - id: antigravity\n    status: ok\n"
        "  - id: claudeAgent\n    status: ok\n"
        "  - id: codex\n    status: ok\n"
    )
    ULTRA = (  # an Ultra plan: Argon draws from the Gemini Models pool, at 65 %
        "version: 1\nproviders:\n"
        "  - id: antigravity\n    status: ok\n    probe: {kind: antigravity}\n    groups:\n"
        "      - name: Gemini Models\n        models: [gemini-4-neon, gemini-4-hydrogen, gemini-4-argon]\n        status: ok\n"
        "        used_percent: 65\n        window: 7d\n        resets_at: 2026-11-26T15:58:04+00:00\n"
        "      - name: Claude and GPT models\n        models: [claude-opus-5-5, claude-sonnet-5-5]\n        status: ok\n"
        "        used_percent: 10\n        window: 7d\n"
    )
    INDIVIDUAL = "Individual quota reached. You have reached the quota for this model. Resets in 2h47m8s."
    UNTIL = "2026-11-20T23:47:08+00:00"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.assets = os.path.join(self.dir, "assets.yaml")
        self.ledger = os.path.join(self.dir, "ledger.jsonl")
        _write(self.assets, self.PROVIDERS)

    def last(self, out):
        return out.strip().splitlines()[-1]

    def group(self, name="Gemini Models"):
        ag = orch.load_file(self.assets)["providers"][0]
        return ag, next(g for g in ag["groups"] if g["name"] == name)

    def probe(self, data, now):
        fake = subprocess.CompletedProcess(args=["agy"], returncode=0, stdout=json.dumps(data), stderr="")
        args = _Args(assets=self.assets, catalog=CATALOG_PATH, now=now, provider="antigravity", low_threshold=None,
                     exhausted_threshold=None, available=None, full=False)
        with mock.patch("shutil.which", return_value="/usr/bin/agy"), mock.patch("subprocess.run", return_value=fake):
            return _run(orch.probe, args)

    # ---------- C3: an individual quota locks only that model ----------
    def test_individual_quota_locks_only_that_model_until_its_reset(self):
        _write(self.assets, self.ULTRA)
        rc, out = _run(orch.exhaust, _exh(self.assets, "antigravity", self.INDIVIDUAL, model="gemini-4-argon"))
        self.assertEqual(rc, 0, out)
        self.assertIn(f"antigravity (gemini-4-argon in Gemini Models): individually exhausted until {self.UNTIL}", out)
        ag, gm = self.group()
        self.assertEqual((ag["status"], gm["status"], gm["used_percent"]), ("ok", "ok", 65))
        self.assertEqual(gm["exhausted_models"], {"gemini-4-argon": self.UNTIL})
        self.assertNotIn("exhausted_until", gm)
        # the sibling stays usable (it held before the fix); the locked model is noted and skipped
        rc, out = _run(orch.select, _sel(self.assets, "antigravity:gemini-4-neon", risk="low", full=False))
        self.assertEqual(rc, 0, out)
        self.assertTrue(self.last(out).startswith("action: dispatch antigravity/gemini-4-neon @ medium (service_tier=default) now"), out)
        rc, out = _run(orch.select, _sel(self.assets, "antigravity:gemini-4-argon,antigravity:gemini-4-neon", risk="low", full=False))
        self.assertEqual(rc, 0, out)
        self.assertIn(f"note: model individually exhausted (until {self.UNTIL}): antigravity:gemini-4-argon", out)
        self.assertTrue(self.last(out).startswith("action: dispatch antigravity/gemini-4-neon @ medium (service_tier=default) now"), out)
        # only the locked model offered: hold until its reset, then the resume follow-up comes due once the lock expires
        rc, out = _run(orch.select, _sel(self.assets, "antigravity:gemini-4-argon", risk="low", ref="PR-X", full=False))
        self.assertEqual(rc, 4, out)
        self.assertTrue(self.last(out).startswith("action: hold until 2026-11-20T23:49:08+00:00"), out)
        _assert_none_due(self, _run(orch.followups_cmd, _fu(self.assets, due=True, available="antigravity:gemini-4-argon"))[1])
        rc, out = _run(orch.followups_cmd, _fu(self.assets, now="2026-11-21T00:00:00Z", due=True, available="antigravity:gemini-4-argon"))
        self.assertIn("followup due: [resume]", out)
        # an expired lock no longer blocks select, even before a probe clears it
        rc, out = _run(orch.select, _sel(self.assets, "antigravity:gemini-4-argon", risk="low", now="2026-11-21T00:00:00Z", full=False))
        self.assertEqual(rc, 0, out)
        self.assertTrue(self.last(out).startswith("action: dispatch antigravity/gemini-4-argon @ high (service_tier=default) now"), out)

    def test_group_flag_and_other_messages_keep_the_group_lock(self):
        for kw, msg in ((dict(group="Gemini Models"), self.INDIVIDUAL),
                        (dict(model="gemini-4-argon"), "Quota limit reached · Resets in 2h47m8s.")):
            _write(self.assets, self.ULTRA)
            rc, out = _run(orch.exhaust, _exh(self.assets, "antigravity", msg, **kw))
            self.assertEqual(rc, 0, out)
            self.assertIn(f"antigravity (Gemini Models): exhausted until {self.UNTIL}", out)
            _, gm = self.group()
            self.assertEqual((gm["status"], gm["exhausted_until"]), ("exhausted", self.UNTIL))
            self.assertNotIn("exhausted_models", gm)
            rc, out = _run(orch.select, _sel(self.assets, "antigravity:gemini-4-neon", risk="low", full=False))
            self.assertEqual(rc, 4, out)

    def test_probe_keeps_an_unexpired_individual_lock_and_clears_an_expired_one(self):
        with open(FIXTURE_PATH, encoding="utf-8") as fh:
            data = json.load(fh)
        groups = data["command"]["data"]["groups"]
        groups[0]["description"] += ", Gemini 4 Argon"  # Ultra: Argon shares the Gemini Models pool
        del groups[2]
        _write(self.assets, "version: 1\nproviders:\n  - id: antigravity\n    status: ok\n    probe: {kind: antigravity}\n")
        # no groups yet: the lock is seeded on Argon's own entry, and the first probe moves it into the pool that lists Argon
        rc, out = _run(orch.exhaust, _exh(self.assets, "antigravity", self.INDIVIDUAL, model="gemini-4-argon"))
        self.assertEqual(rc, 0, out)
        self.assertIn(f"antigravity (gemini-4-argon): individually exhausted until {self.UNTIL}", out)
        for now in ("2026-11-20T21:05:00Z", "2026-11-20T21:10:00Z"):
            rc, out = self.probe(data, now)
            self.assertEqual(rc, 0, out)
            ag, gm = self.group()
            self.assertEqual([g["name"] for g in ag["groups"]], ["Gemini Models", "Claude and GPT models"])
            self.assertEqual((ag["status"], gm["status"]), ("ok", "ok"))
            self.assertEqual(gm["exhausted_models"], {"gemini-4-argon": self.UNTIL})
            rc, out = _run(orch.select, _sel(self.assets, "antigravity:gemini-4-argon,antigravity:gemini-4-neon", risk="low",
                                             now=now, full=False))
            self.assertTrue(self.last(out).startswith("action: dispatch antigravity/gemini-4-neon @ medium (service_tier=default) now"), out)
        rc, out = self.probe(data, "2026-11-21T00:00:00Z")
        self.assertIn("antigravity (gemini-4-argon): expired individual lockout cleared -> ok", out)
        _, gm = self.group()
        self.assertNotIn("exhausted_models", gm)

    def test_probe_keeps_a_lock_whose_model_left_every_pool_on_a_carrier_entry(self):
        with open(FIXTURE_PATH, encoding="utf-8") as fh:
            data = json.load(fh)
        del data["command"]["data"]["groups"][2]  # no probed pool lists Argon any more
        _write(self.assets, self.ULTRA.replace("    status: ok\n    probe:", "    status: ok\n    policy: normal\n    probe:")
               .replace("        resets_at: 2026-11-26T15:58:04+00:00\n",
                        f"        resets_at: 2026-11-26T15:58:04+00:00\n        exhausted_models: {{gemini-4-argon: {self.UNTIL}}}\n"))
        for now in ("2026-11-20T21:05:00Z", "2026-11-20T21:10:00Z"):
            rc, out = self.probe(data, now)
            self.assertEqual(rc, 0, out)
            self.assertIn("antigravity: ok (1/2 groups usable", out)  # the carrier is not a pool
            ag, carrier = self.group("gemini-4-argon")
            self.assertEqual(carrier, {"name": "gemini-4-argon", "models": ["gemini-4-argon"], "exhausted_models": {"gemini-4-argon": self.UNTIL}})
            self.assertEqual(ag["status"], "ok")
            rc, out = _run(orch.select, _sel(self.assets, "antigravity:gemini-4-argon,antigravity:gemini-4-neon", risk="low",
                                             now=now, full=False))
            self.assertIn(f"note: model individually exhausted (until {self.UNTIL}): antigravity:gemini-4-argon", out)
        # the provider status summarises real pools only: both exhausted -> exhausted despite the carrier
        spent = copy.deepcopy(data)
        for b in spent["command"]["data"]["groups"][0]["buckets"]:
            b["remaining_fraction"] = 0
        rc, out = self.probe(spent, "2026-11-20T21:15:00Z")
        self.assertEqual(rc, 4, out)
        self.assertEqual(self.group("gemini-4-argon")[0]["status"], "exhausted")
        # once the lock expires, the carrier goes with it
        rc, out = self.probe(data, "2026-11-21T00:00:00Z")
        self.assertIn("antigravity (gemini-4-argon): expired individual lockout cleared -> ok", out)
        self.assertEqual([g["name"] for g in orch.load_file(self.assets)["providers"][0]["groups"]],
                         ["Gemini Models", "Claude and GPT models"])

    def test_check_validates_lock_times_and_cross_family_needs(self):
        def check(text):
            ap = os.path.join(self.dir, "check.yaml")
            _write(ap, text)
            return _run(orch.check, _Args(assets=ap, catalog=CATALOG_PATH, now="2026-11-20T21:00:00Z", lockfile="", full=False))
        good = self.ULTRA.replace("        window: 7d\n        resets_at:", f"        window: 7d\n        exhausted_models: {{gemini-4-argon: {self.UNTIL}}}\n        resets_at:")
        good += "followups:\n  - kind: preferred-review\n    ref: PR-X\n    needs: \"!anthropic/T4\"\n"
        rc, out = check(good)
        self.assertEqual(rc, 0, out)
        rc, out = check(good.replace(self.UNTIL, "soon").replace("!anthropic/T4", "!antropic/T9"))
        self.assertEqual(rc, 1, out)
        self.assertIn("assets antigravity group Gemini Models: exhausted_models must map model ids to timestamps", out)
        self.assertIn("assets followups[0].needs: bad value !antropic/T9 (expected !<family>/<tier>", out)

    # ---------- C2: weak candidates rank after the others on T3+ work ----------
    def test_low_confidence_or_near_floor_candidate_ranks_last_on_t3_plus_only(self):
        rc, out = _run(orch.select, _sel(self.assets, "antigravity:gemini-4-argon,antigravity:gemini-4-neon", risk="medium", full=False))
        self.assertEqual(rc, 0, out)  # T3: argon is confidence low (51), neon scores 55
        self.assertEqual(self.last(out), "action: dispatch antigravity/gemini-4-neon @ medium (service_tier=default) now; choose the reviewer when its step starts")
        # weakness is judged on the best rated score: hydrogen tops out at 54 (>= 50 + 3), so the cheaper hydrogen@high still wins
        rc, out = _run(orch.select, _sel(self.assets, "antigravity:gemini-4-hydrogen,antigravity:gemini-4-neon", risk="low", full=False))
        self.assertTrue(self.last(out).startswith("action: dispatch antigravity/gemini-4-hydrogen @ high (service_tier=default) now"), out)
        # T4: opus tops out at 57.44 (< 57 + 3) and ranks after neon even from a spend-first pool
        ap = os.path.join(self.dir, "spend.yaml")
        _write(ap, self.PROVIDERS.replace("  - id: claudeAgent\n    status: ok\n", "  - id: claudeAgent\n    status: ok\n    policy: spend-first\n"))
        rc, out = _run(orch.select, _sel(ap, "claudeAgent:claude-opus-5-5,antigravity:gemini-4-neon", complexity="frontier", risk="low",
                                         full=False))
        self.assertTrue(self.last(out).startswith("action: dispatch antigravity/gemini-4-neon @ high (service_tier=default) now"), out)
        # never removed: alone, the weak candidate is dispatched
        rc, out = _run(orch.select, _sel(self.assets, "antigravity:gemini-4-argon", risk="medium", full=False))
        self.assertTrue(self.last(out).startswith("action: dispatch antigravity/gemini-4-argon @ high (service_tier=default) now"), out)
        # below T3 the cheaper low-confidence model still wins on cost
        rc, out = _run(orch.select, _sel(self.assets, "antigravity:gemini-4-argon,antigravity:gemini-4-neon", complexity="standard",
                                         risk="low", full=False))
        self.assertTrue(self.last(out).startswith("action: dispatch antigravity/gemini-4-argon @ high (service_tier=default) now"), out)
        # the orchestrator ladder ranks the same way at T3
        rc, out = _run(orch.select, _sel(self.assets, "antigravity:gemini-4-argon,antigravity:gemini-4-neon", role="orchestrator",
                                         coordination=2, complexity=None, risk=None, full=False))
        self.assertEqual(rc, 0, out)
        self.assertIn("ladder: antigravity/gemini-4-neon @ medium -> antigravity/gemini-4-neon @ high", out)

    def test_policy_ending_still_wins_when_no_candidate_is_weak(self):
        ap = os.path.join(self.dir, "policies.yaml")
        _write(ap, "version: 1\nproviders:\n"
                   "  - id: antigravity\n    status: ok\n    policy: preserve\n"
                   "  - id: claudeAgent\n    status: ok\n    policy: spend-first\n"
                   "  - id: codex\n    status: ok\n    policy: ending\n    renews: 2026-11-22\n")
        avail = ("claudeAgent:claude-opus-5-5,claudeAgent:claude-sonnet-5-5,codex:gpt-6-2-sol,codex:gpt-6-luna,"
                 "antigravity:gemini-4-neon,antigravity:claude-opus-5-5")
        rc, out = _run(orch.select, _sel(ap, avail, risk="medium", full=False))
        self.assertEqual((rc, self.last(out)), (0, "action: dispatch codex/gpt-6-2-sol @ medium (service_tier=default) now; choose the reviewer when its step starts"))

    # ---------- C6: a degraded high-risk review queues a cross-family re-review ----------
    def review(self, available, risk="high", **kw):
        return _run(orch.select, _sel(self.assets, available, role="reviewer", complexity="hard", risk=risk,
                                      implementer="claudeAgent:claude-opus-5-5", full=False, **kw))

    def test_high_risk_single_family_review_uses_fresh_context_without_followup(self):
        for options in ({"ref": "PR-X"}, {}):
            rc, out = self.review("claudeAgent:claude-opus-5-5", **options)
            self.assertEqual(rc, 0, out)
            self.assertIn("use a fresh review context", out)
            self.assertNotIn("degrad", out)
        self.assertFalse(orch.load_file(self.assets).get("followups"))

    def test_defer_refuses_when_single_family_reviewer_is_usable(self):
        args = dict(ref="PR-X", role="reviewer", complexity="hard", risk="high", coordination=None,
                    available="claudeAgent:claude-opus-5-5", implementer="claudeAgent:claude-opus-5-5",
                    ui=False, prefer_family=None, below_tier=None, user_hold=False, needs=None,
                    after=None, on_recovery=False, pool_busy=None, pool_cap=2,
                    catalog=CATALOG_PATH, assets=self.assets, now="2026-11-20T21:00:00Z", full=False)
        rc, out = _run(orch.defer_cmd, _Args(**args))
        self.assertEqual(rc, 5, out)
        self.assertIn("do not defer PR-X; use a fresh review context", out)
        self.assertFalse(orch.load_file(self.assets).get("followups"))

    def test_cross_family_step_one_and_lower_risk_record_nothing(self):
        rc, out = self.review("claudeAgent:claude-opus-5-5,antigravity:gemini-4-neon", ref="PR-X")
        self.assertEqual((rc, self.last(out)), (0, "action: dispatch reviewer antigravity/gemini-4-neon @ high (service_tier=default) now"))
        rc, out = self.review("claudeAgent:claude-opus-5-5", risk="medium", ref="PR-X")
        self.assertEqual(rc, 0, out)
        self.assertNotIn("followup", out)
        self.assertNotIn("followups", orch.load_file(self.assets))

    def test_cross_family_need_form(self):
        by = {m["id"]: m for m in orch.load_file(CATALOG_PATH)["models"]}
        match = orch._model_matches_need
        self.assertTrue(match(by["gemini-4-neon"], "!anthropic/T4"))  # google, high 60 >= 57
        self.assertTrue(match(by["gpt-6-2-sol"], "!Anthropic/t3"))
        self.assertFalse(match(by["claude-opus-5-5"], "!anthropic/T4"))  # same family
        self.assertFalse(match(by["gemini-4-hydrogen"], "!anthropic/T4"))  # xhigh 54 < 57
        self.assertFalse(match(by["gpt-6-2-sol"], "!anthropic/T4"))  # 57.26 only at the emergency effort max
        self.assertFalse(match(by["gemini-4-hydrogen"], "!anthropic"))
        self.assertFalse(match(by["gemini-4-hydrogen"], "!anthropic/"))
        self.assertFalse(match(by["claude-haiku-5-5"], "!anthropic"))

    # ---------- C4: the orchestrator's findings trigger without a same-provider rung ----------
    def esc(self, current, available, cause, **kw):
        base = dict(assets=self.assets, catalog=CATALOG_PATH, now="2026-11-20T21:00:00Z", ledger=self.ledger, role="orchestrator",
                    ref="PR-7", current=current, cause=cause, available=available, findings=None, complexity=None, risk=None,
                    coordination=2, implementer=None, dry_run=False, repo="demo-app", full=False, approved=False, to=None)
        base.update(kw)
        rc, out = _run(orch.escalate_cmd, _Args(**base))
        return rc, out.strip().splitlines()

    def test_orchestrator_findings_continue_without_a_same_provider_rung(self):
        cont = ("action: no same-provider rung above {}: continue on it "
                "(the findings trigger asks for a provider switch only when the user requests one)")
        rc, lines = self.esc("antigravity:gemini-4-argon@high", "antigravity:gemini-4-argon,codex:gpt-6-2-sol", "findings", findings=9)
        self.assertEqual((rc, lines), (0, [cont.format("antigravity/gemini-4-argon @ high")]))
        rc, lines = self.esc("antigravity:gemini-4-neon@high", "antigravity:gemini-4-neon,claudeAgent:claude-opus-5-5", "findings", findings=9)
        self.assertEqual((rc, lines[-1]), (0, cont.format("antigravity/gemini-4-neon @ high")))  # no higher rung anywhere
        self.assertFalse(os.path.exists(self.ledger))
        # a same-provider rung still climbs on findings; rework and status keep the provider-switch ask
        rc, lines = self.esc("antigravity:gemini-4-argon@high", "antigravity:gemini-4-argon,antigravity:gemini-4-neon", "findings",
                             findings=9, dry_run=True)
        self.assertEqual(rc, 0, lines)
        self.assertTrue(lines[-1].startswith("action: switch the orchestrator in place to antigravity/gemini-4-neon @ medium"), lines)
        for cause in ("rework", "status"):
            rc, lines = self.esc("antigravity:gemini-4-argon@high", "antigravity:gemini-4-argon,codex:gpt-6-2-sol", cause)
            self.assertEqual(rc, 3, lines)
            self.assertTrue(lines[-1].startswith("action: ask the user once before switching the orchestrator's provider to "), lines)


class TestCrossFamilyReviewFixes(unittest.TestCase):
    """Regressions for cross-family review findings 1-10 on PRs #32 and #37."""

    NOW = "2026-11-20T21:00:00Z"
    INDIV = "Individual quota reached. You have reached the quota for this model. Resets in 2h47m8s."
    UNTIL = "2026-11-20T23:47:08+00:00"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.assets = os.path.join(self.dir, "assets.yaml")
        self.ledger = os.path.join(self.dir, "ledger.jsonl")
        _write(self.assets, "version: 1\nproviders:\n  - id: antigravity\n    status: ok\n  - id: claude\n    status: ok\n  - id: codex\n    status: ok\n")

    def esc(self, current, available, role="implementer", cause="rework", ref="PR-F", **kw):
        base = dict(assets=self.assets, catalog=CATALOG_PATH, now=self.NOW, ledger=self.ledger, role=role, ref=ref, current=current,
                    cause=cause, available=available, findings=None, complexity=None, risk=None, coordination=None, implementer=None,
                    dry_run=True, repo="demo", full=False, approved=False, to=None)
        if role in ("implementer", "reviewer"):
            base.update(complexity="hard", risk="low")
        else:
            base.update(coordination=0)
        base.update(kw)
        rc, out = _run(orch.escalate_cmd, _Args(**base))
        return rc, out.strip().splitlines()

    # Finding 1: effort step must meet the role's tier floor (reviewer may fall below only when no tier-meeting candidate exists)
    def test_f1_effort_step_respects_tier_floor_after_reclassification(self):
        avail = "claude:claude-haiku-5-5,claude:claude-opus-5-5,codex:gpt-6-2-sol"
        rc, lines = self.esc("claude:claude-haiku-5-5@medium", avail)
        self.assertEqual(rc, 0, lines)
        self.assertIn("-> claude/claude-opus-5-5 @ high", lines[0])
        rc, lines = self.esc("claude:claude-haiku-5-5@medium", avail, role="reviewer", implementer="claude:claude-opus-5-5")
        self.assertEqual(rc, 0, lines)
        self.assertIn("-> codex/gpt-6-2-sol @ medium", lines[0])
        # reviewer with no tier-meeting candidate may still climb haiku's effort below T3
        rc, lines = self.esc("claude:claude-haiku-5-5@medium", "claude:claude-haiku-5-5,codex:gpt-6-2-sol",
                             role="reviewer", implementer="codex:gpt-6-2-sol")
        self.assertEqual(rc, 0, lines)
        self.assertIn("-> claude/claude-haiku-5-5 @ high", lines[0])

    # Finding 2: orchestrator escalation searches full auto/explicit rungs without ladder slicing
    def test_f2_orchestrator_escalation_full_rung_search(self):
        # (a) auto ladder not truncated at max_escalations + 1 from cheapest start
        avail_a = "claude:claude-haiku-5-5,claude:claude-sonnet-5-5,claude:claude-opus-5-5"
        rc, lines = self.esc("claude:claude-sonnet-5-5@medium", avail_a, role="orchestrator", coordination=0)
        self.assertEqual(rc, 0, lines)
        self.assertIn("-> claude/claude-sonnet-5-5 @ high", lines[0])
        rc, lines = self.esc("claude:claude-sonnet-5-5@high", avail_a, role="orchestrator", coordination=0)
        self.assertEqual(rc, 0, lines)
        self.assertIn("-> claude/claude-opus-5-5 @ medium", lines[0])
        # (b) effort step first before same-provider model step
        rc, lines = self.esc("codex:gpt-6-2-sol@low", "codex:gpt-6-1-terra,codex:gpt-6-2-sol", role="orchestrator", coordination=0)
        self.assertEqual(rc, 0, lines)
        self.assertIn("-> codex/gpt-6-2-sol @ medium", lines[0])
        # (c) other-provider search inspects all providers, not just one pre-sliced switch rung
        ap = os.path.join(self.dir, "three.yaml")
        _write(ap, "version: 1\nproviders:\n  - id: claude\n    status: ok\n    policy: ending\n"
                   "  - id: codex\n    status: ok\n    policy: normal\n  - id: antigravity\n    status: ok\n    policy: preserve\n")
        avail_c = "claude:claude-opus-5-5,codex:gpt-6-2-sol,antigravity:gemini-4-neon"
        rc, lines = self.esc("codex:gpt-6-2-sol@high", avail_c, role="orchestrator", coordination=1, assets=ap)
        self.assertEqual(rc, 3, lines)
        self.assertIn("antigravity/gemini-4-neon @ medium", lines[-1])
        # explicit ladder searches all surviving entries beyond max_escalations + 1
        exp = os.path.join(self.dir, "exp.yaml")
        _write(exp, "version: 1\npreferences:\n  orchestrator:\n    max_escalations: 1\n"
                    "    ladder: [claude:claude-haiku-5-5@medium, claude:claude-sonnet-5-5@medium, claude:claude-sonnet-5-5@high, claude:claude-opus-5-5@high]\n"
                    "providers:\n  - id: claude\n    status: ok\n")
        rc, lines = self.esc("claude:claude-sonnet-5-5@medium", avail_a, role="orchestrator", coordination=0, assets=exp)
        self.assertEqual(rc, 0, lines)
        self.assertIn("-> claude/claude-sonnet-5-5 @ high", lines[0])

    # Finding 3: --approved --to emergency effort order (max < ultra) and provider:model pair check
    def test_f3_approved_to_emergency_order_and_pair_offer(self):
        rc, lines = self.esc("claude:claude-fable-5-2@max", "claude:claude-fable-5-2", approved=True, to="claude:claude-fable-5-2@ultra")
        self.assertEqual(rc, 0, lines)
        rc, lines = self.esc("claude:claude-fable-5-2@ultra", "claude:claude-fable-5-2", approved=True, to="claude:claude-fable-5-2@max")
        self.assertEqual(rc, 1, lines)
        # unoffered model on an offered provider and a missing --current offer are rejected
        rc, lines = self.esc("claude:claude-sonnet-5-5@xhigh", "claude:claude-sonnet-5-5", approved=True, to="claude:claude-opus-5-5@xhigh")
        self.assertEqual(rc, 1, lines)
        rc, lines = self.esc("codex:gpt-6-2-sol@xhigh", "claude:claude-opus-5-5", approved=True, to="codex:gpt-6-2-sol@max")
        self.assertEqual(rc, 1, lines)

    # Finding 4: _phase_effort review never steps to a lower-scoring effort (terra none 30.52 -> medium 38.17, not low 29.42)
    def test_f4_phase_effort_review_requires_strictly_higher_score(self):
        ap = os.path.join(self.dir, "pe.yaml")
        _write(ap, "version: 1\npreferences:\n  orchestrator:\n    phase_effort: on\nproviders:\n  - id: codex\n    status: ok\n")
        rc, out = _run(orch.select, _sel(ap, "codex:gpt-6-1-terra", role="orchestrator", coordination=0, complexity=None, risk=None,
                                         phase="review", current="codex:gpt-6-1-terra@none", full=False))
        self.assertEqual(rc, 0, out)
        self.assertIn("phase effort: review -> codex/gpt-6-1-terra @ medium", out)

    # Finding 5: history --by normalises provider and model even when effort is missing (@?)
    def test_f5_history_by_merges_effortless_provider_and_model_spellings(self):
        with open(self.ledger, "w", encoding="utf-8") as fh:
            for row in ({"event": "select", "ref": "PR-1", "provider": "claudeAgent", "model": "Claude Opus 5.5"},
                        {"event": "select", "ref": "PR-2", "provider": "claudeagent", "model": "claude-opus-5-5"}):
                fh.write(json.dumps(row) + "\n")
        rc, out = _run(orch.history_cmd, _Args(ledger=self.ledger, assets=self.assets, ref=None, last=None, now=self.NOW,
                                               full=False, role="implementer", by="model,effort"))
        self.assertEqual(rc, 0, out)
        self.assertIn("claudeagent:claude-opus-5-5@?: 2 item(s)", out)
        self.assertIn("ok: 1 combination(s) for role implementer", out)

    # Findings 6, 8, 9: carrier resume needs, second pre-probe individual lock, find_usable_in_assets ignores carriers
    def test_legacy_carrier_named_resume_need_still_matches_its_model(self):
        cat = orch.load_file(os.path.join(os.path.dirname(orch.__file__), "..", "catalog.yaml"))
        argon = next(m for m in cat["models"] if m["id"] == "gemini-4-argon")
        need = "provider:antigravity/gemini-4-argon/T3"  # written by v0.21.0/0.21.1
        self.assertTrue(orch._model_matches_need(argon, need, provider_id="antigravity", group_name="Gemini Models"))
        neon = next(m for m in cat["models"] if m["id"] == "gemini-4-neon")
        self.assertFalse(orch._model_matches_need(neon, need, provider_id="antigravity", group_name="Gemini Models"))

    def test_f6_f8_f9_individual_locks_carriers_and_resume_needs(self):
        _write(self.assets, "version: 1\nproviders:\n  - id: antigravity\n    status: ok\n    probe: {kind: antigravity}\n")
        # F8: two individual locks before first probe both succeed
        self.assertEqual(_run(orch.exhaust, _exh(self.assets, "antigravity", self.INDIV, model="gemini-4-argon"))[0], 0)
        rc, out = _run(orch.exhaust, _exh(self.assets, "antigravity", self.INDIV, model="gemini-4-hydrogen"))
        self.assertEqual(rc, 0, out)
        # F9: pre-probe carrier does not hide usable gemini-4-neon for !anthropic/T4; after expiry carrier is not a pool
        cat = orch.load_file(CATALOG_PATH)
        self.assertEqual(orch.find_usable_in_assets(cat, orch.load_file(self.assets), orch.get_now(self.NOW), "!anthropic/T4"), ["antigravity"])
        self.assertEqual(orch.find_usable_in_assets(cat, orch.load_file(self.assets), orch.get_now("2026-11-21T00:00:00Z"), "provider:antigravity/gemini-4-argon"), ["antigravity"])
        # a legacy carrier-named need (v0.21.0/0.21.1) becomes due once the lock expired (23:47) instead of never
        self.assertEqual(orch.find_usable_in_assets(cat, orch.load_file(self.assets), orch.get_now("2026-11-21T00:00:00Z"), "provider:antigravity/gemini-4-argon/T3"), ["antigravity"])
        # F6 (carrier): resume needs is provider:antigravity/gemini-4-argon (never carrier group /T3), stays due after probe moves it
        rc, out = _run(orch.select, _sel(self.assets, "antigravity:gemini-4-argon", risk="low", ref="PR-C", full=False))
        self.assertEqual(rc, 4, out)
        self.assertEqual(orch.load_file(self.assets)["followups"][0]["needs"], "provider:antigravity/gemini-4-argon")
        # F6 (real ok pool): individual lock emits model-scoped need so unlocked siblings do not mark it ready early
        _write(self.assets, TestRetroSelectionRules.ULTRA)
        self.assertEqual(_run(orch.exhaust, _exh(self.assets, "antigravity", self.INDIV, model="gemini-4-argon"))[0], 0)
        rc, out = _run(orch.select, _sel(self.assets, "antigravity:gemini-4-argon", risk="low", ref="PR-P", full=False))
        self.assertEqual(rc, 4, out)
        self.assertEqual(orch.load_file(self.assets)["followups"][0]["needs"], "provider:antigravity/gemini-4-argon")
        self.assertEqual(orch.pending_ready_followups(cat, orch.load_file(self.assets), orch.get_now("2026-11-20T21:01:00Z")), [])
        self.assertEqual(len(orch.pending_ready_followups(cat, orch.load_file(self.assets), orch.get_now("2026-11-21T00:00:00Z"))), 1)

    # Finding 7: flow-map key unquoting, colon model ids, alias dedup in exhaust, latest timestamp in model_lock
    def test_f7_yaml_quoted_colon_keys_and_model_lock_shadowing(self):
        parsed = orch.load_yaml('m: {"gemini-4-argon": 2026-11-20T23:47:08+00:00, "qwen3:32b": "2026-11-20T23:00:00+00:00"}\n')
        self.assertEqual(parsed["m"], {"gemini-4-argon": self.UNTIL, "qwen3:32b": "2026-11-20T23:00:00+00:00"})
        # colon model id round-trips through exhaust and passes check
        _write(self.assets, "version: 1\nproviders:\n  - id: ollama\n    status: ok\n")
        self.assertEqual(_run(orch.exhaust, _exh(self.assets, "ollama", self.INDIV, model="qwen3:32b"))[0], 0)
        self.assertEqual(orch.load_file(self.assets)["providers"][0]["groups"][0]["exhausted_models"], {"qwen3:32b": self.UNTIL})
        self.assertEqual(_run(orch.check, _Args(assets=self.assets, catalog=CATALOG_PATH, now=self.NOW, lockfile="", full=False))[0], 0)
        # expired alias/display-name key must not shadow a fresh lock; exhaust drops alias duplicates
        g = {"exhausted_models": {"Gemini 4 Argon": "2026-11-20T20:00:00+00:00", "gemini-4-argon": self.UNTIL}}
        m_argon = orch._rung_model(orch.load_file(CATALOG_PATH), "gemini-4-argon")
        until, expired = orch.model_lock(g, "gemini-4-argon", m_argon, orch.get_now(self.NOW))
        self.assertFalse(expired)
        self.assertEqual(until.isoformat(timespec="seconds"), self.UNTIL)
        _write(self.assets, TestRetroSelectionRules.ULTRA.replace(
            "        window: 7d\n", '        window: 7d\n        exhausted_models: {"Gemini 4 Argon": 2026-11-20T20:00:00+00:00}\n', 1))
        self.assertEqual(_run(orch.exhaust, _exh(self.assets, "antigravity", self.INDIV, model="gemini-4-argon"))[0], 0)
        self.assertEqual(orch.load_file(self.assets)["providers"][0]["groups"][0]["exhausted_models"], {"gemini-4-argon": self.UNTIL})


class TestAvailableCapabilitiesErrors(unittest.TestCase):
    def test_broken_or_empty_capabilities_json_is_an_error(self):
        tmp = tempfile.mkdtemp(); self.addCleanup(shutil.rmtree, tmp)
        for name, text, why in (("bad.json", '{"providers":[', "not valid JSON"),
                                ("empty.json", '{"providers":[]}', "no provider that can run a child task")):
            path = os.path.join(tmp, name)
            _write(path, text)
            a = _Args(available="@" + path)
            self.assertIn(why, orch._expand_available(a))


class TestLandCheck(unittest.TestCase):
    NOW = "2026-11-20T21:00:00Z"
    AVAIL = "claude:claude-opus-5-5,antigravity:gemini-4-neon"
    FU = "  - kind: preferred-review\n    ref: PR-37\n    needs: '!anthropic/T4'\n"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.assets = os.path.join(self.tmp.name, "assets.yaml")

    def run_lc(self, ref="PR-37", risk="high", available=AVAIL, now=NOW, assets=None):
        return _run(orch.land_check_cmd, _Args(ref=ref, risk=risk, available=available, assets=assets or self.assets,
                                               catalog=CATALOG_PATH, now=now, full=False, repo=self.tmp.name))

    def write_assets(self, providers, followups=FU, prefs=""):
        _write(self.assets, "version: 1\n" + (f"preferences:\n{prefs}" if prefs else "")
               + f"providers:\n{providers}" + (f"followups:\n{followups}" if followups else ""))

    def test_invalid_repo_gate_fields_hold_even_with_permissive_assets(self):
        self.write_assets("  - id: pool\n", followups="", prefs="  review: {signal: none}\n")
        policy = os.path.join(self.tmp.name, "AGENTS.md")
        for key, fields in (
            ("Review-options", '- Review-options:\n  {"max_rounds": 3}\n'),
            ("Review-options", '- Review-options: {"max_rounds": "three"}\n'),
            ("Review-signal", "- Review-signal: none\n- review-signal: status:cross-review\n"),
            ("Review-attest", "- Review-attest: reviewer\n- Review-attest: reviewer\n"),
            ("Review-signal", "- **Review-signal** status:cross-review\n"),
            ("Review-signal", "+ Review-signal: status:cross-review\n"),
            ("Review-signal", "- Land: apply policy\n  Review-signal: status:cross-review\n"),
            ("Review-attest", "Review-attest: reviewer\n"),
            ("Review-attest", "- Land: apply policy\n  - Review-attest: reviewer\n"),
        ):
            with self.subTest(fields=fields):
                _write(policy, f"## Orchestration\n{fields}")
                self.assertEqual(self.run_lc(risk="low"),
                                 (3, f"action: hold landing; repair {key} in repo policy\n"))

    def test_rejected_gate_spellings_block_both_policy_locations(self):
        self.write_assets("  - id: pool\n", followups="", prefs="  review: {signal: none}\n")
        cases = (
            ("Review-signal", "- *Review-signal*: status:ci\n"),
            ("Review-signal", "- _Review-signal_: status:ci\n"),
            ("Review-signal", "- *Review-signal* status:ci\n"),
            ("Review-signal", "- Review signal: status:ci\n"),
            ("Review-signal", "- Review_signal: status:ci\n"),
            ("Review-signal", "- Land: apply policy\n| Review-signal | status:ci |\n"),
            ("Review-signal", "*Review-signal*: status:ci\n"),
            ("Review-attest", "| _Review attest_ | reviewer |\n"),
            ("Review-options", "- Land: apply policy\n  Review_options: {}\n"),
        )
        os.mkdir(os.path.join(self.tmp.name, ".agents"))
        for location, intro in (("AGENTS.md", "## Orchestration\n"), (".agents/orchestration.md", "")):
            policy = os.path.join(self.tmp.name, location)
            for key, line in cases:
                with self.subTest(location=location, line=line):
                    _write(policy, intro + line)
                    rc, out = _run(orch.policy_cmd, _Args(repo=self.tmp.name, assets=self.assets, catalog=CATALOG_PATH))
                    self.assertEqual(rc, 1, out)
                    self.assertEqual(self.run_lc(risk="low"), (3, f"action: hold landing; repair {key} in repo policy\n"))
            os.unlink(policy)

    def test_unreadable_repo_policy_holds_even_with_permissive_assets(self):
        self.write_assets("  - id: pool\n", followups="")
        policy = os.path.join(self.tmp.name, ".agents", "orchestration.md")
        os.makedirs(os.path.dirname(policy))
        with open(policy, "wb") as fh:
            fh.write(b"- Review-signal: status:cross-review\xff\n")
        expected = (3, "action: hold landing; make repo policy readable\n")
        self.assertEqual(self.run_lc(risk="low"), expected)
        os.unlink(policy)
        os.mkdir(policy)
        self.assertEqual(self.run_lc(risk="low"), expected)

    def test_unrelated_policy_error_does_not_change_the_gate(self):
        _write(os.path.join(self.tmp.name, "AGENTS.md"), "## Orchestration\n- Land:\n- Review-signal: none\n")
        self.assertEqual(self.run_lc(risk="low"), (0, "action: land now\n"))

    def test_low_medium_risk_and_ref_filtering(self):
        self.write_assets("  - id: antigravity\n    status: ok\n", self.FU
                          + "  - kind: preferred-review\n    ref: PR-99\n    needs: '!anthropic/T4'\n"
                          + "  - kind: ui-review\n    ref: PR-38\n    needs: ui-ux-review\n"
                          + "  - kind: resume\n    ref: PR-38\n    needs: T4\n")
        for ref, risk in (("PR-37", "low"), ("PR-37", "medium"), ("PR-38", "high"), ("PR-404", "high")):
            self.assertEqual(self.run_lc(ref=ref, risk=risk), (0, "action: land now\n"))
        self.assertEqual(self.run_lc(assets=os.path.join(self.tmp.name, "missing.yaml")), (0, "action: land now\n"))

    def test_usable_now_available_assets_and_resume_bang(self):
        self.write_assets("  - id: claude\n    status: ok\n  - id: antigravity\n    status: ok\n    probe: {kind: antigravity}\n",
                          self.FU + "  - kind: resume\n    ref: PR-38\n    needs: '!openai/T4'\n")
        for avail in (self.AVAIL, None):
            rc, out = self.run_lc(available=avail)
            self.assertEqual(rc, 3, out)
            self.assertIn("followup: preferred-review PR-37 needs !anthropic/T4 — usable now", out)
            self.assertLessEqual(len(out.splitlines()), 3, out)
            self.assertIn("orch.py select --role reviewer --ref PR-37", out)
            if avail is None:
                self.assertIn("fill <available> with discovered provider:model pairs", out)
            self.assertIn("followups --done PR-37 --assets", out)
        rc, out = self.run_lc(ref="PR-38", available="claude:claude-opus-5-5")
        self.assertEqual(rc, 3, out)
        self.assertIn("followup: resume PR-38 needs another family at T4 — usable now", out)
        self.assertNotIn("openai", out)

    def test_group_reset_within_beyond_and_land_hold_hours(self):
        grp = ("  - id: antigravity\n    status: ok\n    probe: {kind: antigravity}\n    groups:\n"
               "      - name: Gemini Models\n        models: [gemini-4-neon, gemini-4-hydrogen]\n"
               "        status: exhausted\n        window: 7d\n        resets_at: %s\n")
        self.write_assets(grp % "2026-11-20T21:30:00+00:00")
        for avail in (self.AVAIL, None):
            rc, out = self.run_lc(available=avail)
            self.assertEqual(rc, 3, out)
            self.assertIn("renews 2026-11-20T21:30:00+00:00", out)
            self.assertIn("action: hold landing until 2026-11-20T21:32:00+00:00; schedule a wakeup, run the cross-family review, then land; at the wakeup, rerun land-check", out)
        # land_hold_hours: 0 disables future-reset holds; 10h reset lands with scheduled wakeup under 4h and holds under 12h
        self.write_assets(grp % "2026-11-20T21:30:00+00:00", prefs="  land_hold_hours: 0\n")
        self.assertEqual(self.run_lc()[0], 0)
        self.write_assets(grp % "2026-11-21T07:00:00+00:00")
        rc, out = self.run_lc()
        self.assertEqual(rc, 0, out)
        self.assertIn("action: land now; schedule a wakeup at 2026-11-21T07:02:00+00:00", out)
        self.assertIn("followups --done PR-37 --assets", out)
        self.write_assets(grp % "2026-11-21T07:00:00+00:00", prefs="  land_hold_hours: 12\n")
        rc, out = self.run_lc()
        self.assertEqual(rc, 3, out)
        self.assertIn("action: hold landing until 2026-11-21T07:02:00+00:00;", out)

    def test_individual_model_lock_and_provider_exhausted(self):
        for body in (
            "  - id: antigravity\n    status: ok\n    probe: {kind: antigravity}\n    groups:\n"
            "      - name: Gemini Models\n        models: [gemini-4-neon, gemini-4-hydrogen]\n        status: ok\n        window: 7d\n"
            '        exhausted_models: {"gemini-4-neon": 2026-11-20T21:30:00+00:00}\n',
            "  - id: antigravity\n    status: ok\n    probe: {kind: antigravity}\n    groups:\n"
            '      - name: gemini-4-neon\n        models: [gemini-4-neon]\n        exhausted_models: {"gemini-4-neon": 2026-11-20T21:30:00+00:00}\n',
        ):
            self.write_assets(body)
            rc, out = self.run_lc()
            self.assertEqual(rc, 3, out)
            self.assertIn("hold landing until 2026-11-20T21:32:00+00:00", out)
        self.write_assets("  - id: claude\n    status: exhausted\n    exhausted_until: 2026-11-20T22:00:00+00:00\n",
                          "  - kind: preferred-review\n    ref: PR-37\n    needs: '!google/T4'\n")
        rc, out = self.run_lc(available="claude:claude-opus-5-5")
        self.assertEqual(rc, 3, out)
        self.assertIn("hold landing until 2026-11-20T22:02:00+00:00", out)

    def test_unknown_reset_not_offered_at_file_and_check_validation(self):
        self.write_assets("  - id: antigravity\n    status: exhausted\n")
        rc, out = self.run_lc()
        self.assertEqual(rc, 0, out)
        self.assertIn("renews unknown", out)
        self.assertIn("the next probe/followups --due shows it as due; run it then and fix forward", out)
        # Cadence-only reset (session / 5h / weekly) is treated as unknown, not a moving future timestamp
        for cad in ("session", "5h", "weekly"):
            self.write_assets(f"  - id: antigravity\n    status: exhausted\n    resets: {cad}\n")
            rc, out = self.run_lc()
            self.assertEqual(rc, 0, f"cadence={cad}: {out}")
            self.assertIn("renews unknown", out, f"cadence={cad}: {out}")
        rc, out = self.run_lc(available="claude:claude-opus-5-5")
        self.assertEqual(rc, 0, out)
        self.assertEqual(out.strip(), "action: land now")
        avail_file = os.path.join(self.tmp.name, "avail.txt")
        _write(avail_file, "claude:claude-opus-5-5\nantigravity:gemini-4-neon\n")
        self.write_assets("  - id: antigravity\n    status: ok\n")
        p = run_cli(ORCH, "land-check", "--ref", "PR-37", "--risk", "high", "--available", "@" + avail_file,
                    "--assets", self.assets, "--catalog", CATALOG_PATH, "--now", self.NOW,
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
        self.assertEqual(p.returncode, 3, p.stdout)
        self.assertIn("usable now", p.stdout)
        for val, want in (("0", 0), ("4", 0), ("2.5", 0), ("-1", 1), ("true", 1), ("nope", 1)):
            _write(self.assets, f"version: 1\npreferences:\n  land_hold_hours: {val}\nproviders: []\n")
            rc, out = _run(orch.check, _Args(assets=self.assets, catalog=CATALOG_PATH, now=self.NOW, lockfile="", full=False))
            self.assertEqual(rc, want, f"land_hold_hours={val}: {out}")
            if want == 1:
                self.assertIn("preferences.land_hold_hours", out)

    def test_usable_review_clears_every_matching_ref_and_names_stale_current_task(self):
        fus = ("  - kind: preferred-review\n    ref: current-task\n    needs: '!anthropic/T4'\n"
               "  - kind: preferred-review\n    ref: PR-37\n    needs: '!anthropic/T4'\n"
               "  - kind: preferred-review\n    ref: bob's fix\n    needs: '!anthropic/T4'\n")
        self.write_assets("  - id: antigravity\n    status: ok\n", fus)
        rc, out = self.run_lc(ref="PR-37")
        self.assertEqual(rc, 3, out)
        self.assertLessEqual(len(out.splitlines()), 3, out)
        self.assertIn("orch.py followups --done current-task --assets", out)
        self.assertIn("orch.py followups --done PR-37 --assets", out)
        self.assertIn("if current-task is from other work", out)
        rc, out = self.run_lc(ref="bob's fix")
        self.assertIn("""followups --done 'bob'"'"'s fix'""", out)

    def test_ref_normalization_current_task_mixed_kinds_and_dedup(self):
        ex30 = "  - id: antigravity\n    status: exhausted\n    exhausted_until: 2026-11-20T21:30:00+00:00\n"
        # Blocker: current-task entry matches any --ref and names stored ref in --done when usable
        self.write_assets(ex30, "  - kind: preferred-review\n    ref: current-task\n    needs: '!anthropic/T4'\n")
        rc, out = self.run_lc(ref="PR-37")
        self.assertEqual(rc, 3, out)
        self.assertIn("current-task (applies to any --ref)", out)
        self.assertIn("hold landing until 2026-11-20T21:32:00+00:00", out)
        self.write_assets("  - id: antigravity\n    status: ok\n", "  - kind: preferred-review\n    ref: current-task\n    needs: '!anthropic/T4'\n")
        rc, out = self.run_lc(ref="PR-37")
        self.assertEqual(rc, 3, out)
        self.assertIn("followups --done current-task", out)
        # Normalized ref matching ("PR #37" and " PR-37" match --ref PR-37) and stored ref quoted in --done
        for stored in ("PR #37", " PR-37"):
            self.write_assets("  - id: antigravity\n    status: ok\n", f"  - kind: preferred-review\n    ref: '{stored}'\n    needs: '!anthropic/T4'\n")
            rc, out = self.run_lc(ref="PR-37")
            self.assertEqual(rc, 3, f"stored={stored!r}: {out}")
            self.assertIn(f"followups --done '{stored}'", out)
        # Mixed follow-up kinds for same ref: warns instead of suggesting bare --done
        mixed = self.FU + "  - kind: ui-review\n    ref: PR-37\n    needs: ui-ux-review\n"
        self.write_assets("  - id: antigravity\n    status: ok\n", mixed)
        rc, out = self.run_lc()
        self.assertEqual(rc, 3, out)
        self.assertIn("remove only the review entry of PR-37 (also has ui-review) in assets.yaml", out)
        self.assertNotIn("then clear it with followups --done PR-37", out)
        self.write_assets("  - id: antigravity\n    status: exhausted\n    exhausted_until: 2026-11-21T07:00:00+00:00\n", mixed)
        rc, out = self.run_lc()
        self.assertEqual(rc, 0, out)
        self.assertIn("(also has ui-review)", out)
        # Duplicate identical follow-ups group as (×2)
        self.write_assets(ex30, self.FU + self.FU)
        rc, out = self.run_lc()
        self.assertEqual(rc, 3, out)
        self.assertEqual(len([l for l in out.splitlines() if l.startswith("followup:")]), 1, out)
        self.assertIn("(×2)", out)


class TestLogInheritWarningsAndCapabilities(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.assets = os.path.join(self.dir, "assets.yaml")
        self.ledger = os.path.join(self.dir, "ledger.jsonl")
        _write(self.assets, "version: 1\nproviders:\n  - id: claudeAgent\n    status: ok\n  - id: codex\n    status: ok\n")

    def cli(self, *args):
        extra = [] if args[0] == "log" else ["--catalog", CATALOG_PATH]
        p = run_cli(ORCH, *args, "--assets", self.assets, *extra, "--now", "2026-11-20T21:00:00Z",
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True, cwd=self.dir)
        return p.returncode, p.stdout

    def rows(self):
        with open(self.ledger, encoding="utf-8") as fh:
            return [json.loads(line) for line in fh if line.strip()]

    def test_complete_inherits_from_select_and_explicit_wins(self):
        rc, out = self.cli("log", "--ledger", self.ledger, "--event", "select", "--ref", "PR-10",
                           "--complexity", "hard", "--risk", "high", "--provider", "codex", "--model", "gpt-6-2-sol",
                           "--effort", "high", "--surface", "conversation", "--repo", "/tmp/my-repo",
                           "--rubric", "size=2,uncertainty=1,deps=1,consequences=2,verification=1,coordination=1",
                           "--requested", "codex:gpt-6-2-sol@high", "--effective", "codex:gpt-6-2-sol@high")
        self.assertEqual(rc, 0, out)
        self.assertNotIn("warning:", out)
        # Compact complete omits note: inherited; explicit --effort overrides select's effort
        rc, out = self.cli("log", "--ledger", self.ledger, "--event", "complete", "--ref", "PR-10",
                           "--outcome", "ok", "--findings", "0", "--effort", "xhigh", "--repo", "my-repo")
        self.assertEqual(rc, 0, out)
        self.assertNotIn("inherited", out)
        self.assertNotIn("warning:", out)
        row = self.rows()[-1]
        self.assertEqual((row["complexity"], row["risk"], row["provider"], row["model"], row["effort"]),
                         ("hard", "high", "codex", "gpt-6-2-sol", "xhigh"))
        self.assertEqual((row["surface"], row["repo"]), ("conversation", "my-repo"))
        self.assertEqual(row["rubric"]["consequences"], 2)
        # --full prints note: inherited ...
        rc, out = self.cli("log", "--ledger", self.ledger, "--event", "select", "--ref", "PR-11",
                           "--complexity", "standard", "--risk", "low", "--provider", "codex", "--model", "gpt-6-2-sol",
                           "--effort", "medium", "--requested", "codex:gpt-6-2-sol@medium", "--effective", "codex:gpt-6-2-sol@medium")
        self.assertEqual(rc, 0, out)
        rc, out = self.cli("log", "--ledger", self.ledger, "--event", "complete", "--ref", "PR-11", "--outcome", "ok", "--full")
        self.assertEqual(rc, 0, out)
        self.assertIn("note: inherited complexity, risk, provider, model, effort, surface from the select of PR-11 (implementer)", out)

    def test_select_missing_flags_errors_and_logs_nothing(self):
        rc, out = self.cli("log", "--ledger", self.ledger, "--event", "select", "--complexity", "standard")
        self.assertEqual(rc, 1, out)
        self.assertIn("action: rerun log with ", out)
        self.assertFalse(os.path.exists(self.ledger))

    def test_incomplete_row_warnings_and_quota_inference(self):
        # select without --requested/--effective warns
        rc, out = self.cli("log", "--ledger", self.ledger, "--event", "select", "--ref", "W-1",
                           "--complexity", "standard", "--risk", "low", "--provider", "codex", "--model", "gpt-6-2-sol", "--effort", "medium")
        self.assertEqual(rc, 0, out)
        self.assertIn("warning: post-dispatch check missing: after dispatch, log the select with --requested/--effective (references/harnesses.md, **Requested vs effective model (after every dispatch)**)", out)
        # outcome quota without --failure-class infers quota + notes
        rc, out = self.cli("log", "--ledger", self.ledger, "--event", "complete", "--ref", "W-1", "--outcome", "quota")
        self.assertEqual(rc, 0, out)
        self.assertIn("note: inferred --failure-class quota from --outcome quota", out)
        self.assertEqual(self.rows()[-1]["failure_class"], "quota")
        # outcome failed / stall without --failure-class warns
        for outcome in ("failed", "stall"):
            rc, out = self.cli("log", "--ledger", self.ledger, "--event", "complete", "--ref", "W-1", "--outcome", outcome)
            self.assertEqual(rc, 0, out)
            self.assertIn(f'warning: --outcome {outcome} logged without --failure-class; rerun orch.py failure "<error>" --ref W-1 for the flags', out)
        # complete with all 5 flags but no earlier select warns
        rc, out = self.cli("log", "--ledger", self.ledger, "--event", "complete", "--ref", "W-2", "--outcome", "ok",
                           "--complexity", "standard", "--risk", "low", "--provider", "codex", "--model", "gpt-6-2-sol", "--effort", "medium")
        self.assertEqual(rc, 0, out)
        self.assertIn("warning: complete for W-2 (unknown) has no earlier select", out)

    def test_history_reviewer_unlogged_when_findings_without_reviewer_attempt(self):
        with open(self.ledger, "w", encoding="utf-8") as fh:
            for e in (
                {"event": "select", "ref": "R-1", "role": "implementer", "provider": "codex", "model": "gpt-6-2-sol", "effort": "medium"},
                {"event": "complete", "ref": "R-1", "role": "implementer", "provider": "codex", "model": "gpt-6-2-sol", "effort": "medium", "outcome": "ok", "findings": 3},
                {"event": "select", "ref": "R-2", "role": "implementer", "provider": "codex", "model": "gpt-6-2-sol", "effort": "medium"},
                {"event": "complete", "ref": "R-2", "role": "implementer", "provider": "codex", "model": "gpt-6-2-sol", "effort": "medium", "outcome": "ok", "findings": 0},
            ):
                fh.write(json.dumps(e) + "\n")
        rc, out = self.cli("history", "--ledger", self.ledger)
        self.assertEqual(rc, 0, out)
        self.assertIn("R-1: codex:gpt-6-2-sol @ medium; reviewer unlogged; ok, 3 finding(s)", out)
        self.assertIn("R-2: codex:gpt-6-2-sol @ medium; reviewer none; ok, 0 finding(s)", out)

    def test_available_reads_t3_capabilities_json(self):
        caps = {
            "providers": [
                {"providerInstanceId": "codex", "canRunChildTask": True, "models": [{"id": "gpt-6-2-sol"}, {"id": "gpt-6-luna"}]},
                {"providerInstanceId": "disabled-p", "canRunChildTask": True, "disabled": True, "models": [{"id": "gpt-6-2-sol"}]},
                {"providerInstanceId": "no-child", "canRunChildTask": False, "models": [{"id": "claude-opus-5-5"}]},
                {"providerInstanceId": "empty-m", "canRunChildTask": True, "models": []},
            ]
        }
        caps_path = os.path.join(self.dir, "caps.json")
        _write(caps_path, json.dumps(caps))
        rc, out = self.cli("select", "--complexity", "standard", "--risk", "low", "--available", "@" + caps_path)
        self.assertEqual(rc, 0, out)
        self.assertIn("codex/gpt-6-2-sol", out)
        self.assertNotIn("claude-opus-5-5", out)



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


class TestRetroLoop(unittest.TestCase):
    """log --event friction|retro and retro-check: when to run a retro for a repo (references/improvement.md)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ledger = os.path.join(self.tmp.name, "ledger.jsonl")

    def cli(self, *args):
        p = run_cli(ORCH, *args, "--ledger", self.ledger, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    universal_newlines=True, cwd=self.tmp.name)
        return p.returncode, p.stdout

    def friction(self, sev="P2", repo="my-app", cat="tool-economy", note="polled gh pr checks"):
        return self.cli("log", "--event", "friction", "--repo", repo, "--ref", "PR-1", "--category", cat, "--severity", sev, "--note", note)

    def rows(self):
        with open(self.ledger, encoding="utf-8") as fh:
            return [json.loads(x) for x in fh]

    def last(self, out):
        return out.strip().splitlines()[-1]

    def test_friction_row_keeps_only_the_contract_fields(self):
        rc, out = self.friction(repo="/home/u/src/my-app", note="read /home/u/.cache/x/run.log\n token ghp_abcdefghijklmnopqr " + "z" * 200)
        self.assertEqual(rc, 0, out)
        self.assertIn("note: --note redacted", out)
        (row,) = self.rows()
        self.assertEqual({k: row[k] for k in ("event", "repo", "ref", "category", "severity")},
                         {"event": "friction", "repo": "my-app", "ref": "PR-1", "category": "tool-economy", "severity": "P2"})
        self.assertNotIn("/home", row["note"])
        self.assertNotIn("ghp_", row["note"])
        self.assertIn("run.log", row["note"])
        self.assertLessEqual(len(row["note"]), orch.NOTE_MAX)

    def test_note_redacts_windows_paths_secret_values_and_prompt_text(self):
        # Review of #46: these three survived into the ledger verbatim.
        note = r"C:\Users\demo\report.log unreadable; DB_PASSWORD=demo-password set; P0/P1 rows; prompt: summarize the plan for user"
        rc, out = self.friction(note=note)
        self.assertEqual(rc, 0, out)
        kept = self.rows()[0]["note"]
        for leaked in ("Users", "demo-password", "summarize", "for user"):
            self.assertNotIn(leaked, kept)
        for shown in ("report.log unreadable", "DB_PASSWORD=<redacted>", "P0/P1 rows", "<prompt redacted>"):
            self.assertIn(shown, kept)
        for raw, want in ((r"see \\host\share\x.txt", "see x.txt"), (r"open .\logs\a.log", "open a.log"),
                          ("ran ~/w/run.sh then /usr/bin/env", "ran run.sh then env"), ("user: do it now", "<prompt redacted>")):
            self.assertEqual(orch._clean_note(raw)[0], want, raw)

    def test_quoted_secret_value_is_redacted_whole(self):
        # Delta review of #46: only the first word of a quoted value was redacted.
        self.friction(note='dotenv: DB_PASSWORD="demo password with spaces" ignored; API_KEY=\'two words\' and token: "unterminated value')
        with open(self.ledger, encoding="utf-8") as fh:
            raw = fh.read()
        for leaked in ("demo", "with spaces", "two words", "unterminated"):
            self.assertNotIn(leaked, raw)
        self.assertIn("DB_PASSWORD=<redacted> ignored; API_KEY=<redacted> and token=<redacted>", self.rows()[0]["note"])

    def test_windows_repo_path_is_keyed_by_its_last_segment(self):
        # Delta review of #46: on Linux a Windows --repo path became the key, hiding a P1 from retro-check --repo example.
        self.friction(repo="C:\\Users\\demo\\work\\example\\", sev="P1")
        rc, out = self.cli("retro-check", "--repo", "example")
        self.assertTrue(self.last(out).startswith("action: run retro for example (1 new friction row(s), 1 P0/P1)"), out)
        self.assertEqual(self.rows()[0]["repo"], "example")

    def test_repos_sharing_a_long_prefix_count_separately(self):
        # Review of #46: names cut at 40 chars shared one count, so a retro on -b hid the P1 of -a.
        a, b = "forty-character-prefix-for-the-same-repository-a", "forty-character-prefix-for-the-same-repository-b"
        self.friction(repo=a, sev="P1")
        rc, out = self.cli("retro-check", "--repo", b)
        self.assertTrue(self.last(out).startswith("ok: no retro"), out)
        self.cli("log", "--event", "retro", "--repo", b)
        rc, out = self.cli("retro-check", "--repo", a)
        self.assertTrue(self.last(out).startswith(f"action: run retro for {a} (1 new"), out)
        self.assertTrue(self.last(out).endswith("(references/improvement.md)"), out)
        self.assertEqual({r["repo"] for r in self.rows()}, {a, b})

    def test_dispatch_cap_holds_the_fourth_group_across_batches(self):
        # Review of #46: two batch closes on one day could dispatch three groups each.
        def dispatch(ref, now="2026-11-30T10:00:00Z"):
            return self.cli("retro-check", "--repo", "my-app", "--dispatch", ref, "--now", now)
        for ref in ("retro-1", "retro-2"):  # first batch
            rc, out = dispatch(ref)
            self.assertTrue(self.last(out).startswith(f"action: dispatch {ref} ("), out)
        rc, out = dispatch("retro-3", "2026-11-30T15:00:00Z")  # second batch, same day
        self.assertIn("(3/3 for my-app in 24 h)", self.last(out))
        rc, out = dispatch("retro-4", "2026-11-30T16:00:00Z")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.last(out), "action: hold retro-4 for the next batch; rerun retro-check --repo my-app --dispatch retro-4 "
                                         "after 2026-12-01T10:00+00:00")
        rc, out = dispatch("retro-2", "2026-11-30T16:00:00Z")
        self.assertTrue(self.last(out).startswith("action: continue retro-2: already counted on 2026-11-30T10:00:00+00:00"), out)
        rc, out = dispatch("retro-1", "2026-11-30T16:00:00Z")  # a group from another repo never counts here
        rc, out = self.cli("retro-check", "--repo", "project-c", "--dispatch", "retro-9", "--now", "2026-11-30T16:00:00Z")
        self.assertTrue(self.last(out).startswith("action: dispatch retro-9 (1/3"), out)
        rc, out = dispatch("retro-4", "2026-12-01T10:30:00Z")  # retro-1 and retro-2 left the 24 h window
        self.assertTrue(self.last(out).startswith("action: dispatch retro-4 (2/3"), out)
        self.assertEqual(sum(r["event"] == "dispatch" for r in self.rows()), 5)

    def test_a_reservation_outside_the_window_rechecks_the_cap(self):
        # Delta review of #46: a group recorded yesterday (a `confirm` awaiting approval) came back as a 4th dispatch today.
        def dispatch(ref, now):
            return self.cli("retro-check", "--repo", "my-app", "--dispatch", ref, "--now", now)
        dispatch("retro-101", "2026-11-29T09:00:00Z")
        for ref in ("retro-1", "retro-2", "retro-3"):
            dispatch(ref, "2026-11-30T10:00:00Z")
        rc, out = dispatch("retro-101", "2026-11-30T11:00:00Z")
        self.assertTrue(self.last(out).startswith("action: hold retro-101 for the next batch"), out)
        rc, out = dispatch("retro-101", "2026-12-01T10:30:00Z")
        self.assertTrue(self.last(out).startswith("action: dispatch retro-101 (1/3"), out)

    def test_friction_requires_ref_and_note_and_suggests_invalid_category(self):
        rc, out = self.cli("log", "--event", "friction", "--repo", "my-app")
        self.assertEqual(rc, 1, out)
        self.assertEqual(self.last(out), "action: rerun log --event friction with --ref, --note")
        self.assertFalse(os.path.exists(self.ledger))
        rc, out = self.friction(cat="tool-econmy")
        self.assertEqual(rc, 1, out)
        self.assertEqual(self.last(out), "action: rerun log with --category tool-economy")
        self.assertFalse(os.path.exists(self.ledger))
        rc, out = self.friction(sev="P4")
        self.assertEqual(rc, 0, out)
        self.assertIn("--severity P3", out)
        self.assertEqual([(row["category"], row["severity"]) for row in self.rows()], [("tool-economy", "P3")])

    def test_retro_check_counts_rows_since_the_last_retro_of_that_repo(self):
        rc, out = self.cli("retro-check", "--repo", "my-app")
        self.assertEqual(self.last(out), "ok: no retro for my-app yet (0 new friction row(s), no P0/P1; a retro starts at 3 or any P0/P1)")
        for _ in range(2):
            self.friction()
        self.friction(repo="project-c", sev="P0")
        rc, out = self.cli("retro-check", "--repo", "my-app")
        self.assertEqual(rc, 0, out)
        self.assertTrue(self.last(out).startswith("ok: no retro for my-app yet (2 new"), out)
        self.friction(cat="navigation", sev="P3")
        rc, out = self.cli("retro-check", "--repo", "my-app")
        self.assertIn("severity: P2 2, P3 1", out)
        self.assertIn("category: tool-economy 2, navigation 1", out)
        self.assertTrue(self.last(out).startswith("action: run retro for my-app (3 new friction row(s)) in a fresh session"), out)
        self.assertTrue(self.last(out).endswith("(references/improvement.md)"), out)
        rc, out = self.cli("log", "--event", "retro", "--repo", "my-app")
        self.assertEqual(rc, 0, out)
        rc, out = self.cli("retro-check", "--repo", "my-app")
        self.assertTrue(self.last(out).startswith("ok: no retro for my-app yet (0 new"), out)
        self.assertIn("since the retro of", out)
        self.friction()
        rc, out = self.cli("retro-check", "--repo", "my-app")
        self.assertIn("1 new row(s)", out)

    def test_one_p0_or_p1_row_calls_for_a_retro(self):
        for sev, want in (("P1", "1 P0/P1"), ("P0", "2 P0/P1")):
            self.friction(repo="project-c", sev=sev)
            rc, out = self.cli("retro-check", "--repo", "project-c")
            self.assertTrue(self.last(out).startswith("action: run retro for project-c ("), out)
            self.assertIn(want, self.last(out))

    def test_retro_start_is_scoped_to_the_repo_and_a_finish_closes_it(self):
        self.friction(sev="P1")
        self.friction(sev="P1", repo="another")
        start = ("log", "--event", "retro", "--phase", "start", "--repo", "my-app",
                 "--now", "2026-11-30T10:00:00Z")
        rc, out = self.cli(*start)
        self.assertEqual(rc, 0, out)
        self.assertTrue(self.last(out).startswith("action: run retro"), out)
        for repo, expected in (("my-app", "action: retro already running (started 2026-11-30T10:00:00+00:00)"),
                               ("another", "action: run retro for another")):
            _, out = self.cli("retro-check", "--repo", repo, "--now", "2026-11-30T10:05:00Z")
            self.assertTrue(self.last(out).startswith(expected), out)
        claim = self.rows()[-1]["claim"]
        self.cli("log", "--event", "retro", "--repo", "my-app", "--claim", claim, "--now", "2026-11-30T10:10:00Z")
        _, out = self.cli("retro-check", "--repo", "my-app", "--now", "2026-11-30T10:15:00Z")
        self.assertTrue(self.last(out).startswith("ok: no retro for my-app yet (0 new"), out)

    def test_retro_start_times_out_without_consuming_the_friction(self):
        self.friction(sev="P1")
        self.cli("log", "--event", "retro", "--phase", "start", "--repo", "my-app", "--now", "2026-11-30T10:00:00Z")
        for now, expected in (("15:59:59", "action: retro already running"), ("16:00:00", "action: run retro for my-app (1 new")):
            _, out = self.cli("retro-check", "--repo", "my-app", "--now", f"2026-11-30T{now}Z")
            self.assertTrue(self.last(out).startswith(expected), out)

    def test_concurrent_retro_starts_claim_the_repo_once(self):
        args = ("log", "--event", "retro", "--phase", "start", "--repo", "my-app", "--now", "2026-11-30T10:00:00Z")
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            outcomes = list(pool.map(lambda _: self.cli(*args), range(4)))
        self.assertTrue(all(rc == 0 for rc, _ in outcomes), outcomes)
        self.assertEqual(sum(self.last(out).startswith("action: run retro") for _, out in outcomes), 1, outcomes)
        self.assertEqual(sum(self.last(out).startswith("action: retro already running") for _, out in outcomes), 3, outcomes)
        (entry,) = self.rows()
        self.assertEqual(entry["phase"], "start")

    def test_late_finish_cannot_close_a_replacement_claim(self):
        intro = ("log", "--event", "retro", "--repo", "example")
        self.cli(*intro, "--phase", "start", "--now", "2026-11-30T10:00:00Z")
        old = self.rows()[-1]["claim"]
        self.cli(*intro, "--phase", "start", "--now", "2026-11-30T16:00:00Z")
        new = self.rows()[-1]["claim"]
        self.assertNotEqual(old, new)
        late = ("--now", "2026-11-30T16:01:00Z")
        rc, out = self.cli(*intro, "--claim", old, *late)
        self.assertEqual((rc, self.last(out)), (0, "ok: retro claim already closed or replaced"))
        rc, _ = self.cli(*intro, *late)
        self.assertEqual(rc, 1)
        self.assertEqual(len(self.rows()), 2)
        _, out = self.cli("retro-check", "--repo", "example", *late)
        self.assertEqual(self.last(out), "action: retro already running (started 2026-11-30T16:00:00+00:00)")
        self.cli(*intro, "--claim", new, *late)
        self.assertEqual(self.rows()[-1]["claim"], new)

    def test_due_claim_rechecks_friction_after_the_winner_finishes(self):
        self.friction(sev="P1", repo="example")
        intro = ("log", "--event", "retro", "--repo", "example", "--now", "2026-11-30T10:00:00Z")
        self.cli(*intro, "--phase", "start", "--if-due")
        claim = self.rows()[-1]["claim"]
        self.cli(*intro, "--claim", claim)
        _, out = self.cli(*intro, "--phase", "start", "--if-due")
        self.assertEqual(self.last(out), "ok: no retro remains due for example")
        self.assertEqual(len(self.rows()), 3)

    def test_finish_keeps_friction_appended_since_the_claim(self):
        ledger_time = ("--repo", "example", "--now", "2026-11-30T10:00:00Z")
        friction = ("log", "--event", "friction", "--category", "tool-economy", *ledger_time)
        retro = ("log", "--event", "retro", *ledger_time)
        self.cli(*friction, "--ref", "before", "--severity", "P1", "--note", "before claim")
        self.cli(*retro, "--phase", "start", "--if-due")
        claim = self.rows()[-1]["claim"]
        self.cli(*friction, "--ref", "during", "--severity", "P0", "--note", "during retro")
        self.cli("log", "--event", "retro", "--repo", "example", "--claim", claim, "--now", "2026-11-30T10:15:00Z")
        rc, out = self.cli("retro-check", "--repo", "example", "--now", "2026-11-30T10:16:00Z", "--full")
        self.assertEqual(rc, 0, out)
        self.assertIn("since the retro of 2026-11-30T10:00:00+00:00", out)
        self.assertIn("during retro", out)
        self.assertNotIn("before claim", out)
        self.assertTrue(self.last(out).startswith("action: run retro for example (1 new friction row(s), 1 P0/P1)"), out)

    def test_windows_lock_failure_reports_one_decision_and_keeps_the_ledger(self):
        args = orch.build_parser().parse_args(["log", "--event", "retro", "--repo", "example", "--phase", "start",
                                               "--ledger", self.ledger])
        msvcrt = mock.Mock(LK_LOCK=1)
        msvcrt.locking.side_effect = OSError("lock unavailable")
        with mock.patch.object(orch.os, "name", "nt"), mock.patch.dict(sys.modules, {"msvcrt": msvcrt}):
            rc, out = _run(orch.log_cmd, args)
        self.assertEqual(rc, 1, out)
        self.assertIn("lock unavailable", out)
        self.assertTrue(self.last(out).startswith("error: 1 problem(s); action: "), out)
        self.assertFalse(os.path.exists(self.ledger))

    def test_friction_and_retro_rows_stay_out_of_history(self):
        _write(self.ledger, '{"event":"friction","repo":"r","ref":"PR-1","category":"no-ops","severity":"P3","note":"n"}\n'
                            '{"event":"retro","repo":"r"}\n{"event":"dispatch","repo":"r","ref":"retro-1"}\n')
        p = run_cli(ORCH, "history", "--ledger", self.ledger, "--assets", os.path.join(self.tmp.name, "none.yaml"),
                    stdout=subprocess.PIPE, universal_newlines=True)
        self.assertEqual(p.stdout.strip(), "ok: 0 ref(s); 0 pending follow-up(s)")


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


class TestManualResetAndApprovedEmergency(unittest.TestCase):
    SOL = "codex:gpt-6-2-sol"
    OPUS = "claudeAgent:claude-opus-5-5"
    NOW = "2026-11-20T21:00:00Z"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.assets = os.path.join(tmp.name, "assets.yaml")
        self.catalog = orch.load_file(CATALOG_PATH)
        self.config = {
            "preferences": {},
            "providers": [
                {"id": "codex", "status": "low", "used_percent": 93},
                {"id": "claudeAgent", "policy": "preserve", "used_percent": 25},
            ],
        }

    def cli(self, command, *args):
        lines = [f"preferences: {json.dumps(self.config['preferences'])}", "providers:"]
        for provider in self.config["providers"]:
            lines.append(f"  - id: {provider['id']}")
            for key, value in provider.items():
                if key != "id":
                    lines.append(f"    {key}: {json.dumps(value)}")
        _write(self.assets, "\n".join(lines) + "\n")
        proc = run_cli(
            ORCH, command, "--assets", self.assets, "--now", self.NOW, *args,
            capture_output=True, text=True,
        )
        self.assertEqual(proc.stderr, "")
        return proc.returncode, proc.stdout

    def selection(self, complexity, *args, command="select"):
        return self.cli(command, "--role", "implementer", "--available", f"{self.SOL},{self.OPUS}",
                        "--complexity", complexity, "--risk", "medium", *args)

    def test_low_manual_reset_pool_ranks_as_normal_but_keeps_status(self):
        rc, out = self.selection("hard")
        self.assertEqual(rc, 0, out)
        self.assertIn("dispatch claudeAgent/", out)
        self.config["providers"][0]["manual_reset"] = True
        rc, out = self.selection("hard", "--full")
        self.assertEqual(rc, 0, out)
        self.assertIn("dispatch codex/", out)
        self.assertIn("status low", out)
        rc, out = self.selection("hard", "--fail-on-low")
        self.assertEqual(rc, 0, out)
        self.assertIn("dispatch claudeAgent/", out)

    def test_manual_reset_select_names_fallback(self):
        self.config["providers"][0].update(status="exhausted", manual_reset=True)
        rc, out = self.selection("hard")
        self.assertEqual(rc, 3, out)
        self.assertIn("manual reset for codex", out)
        self.assertIn("orch.py status codex ok", out)
        self.assertIn("dispatch claudeAgent/", out)
        self.assertEqual(sum(line.startswith("action:") for line in out.splitlines()), 1)

    def test_select_skips_reset_if_anthropic_wins_ui_or_family_preference(self):
        self.config["providers"][0].update(status="exhausted", manual_reset=True)
        available = f"{self.SOL},{self.OPUS},claudeAgent:claude-sonnet-5-5"
        for preference in (("--ui",), ("--prefer-family", "anthropic")):
            with self.subTest(preference=preference):
                rc, out = self.cli("select", "--role", "implementer",
                                   "--complexity", "standard", "--risk", "medium",
                                   "--available", available, *preference)
                self.assertEqual(rc, 0, out)
                self.assertIn("dispatch claudeAgent/", out)
                self.assertNotIn("manual reset", out)

    def test_select_skips_reset_if_cross_family_reviewer_wins(self):
        self.config["providers"][0].update(status="exhausted", manual_reset=True)
        rc, out = self.cli(
            "select", "--role", "reviewer", "--implementer", "gpt-6-2-sol",
            "--complexity", "standard", "--risk", "medium",
            "--available", f"{self.SOL},{self.OPUS},claudeAgent:claude-sonnet-5-5",
        )
        self.assertEqual(rc, 0, out)
        self.assertIn("dispatch reviewer claudeAgent/", out)
        self.assertNotIn("manual reset", out)

    def test_select_asks_only_if_reset_provider_has_no_usable_tier_model(self):
        self.config["providers"][0].update(status="ok", manual_reset=True, groups=[
            {"name": "sol", "models": ["gpt-6-2-sol"], "status": "exhausted"},
        ])
        rc, out = self.selection("hard")
        self.assertEqual(rc, 3, out)
        self.assertIn("clear the reset group's or model's exhaustion", out)
        rc, out = self.cli("select", "--complexity", "hard", "--risk", "medium",
                           "--available", f"{self.SOL},codex:claude-opus-5-5,{self.OPUS}")
        self.assertEqual(rc, 0, out)
        self.assertIn("dispatch codex/", out)

    def test_exhaust_manual_reset_names_fallback(self):
        self.config["providers"][0]["manual_reset"] = True
        rc, out = self.selection("hard", "codex", "limit reached", command="exhaust")
        self.assertEqual(rc, 3, out)
        self.assertIn("manual reset for codex", out)
        self.assertIn("if the user declines or does not respond, dispatch claudeAgent/", out)
        self.assertEqual(orch.load_file(self.assets)["providers"][0]["status"], "exhausted")
        self.assertEqual(sum(line.startswith("action:") for line in out.splitlines()), 1)

    def test_approved_effort_meets_t4_and_respects_caps_and_model_gate(self):
        self.config["providers"][0]["manual_reset"] = True
        rc, out = self.selection("frontier")
        self.assertEqual(rc, 0, out)
        self.assertIn("dispatch claudeAgent/", out)
        self.config["preferences"]["approved_emergency"] = ["gpt-6-2-sol@max", "gpt-6-2-astra@max"]
        rc, out = self.selection("frontier")
        self.assertEqual(rc, 0, out)
        self.assertIn("dispatch codex/gpt-6-2-sol @ max", out)
        rows, _, _ = orch.candidates(self.catalog, self.config, [self.SOL, "codex:gpt-6-2-astra"],
                                     57, orch.FLOORS, orch.get_now(self.NOW), max_effort="xhigh")
        self.assertEqual(rows, [])
        astra = next(m for m in self.catalog["models"] if m["id"] == "gpt-6-2-astra")
        astra.update(rating="rated", scores={"max": 100})
        rows, _, _ = orch.candidates(self.catalog, self.config, ["codex:gpt-6-2-astra"],
                                     0, orch.FLOORS, orch.get_now(self.NOW))
        self.assertEqual(rows, [])

    def test_reviewer_uses_approved_tier_meeting_effort(self):
        args = ("--role", "reviewer", "--complexity", "frontier", "--risk", "medium",
                "--implementer", "claude-sonnet-5-5", "--available", f"{self.SOL},{self.OPUS}")
        rc, out = self.cli("select", *args)
        self.assertEqual(rc, 0, out)
        self.assertIn("dispatch reviewer claudeAgent/", out)
        self.config["preferences"]["approved_emergency"] = ["gpt-6-2-sol@max"]
        rc, out = self.cli("select", *args)
        self.assertEqual(rc, 0, out)
        self.assertIn("dispatch reviewer codex/gpt-6-2-sol @ max", out)

    def test_escalate_approved_effort_dispatches_without_asking(self):
        args = ("--current", self.SOL + "@xhigh", "--cause", "rework", "--ref", "PR-1", "--dry-run")
        rc, out = self.selection("frontier", *args, command="escalate")
        self.assertEqual(rc, 0, out)
        self.assertIn("claudeAgent/claude-opus-5-5 @ xhigh", out)
        self.config["preferences"]["approved_emergency"] = ["gpt-6-2-sol@max"]
        rc, out = self.selection("frontier", *args, command="escalate")
        self.assertEqual(rc, 0, out)
        self.assertIn("-> codex/gpt-6-2-sol @ max", out)
        self.assertNotIn("ask the user once", out)

    def test_check_rejects_unknown_model_and_non_emergency_effort(self):
        self.config["preferences"]["approved_emergency"] = ["unknown@max", "gpt-6-2-sol@high"]
        rc, out = self.cli("check")
        self.assertNotEqual(rc, 0, out)
        self.assertIn("unknown@max", out)
        self.assertIn("gpt-6-2-sol@high", out)

    def test_model_and_provider_approvals_unlock_rated_models_in_scope(self):
        astra = next(m for m in self.catalog["models"] if m["id"] == "gpt-6-2-astra")
        astra.update(rating="rated", scores={"high": 80, "max": 100})
        self.config["providers"].append({"id": "codex-other", "family": "openai"})
        pairs = ["codex:gpt-6-2-astra", "codex-other:gpt-6-2-astra"]
        now = orch.get_now(self.NOW)
        for grant, expected in (("codex:*", pairs[:1]), ("gpt-6-2-astra", pairs)):
            self.config["preferences"]["approved_emergency"] = [grant]
            rows, _, _ = orch.candidates(self.catalog, self.config, pairs, 90, orch.FLOORS, now)
            self.assertEqual([row["pair"] for row in rows], expected)
            self.assertTrue(all(row["effort"] == "max" for row in rows))
        astra["rating"] = "unrated"
        rows, notes, _ = orch.candidates(self.catalog, self.config, pairs, 0, orch.FLOORS, now)
        self.assertEqual(rows, [])
        self.assertIn("unrated -> research once", notes[0])

    def test_offset_approvals_expire_at_the_boundary_and_probe_prunes_them(self):
        self.config["providers"] = [{"id": "pool", "family": "openai"}]
        grants = ["gpt-6-2-sol@max", {"target": "pool:*", "until": "2026-11-20T16:00:00-05:00"}]
        self.config["preferences"].update(approved_emergency=grants, below_tier="wait")
        rc, out = self.cli("probe")
        self.assertEqual(rc, 0, out)
        self.assertIn("expired approval: approved_emergency pool:*", out)
        prefs = orch.load_file(self.assets)["preferences"]
        self.assertEqual(prefs, {"approved_emergency": grants[:1], "below_tier": "wait"})
        self.assertTrue(out.splitlines()[-1].startswith("action:"))

    def test_reset_approval_is_pinned_before_probe_replaces_the_sample(self):
        self.config["providers"] = [{"id": "codex", "probe": {"kind": "codex"}}]
        self.config["preferences"]["approved_emergency"] = [{"target": "codex:*", "until": "reset"}]
        args = ("--complexity", "frontier", "--risk", "medium", "--available", self.SOL)
        rc, out = self.cli("select", *args)
        self.assertNotIn(" @ max ", out)
        self.assertIn("note: approved_emergency codex:* (reset) is pending; run probe", out)
        first = "2026-11-20T22:00:00+00:00"
        second = "2026-11-21T03:00:00+00:00"

        def run_probe(reset, now):
            with mock.patch.object(orch, "probe_codex", return_value=(
                {"used_percent": 10, "window": "5h", "resets_at": reset}, None,
            )), contextlib.redirect_stdout(io.StringIO()) as output:
                rc = orch.probe(orch.build_parser().parse_args(["probe", "--assets", self.assets, "--now", now]))
            self.assertEqual(rc, 0, output.getvalue())
            return output.getvalue()

        run_probe(first, self.NOW)
        prefs = orch.load_file(self.assets)["preferences"]
        self.assertEqual(prefs["approved_emergency"][0]["until"], first)
        # The CLI fixture rewrites its input between calls. Use the recorded sample for this selection.
        self.config = orch.load_file(self.assets)
        rc, out = self.cli("select", *args)
        self.assertEqual(rc, 0, out)
        self.assertIn(" @ max ", out)
        self.assertNotIn("is pending", out)
        self.assertIn("expired approval: approved_emergency codex:*", run_probe(second, first))
        self.assertEqual(orch.load_file(self.assets)["preferences"]["approved_emergency"], [])

    def test_group_resets_scope_model_approvals_and_provider_wildcards(self):
        near = "2026-11-20T21:10:00+00:00"
        far = "2026-11-20T22:00:00+00:00"
        self.config["providers"] = [{"id": "relay", "groups": [
            {"name": "A", "models": ["gpt-6-2-sol"], "windows": [{"resets_at": far}]},
            {"name": "B", "models": ["claude-opus-5-5"], "resets_at": near},
        ]}]
        now = orch.get_now("2026-11-20T21:30:00Z")
        for target, expected in (("gpt-6-2-sol@max", 1), ("relay:*", 0)):
            self.config["preferences"]["approved_emergency"] = [{"target": target, "until": "reset"}]
            rc, out = self.cli("probe")
            self.assertEqual(rc, 0, out)
            saved = orch.load_file(self.assets)
            rows, _, _ = orch.candidates(self.catalog, saved, ["relay:gpt-6-2-sol"],
                                         57, orch.FLOORS, now)
            self.assertEqual(len(rows), expected)

    def test_probe_binds_new_grants_after_replacing_stale_observations(self):
        self.config["providers"][0].update(
            service_tier="fast-when-approved", resets_at="2026-11-20T20:00:00Z", window="5h",
        )
        self.config["preferences"].update(
            approved_emergency=[{"target": "codex:*", "until": "reset"}],
            approved_fast=[{"target": "codex", "until": "reset:7d"}],
        )
        args = ("--complexity", "frontier", "--risk", "low", "--available", self.SOL)
        rc, out = self.cli("select", *args)
        self.assertNotIn("dispatch codex/", out)
        soon = "2026-11-20T22:00:00+00:00"
        later = "2026-11-21T03:00:00+00:00"
        windows = [{"used_percent": 10, "window": label, "resets_at": deadline}
                   for label, deadline in (("5h", soon), ("7d", later))]
        with mock.patch.object(orch, "probe_codex", return_value=({**windows[0], "windows": windows}, None)):
            with contextlib.redirect_stdout(io.StringIO()) as output:
                rc = orch.probe(orch.build_parser().parse_args(["probe", "--assets", self.assets, "--now", self.NOW]))
        self.assertEqual(rc, 0, output.getvalue())
        self.assertNotIn("expired approval", output.getvalue())
        self.config = orch.load_file(self.assets)
        prefs = self.config["preferences"]
        self.assertEqual(prefs["approved_emergency"][0]["until"], soon)
        self.assertEqual(prefs["approved_fast"][0]["until"], later)
        rc, out = self.cli("select", *args)
        self.assertEqual(rc, 0, out)
        self.assertIn("service_tier=fast", out)
        # The short-window expiry must not move to the still-future weekly boundary.
        res = orch.candidates(self.catalog, self.config, [self.SOL], 57, orch.FLOORS, orch.get_now(soon))
        self.assertEqual(res[0], [])

    def test_named_reset_waits_for_its_window(self):
        self.config["providers"] = [{"id": "pool", "window": "5h", "resets_at": "2026-11-20T22:00:00Z"}]
        grants = [{"target": "pool:*", "until": "reset:7d"}]
        self.config["preferences"]["approved_emergency"] = grants
        rc, out = self.cli("probe")
        self.assertEqual(rc, 0, out)
        self.assertEqual(orch.load_file(self.assets)["preferences"]["approved_emergency"], grants)

    def test_check_warns_about_unlisted_provider_approval_targets(self):
        self.config["preferences"].update(approved_emergency=["missing:*", "codex:*"],
                                         approved_fast=[{"target": "missing", "until": "reset:7d"}])
        rc, out = self.cli("check")
        self.assertEqual(rc, 0, out)
        self.assertIn("warning:", out)
        self.assertIn("missing", out)
        self.assertNotIn("codex", out)
        self.assertTrue(out.splitlines()[-1].startswith("ok:"))

    def test_check_warns_only_about_unknown_windows_for_the_grants_scope(self):
        self.config["providers"] = [
            {"id": "pool-a", "groups": [
                {"name": "one", "models": ["gpt-6-2-sol"], "windows": [{"window": "2h"}]},
                {"name": "two", "models": ["claude-opus-5-5"], "windows": [{"window": "3h"}]},
            ]},
            {"id": "pool-b", "windows": [{"window": "4h"}]},
        ]
        self.config["preferences"].update(
            approved_emergency=[{"target": "gpt-6-2-sol@max", "until": until}
                                for until in ("reset:weekly", "reset:120m", "reset:3h")],
            approved_fast=[{"target": "pool-a", "until": until}
                           for until in ("reset:3h", "reset:4h", "reset:7days")],
        )
        rc, out = self.cli("check")
        self.assertEqual(rc, 0, out)
        warnings = [line for line in out.splitlines() if line.startswith("warning: unknown approval reset")]
        self.assertEqual(len(warnings), 1, out)
        for label in ("approved_emergency gpt-6-2-sol@max (reset:3h)",
                      "approved_fast pool-a (reset:4h)", "approved_fast pool-a (reset:7days)"):
            self.assertIn(label, warnings[0])
        self.assertEqual(warnings[0].count("(reset:"), 3, out)

    def test_select_reports_only_pending_grants_that_change_its_decision(self):
        catalog = os.path.join(os.path.dirname(self.assets), "catalog.yaml")
        with open(CATALOG_PATH, encoding="utf-8") as original:
            _write(catalog, original.read().replace("codex: {fast_quota_multiplier: 2.5, standard_service_tiers: [default, standard, flex, auto], t3_tier_option: serviceTier}",
                                                   "pool-a: {fast_quota_multiplier: 2.5}\n  pool-b: {fast_quota_multiplier: 2.5}"))
        self.config["providers"] = [
            {"id": "pool-a", "service_tier": "fast-when-approved", "policy": "normal"},
            {"id": "pool-b", "service_tier": "fast-when-approved", "policy": "preserve"},
            {"id": "pool-c", "pay_per_use": True},
        ]
        self.config["preferences"].update(
            approved_fast=[{"target": pool, "until": "reset:5h"} for pool in ("pool-a", "pool-b")],
            approved_emergency=[{"target": "pool-c:*", "until": "reset"}],
        )
        rc, out = self.cli("select", "--catalog", catalog, "--complexity", "standard", "--risk", "low",
                           "--available", "pool-a:gpt-6-2-sol,pool-b:gpt-6-2-sol,pool-c:gpt-6-2-astra")
        self.assertEqual(rc, 0, out)
        self.assertEqual(out.count("is pending; run probe"), 1, out)
        self.assertIn("note: approved_fast pool-a (reset:5h) is pending", out)
        self.assertIn("dispatch pool-a/gpt-6-2-sol", out.splitlines()[-1])
        self.assertIn("service_tier=default", out.splitlines()[-1])
        self.assertEqual(orch.load_file(self.assets)["preferences"], self.config["preferences"])

    def test_custom_pool_multiplier_is_used_by_select_and_log(self):
        catalog = os.path.join(os.path.dirname(self.assets), "catalog.yaml")
        with open(CATALOG_PATH, encoding="utf-8") as original:
            _write(catalog, original.read().replace("codex: {fast_quota_multiplier: 2.5, standard_service_tiers: [default, standard, flex, auto], t3_tier_option: serviceTier}",
                                                    "pool-a: {fast_quota_multiplier: 3.2}"))
        self.config["providers"] = [
            {"id": "pool-a", "family": "openai", "service_tier": "fast-when-approved",
             "resets_at": "2026-11-20T22:00:00Z"},
            {"id": "pool-b", "family": "openai", "service_tier": "fast-when-approved",
             "resets_at": "2026-11-20T23:00:00Z"},
        ]
        self.config["preferences"]["approved_fast"] = [
            {"target": "pool-a", "until": "reset"},
        ]
        rc, out = self.cli("probe", "--catalog", catalog)
        self.assertEqual(rc, 0, out)
        self.config = orch.load_file(self.assets)
        for provider, tier in (("pool-a", "fast, quota_multiplier=3.2"), ("pool-b", "default")):
            rc, out = self.cli("select", "--catalog", catalog, "--complexity", "standard", "--risk", "low",
                               "--available", f"{provider}:gpt-6-2-sol")
            self.assertEqual(rc, 0, out)
            self.assertIn(f"(service_tier={tier})", out.splitlines()[-1])
        ledger = os.path.join(os.path.dirname(self.assets), "decision.jsonl")
        rc, out = self.cli("log", "--catalog", catalog, "--ledger", ledger, "--event", "select", "--repo", "demo",
                           "--complexity", "standard", "--risk", "low", "--provider", "pool-b",
                           "--model", "gpt-6-2-sol", "--effort", "low", "--effective", "pool-a:gpt-6-2-sol@low",
                           "--service-tier", "fast")
        self.assertEqual(rc, 0, out)
        with open(ledger, encoding="utf-8") as fh:
            self.assertEqual(json.load(fh)["quota_multiplier"], 3.2)

    def test_probe_expires_both_grant_types_in_block_yaml_and_keeps_siblings(self):
        deadline = "2026-11-20T16:00:00-05:00"
        _write(self.assets, f"""version: 1
preferences:
  approved_emergency: # owner approvals
  - gpt-6-2-sol@max
  # A one-time grant.
  - target: "pool:*"
    until: {deadline}
  # Keep this separator.
  below_tier: wait # keep this setting
  approved_fast: [{{target: pool, until: {deadline}}}]
providers:
  - id: pool
    service_tier: fast-when-approved
""")
        p = run_cli(ORCH, "probe", "--assets", self.assets, "--now", self.NOW, capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(p.stdout.count("expired approval:"), 2)
        self.assertEqual(orch.load_file(self.assets)["preferences"],
                         {"approved_emergency": ["gpt-6-2-sol@max"], "below_tier": "wait", "approved_fast": []})
        with open(self.assets, encoding="utf-8") as fh:
            source = fh.read()
        self.assertIn("approved_emergency: # owner approvals", source)
        self.assertIn("  # Keep this separator.\n  below_tier: wait # keep this setting", source)

    def test_expiry_write_keeps_a_concurrent_provider_update(self):
        _write(self.assets, """preferences:
  approved_emergency: [{target: "pool:*", until: 2026-11-20T20:00:00Z}]
providers:
  - id: pool
    status: ok
""")
        now = orch.get_now(self.NOW)
        writing, proceed = threading.Event(), threading.Event()
        atomic_text = orch._atomic_text

        def hold_expiry_write(path, source):
            if "approved_emergency: []" in source and not writing.is_set():
                writing.set()
                if not proceed.wait(5):
                    raise TimeoutError("test did not release the expiry write")
            atomic_text(path, source)

        with mock.patch.object(orch, "_atomic_text", side_effect=hold_expiry_write):
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
                expiry = executor.submit(orch._refresh_approvals, self.assets, self.catalog, now)
                self.assertTrue(writing.wait(5))
                status = executor.submit(orch.edit_provider, self.assets, "pool", {"status": "low"}, now)
                try:
                    status.result(timeout=0.5)
                except concurrent.futures.TimeoutError:
                    pass
                finally:
                    proceed.set()
                status.result()
                expiry.result()
        config = orch.load_file(self.assets)
        self.assertEqual(config["providers"][0]["status"], "low")
        self.assertEqual(config["preferences"]["approved_emergency"], [])

    def test_check_validates_approval_shape_deadline_and_service_tier(self):
        self.config["providers"][0]["service_tier"] = "turbo"
        self.config["preferences"].update(
            approved_emergency=[{"target": "codex:*", "until": "2026-11-20T22:00:00"},
                                {"target": "codex:*", "expiry": "reset"}, "missing:**",
                                {"target": "codex:*", "until": "reset:"}],
            approved_fast=[{"target": "codex", "until": None}],
        )
        rc, out = self.cli("check")
        self.assertEqual(rc, 1, out)
        for detail in ("ISO 8601", "expiry", "missing:**", "approved_fast", "service_tier"):
            self.assertIn(detail, out)
        self.assertTrue(out.splitlines()[-1].startswith("error:"))

    def test_fast_dispatch_and_ledger_keep_effective_tier_and_multiplier(self):
        self.config["providers"][0]["service_tier"] = "fast-when-approved"
        self.config["preferences"]["approved_fast"] = [{"target": "codex", "until": "2026-11-20T22:00:00Z"}]
        args = ("--complexity", "standard", "--risk", "low", "--available", self.SOL)
        rc, out = self.cli("select", *args)
        self.assertEqual(rc, 0, out)
        self.assertIn("service_tier=fast", out.splitlines()[-1])
        self.assertIn("quota_multiplier=2.5", out.splitlines()[-1])

        ledger = os.path.join(os.path.dirname(self.assets), "decision.jsonl")
        common = ("--repo", "demo", "--ref", "work", "--ledger", ledger)
        rc, out = self.cli("log", "--event", "select", *common, "--complexity", "standard", "--risk", "low",
                           "--provider", "codex", "--model", "gpt-6-2-sol", "--effort", "medium", "--service-tier", "fast")
        self.assertEqual(rc, 0, out)
        rc, out = self.cli("log", "--event", "complete", *common, "--outcome", "ok")
        self.assertEqual(rc, 0, out)
        with open(ledger, encoding="utf-8") as fh:
            rows = [json.loads(line) for line in fh]
        self.assertEqual([(row["service_tier"], row["quota_multiplier"]) for row in rows], [("fast", 2.5)] * 2)

        self.config["preferences"]["approved_fast"][0]["until"] = self.NOW
        rc, out = self.cli("select", *args)
        self.assertEqual(rc, 0, out)
        self.assertIn("service_tier=default", out.splitlines()[-1])
        self.config["providers"][0]["service_tier"] = "fast"
        rc, out = self.cli("select", *args)
        self.assertEqual(rc, 0, out)
        self.assertIn("service_tier=fast", out.splitlines()[-1])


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

    def test_history_tolerates_invalid_assets(self):
        with tempfile.TemporaryDirectory() as tmp:
            assets = Path(tmp, "assets.yaml")
            assets.write_text("providers: [{id: example, policy: low}]\n")
            result = self.cli("history", "--assets", str(assets))
            self.assertEqual(result.returncode, 0, result.stdout)
            self.assertIn("providers[example].policy", result.stdout)
            self.assertIn(f"fix {assets} and rerun", result.stdout)
            result = self.cli("history", "--ref", "missing", "--assets", str(assets))
            self.assertEqual(result.returncode, 1)
            self.assertEqual(result.stdout.count("action:"), 1)
            self.assertIn("rerun history without --ref", result.stdout.splitlines()[-1])

    def test_non_selection_commands_tolerate_provider_enum_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            assets = Path(tmp, "assets.yaml")
            for command in ("surface", "followups"):
                with self.subTest(command=command):
                    assets.write_text("providers: [{id: example, policy: normal}]\n")
                    baseline = self.cli(command, "--assets", str(assets))
                    self.assertEqual(baseline.returncode, 0, baseline.stdout + baseline.stderr)
                    assets.write_text("providers: [{id: example, policy: low}]\n")
                    result = self.cli(command, "--assets", str(assets))
                    self.assertEqual(result.returncode, baseline.returncode, result.stdout + result.stderr)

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

    def test_invalid_assets_policy_names_file_key_and_choices(self):
        with tempfile.TemporaryDirectory() as tmp:
            assets = Path(tmp, "custom.yaml")
            assets.write_text("providers: [{id: example, policy: low, status: invalid}]\n")
            for command in ("check", "select"):
                with self.subTest(command=command):
                    result = self.cli(command, "--assets", str(assets), "--available", "codex:gpt-6-2-sol")
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(
                        f"{assets}: providers[example].policy: 'low' not in ending|spend-first|normal|preserve|avoid",
                        result.stdout,
                    )
                    self.assertIn("providers[example].status: 'invalid' not in ok|low|exhausted", result.stdout)
                    if command == "select":
                        self.assertTrue(result.stdout.rstrip().endswith(f"action: fix {assets} and rerun"))


if __name__ == "__main__":
    unittest.main()
