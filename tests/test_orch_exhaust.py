import contextlib
import io
import os
import sys
import tempfile
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from tests._isolation import isolate_module
from tests._orch_test_support import CATALOG_PATH, _Args, _DeferExhaustFixture, _OrchCliFixture, orch, _assert_none_due, _run_orch

setUpModule = isolate_module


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
                    catalog=self.catalog,
                    assets=orch.load_file(assets_path),
                    now=orch.get_now("2026-11-25T00:05:00Z"),
                    need="provider:claude-extra",
                    available=["claude-extra:claude-opus-5-5"],
                ),
                [],
            )
            self.assertEqual(
                orch.find_usable_in_available(
                    catalog=self.catalog,
                    assets=orch.load_file(assets_path),
                    now=orch.get_now("2026-11-25T00:05:00Z"),
                    need="claude-extra",
                    available=["claude-extra:claude-opus-5-5"],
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


class TestExhaustNext(_DeferExhaustFixture, unittest.TestCase):
    """Exhaust and cross-command selection handoffs."""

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
        self.assertIn("[note] same-family review:", out)
        self.assertNotIn("degrad", out.lower())
        last = out.strip().splitlines()[-1]
        self.assertEqual(
            last,
            "action: dispatch reviewer claudeAgent/claude-sonnet-5-5 @ high (service_tier=default) now; use a fresh review context",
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

        # Exhaust the last remaining provider with a per-conversation ref, preserving current-task.
        rc2, out2 = self._exhaust(
            ap,
            "codex",
            "You've hit your usage limit · resets Nov 22, 6:50am (UTC)",
            is_self=True,
            coordination=2,
            available="claudeAgent:claude-opus-5-5,codex:gpt-6-2-sol",
            ref=None,
            run_id="thread-test",
        )
        self.assertEqual(rc2, 4, out2)
        self.assertIn("codex: exhausted until 2026-11-22T06:50:00+00:00", out2)
        self.assertIn("followup recorded: [resume] orchestrator-self", out2)
        last2 = out2.strip().splitlines()[-1]
        self.assertEqual(last2, "action: hold until 2026-11-22T06:52:00+00:00; schedule this conversation's resume and pause any supervision schedule until then")
        by_ref = {fu["ref"]: fu for fu in (orch.load_file(ap).get("followups") or [])}
        self.assertIn("current-task", by_ref)
        self.assertEqual(by_ref["current-task"]["after"], "2026-11-25T00:00:00+00:00")
        self.assertIn("orchestrator-self-thread-test", by_ref)
        self.assertEqual(by_ref["orchestrator-self-thread-test"]["after"], "2026-11-22T06:52:00+00:00")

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

        # exhaust with --ui / --below-tier without core selection args (silently dropped -> error)
        for extra in ({"ui": True}, {"below_tier": "wait"}):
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

    def test_usage_lists_exhaust_role_orchestrator_form(self):
        usage = orch.__doc__.split("Exit codes")[0]
        exhaust_usage = usage[usage.index("orch.py exhaust"):usage.index("orch.py status")]
        self.assertIn("--role orchestrator --coordination 0|1|2 --available ...", exhaust_usage)
        self.assertIn("--self --coordination 0|1|2 --available ...", exhaust_usage)


class TestExhaustCompactIdentity(_OrchCliFixture):
    def test_ref_without_selection_is_recorded_and_output_stays_compact(self):
        self.write_assets(providers="providers:\n  - id: pool\n")
        out = self.cli("exhaust", "pool", "usage limit reached", "--ref", "item")
        self.assertEqual(self.rows()[-1]["ref"], "item")
        lines = out.splitlines()
        self.assertTrue(lines[0].startswith("pool: exhausted until "))
        self.assertTrue(lines[-1].startswith("action:"))
        self.assertLessEqual(len(lines), 5)
        self.assertLessEqual(len(self.cli("exhaust", "--help").splitlines()), 25)

    def test_unreadable_policy_does_not_block_quota_reporting(self):
        self.write_assets(providers="providers:\n  - id: pool\n")
        (self.root / ".agents").mkdir()
        (self.root / ".agents" / "orchestration.md").symlink_to("missing-policy")
        out = self.cli("exhaust", "pool", "usage limit reached")
        self.assertEqual(self.rows()[-1]["signature"], "quota:pool:provider")
        self.assertTrue(out.splitlines()[0].startswith("pool: exhausted until "))
        self.assertTrue(out.splitlines()[-1].startswith("action:"))


if __name__ == "__main__":
    unittest.main()
