import json
import os
import subprocess
import tempfile
import unittest
from unittest import mock

from tests._isolation import isolate_module
from tests._orch_test_support import FIXTURE_PATH, _exh, _fu, _grouped_ag, _probe, _run, _sel, _write, orch

setUpModule = isolate_module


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

    def test_b2_stage_high_risk_reviewer_falls_back_to_same_model_and_holds_only_when_all_tier_exhausted(self):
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
            self.assertIn("same-model, fresh context", out)
            self.assertIn("dispatch reviewer antigravity/gemini-4-neon @ high", out)
            self.assertNotIn("degrad", out.lower())
            self.assertFalse(orch.load_file(ap).get("followups"))

            _write(
                ap,
                "version: 1\npreferences:\n  below_tier: stage\nproviders:\n"
                "  - id: antigravity\n    status: exhausted\n    exhausted_until: 2026-11-23T09:00:00+00:00\n"
                "  - id: claude\n    status: exhausted\n    exhausted_until: 2026-11-23T08:00:00+00:00\n"
                "  - id: codex\n    status: ok\n",
            )
            rc2, out2 = _run(orch.select, _sel(ap, avail, implementer="gemini-4-neon", ref="rev-high-1"))
            self.assertEqual(rc2, 4, out2)
            self.assertIn("NO REVIEWER", out2)
            self.assertEqual(orch.load_file(ap)["followups"][0]["kind"], "resume")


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
