import json
import os
import unittest
from unittest.mock import patch

from tests._isolation import isolate_module, run_orch
from tests._orch_test_support import CLI_NOW, ORCH, _hours_ago, _OrchCliFixture, orch

setUpModule = isolate_module

_LOCAL_FLAGS = ("--now", CLI_NOW)


def evidence(event, **details):
    return {"event": event, "repo": "demo-app", "ts": CLI_NOW, **details}


class BacklogTest(_OrchCliFixture):
    def rank(self, *args, repo="demo-app"):
        return self.cli("backlog", "--repo", repo, *args)

    def plan(self, name, *rows, holds=""):
        path = self.plans / f"{name}.md"
        path.write_text(
            "# Roadmap\n\n## Current state\nRepo: demo/demo-app\n" + holds
            + "\n| ID | Item | State | PR / issue | Needs owner | After | Note | Threads |\n"
            + "|---|---|---|---|---|---|---|---|\n"
            + "\n".join(rows) + "\n", encoding="utf-8")
        return path

    def check_assets(self, want):
        return self.cli("check", want=want, flags=("--assets", str(self.assets), *_LOCAL_FLAGS))

    def forge_states(self, **states):
        (self.root / ".forge-states.json").write_text(json.dumps({
            "demo/demo-app": {number: {"state": state, "ts": stamp} for number, (state, stamp) in states.items()},
        }), encoding="utf-8")

    def test_ledger_only_shows_stale_open_issues_without_dispatching_them(self):
        self.seed(evidence("filing", ref="closed-group", issue="#4", severity="P0", rows=[]),
                  evidence("friction", issue="#5", ref="PR-12", severity="P0", category="navigation"),
                  evidence("friction", issue="#6", ref="PR-13", severity="P0", category="tool-economy"),
                  evidence("filing", ref="open-group", issue="#7", rows=[]))
        self.forge_states(**{"4": ("closed", CLI_NOW), "5": ("open", _hours_ago(2)), "7": ("open", CLI_NOW)})
        out = self.rank()
        for number in (4, 6):
            self.assertNotIn(f"#{number}:", out)
        self.assertIn("1 closed", out)
        self.assertIn("1 without a forge observation", out)
        self.assertIn("add issue refs to a plan and run orch.py board --reconcile", out)
        self.assertIn("#5: unverified", out)
        self.assertLess(out.index("#5:"), out.index("#7:"))
        self.assertEqual(out.splitlines()[-1], "action: dispatch #7 next")
        self.forge_states(**{"4": ("closed", CLI_NOW), "5": ("open", _hours_ago(2))})
        self.assertEqual(self.rank().splitlines()[-1], "action: none")
        out = self.cli("log", "--event", "friction", "--ref", "PR-14", "--note", "New symptom", "--category", "navigation")
        self.assertIn("ok: logged friction", out)

    def test_retro_counts_explicitly_linked_friction_but_cannot_reserve_it_again(self):
        self.seed(evidence("friction", issue="#4", ref="PR-12", severity="P1", category="navigation", ts=_hours_ago(2)),
                  evidence("retro", phase="start", claim="retro1", ts=_hours_ago(1)))
        out = self.cli("retro-check", "--repo", "demo-app", "--claim", "retro1")
        self.assertIn("friction: 1 new row(s)", out)
        self.assertIn("severity: P1 1", out)
        self.assertIn("1 already linked", out)
        out = self.cli("retro-check", "--repo", "demo-app", "--claim", "retro1", "--file", "duplicate",
                       "--rows", "1", "--severity", "P1", want=1)
        self.assertIn("already linked or reserved", out)

    def test_category_matching_starts_at_link_but_keeps_explicit_retro_group_rows(self):
        self.plan("roadmap", "| a | One | pending | #7 | no | | | |")
        self.seed(evidence("friction", ref="PR-80", category="navigation", ts=_hours_ago(6)),
                  evidence("friction", ref="PR-81", category="navigation", ts=_hours_ago(5)),
                  evidence("filing", ref="navigation-group", issue="#7", rows=[2], ts=_hours_ago(4)),
                  evidence("friction", ref="PR-82", category="navigation", ts=_hours_ago(3)))
        self.assertIn("2 occurrence(s)", self.rank())
        args = ("log", "--event", "friction", "--ref", "PR-83", "--note", "Logged later", "--category", "navigation")
        self.assertIn("ok: logged friction", self.cli(*args))
        self.assertNotIn("issue", self.rows()[-1])
        self.assertIn("3 occurrence(s)", self.rank())
        self.assertIn("use log --event friction --issue '#7'", self.cli("retro-check", "--repo", "demo-app"))

    def test_blocking_window_counts_only_distinct_reviews_after_friction(self):
        self.plan("roadmap", "| a | One | pending | #7 | no | | | |")
        self.seed(evidence("review-round", ref="PR-90", run_id="baseline", ts=_hours_ago(500)),
                  evidence("review-round", ref="PR-90", run_id="before-friction", ts=_hours_ago(300)),
                  evidence("friction", issue="#7", ref="PR-90", ts=_hours_ago(250)),
                  evidence("review-round", ref="PR-90", run_id="expired", ts=_hours_ago(200)),
                  evidence("escalate", ref="PR-90", ts=_hours_ago(180)),
                  evidence("review-round", ref="PR-90", run_id="recent", ts=_hours_ago(4)),
                  evidence("review-round", ref="PR-90", run_id="recent", ts=_hours_ago(3)))
        self.assertIn("1 extra full review(s)", self.rank())
        self.assertNotIn("escalation", self.rank())
        self.write_assets("  backlog:\n    blocking_window_days: 10\n")
        self.check_assets(0)
        self.assertIn("2 extra full review(s)", self.rank())
        self.assertIn("1 escalation(s)", self.rank())

    def test_owner_hold_blocks_dispatch_until_resumed_or_expired(self):
        self.plan("roadmap", "| a | One | pending | #7 | no | | | |",
                  "| b | Two | pending | #8 | no | | | |")
        self.seed(evidence("dispatch-hold", ref="#7", needs_owner=True, ts=_hours_ago(25)),
                  evidence("dispatch", ref="#8", needs_owner=True, ts=_hours_ago(1)))
        out = self.rank()
        self.assertIn("#8: 1 owner interruption(s)", out)
        self.assertEqual(out.splitlines()[-1], "action: dispatch #7 next")

    def test_current_holds_exclude_closed_prs_and_resumed_owner_dispatches(self):
        self.plan("roadmap", "| a | One | pending | #7 | no | | | |")
        self.seed(evidence("friction", issue="#7", ref="PR-90", ts=_hours_ago(2)),
                  evidence("gate", gate="land-check", ref="demo-app/PR-90", reason="review-chain", ts=_hours_ago(1)),
                  evidence("dispatch", ref="#7", needs_owner=True, ts=_hours_ago(2)),
                  evidence("dispatch", ref="#7", ts=_hours_ago(1)))
        self.forge_states(**{"90": ("merged", CLI_NOW)})
        out = self.rank()
        self.assertNotIn("blocks", out)
        self.assertNotIn("owner interruption", out)

    def test_board_ranks_archived_friction_without_a_raw_ledger_scan(self):
        self.plan("roadmap", "| a | One | pending | #7 | no | | | |")
        self.seed(evidence("friction", issue="#7", ref="PR-90", category="navigation"))
        archive = self.root / "ledger.jsonl.archive-0000000000000001"
        archive.write_text(json.dumps(evidence("friction", issue="#7", ref="PR-89", category="navigation")) + "\n")
        flags = ("--assets", str(self.assets), *_LOCAL_FLAGS)
        commands = [
            (("board", "--json", *flags), 0, 1, "2 occurrence(s)"),
            (("retro-check", "--repo", "demo-app", "--full", *flags), 1, 1, "2 occurrence(s)"),
            (("log", "--event", "friction", "--category", "navigation", "--ref", "PR-91", "--note", "Repeated", *flags),
             0, 0, "ok: logged friction"),
        ]
        backlog = orch._sibling_module("orch_backlog")
        store = type(orch._ledger.backend(self.ledger))
        for argv, scans, rankings, expected in commands:
            with (self.subTest(command=argv[0]),
                  patch.object(store, "iter_entries", autospec=True,
                               side_effect=store.iter_entries) as reader,
                  patch.object(backlog, "load", wraps=backlog.load) as ranking):
                rc, out = run_orch(orch, ORCH, argv, self.root, dict(os.environ))
                self.assertEqual(rc, 0, out)
                self.assertEqual(reader.call_count, scans, out)
                self.assertEqual(ranking.call_count, rankings, out)
                self.assertIn(expected, out)

    def test_retro_snapshot_keeps_audit_and_scoring_fields_with_original_positions(self):
        report = orch._sibling_module("orch_retro_report")
        rows = [(0, evidence("usage", details="large payload")),
                (1, evidence("complete", ref="PR-12", select_missing=True, outcome="failed",
                             issue="#7", failure_class="scope", details="large payload")),
                (2, evidence("report", ref="irrelevant", details="large payload")),
                (3, evidence("friction", ref="PR-12", note="friction details", error_excerpt="the error", issue="#7"))]
        with patch.object(type(orch._ledger.backend(self.ledger)), "iter_entries", return_value=iter(rows)):
            entries = list(report._report_entries(orch, self.ledger, full=True))
        self.assertEqual([pos for pos, _ in entries], [1, 2, 3])
        self.assertEqual(entries[0][1], {key: value for key, value in rows[1][1].items() if key != "details"})
        self.assertEqual(entries[1][1], evidence("report"))
        self.assertEqual(entries[2][1]["note"], "friction details")
        self.assertEqual(entries[2][1]["error_excerpt"], "the error")

    def test_bare_numeric_refs_do_not_match_an_issue_number(self):
        self.plan("roadmap", "| a | One | pending | #77 | no | | | |")
        self.seed(evidence("friction", ref="77"))
        self.assertNotIn("occurrence(s)", self.rank())
        args = ("log", "--event", "friction", "--ref", "77", "--note", "Numeric item ID")
        self.assertIn("ok: logged friction", self.cli(*args))
        self.cli(*args, "--issue", "77", want=1)
        self.assertNotIn("issue", self.rows()[-1])

    def test_recency_weights_and_ties(self):
        self.plan("roadmap", "| a | One | pending | #1 | no | | | |",
                  "| b | Two | pending | #2 | no | | | |",
                  "| c | Three | pending | #3 | no | | | |")
        self.seed(evidence("friction", ref="#1", ts=_hours_ago(168)),
                  evidence("friction", ref="#1", ts=_hours_ago(168)),
                  evidence("complete", ref="#2", outcome="failed"),
                  evidence("friction", ref="#3", ts="2100-01-01T00:00:00Z"))
        self.assertEqual(self.rank().splitlines()[-1], "action: dispatch #1 next")
        self.assertIn("2 occurrence(s), decay 1.00", self.rank())
        self.write_assets("  backlog:\n    half_life_days: 2.5\n    weights: {recurrence: 2, reach: 0}\n")
        self.check_assets(0)
        self.assertEqual(self.rank().splitlines()[-1], "action: dispatch #2 next")

    def test_blocking_effort_and_current_gate_resolution(self):
        self.plan("roadmap", "| a | Gate chain | pending | #7 | no | | effort: high; risk: high | |",
                  "| b | Other | pending | #8 | no | | severity: P0 | |",
                  "| c | Later | blocked after #7 | https://github.com/demo/demo-app/pull/92 | yes: decision | a | | |",
                  "| d | Paused | pending | #10 | no | | | |",
                  holds='<!-- orch:paused {"item d": "blocked by #7"} -->\n')
        self.seed(evidence("friction", ref="PR-90", issue="#7"),
                  evidence("gate", gate="land-check", ref="demo-app/PR-90", reason="review-chain"),
                  evidence("review-round", ref="PR-90", run_id="old"),
                  evidence("review-round", ref="PR-90", run_id="new"),
                  evidence("review-round", ref="PR-90", run_id="delta", delta_from="baseline"),
                  evidence("escalate", ref="PR-90"))
        out = self.rank()
        self.assertIn("blocks 3 item(s)/PR(s)", out)
        self.assertIn("1 extra full review(s)", out)
        self.assertEqual(out.splitlines()[-1], "action: dispatch #8 next")
        self.seed(evidence("gate", gate="land-check", ref="demo-app/PR-90", reason="resolved-changed"))
        self.assertIn("blocks 2 item(s)/PR(s)", self.rank())

    def test_plan_scope_and_forge_cache_keep_closed_and_active_work_out_of_dispatch(self):
        self.plan("first", "| a | Active | in progress | #1 | no | | P0 | |",
                  "| b | Closed at forge | pending | #2 | no | | P0 | |",
                  "| c | Ready | pending | #5 | no | | | |")
        self.plan("other", "| d | Other plan | pending | #6 | no | | P0 | |")
        (self.root / ".forge-states.json").write_text(json.dumps(
            {"demo/demo-app": {"2": {"state": "closed", "ts": CLI_NOW}}}), encoding="utf-8")
        out = self.rank("--plan", "first")
        self.assertNotIn("#2:", out)
        self.assertNotIn("#6:", out)
        self.assertIn("#1:", out)
        self.assertEqual(out.splitlines()[-1], "action: dispatch #5 next")
        self.assertEqual(self.rank(repo="elsewhere"), "action: none\n")

    def test_stale_forge_closures_keep_open_plan_items_visible_and_unverified(self):
        self.plan("roadmap", "| a | Stale closure | pending | #7 | no | | P0 | |",
                  "| b | Stale merge | pending | #8 | no | | P0 | |",
                  "| c | Fresh closure | pending | #9 | no | | P0 | |",
                  "| d | Ready | pending | #10 | no | | | |")
        self.seed(evidence("friction", issue="#7", ref="PR-30"),
                  evidence("filing", ref="closed-group", issue="#9", rows=[]),
                  evidence("friction", issue="#11", ref="PR-31"))
        self.forge_states(**{"7": ("closed", _hours_ago(2)), "8": ("merged", _hours_ago(2)),
                             "9": ("closed", CLI_NOW), "11": ("closed", _hours_ago(2))})

        for args in ((), ("--plan", "roadmap")):
            with self.subTest(args=args):
                out = self.rank(*args)
                self.assertIn("#7: unverified", out)
                self.assertIn("#8: unverified", out)
                self.assertNotIn("#9:", out)
                self.assertNotIn("#11:", out)
                self.assertIn("2 plan issue(s) with a stale forge closure", out)
                self.assertIn("orch.py board --reconcile", out)
                self.assertEqual(out.splitlines()[-1], "action: dispatch #10 next")

        self.forge_states(**{"7": ("open", CLI_NOW), "8": ("merged", CLI_NOW), "9": ("closed", CLI_NOW)})
        out = self.rank("--plan", "roadmap")
        self.assertNotIn("stale forge closure", out)
        self.assertNotIn("#8:", out)
        self.assertEqual(out.splitlines()[-1], "action: dispatch #7 next")

    def test_unscoped_plan_requires_explicit_selection(self):
        plan = self.plan("unscoped", "| a | One | pending | #4 | no | | | |")
        plan.write_text(plan.read_text().replace("Repo: demo/demo-app\n", ""), encoding="utf-8")
        self.assertEqual(self.rank(), "action: none\n")
        self.assertEqual(self.rank("--plan", "unscoped").splitlines()[-1], "action: dispatch #4 next")

    def test_cross_repo_threads_and_failures_count_towards_the_linked_issue(self):
        self.plan("roadmap", "| a | One | pending | #1 | no | | | |",
                  "| b | Shared | pending | #2 | no | | | worker-a |")
        self.seed(evidence("friction", issue="#1", ref="PR-12", component="project"),
                  evidence("failure", issue="demo/demo-app#2", ref="PR-5", repo="other-repo", thread="worker-b"))
        out = self.rank()
        self.assertIn("2 repo(s), 2 thread(s)", out)
        self.assertEqual(out.splitlines()[-1], "action: dispatch #2 next")

    def test_retro_suggests_linking_existing_issue_without_a_new_ledger_row(self):
        self.seed(evidence("friction", ref="PR-12", category="navigation"),
                  evidence("filing", ref="navigation-group", issue="https:-github.com-demo-demo-app-issues-7", rows=[1], severity="P2"),
                  evidence("friction", ref="navigation-group", category="navigation"))
        self.forge_states(**{"7": ("open", CLI_NOW)})
        args = ("log", "--event", "friction", "--ref", "PR-13", "--note", "More friction", "--category", "navigation")
        out = self.cli("retro-check", "--repo", "demo-app")
        self.assertIn("use log --event friction --issue '#7' for matching new occurrences", out)
        self.assertEqual(len(self.rows()), 3)
        self.cli(*args, "--issue", "https://github.com/demo/demo-app/issues/7")
        self.assertEqual(self.rows()[-1]["issue"], "demo/demo-app#7")
        self.assertIn("3 occurrence(s), decay 3.00", self.rank())
        out = self.cli("retro-check", "--repo", "demo-app")
        self.assertIn("backlog: #7", out)
        self.assertIn("use log --event friction --issue '#7' for matching new occurrences", out)
        self.assertIn("friction: 2 new row(s)", out)

    def test_retro_does_not_suggest_linking_an_ambiguous_group(self):
        self.seed(evidence("friction", ref="PR-12", issue="#7", category="navigation"),
                  evidence("friction", ref="PR-13", issue="#8", category="navigation"))
        self.forge_states(**{ref: ("open", CLI_NOW) for ref in ("7", "8")})
        out = self.cli("log", "--event", "friction", "--ref", "PR-14", "--note", "Another issue", "--category", "navigation")
        self.assertIn("ok: logged friction", out)
        self.assertNotIn("issue", self.rows()[-1])
        self.assertNotIn("use log --event friction --issue", self.cli("retro-check", "--repo", "demo-app"))
        self.assertEqual(self.rank().count("1 occurrence(s)"), 2)

    def test_board_preserves_plan_order_with_owner_questions_first(self):
        self.plan("roadmap", "| a | One | pending | #1 | no | | | |",
                  "| b | Two | pending | #2 | no | | P1 | |",
                  "| c | Owner | pending | #3 | yes: choose wording | | | |")
        flags = ("--assets", str(self.assets), *_LOCAL_FLAGS)
        board = self.cli("board", flags=flags)
        self.assertLess(board.index("| #3 |"), board.index("| #1 |"))
        self.assertLess(board.index("| #1 |"), board.index("| #2 |"))
        data = json.loads(self.cli("board", "--json", flags=flags))["data"]["plans"][0]["items"]
        self.assertTrue(all("backlog" not in row for row in data))
        self.assertEqual(self.rank().splitlines()[-1], "action: dispatch #2 next")

    def test_preferences_reject_unknown_weights_and_invalid_numbers(self):
        self.write_assets("  backlog:\n    half_life_days: 0\n    blocking_window_days: -1\n    weights: {recurrence: false, extra: 1}\n")
        out = self.check_assets(1)
        self.assertIn("preferences.backlog.half_life_days", out)
        self.assertIn("preferences.backlog.blocking_window_days", out)
        self.assertIn("preferences.backlog.weights", out)

    def test_operator_can_decline_a_match(self):
        self.seed(evidence("friction", ref="PR-12", issue="#7", category="navigation"))
        self.forge_states(**{"7": ("open", CLI_NOW)})
        self.cli("log", "--event", "friction", "--ref", "PR-13", "--note", "Different cause",
                 "--category", "navigation", "--unlinked")
        self.assertNotIn("issue", self.rows()[-1])
        self.assertIn("1 occurrence(s)", self.rank())

    def test_invalid_issue_link_leaves_the_ledger_intact(self):
        self.cli("log", "--event", "friction", "--ref", "PR-10", "--note", "Something", "--issue",
                 "https://github.com/demo/demo-app/pull/10", want=1)
        self.assertEqual(self.rows(), [])


if __name__ == "__main__":
    unittest.main()
