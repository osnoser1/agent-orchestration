import contextlib
import io
import os
import tempfile
import unittest

from tests._isolation import isolate_module
from tests._orch_test_support import ANTIGRAVITY_ULTRA, CATALOG_PATH, _Args, _run, _write, orch, _sel, _exh

setUpModule = isolate_module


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
        with open(self.assets, "a", encoding="utf-8") as stream:
            stream.write("preferences: {approved_emergency: [claude-fable-5-2]}\n")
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

    # Findings 6, 8, 9: carrier resume needs, second pre-probe individual lock, find_usable_in_assets ignores carriers
    def test_legacy_carrier_named_resume_need_still_matches_its_model(self):
        cat = orch.load_file(os.path.join(os.path.dirname(orch.__file__), "..", "catalog.yaml"))
        argon = next(m for m in cat["models"] if m["id"] == "gemini-4-argon")
        need = "provider:antigravity/gemini-4-argon/T3"  # written by v0.21.0/0.21.1
        self.assertTrue(orch._model_matches_need(
            m=argon, need=need, provider_id="antigravity", group_name="Gemini Models",
        ))
        neon = next(m for m in cat["models"] if m["id"] == "gemini-4-neon")
        self.assertFalse(orch._model_matches_need(
            m=neon, need=need, provider_id="antigravity", group_name="Gemini Models",
        ))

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
        _write(self.assets, ANTIGRAVITY_ULTRA)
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
        _write(self.assets, ANTIGRAVITY_ULTRA.replace(
            "        window: 7d\n", '        window: 7d\n        exhausted_models: {"Gemini 4 Argon": 2026-11-20T20:00:00+00:00}\n', 1))
        self.assertEqual(_run(orch.exhaust, _exh(self.assets, "antigravity", self.INDIV, model="gemini-4-argon"))[0], 0)
        self.assertEqual(orch.load_file(self.assets)["providers"][0]["groups"][0]["exhausted_models"], {"gemini-4-argon": self.UNTIL})
