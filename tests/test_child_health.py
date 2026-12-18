"""Child health is scoped to the coordinator's plans and recorded references."""
import json
from pathlib import Path
import tempfile
import unittest

from tests._isolation import isolate_module, run_cli
from tests._orch_test_support import ORCH, orch

setUpModule = isolate_module
NOW = "2026-12-15T02:00:00Z"


class ChildHealth(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.plans = self.root / "plans"
        self.plans.mkdir()
        (self.plans / "parent.md").write_text(
            "## Current state\n- Owner thread: parent\n| ID | Item | State | Needs owner | Threads |\n"
            "|---|---|---|---|---|\n| child | Child | running | no | child |\n")
        (self.plans / "child.md").write_text(
            "## Current state\n- Owner thread: child\n- Reports to: parent\n- Repo: team/example\n"
            "| ID | Item | State | PR / issue | Needs owner | Updated |\n|---|---|---|---|---|---|\n"
            "| a | First | done | #1 | no | 2026-12-15T00:00:00Z |\n"
            "| b | Second | done | #2 | no | 2026-12-15T00:00:00Z |\n")
        self.assets = self.root / "assets.yaml"
        self.ledger = self.root / "ledger.jsonl"

    def run_orch(self, *args):
        clock = () if args[0] == "plan-check" else ("--now", NOW)
        result = run_cli(ORCH, *map(str, args), "--assets", str(self.assets), *clock,
                         cwd=self.root, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout

    def write_events(self, count):
        events = []
        for number in range(1, count + 1):
            common = {"repo": "example", "ref": f"PR-{number}", "ts": "2026-12-15T01:00:00Z"}
            events += [{**common, "event": "review-cap", "decision": "close-and-redesign"},
                       {**common, "event": "friction", "signature": "test:repeat:example"}]
        self.ledger.write_text("".join(json.dumps(row) + "\n" for row in events))

    def board(self):
        return self.run_orch("board", "--plans-dir", self.plans, "--mine", "parent", "--ledger", self.ledger)

    def test_board_threshold_and_disabled(self):
        self.write_events(1)
        self.assertNotIn("reprioritise it", self.board())
        self.write_events(2)
        out = self.board()
        self.assertIn("cap 2", out)
        self.assertIn("test:repeat:example", out)
        self.assertIn("items 2 done, 0 open", out)
        self.assertIn("redesign epic", out.splitlines()[-1])
        self.assets.write_text("preferences:\n  supervision:\n    child_health: off\n")
        self.assertNotIn("child health:", self.board())

    def test_excludes_other_repositories_and_old_evidence(self):
        rows = [
            {"event": "review-cap", "repo": "other", "ref": "PR-1", "decision": "close-and-redesign", "ts": NOW},
            {"event": "review-cap", "repo": "example", "ref": "PR-2", "decision": "close-and-redesign", "ts": "2026-12-13T00:00:00Z"},
        ]
        self.ledger.write_text("".join(json.dumps(row) + "\n" for row in rows))
        out = self.board()
        self.assertIn("cap 0", out)
        self.assertNotIn("reprioritise it", out)

    def test_parked_cap_and_open_escalation(self):
        path = self.plans / "child.md"
        path.write_text(path.read_text().replace("| a | First | done", "| a | First | blocked")
                        .replace("| b | Second | done", "| b | Second | in progress"))
        rows = [
            {"event": "review-cap", "repo": "example", "ref": "PR-1", "decision": "ask", "ts": NOW},
            {"event": "escalate", "repo": "example", "ref": "PR-2", "cause": "rework", "ts": NOW},
        ]
        self.ledger.write_text("".join(json.dumps(row) + "\n" for row in rows))
        out = self.board()
        self.assertIn("cap 1 | escalated 1", out)
        self.assertNotIn("reprioritise it", out.splitlines()[-1])

    def test_policy_schema_accepts_thresholds_and_rejects_unknowns(self):
        validate = orch._PROCESS_MAPS["Supervision"]["child_health"]
        self.assertTrue(validate("off"))
        self.assertTrue(validate({"window_hours": 48, "repeat_friction": 3}))
        self.assertFalse(validate({"window_hours": 0}))
        self.assertFalse(validate({"repeat_friction": 1}))
        self.assertFalse(validate({"unknown": 2}))

    def test_stored_identity_prevents_cross_repository_attribution(self):
        identity = {"version": 1, "kind": "pr", "authority": "github.com", "repo_path": "other/example",
                    "item_id": "1", "proof": {"fetch": "github.com/other/example"}}
        rows = [{"event": "review-cap", "repo": "example", "ref": "PR-1", "ref_identity": identity,
                 "decision": "close-and-redesign", "ts": NOW}]
        self.ledger.write_text("".join(json.dumps(row) + "\n" for row in rows))
        self.assertIn("cap 0", self.board())

    def test_landed_work_is_not_a_cap_closure(self):
        path = self.plans / "child.md"
        path.write_text(path.read_text().replace("| a | First | done", "| a | First | merged"))
        self.write_events(1)
        self.assertIn("cap 0", self.board())

    def test_stop_and_redesign_uses_review_policy(self):
        path = self.plans / "child.md"
        path.write_text(path.read_text().replace("| a | First | done", "| a | First | in progress"))
        row = {"event": "review-round", "repo": "example", "ref": "PR-1", "result": "design-gap",
               "run_id": "review-1", "ts": NOW}
        self.ledger.write_text(json.dumps(row) + "\n")
        self.assertIn("cap 1", self.board())

    def test_tick_batch_and_plan_header_survives_item(self):
        self.write_events(2)
        snapshot = self.root / "snapshot.json"
        snapshot.write_text('{"threads": []}')
        out = self.run_orch("tick", "--plans-dir", self.plans, "--snapshot", snapshot, "--mine", "parent")
        self.assertIn("child health: child", out)
        self.assertIn("redesign epic", out.splitlines()[-1])
        self.run_orch("item", self.plans / "child.md", "a", "--state", "done")
        self.assertIn("Reports to: parent", (self.plans / "child.md").read_text())
        self.run_orch("plan-check", self.plans / "child.md")

    def test_tick_unreadable_ledger_is_advisory_in_both_modes(self):
        self.ledger.write_bytes(b'{"event":"friction"}\n\xff\xfe bad \xff\n')
        snapshot = self.plans / "parent.threads.json"
        snapshot.write_text('{"repo":"example","threads":[]}')
        for args in (("--plans-dir", self.plans, "--snapshot", snapshot, "--mine", "parent"), (snapshot,)):
            with self.subTest(args=args):
                output = self.run_orch("tick", *args)
                self.assertIn("note: unable to read child health evidence", output)
                self.assertNotIn("Traceback", output)
                if len(args) == 1:
                    self.assertIn("action: stop supervision; all items closed", output)
                self.assets.write_text("preferences:\n  supervision:\n    child_health: off\n")
                baseline = self.run_orch("tick", *args)
                self.assets.unlink()
                self.assertEqual([line for line in output.splitlines() if not line.startswith("note: unable to read child health")],
                                 baseline.splitlines())

    def test_active_tick_falls_back_after_unreadable_child_health_ledger(self):
        self.ledger.write_bytes(b'{"event":"friction"}\n\xff\xfe bad \xff\n')
        snapshot = self.plans / "parent.threads.json"
        snapshot.write_text(json.dumps({"repo": "example", "threads": [
            {"id": "worker", "ref": "PR-1", "role": "implementer", "state": "running"}]}))
        output = self.run_orch("tick", snapshot)
        self.assertIn("note: unable to read child health evidence", output)
        self.assertNotIn("Traceback", output)

    def test_directory_ledger_and_board_read_failure_remain_advisory(self):
        self.ledger.mkdir()
        snapshot = self.plans / "parent.threads.json"
        snapshot.write_text('{"repo":"example","threads":[]}')
        for args in (("--plans-dir", self.plans, "--snapshot", snapshot, "--mine", "parent"), (snapshot,)):
            with self.subTest(args=args):
                self.assertIn("note: unable to read child health evidence", self.run_orch("tick", *args))
        self.assertIn("unable to read backlog evidence", self.board())

    def test_open_count_includes_stale_and_undated_items(self):
        path = self.plans / "child.md"
        path.write_text(path.read_text().replace("| a | First | done", "| a | First | in progress")
                        .replace("2026-12-15T00:00:00Z", "2026-12-10T00:00:00Z", 1)
                        .replace("| b | Second | done", "| b | Second | pending")
                        .replace("2026-12-15T00:00:00Z", "", 1))
        self.assertIn("items 0 done, 2 open", self.board())

    def test_escalation_threshold_is_configurable(self):
        path = self.plans / "child.md"
        path.write_text(path.read_text().replace("| a | First | done", "| a | First | in progress"))
        row = {"event": "escalate", "repo": "example", "ref": "PR-1", "cause": "status", "ts": NOW}
        self.ledger.write_text(json.dumps(row) + "\n")
        self.assertNotIn("reprioritise it", self.board())
        self.ledger.write_text((json.dumps(row) + "\n") * 2)
        self.assertIn("reprioritise it", self.board())
        self.assets.write_text("preferences:\n  supervision:\n    child_health:\n      escalations: 3\n")
        self.assertNotIn("reprioritise it", self.board())
        self.assertFalse(orch._PROCESS_MAPS["Supervision"]["child_health"]({"escalations": 0}))

    def test_done_rows_do_not_make_a_peer_a_child(self):
        self.write_events(2)
        child = self.plans / "child.md"
        child.write_text(child.read_text().replace("- Reports to: parent\n", ""))
        parent = self.plans / "parent.md"
        self.assertIn("child health: child", self.board())
        parent.write_text(parent.read_text().replace("| child | Child | running |", "| child | Child | done |"))
        self.assertNotIn("child health:", self.board())
        parent.write_text(parent.read_text().replace("| child | Child | done |", "| child | Child | hecho |"))
        self.assertNotIn("child health:", self.board())
        parent.write_text(parent.read_text().replace("| child | Child | hecho |", "| child | Child | dropped |"))
        self.assertNotIn("child health:", self.board())

    def test_reports_to_still_counts_when_the_row_is_done(self):
        self.write_events(2)
        parent = self.plans / "parent.md"
        parent.write_text(parent.read_text().replace("| child | Child | running |", "| child | Child | done |"))
        self.assertIn("child health: child", self.board())

    def test_cap_closures_name_the_redesign_route_and_other_signals_keep_the_text(self):
        redesign = "open or route to a redesign epic"
        self.write_events(2)
        out = self.board()
        self.assertIn(redesign, out.splitlines()[-1])
        self.assertLessEqual(len(out.splitlines()[-1]), 350)
        rows = [{"repo": "example", "ref": f"PR-{n}", "ts": NOW, "event": "friction", "signature": "test:repeat:example"}
                for n in (1, 2)]
        self.ledger.write_text("".join(json.dumps(row) + "\n" for row in rows))
        out = self.board()
        self.assertIn("reprioritise it before the owner asks (pull a tooling fix ahead, split a PR, or stop and redesign)", out)
        self.assertNotIn(redesign, out.splitlines()[-1])

    def test_tick_names_the_redesign_route_for_cap_closures(self):
        self.write_events(2)
        snapshot = self.root / "snapshot.json"
        snapshot.write_text('{"threads": []}')
        out = self.run_orch("tick", "--plans-dir", self.plans, "--snapshot", snapshot, "--mine", "parent")
        self.assertIn("open or route to a redesign epic", out.splitlines()[-1])
