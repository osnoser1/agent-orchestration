import contextlib
import copy
import io
import json
import os
import subprocess
import tempfile
import unittest
from unittest import mock

from tests._isolation import isolate_module
from tests._orch_test_support import ANTIGRAVITY_ULTRA, CATALOG_PATH, FIXTURE_PATH, _Args, _run, _write, orch, _assert_none_due, _sel, _exh, _fu

setUpModule = isolate_module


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

    def test_skips_buckets_with_unrepresentable_numbers_or_dates(self):
        for bucket in (
            {"remaining_fraction": 0, "reset_time": "9999-12-31T23:59:59-12:00"},
            {"remaining_fraction": 10**400},
        ):
            with self.subTest(bucket=bucket):
                data = {"groups": [{"name": "Sampled", "buckets": [
                    {"remaining_fraction": 0.8, "window": "5h"}, bucket,
                ]}]}
                result, err = orch.parse_antigravity_usage(data, self.now, catalog=self.catalog)
                self.assertIsNone(err)
                group, = result["groups"]
                self.assertEqual((group["used_percent"], group["window"]), (20, "5h"))
                self.assertEqual(len(group["windows"]), 1)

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


class TestRetroSelectionRules(unittest.TestCase):
    """An individual quota locks one model (C3), weak candidates rank last on T3+ (C2), a degraded high-risk review queues a
    cross-family re-review (C6), and the orchestrator's findings trigger without a same-provider rung continues (C4)."""

    PROVIDERS = (
        "version: 1\nproviders:\n"
        "  - id: antigravity\n    status: ok\n"
        "  - id: claudeAgent\n    status: ok\n"
        "  - id: codex\n    status: ok\n"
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
        _write(self.assets, ANTIGRAVITY_ULTRA)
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
            _write(self.assets, ANTIGRAVITY_ULTRA)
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
        _write(self.assets, ANTIGRAVITY_ULTRA.replace("    status: ok\n    probe:", "    status: ok\n    policy: normal\n    probe:")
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
        good = ANTIGRAVITY_ULTRA.replace("        window: 7d\n        resets_at:", f"        window: 7d\n        exhausted_models: {{gemini-4-argon: {self.UNTIL}}}\n        resets_at:")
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
                                      implementer="claudeAgent:claude-sonnet-5-5", full=False, **kw))

    def test_high_risk_single_family_review_uses_fresh_context_without_followup(self):
        for options in ({"ref": "PR-X"}, {}):
            rc, out = self.review("claudeAgent:claude-opus-5-5", **options)
            self.assertEqual(rc, 0, out)
            self.assertIn("use a fresh review context", out)
            self.assertNotIn("degrad", out)
        self.assertFalse(orch.load_file(self.assets).get("followups"))

    def test_defer_refuses_when_single_family_reviewer_is_usable(self):
        args = dict(ref="PR-X", role="reviewer", complexity="hard", risk="high", coordination=None,
                    available="claudeAgent:claude-opus-5-5", implementer="claudeAgent:claude-sonnet-5-5",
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
