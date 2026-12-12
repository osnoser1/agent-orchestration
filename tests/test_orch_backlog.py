import json
import unittest

from tests._isolation import isolate_module
from tests._orch_test_support import CLI_NOW, _hours_ago, _OrchCliFixture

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

    def test_filing_groups_suggest_existing_issue_without_duplicate_row(self):
        self.seed(evidence("friction", ref="PR-12", category="navigation"),
                  evidence("filing", ref="navigation-group", issue="https:-github.com-demo-demo-app-issues-7", rows=[1], severity="P2"),
                  evidence("friction", ref="navigation-group", category="navigation"))
        args = ("log", "--event", "friction", "--ref", "PR-13", "--note", "More friction", "--category", "navigation")
        out = self.cli(*args)
        self.assertIn("action: attach this occurrence to the open issue", out)
        self.assertIn("--issue '#7'", out)
        self.assertEqual(len(self.rows()), 3)
        self.cli(*args, "--issue", "https://github.com/demo/demo-app/issues/7")
        self.assertEqual(self.rows()[-1]["issue"], "demo/demo-app#7")
        self.assertIn("3 occurrence(s), decay 3.00", self.rank())
        out = self.cli("retro-check", "--repo", "demo-app")
        self.assertIn("backlog: #7", out)
        self.assertIn("use log --event friction --issue '#7' for matching new occurrences", out)
        self.assertIn("friction: 1 new row(s)", out)

    def test_ambiguous_group_logs_normally(self):
        self.seed(evidence("friction", ref="PR-12", issue="#7", category="navigation"),
                  evidence("friction", ref="PR-13", issue="#8", category="navigation"))
        out = self.cli("log", "--event", "friction", "--ref", "PR-14", "--note", "Another issue", "--category", "navigation")
        self.assertIn("ok: logged friction", out)
        self.assertNotIn("issue", self.rows()[-1])

    def test_board_uses_same_score_and_preserves_owner_priority(self):
        self.plan("roadmap", "| a | One | pending | #1 | no | | | |",
                  "| b | Two | pending | #2 | no | | P1 | |",
                  "| c | Owner | pending | #3 | yes: choose wording | | | |")
        flags = ("--assets", str(self.assets), *_LOCAL_FLAGS)
        board = self.cli("board", flags=flags)
        self.assertLess(board.index("| #3 |"), board.index("| #2 |"))
        self.assertLess(board.index("| #2 |"), board.index("| #1 |"))
        data = json.loads(self.cli("board", "--json", flags=flags))["plans"][0]["items"]
        self.assertEqual(data[1]["backlog"]["reasons"][0], "P1")
        self.assertEqual(self.rank().splitlines()[-1], "action: dispatch #2 next")

    def test_preferences_reject_unknown_weights_and_invalid_numbers(self):
        self.write_assets("  backlog:\n    half_life_days: 0\n    weights: {recurrence: false, extra: 1}\n")
        out = self.check_assets(1)
        self.assertIn("preferences.backlog.half_life_days", out)
        self.assertIn("preferences.backlog.weights", out)

    def test_operator_can_decline_a_match(self):
        self.seed(evidence("friction", ref="PR-12", issue="#7", category="navigation"))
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
