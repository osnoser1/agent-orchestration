import json
import os
import tempfile
import unittest

from tests._isolation import isolate_module
from tests._orch_test_support import (
    CATALOG_PATH,
    _Args,
    _hours_ago,
    _OrchCliFixture,
    _run,
    _write,
    orch,
)

setUpModule = isolate_module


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
            rows = (json.loads(line) for line in fh if line.strip())
            return [{k: v for k, v in row.items() if k not in ("host_id", "idempotency_key")}
                    for row in rows if row["event"] != "select-receipt"]

    def assert_switch_action(self, action, prefix):
        self.assertTrue(action.startswith(prefix + " (references/harnesses.md, Switch model in place); verify with "), action)
        self.assertIn("orch.py dispatch-check --selection ", action)

    def seed(self, *entries):
        with open(self.ledger, "a", encoding="utf-8") as fh:
            for e in entries:
                fh.write(json.dumps(e) + "\n")

    def test_capacity_is_excluded_from_escalation_even_when_approved(self):
        self.seed({"event": "capacity", "ts": "2026-11-20T21:00:00+00:00", "provider": "codex",
                   "model": "gpt-6-2-sol", "step": 0, "until": "2026-11-20T21:05:00+00:00"})
        current = "codex:gpt-6-2-sol@medium"
        offers = "codex:gpt-6-2-sol,claude:claude-opus-5-5"
        rc, lines = self.esc(current, offers, dry_run=True)
        self.assertIn("capacity backoff", "\n".join(lines))
        self.assertNotIn("codex/gpt-6-2-sol @ high", lines[-1])
        rc, lines = self.esc(current, offers, dry_run=True, approved=True, to="codex:gpt-6-2-sol@high")
        self.assertNotEqual(rc, 0, lines)
        self.assertIn("capacity", "\n".join(lines))

    def test_capacity_only_escalation_waits_with_or_without_target(self):
        self.seed({"event": "capacity", "ts": "2026-11-20T21:00:00+00:00", "provider": "codex",
                   "model": "gpt-6-2-sol", "step": 0, "until": "2026-11-20T21:05:00+00:00"})
        current, offers = "codex:gpt-6-2-sol@medium", "codex:gpt-6-2-sol"
        for options in ({}, {"approved": True, "to": "codex:gpt-6-2-sol@high"}):
            rc, lines = self.esc(current, offers, dry_run=True, **options)
            self.assertEqual(rc, 3, lines)
            self.assertIn("wait for capacity backoff until", lines[-1])
            self.assertIn("5m remaining", lines[-1])

    # ---------- escalate: rungs ----------
    def test_effort_step_first_logs_the_row_with_its_cause(self):
        rc, lines = self.esc("codex:gpt-6-2-sol@medium", "codex:gpt-6-2-sol,claude:claude-opus-5-5")
        self.assertEqual(rc, 0, lines)
        self.assertEqual(lines[:-1], [
            "escalate: implementer codex/gpt-6-2-sol @ medium -> codex/gpt-6-2-sol @ high (cause rework; escalation 1 of 2)",
        ])
        self.assert_switch_action(lines[-1], "action: switch the implementer in place to codex/gpt-6-2-sol @ high")
        self.assertEqual(self.rows(), [{
            "ts": "2026-11-20T21:00:00+00:00", "event": "escalate", "repo": "demo-app", "role": "implementer", "ref": "PR-7",
            "from": "codex:gpt-6-2-sol@medium", "to": "codex:gpt-6-2-sol@high", "cause": "rework",
            "skill_version": orch._ledger.installed_skill_version(),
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
        self.assert_switch_action(lines2[-1], "action: switch the implementer in place to antigravity/gemini-4-neon @ high")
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
        self.assertEqual(lines[-1], "action: no non-emergency escalation; keep antigravity/gemini-4-neon @ xhigh")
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
        self.assertIn("active grant for claude-opus-5-5@max, rerun this escalate with --approved --to claude:claude-opus-5-5@max", asks[0])
        self.assertIn("--approved --to 'codex:gpt-6-2-astra@<effort>'", asks[1])
        self.assertEqual(self.rows(), [])

    def test_escalate_prefers_the_non_emergency_rung_even_with_a_live_grant(self):
        assets = self.prefs("  approved_emergency: [gpt-6-2-sol@max]\n")
        current, available = "codex:gpt-6-2-sol@xhigh", "codex:gpt-6-2-sol,claudeAgent:claude-opus-5-5"
        options = dict(assets=assets, complexity="frontier", risk="medium", dry_run=True)
        rc, lines = self.esc(current, available, **options)
        self.assertEqual(rc, 0, lines)
        self.assertIn("-> claudeAgent/claude-opus-5-5 @ xhigh", lines[0])
        rc, lines = self.esc(current, available, approved=True, to="codex:gpt-6-2-sol@max", **options)
        self.assertEqual(rc, 0, lines)
        self.assertIn("-> codex/gpt-6-2-sol @ max", lines[0])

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
        # With no review rows, the derived count is zero.
        rc, lines = self.esc(cur, avail, cause="findings")
        self.assertEqual(rc, 0, lines)
        self.assertIn("findings below threshold: 0 < 3", lines[-1])

    def test_cap_counts_earlier_escalations_per_ref_and_role(self):
        row = {"event": "escalate", "from": "codex:gpt-6-2-sol@low", "to": "codex:gpt-6-2-sol@medium", "cause": "rework"}
        self.seed({**row, "ref": "PR-7", "role": "implementer"}, {**row, "ref": "PR-7", "role": "implementer"},
                  {**row, "ref": "PR-7", "role": "reviewer"}, {**row, "ref": "PR-8", "role": "implementer"},
                  {"event": "select", "ref": "PR-7", "role": "implementer", "provider": "codex", "model": "gpt-6-2-sol", "effort": "low"})
        rc, lines = self.esc("codex:gpt-6-2-sol@medium", "codex:gpt-6-2-sol", ref="PR 7")
        self.assertEqual(rc, 3, lines)
        self.assertIn("escalation cap reached (2 of 2) for PR-7", lines)
        self.assertTrue(lines[-1].startswith("action: close or park the PR"), lines)
        self.assertEqual(len(self.rows()), 6)
        self.assertEqual(self.rows()[-1]["signature"], "cap:escalate:implementer")
        rc, lines = self.esc("codex:gpt-6-2-sol@medium", "codex:gpt-6-2-sol,antigravity:gemini-4-neon", role="reviewer",
                             implementer="claude-opus-5-5", ref="PR-7")
        self.assertEqual(rc, 0, lines)
        self.assertIn("escalation 2 of 2", lines[0])
        ap = self.prefs("  escalation: {findings: 3, max: 1}\n")
        rc, lines = self.esc("codex:gpt-6-2-sol@medium", "codex:gpt-6-2-sol", ref="PR-8", assets=ap)
        self.assertIn("escalation cap reached (1 of 1) for PR-8", lines)
        self.assertTrue(lines[-1].startswith("action: close or park the PR"), lines)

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
        self.assertEqual(lines[:-1], [
            "note: ignored for --role orchestrator: --complexity",
            "escalate: orchestrator antigravity/gemini-4-argon @ high -> antigravity/gemini-4-neon @ medium (cause status; escalation 1 of 2)",
        ])
        self.assert_switch_action(lines[-1], "action: switch the orchestrator in place to antigravity/gemini-4-neon @ medium")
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
        self.assertEqual(lines[:-1], [
            "escalate: orchestrator antigravity/gemini-4-argon @ high -> codex/gpt-6-2-sol @ medium (cause status; escalation 1 of 2; approved)",
        ])
        self.assert_switch_action(lines[-1], "action: at this phase boundary switch the orchestrator in place to codex/gpt-6-2-sol @ medium")
        self.assertEqual({k: v for k, v in self.rows()[-1].items()
                          if k not in ("ts", "repo", "host_id", "idempotency_key")}, {
            "event": "escalate", "role": "orchestrator", "ref": "PR-7", "from": "antigravity:gemini-4-argon@high",
            "to": "codex:gpt-6-2-sol@medium", "cause": "status", "approved": True,
            "skill_version": orch._ledger.installed_skill_version(),
        })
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
        self.assertIn("escalation cap reached (1 of 1) for PR-8", lines)
        self.assertTrue(lines[-1].startswith("action: close or park the PR"), lines)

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


class TestEscalationCli(_OrchCliFixture):
    def esc(self, current, available, *args, role="implementer", cause="rework", want=0, complexity="standard", risk="low"):
        extra = ["--coordination", "2"] if role == "orchestrator" else ["--complexity", complexity, "--risk", risk]
        return self.cli("escalate", "--role", role, "--ref", "x", "--cause", cause, "--current", current,
                        "--available", available, *extra, *args, want=want)

    def test_invalid_tier_floors_names_the_assets_edit(self):
        for settings, key, problem in (
            ("preferences: {tier_floors: 5}", "preferences.tier_floors", "expected a mapping"),
            ("preferences: {tier_floors: {T2: high}}", "preferences.tier_floors.T2", "expected a number"),
            ("harnesses: {codex: {preferences: {tier_floors: {T2: false}}}}",
             "harnesses.codex.preferences.tier_floors.T2", "expected a number"),
        ):
            with self.subTest(settings=settings):
                self.assets.write_text(settings + "\n" + "providers: [{id: codex}]\n", encoding="utf-8")
                out = self.esc("codex:gpt-6-2-sol@medium", "codex:gpt-6-2-sol", want=1)
                self.assertEqual(out.splitlines(), [
                    f"error: {self.assets}: {key}: {problem}",
                    f"action: fix preferences.tier_floors at the reported location in {self.assets} to map tier names to numbers and rerun",
                ])
        self.assertFalse(self.ledger.exists())

    def test_mixed_assets_errors_use_the_generic_action(self):
        self.write_assets("  tier_floors: 5\n", "providers: [{id: codex, status: bogus}]\n")
        commands = (
            ("escalate", f"fix {self.assets} and rerun"),
            ("check", "fix the entries above in catalog.yaml or assets.yaml and rerun check"),
        )
        for command, action in commands:
            with self.subTest(command=command):
                if command == "escalate":
                    out = self.esc("codex:gpt-6-2-sol@medium", "codex:gpt-6-2-sol", want=1)
                else:
                    out = self.cli("check", flags=("--assets", str(self.assets)), want=1)
                self.assertIn("preferences.tier_floors: expected a mapping", out)
                self.assertIn("providers[codex].status: 'bogus' not in ok|low|exhausted", out)
                self.assertEqual(out.splitlines()[-1], f"error: 2 problem(s); action: {action}")

    def test_unwritable_ledger_names_the_obstruction_before_switching(self):
        self.ledger = self.root / ("long-ledger-name-" * 6 + ".jsonl")
        for path in (self.ledger.with_suffix(".jsonl.lock"), self.ledger):
            with self.subTest(path=path):
                path.mkdir()
                out = self.esc("codex:gpt-6-2-sol@medium", "codex:gpt-6-2-sol", want=1)
                self.assertEqual(out.splitlines(), [
                    f"error: cannot record escalation in {self.ledger}",
                    f"action: restore write access to the ledger and its lock at {self.ledger} and rerun escalate",
                ])
                path.rmdir()
        self.assertFalse(self.ledger.exists())

    def test_reviewer_below_tier_takes_the_best_scored_candidate(self):
        out = self.esc("claude:claude-haiku-5-5@xhigh", "codex:gpt-6-1-terra,codex:gpt-6-2-sol,claude:claude-haiku-5-5",
                       "--implementer", "claude:claude-haiku-5-5", role="reviewer", complexity="frontier", risk="high")
        self.assertIn("-> codex/gpt-6-2-sol @ low", out)

    def assert_no_emergency_ask(self, providers):
        self.write_assets(providers=providers)
        out = self.esc("claude:claude-opus-5-5@xhigh", "claude:claude-opus-5-5", want=2)
        self.assertIn("no non-emergency escalation; keep", out)

    def test_emergency_ask_skips_an_exhausted_pool(self):
        self.assert_no_emergency_ask("providers:\n  - id: claude\n    status: exhausted\n"
                                     "    exhausted_until: 2026-11-28T00:00:00+00:00\n")

    def test_emergency_ask_skips_a_pay_per_use_pool(self):
        self.assert_no_emergency_ask("providers:\n  - id: claude\n    pay_per_use: true\n")

    def test_emergency_ask_skips_an_avoided_pool(self):
        self.assert_no_emergency_ask("providers:\n  - id: claude\n    policy: avoid\n")

    def test_emergency_ask_skips_an_exhausted_group(self):
        self.assert_no_emergency_ask("providers:\n  - id: claude\n    groups:\n      - name: Opus\n"
                                     "        models: [claude-opus-5-5]\n        status: exhausted\n"
                                     "        exhausted_until: 2026-11-28T00:00:00+00:00\n")

    def test_emergency_ask_never_names_the_implementer(self):
        out = self.esc("claude:claude-sonnet-5-5@xhigh", "claude:claude-opus-5-5,claude:claude-sonnet-5-5",
                       "--implementer", "claude:claude-opus-5-5", role="reviewer", want=3)
        self.assertIn("claude:claude-sonnet-5-5@max", out)
        self.assertNotIn("claude-opus", out)

    def test_explicit_ladder_never_lowers_the_current_models_effort(self):
        self.write_assets("  orchestrator:\n    tiers: {2: T1}\n    ladder: ['codex:gpt-6-1-terra@none']\n")
        out = self.esc("codex:gpt-6-1-terra@low", "codex:gpt-6-1-terra", role="orchestrator", want=2)
        self.assertIn("no non-emergency escalation; keep", out)

    def test_explicit_ladder_asks_before_crossing_providers(self):
        self.write_assets("  orchestrator:\n    ladder: ['antigravity:gemini-4-neon@high']\n")
        out = self.esc("codex:gpt-6-2-sol@high", "codex:gpt-6-2-sol,antigravity:gemini-4-neon", role="orchestrator", want=3)
        self.assertIn("ask the user once before switching", out)

    def handbacks(self, count):
        self.seed(*[{"event": "complete", "outcome": "incomplete", "role": "implementer", "repo": "demo-app", "ref": "x",
                     "effective": "codex:gpt-6-2-sol@medium", "run_id": f"h{i}", "ts": _hours_ago(1)} for i in range(count)])

    def test_repeated_handback_without_an_alternative_escalates(self):
        self.handbacks(2)
        out = self.esc("codex:gpt-6-2-sol@medium", "codex:gpt-6-2-sol", cause="status")
        self.assertIn("-> codex/gpt-6-2-sol @ high", out)

    def test_approved_switch_is_not_held_by_a_handback(self):
        self.handbacks(1)
        out = self.esc("codex:gpt-6-2-sol@medium", "codex:gpt-6-2-sol", "--approved", "--to", "codex:gpt-6-2-sol@high",
                       cause="status")
        self.assertIn("; approved)", out)

    def test_approved_target_cannot_be_the_implementer(self):
        out = self.esc("codex:gpt-6-2-sol@medium", "codex:gpt-6-2-sol,claude:claude-opus-5-5", "--implementer",
                       "claude:claude-opus-5-5", "--approved", "--to", "claude:claude-opus-5-5@xhigh", role="reviewer", want=1)
        self.assertIn("--to is the implementer's model", out)

    def test_approved_target_with_an_equal_score_is_refused(self):
        out = self.esc("antigravity:gemini-4-argon@high", "antigravity:gemini-4-argon,antigravity:gemini-4-hydrogen",
                       "--approved", "--to", "antigravity:gemini-4-hydrogen@high", want=1)
        self.assertIn("--to scores 51, not above the current 51", out)

    def test_unrated_reviewer_below_tier_still_steps_effort(self):
        out = self.esc("antigravity:gemini-3-8-flash@none", "antigravity:gemini-3-8-flash", "--implementer",
                       "claude:claude-opus-5-5", role="reviewer", complexity="hard", risk="high")
        self.assertIn("-> antigravity/gemini-3-8-flash @ low", out)
