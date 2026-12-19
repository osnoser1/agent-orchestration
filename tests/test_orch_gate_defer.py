import os
import unittest
from unittest.mock import patch

from tests._isolation import isolate_module
from tests._orch_test_support import CATALOG_PATH, _DeferExhaustFixture, orch

setUpModule = isolate_module


class TestDeferGate(_DeferExhaustFixture, unittest.TestCase):
    def test_child_defer_routes_provider_switch_to_coordinator(self):
        ap = self._write_assets("version: 1\nproviders:\n  - id: antigravity\n  - id: claudeAgent\n")
        self._write_assets("# Plan\nOwner thread: child-1\nReports to: coord-1\n\n## Current state\nWorking.\n", "child.md")
        with patch.object(orch, "_CURRENT_HARNESS", "t3"), patch.dict(os.environ, {"T3CODE_THREAD_ID": "child-1"}):
            rc, out = self._defer(ap, role="orchestrator", complexity=None, risk=None, coordination=2,
                                  plans_dir=self.tmp.name, available="antigravity:gemini-4-neon,claudeAgent:claude-opus-5-5")
        self.assertEqual(rc, 5, out)
        self.assertIn("coordinator coord-1", out.splitlines()[-1])
        self.assertIn("current provider", out.splitlines()[-1])

    def test_defer_excludes_avoided_group(self):
        ap = self._write_assets(
            "providers:\n  - id: codex\n    groups: [{name: blocked, models: [gpt-6-2-sol], policy: avoid}]\n"
            "  - id: claudeAgent\n")
        rc, out = self._defer(ap, ref="PR-avoid", complexity="hard", risk="medium",
                              available="codex:gpt-6-2-sol,claudeAgent:claude-opus-5-5")
        self.assertEqual(rc, 5, out)
        self.assertIn("dispatch claudeAgent/", out)
        self.assertNotIn("dispatch codex/", out)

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

    def test_pattern_b_defer_reviewer_dispatches_same_family_without_degradation(self):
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
        self.assertIn("[note] same-family review:", out)
        self.assertNotIn("degrad", out.lower())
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
            pool_busy="antigravity/Gemini Models=2,antigravity/Gemini Models=5,antigravity/Gemini Models=2,antigravity/Gemini 4 Argon=2",
            pool_cap=2,
        )
        self.assertEqual(rc_g2, 0, out_g2)
        self.assertIn("pool antigravity/Gemini Models at cap 5/2", out_g2.strip().splitlines()[-1])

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
            orch.find_usable_in_available(catalog=cat, assets=loaded, now=after_reset, need=by_ref["user-grp"]["needs"], available=["antigravity:gemini-4-neon"])
        )
        self.assertTrue(
            orch.find_usable_in_available(catalog=cat, assets=loaded, now=after_reset, need=by_ref["user-alias"]["needs"], available=["codex:gpt-6-2-sol"])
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
