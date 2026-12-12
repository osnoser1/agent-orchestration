import json
import os
import subprocess
import tempfile
import unittest

from tests._isolation import isolate_module, run_cli
from tests._orch_test_support import CATALOG_PATH, ORCH, _Args, _run, _write, orch, _assert_none_due, _sel, _fu

setUpModule = isolate_module


class TestClassifyAndOrchestratorRole(unittest.TestCase):
    """`orch.py classify`, `select --role orchestrator`, `preferences.orchestrator`, `coordinator`."""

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

        full_help = run_cli(ORCH, "log", "--full", "--help", stdout=subprocess.PIPE, universal_newlines=True).stdout
        self.assertIn("--pr-head SHA", full_help)
        self.assertIn("--revert-sha SHA", full_help)


class TestOrchestratorPhaseEffort(unittest.TestCase):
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
