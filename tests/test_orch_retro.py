import os
import shlex
import unittest
from pathlib import Path

from tests._isolation import isolate_module
from tests._orch_test_support import CLI_NOW, _hours_ago, _OrchCliFixture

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

    def test_long_repo_name_is_preserved_in_the_retry_command(self):
        self.write_assets("  retro: {max_groups_per_day: 1}\n")
        self.check("--dispatch", "a", repo="r" * 90)
        self.assertIn(f"rerun orch.py retro-check --repo {'r' * 90} --dispatch b",
                      self.check("--dispatch", "b", repo="r" * 90))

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

    def test_filing_after_cap_and_critical_dispatch_exemption(self):
        self.seed(friction(), start())
        self.fill_cap()
        self.assertIn("action: file g1,", self.file_("--rows", "1", "--severity", "P0"))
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
        self.write_assets("  retro: {max_groups_per_day: 1, cap_exempt_severity: critical}\n")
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
        self.fill_cap()
        self.assertIn("hold #11 for the next batch", self.check("--dispatch", "#11"))
        action = self.check("--dispatch", "#12").splitlines()[-1]
        self.assertIn("#11 (P3), #12 (P3)", action)
        self.assertIn("action: hold #10", self.check("--dispatch", "#10"))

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

    def test_personal_exemption_without_a_repo_override(self):
        self.seed(filing("high", hours=30, issue="#10", severity="P1"))
        self.fill_cap()
        self.write_assets("  retro: {max_groups_per_day: 1, cap_exempt_severity: high}\n")
        self.assertIn("dispatch #10 (P1, exempt from the daily cap)", self.check("--dispatch", "#10"))
        self.write_assets("  retro: {max_groups_per_day: 1, cap_exempt_severity: off}\n")
        self.seed(filing("critical", hours=30, issue="#11", severity="P0"))
        self.assertIn("hold #11", self.check("--dispatch", "#11"))

    def test_dispatch_uses_the_highest_priority_across_reservations(self):
        self.seed(friction(severity="P0"))
        for issue, first, last in (("#10", "P0", "P3"), ("#11", "P3", "P0"), ("#12", None, "P3")):
            with self.subTest(issue=issue):
                self.seed(filing(f"{issue}-first", hours=30, issue=issue, severity=first),
                          filing(f"{issue}-last", hours=30, issue=issue, severity=last))
        self.fill_cap()
        for issue in ("#10", "#11", "#12"):
            with self.subTest(issue=issue):
                self.assertIn(f"dispatch {issue} (P0, exempt from the daily cap)", self.check("--dispatch", issue))

    def test_released_reservations_and_other_repos_stay_out_of_the_cap_and_priority(self):
        self.write_assets("  retro: {max_groups_per_day: 1}\n")
        self.seed(friction(repo="other-app", severity="P0"),
                  filing("legacy", hours=30, issue="#12"),
                  filing("released", severity="P0"),
                  filing("released", severity="P0", released=True),
                  {**filing("foreign", issue="#11", severity="P0"), "repo": "other-app"},
                  {"event": "dispatch", "repo": "other-app", "ref": "foreign", "ts": _hours_ago(1)})
        out = self.check("--dispatch", "ordinary")
        self.assertIn("groups: 0 retro group(s)", out)
        self.assertIn("dispatch ordinary (1/1", out)
        for ref in ("released", "#11", "#12"):
            with self.subTest(ref=ref):
                self.assertIn(f"hold {ref} for the next batch", self.check("--dispatch", ref))

    def test_invalid_repo_exemption_warns_in_check_and_blocks_cap_commands(self):
        self.fill_cap()
        before = self.ledger.read_bytes()
        policy = self.root / "AGENTS.md"
        for value in ('"Off"', '"none"', 'null', 'false'):
            policy.write_text(f'## Orchestration\n- Repo-name: demo-app\n- Retro: {{"cap_exempt_severity":{value}}}\n',
                              encoding="utf-8")
            with self.subTest(value=value, args=("check",)):
                out = self.cli("check", flags=("--assets", str(self.assets), "--now", CLI_NOW))
                self.assertIn("warning: Retro.cap_exempt_severity: expected off, critical, or high", out)
                self.assertIn("fix Retro.cap_exempt_severity in AGENTS.md and run orch.py policy --check", out)
                self.assertEqual(out.splitlines()[-1], "ok: catalog and assets valid")
            for args, flags in (
                (("policy", "--check"), ("--assets", str(self.assets))),
                (("retro-check", "--repo", "demo-app", "--file", "g1", "--claim", "c1",
                  "--rows", "1", "--severity", "P0"), None),
                (("retro-check", "--repo", "demo-app"), None),
                (("retro-check", "--repo", "demo-app", "--dispatch", "#10"), None),
            ):
                with self.subTest(value=value, args=args):
                    out = self.cli(*args, flags=flags, want=1)
                    self.assertIn("error: Retro.cap_exempt_severity: expected off, critical, or high", out)
                    if args == ("policy", "--check"):
                        command = shlex.join(("orch.py", "policy", "--check", "--repo", str(self.root)))
                        self.assertEqual(out.splitlines()[-1],
                                         f"action: fix Retro.cap_exempt_severity in AGENTS.md and run {command}")
                    else:
                        self.assertIn("action: fix Retro.cap_exempt_severity", out)
        self.assertEqual(self.ledger.read_bytes(), before)

    def test_held_list_filters_counted_closed_expired_and_dispatched_issues(self):
        self.write_assets("  retro: {max_groups_per_day: 1}\n")
        hold = {"event": "dispatch-hold", "repo": "demo-app", "ts": _hours_ago(1), "severity": "P1"}
        self.seed({"event": "dispatch", "repo": "demo-app", "ref": "counted", "ts": _hours_ago(2)},
                  {**hold, "ref": "counted"}, {**hold, "ref": "closed"},
                  {**hold, "ref": "expired", "ts": _hours_ago(24)},
                  {**hold, "ref": "dispatched"}, {**hold, "ref": "dispatched", "event": "dispatch-exempt"},
                  {**hold, "ref": "pending"})
        action = self.check("--dispatch", "next", "--closed-issue", "closed").splitlines()[-1]
        self.assertEqual(action.split("cap holds in priority order: ")[-1], "pending (P1), next (P3)")

    def test_held_list_caps_compact_output_but_full_lists_every_hold(self):
        self.fill_cap()
        hold = {"event": "dispatch-hold", "repo": "demo-app", "ts": _hours_ago(1), "severity": "P1"}
        self.seed(*({**hold, "ref": f"pending-{n:02d}"} for n in range(60)))
        action = self.check("--dispatch", "next").splitlines()[-1]
        self.assertIn("pending-09 (P1), … 51 more (rerun with --full)", action)
        self.assertNotIn("pending-10", action)
        self.assertIn("pending-59 (P1), next (P3)", self.check("--dispatch", "next", "--full"))

    def test_retry_preserves_paths_policy_and_ledger_flags(self):
        (self.root / "AGENTS.md").write_text(
            '## Orchestration\n- Repo-name: demo-app\n- Retro lanes: {"default":"direct"}\n', encoding="utf-8",
        )
        issue_body = self.root / "issue body.md"
        issue_body.write_text("## Files\n- src/fallback.py\n", encoding="utf-8")
        self.fill_cap()
        for n, paths in enumerate((("--paths", "src/a.py", "src/b.py"), ())):
            ref = f"#{n + 10}"
            flags = ("--issue-body", str(issue_body), "--repo-dir", str(self.root),
                     "--assets", str(self.assets), "--ledger", str(self.ledger))
            out = self.check("--dispatch", ref, *paths, *flags, flags=("--now", CLI_NOW))
            retry = out.split("rerun ", 1)[1].split(" after ", 1)[0]
            self.assertEqual(shlex.split(retry), ["orch.py", "retro-check", "--repo", "demo-app",
                                                 "--dispatch", ref, *paths, *flags[2:], *flags[:2]])

    def test_dispatch_rejects_filing_priority(self):
        out = self.check("--dispatch", "#21", "--severity", "P0", want=1)
        self.assertEqual(out.splitlines(), ["action: use --severity when reserving a new --file GROUP"])
        self.assertFalse(self.ledger.exists())

    def test_cap_hold_can_be_recorded_again_after_expiry(self):
        self.fill_cap()
        self.check("--dispatch", "#21")
        self.seed({"event": "dispatch", "repo": "demo-app", "ref": "later", "ts": "2026-11-21T21:00:00Z"})
        flags = ("--assets", str(self.assets), "--ledger", str(self.ledger), "--now", "2026-11-21T21:00:00Z")
        self.check("--dispatch", "#21", flags=flags)
        self.assertEqual([r["ts"] for r in self.rows() if r["event"] == "dispatch-hold"],
                         ["2026-11-20T21:00:00+00:00", "2026-11-21T21:00:00+00:00"])

    def test_held_list_keeps_retried_issues_across_the_cap_window(self):
        self.write_assets("  retro: {max_groups_per_day: 1}\n")
        (self.root / "AGENTS.md").write_text(
            '## Orchestration\n- Repo-name: demo-app\n- Retro: {"hold_dedupe_minutes": 1440}\n',
            encoding="utf-8",
        )
        for initial_at, retry_at in (("08:55", "09:30"), ("09:00", "08:00")):
            with self.subTest(initial_at=initial_at, retry_at=retry_at):
                self.ledger.unlink(missing_ok=True)
                steps = [
                    (f"2026-12-01T{initial_at}:00Z", "initial", "dispatch initial (1/1"),
                    ("2026-12-01T10:00:00Z", "#A", "hold #A for the next batch"),
                    ("2026-12-02T09:05:00Z", "replacement", "dispatch replacement (1/1"),
                    (f"2026-12-02T{retry_at}:00Z", "#A", "hold #A for the next batch"),
                    ("2026-12-02T10:30:00Z", "#B", "hold #B for the next batch"),
                ]
                for stamp, ref, expected in sorted(steps):
                    flags = ("--assets", str(self.assets), "--ledger", str(self.ledger), "--now", stamp)
                    out = self.check("--dispatch", ref, flags=flags)
                    self.assertIn(expected, out)
                self.assertTrue(out.splitlines()[-1].endswith("cap holds in priority order: #A (P3), #B (P3)"), out)
                self.assertEqual([row["ref"] for row in self.rows() if row["event"] == "dispatch-hold"], ["#A", "#B"])

    def test_future_hold_does_not_suppress_a_backdated_hold(self):
        self.fill_cap()
        for stamp, ref in (("21:15", "#21"), ("21:00", "#21"), ("21:05", "#22")):
            flags = ("--assets", str(self.assets), "--ledger", str(self.ledger),
                     "--now", f"2026-11-20T{stamp}:00Z")
            out = self.check("--dispatch", ref, flags=flags)
        self.assertIn("cap holds in priority order: #21 (P3), #22 (P3)", out)

    def test_cap_hold_retry_records_a_severity_change(self):
        self.fill_cap()
        self.check("--dispatch", "#21")
        self.seed(filing("raised", hours=30, issue="#21", severity="P2"))
        self.check("--dispatch", "#21")
        self.assertEqual([(r["ref"], r["severity"]) for r in self.rows() if r["event"] == "dispatch-hold"],
                         [("#21", "P3"), ("#21", "P2")])

    def test_status_summarizes_only_recent_exempt_dispatches_for_the_repo(self):
        self.assertNotIn("exempt dispatches:", self.check())
        exempt = {"event": "dispatch-exempt", "repo": "demo-app", "severity": "P0", "ts": _hours_ago(1)}
        self.seed({**exempt, "ref": "#1"}, {**exempt, "ref": "#1"}, {**exempt, "ref": "#2"},
                  {**exempt, "ref": "#3", "ts": _hours_ago(24)},
                  {**exempt, "ref": "#4", "ts": _hours_ago(-1)},
                  {**exempt, "ref": "#5", "repo": "another-repo"},
                  {**exempt, "ref": "#6", "event": "dispatch"})
        self.assertEqual([line for line in self.check().splitlines() if line.startswith("exempt dispatches:")],
                         ["exempt dispatches: 2 in the last 24 h"])
        self.seed(start())
        self.assertIn("exempt dispatches: 2 in the last 24 h", self.check())
        self.assertNotIn("exempt dispatches:", self.check("--claim", "c1"))
