import inspect
import os
import tempfile
import unittest

from tests._isolation import isolate_module
from tests._orch_test_support import _write_anthropic_exhausted_assets, CATALOG_PATH, _Args, _run, _write, orch, _sel, _run_orch

import orch_dispatch_below_tier
import orch_dispatch_candidates
import orch_dispatch_check
import orch_dispatch_orchestrator
import orch_dispatch_quota

setUpModule = isolate_module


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


class TestDispatchSignatures(unittest.TestCase):
    def test_only_core_is_positional(self):
        helpers = (
            orch_dispatch_below_tier._stage_below_tier,
            orch_dispatch_below_tier._select_below_tier,
            orch_dispatch_candidates._candidate_offers,
            orch_dispatch_check._check_dispatch,
            orch_dispatch_check._dispatch_result,
            orch_dispatch_orchestrator._eval_explicit_ladder,
            orch_dispatch_quota._cand_reset_dt,
            orch_dispatch_quota.find_usable_in_available,
        )
        for helper in helpers:
            with self.subTest(helper=helper.__name__):
                parameters = tuple(inspect.signature(helper).parameters.values())
                core, *options = parameters
                self.assertEqual(core.name, "core")
                self.assertEqual(core.kind, inspect.Parameter.POSITIONAL_OR_KEYWORD)
                for option in options:
                    self.assertEqual(option.kind, inspect.Parameter.KEYWORD_ONLY, option.name)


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

    def test_provider_avoid_cannot_be_lifted_by_group(self):
        with tempfile.TemporaryDirectory() as tmp:
            ap = os.path.join(tmp, "assets.yaml")
            _write(ap, "providers:\n  - id: antigravity\n    policy: avoid\n    groups: [{name: g, models: [gemini-4-neon], policy: spend-first}]\n  - id: claudeAgent\n")
            rc, out = _run(orch.select, _sel(ap, "antigravity:gemini-4-neon,claudeAgent:claude-sonnet-5-5", complexity="standard", risk="low"))
            self.assertEqual(rc, 0, out)
            self.assertIn("dispatch claudeAgent/", out)
            self.assertNotIn("dispatch antigravity/", out)

    def test_avoid_group_does_not_block_sibling(self):
        with tempfile.TemporaryDirectory() as tmp:
            ap = os.path.join(tmp, "assets.yaml")
            _write(ap, "providers:\n  - id: antigravity\n    groups:\n      - name: blocked\n        models: [gemini-4-neon]\n        policy: avoid\n      - name: allowed\n        models: [claude-sonnet-5-5]\n")
            rc, out = _run(orch.select, _sel(ap, "antigravity:gemini-4-neon,antigravity:claude-sonnet-5-5", complexity="standard", risk="low"))
            self.assertEqual(rc, 0, out)
            self.assertIn("action: dispatch antigravity/claude-sonnet-5-5", out)
            self.assertNotIn("action: dispatch antigravity/gemini-4-neon", out)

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
            _write_anthropic_exhausted_assets(ap, mode)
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
            complexity="standard", risk="high", below_tier="proceed", ref="review",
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

    def test_ledger_preserves_vendor_routes_and_resolves_effective_identity(self):
        aliases = ["vendor-a/gpt-6-2-sol", "vendor-b/gpt-6-2-sol"]
        canonical_id = "vendor-c/engine:latest"
        models = [
            {**model, "aliases": aliases} if model["id"] == "gpt-6-2-sol" else model
            for model in self.catalog["models"]
        ]
        catalog = {**self.catalog, "models": [*models, {"id": canonical_id, "family": "local"}]}
        for model_name, expected in (
            (aliases[0], "gpt-6-2-sol"),
            (aliases[1], "gpt-6-2-sol"),
            (canonical_id, canonical_id),
        ):
            with self.subTest(model=model_name):
                route = f"pool-a:{model_name}@low"
                # Historical attempts already store the routed spelling.
                provider, model = orch._review_effective({"select": {"effective": route}}, catalog)
                self.assertEqual((provider, model["id"]), ("pool-a", expected))
                self.assertEqual(orch._canon_pme(route, catalog), route)

        for model_name in ("vendor-d/gpt-6-2-sol", "vendor-d/gpt-6-2-sol:latest"):
            with self.subTest(model=model_name):
                route = f"pool-a:{model_name}@low"
                canon = orch._canon_pme(route, catalog)
                self.assertEqual(canon, route)
                attempt = {"select": {"effective": f"pool-a:{aliases[0]}@low"}, "complete": {"effective": canon}}
                self.assertIsNone(orch._review_effective(attempt, catalog))

    def test_shared_effective_model_keeps_each_offer_and_uses_its_own_eligibility(self):
        first, second = "pool-a:vendor/gpt-6-2-sol", "pool-b:GPT-6.2 Sol"
        pools = [{"id": "pool-a", "policy": "spend-first"}, {"id": "pool-b"}]
        now = orch.get_now("2026-11-23T14:00:00Z")
        assets = {"providers": pools}
        rows, _, _ = orch.candidates(
            catalog=self.catalog, assets=assets, available=[first, second], floor=40, floors=orch.FLOORS, now=now,
        )
        self.assertEqual([(r["pair"], r["provider"], r["model"]["id"]) for r in rows],
                         [(first, "pool-a", "gpt-6-2-sol"), (second, "pool-b", "gpt-6-2-sol")])
        future = "2026-11-23T15:00:00+00:00"
        pools[0]["groups"] = [{"name": "Example", "models": ["gpt-6-2-sol"], "window": "5h",
                               "status": "exhausted", "resets_at": future}]
        rows, _, _ = orch.candidates(
            catalog=self.catalog, assets=assets, available=[first, second], floor=40, floors=orch.FLOORS, now=now,
        )
        self.assertEqual([r["pair"] for r in rows], [second])
        self.assertEqual(orch.find_usable_in_available(catalog=self.catalog, assets=assets, now=now, need="openai", available=[first, second]), ["pool-b"])
        self.assertEqual(orch.classify_unmet_preference(
            catalog=self.catalog, assets=assets, available=[first], need="openai", floor=40, now=now,
        ),
                         ("exhausted", future))
        self.assertEqual(orch.earliest_exhausted_tier_reset(
            catalog=self.catalog, assets=assets, available=[first, second], floor=40, now=now,
        ),
                         (True, orch.get_now(future)))
        pools[0].update(pay_per_use=True, groups=[])
        rows, _, _ = orch.candidates(
            catalog=self.catalog, assets=assets, available=[first, second], floor=40, floors=orch.FLOORS, now=now,
        )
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
        self.assertEqual(orch.find_usable_in_available(catalog=self.catalog, assets=assets, now=now, need="openai", available=[unknown]), [])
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
