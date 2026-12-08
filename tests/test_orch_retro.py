import os
import unittest
from pathlib import Path

from tests._isolation import isolate_module
from tests._orch_test_support import _hours_ago, _OrchCliFixture

setUpModule = isolate_module


def friction(**kw):
    return {"event": "friction", "ts": _hours_ago(3), "repo": "demo-app", "ref": "i", "severity": "P3", "category": "navigation", **kw}


def start(claim="c1", hours=1):
    return {"event": "retro", "phase": "start", "claim": claim, "repo": "demo-app", "ts": _hours_ago(hours)}


def filing(ref="g1", hours=1, **kw):
    return {"event": "filing", "ref": ref, "repo": "demo-app", "ts": _hours_ago(hours), "rows": [1], "claim": "c1", **kw}


class TestRetroCheckCli(_OrchCliFixture):
    def check(self, *args, repo="demo-app", **kw):
        return self.cli("retro-check", "--repo", repo, *args, **kw)

    def file_(self, *args, **kw):
        return self.check("--file", "g1", "--claim", "c1", *args, **kw)

    def test_another_claims_finish_leaves_the_retro_running(self):
        self.seed(friction(), start(), {"event": "retro", "claim": "zz", "repo": "demo-app", "ts": _hours_ago(1)})
        self.assertIn("retro already running", self.check())

    def test_expired_reservation_frees_its_rows(self):
        self.seed(friction(), filing(hours=30))
        self.assertIn("friction: 1 new row(s)", self.check())

    def test_linked_reservation_cannot_be_released(self):
        self.seed(friction(), start(), filing(issue="o/r#1"))
        out = self.file_("--release", want=1)
        self.assertEqual(out.splitlines()[-1], "action: release a reservation only after confirming it has no filed issue")

    def test_release_is_written_once(self):
        self.seed(friction(), start(), filing())
        self.file_("--release")
        before = len(self.rows())
        self.file_("--release")
        self.assertEqual(len(self.rows()), before)

    def test_reservation_of_another_claim_needs_a_new_group(self):
        self.seed(friction(), filing(claim="c0"), start())
        self.assertIn("use a new --file group ID", self.file_(want=1))

    def test_reservation_rows_cannot_change(self):
        self.seed(friction(), friction(), start(), filing())
        self.assertIn("use a new --file group ID", self.file_("--rows", "2", want=1))

    def test_linked_group_cannot_move_to_another_issue(self):
        self.seed(friction(), start(), filing(issue="o/r#1"))
        self.assertIn("link its actual issue", self.file_("--issue", "o/r#2", want=1))

    def test_rows_after_the_claim_cannot_be_filed(self):
        self.seed(friction(), start(), friction())
        self.assertIn("from this claim's cutoff", self.file_("--rows", "3", "--severity", "P3", want=1))

    def test_claim_view_hides_later_rows(self):
        self.seed(friction(), start(), friction())
        self.assertIn("friction: 1 new row(s)", self.check("--claim", "c1"))

    def test_unknown_claim_is_refused(self):
        self.seed(friction(), start())
        out = self.check("--claim", "zz", want=1)
        self.assertEqual(out.splitlines()[-1], "action: pass the active retro's --claim or start a fresh retro")

    def test_filing_needs_the_live_claim(self):
        self.seed(friction(), start())
        self.check("--file", "g1", "--claim", "zz", "--rows", "1", want=1)
        self.assertEqual(len(self.rows()), 2)

    def test_disabled_bypass_names_only_the_row_threshold(self):
        self.write_assets("  retro: {bypass_severity: off}\n")
        self.assertIn("(0 new friction row(s); a retro starts at 3 rows)", self.check())

    def test_long_repo_name_is_not_repeated_in_the_command(self):
        self.write_assets("  retro: {max_groups_per_day: 1}\n")
        self.check("--dispatch", "a", repo="r" * 90)
        self.assertIn("--repo <the same --repo>", self.check("--dispatch", "b", repo="r" * 90))

    def test_row_ids_are_sorted_and_unique(self):
        self.seed(friction(), friction(), start())
        self.file_("--rows", "2,1,2", "--severity", "P3")
        self.assertEqual(self.rows()[-1]["rows"], [1, 2])

    def test_gate_friction_is_named_in_the_claim_action(self):
        self.write_assets("  retro: {gate_min_resolved: 1, gate_manual_clear_ratio: 0}\n")
        self.seed(start(), {"event": "gate", "gate": "defer", "ref": "demo-app/a", "reason": "hold", "ts": _hours_ago(3)},
                  {"event": "gate", "gate": "defer", "ref": "demo-app/a", "reason": "resolved-override", "ts": _hours_ago(2)})
        out = self.check("--claim", "c1")
        self.assertIn("review gate clears", out.splitlines()[-1])

    def test_future_dispatches_do_not_use_the_cap(self):
        self.write_assets("  retro: {max_groups_per_day: 1}\n")
        self.seed({"event": "dispatch", "ref": "later", "repo": "demo-app", "ts": _hours_ago(-4)})
        self.assertIn("action: dispatch now", self.check("--dispatch", "now"))

    def test_filing_flags_need_a_group(self):
        self.assertIn("use --file GROUP", self.check("--rows", "1", want=1))

    @unittest.skipUnless(hasattr(os, "symlink") and os.name == "posix", "symlinks")
    def test_lock_follows_a_symlinked_ledger(self):
        target = self.root / "real" / "ledger.jsonl"
        target.parent.mkdir()
        target.write_text("", encoding="utf-8")
        self.ledger.symlink_to(target)
        self.check("--dispatch", "a")
        self.assertTrue(Path(str(target) + ".retro.lock").exists())


    def fill_cap(self):
        self.write_assets("  retro: {max_groups_per_day: 1}\n")
        self.check("--dispatch", "ordinary")

    def test_critical_filing_and_dispatch_bypass_the_cap_once(self):
        self.seed(friction(), start())
        self.fill_cap()
        self.assertIn("exempt from the daily cap", self.file_("--rows", "1", "--severity", "P0"))
        self.file_("--issue", "#10")
        self.assertIn("exempt from the daily cap", self.check("--dispatch", "#10"))
        self.assertIn("already dispatched", self.check("--dispatch", "#10"))
        events = [r for r in self.rows() if r["event"] == "dispatch-exempt"]
        self.assertEqual([(r["ref"], r["severity"]) for r in events], [("#10", "P0")])
        self.assertIn("groups: 1 retro group(s)", self.check("--dispatch", "#11"))

    def test_owner_decision_takes_precedence_over_exemption(self):
        self.seed(friction(), filing(issue="#10", severity="P0"))
        self.fill_cap()
        (self.root / "AGENTS.md").write_text('## Orchestration\n- Repo-name: demo-app\n- Retro lanes: {"default":"owner-decision"}\n', encoding="utf-8")
        before = self.rows()
        out = self.check("--dispatch", "#10", "--repo-dir", str(self.root))
        self.assertIn("action: hold #10", out)
        self.assertIn("obtain the owner's decision before dispatch", out)
        self.assertEqual(self.rows(), before)

    def test_missing_severity_holds_with_a_complete_retry_command(self):
        self.seed(friction(severity="P1"), start())
        out = self.file_("--rows", "1", want=1)
        self.assertIn("orch.py retro-check --repo demo-app --file g1 --claim c1 --rows 1 --severity P1", out)
        self.assertIn(f"--ledger {self.ledger}", out)
        self.assertEqual(len(self.rows()), 2)

    def test_cap_holds_are_listed_in_severity_order(self):
        self.seed(filing("low", hours=30, issue="#1", severity="P3"),
                  filing("high", hours=30, issue="#3", severity="P1"),
                  filing("medium", hours=30, issue="#2", severity="P2"))
        self.fill_cap()
        for ref in ("#1", "#3", "#2"):
            out = self.check("--dispatch", ref)
        self.assertIn("cap holds in priority order: #3 (P1), #2 (P2), #1 (P3)", out.splitlines()[-1])

    def test_legacy_filing_uses_highest_linked_severity(self):
        self.seed(friction(severity="P2"), friction(severity="P0"),
                  {**filing(hours=30, issue="#10"), "rows": [1, 2]})
        self.fill_cap()
        self.assertIn("exempt from the daily cap", self.check("--dispatch", "#10"))

    def test_legacy_filing_without_priority_or_severity_is_p3(self):
        row = friction()
        del row["severity"]
        self.seed(row, start(), filing(issue="#10"))
        self.assertIn("already linked", self.file_())
        self.write_assets("  retro: {max_groups_per_day: 1}\n")
        self.assertIn("hold #11 for the next batch", self.check("--dispatch", "#11"))
        action = self.check("--dispatch", "#12").splitlines()[-1]
        self.assertIn("#11 (P3), #12 (P3)", action)
        self.assertIn("action: dispatch #10", self.check("--dispatch", "#10"))

    def test_repo_can_override_personal_exemption_threshold(self):
        self.seed(filing("high", hours=30, issue="#10", severity="P1"),
                  filing("critical", hours=30, issue="#11", severity="P0"))
        self.fill_cap()
        self.write_assets("  retro: {max_groups_per_day: 1, cap_exempt_severity: off}\n")
        policy = self.root / "AGENTS.md"
        policy.write_text('## Orchestration\n- Repo-name: demo-app\n- Retro: {"cap_exempt_severity":"high"}\n', encoding="utf-8")
        self.assertIn("exempt from the daily cap", self.check("--repo-dir", str(self.root), "--dispatch", "#10"))
        policy.write_text('## Orchestration\n- Repo-name: demo-app\n- Retro: {"cap_exempt_severity":"off"}\n', encoding="utf-8")
        self.assertIn("hold #11", self.check("--repo-dir", str(self.root), "--dispatch", "#11"))
