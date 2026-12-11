"""Regression coverage for implementer handback triage and recording."""

import json
import shlex

from tests._isolation import isolate_module
from tests.test_retro_stack import NOW, RetroWorkspace

setUpModule = isolate_module


class HandbackTests(RetroWorkspace):
    rung = "pool-a:claude-sonnet-5-5@medium"
    candidates = "pool-a:claude-sonnet-5-5,pool-b:claude-sonnet-5-5"

    def setUp(self):
        super().setUp()
        self.report = self.root / "child report.txt"
        self.assets.write_text("providers: [{id: pool-a}, {id: pool-b}]\n", encoding="utf-8")

    def select(self, run=None, ref="task"):
        args = ("--run-id", run) if run else ()
        rc, out = self.orch("log", "--event", "select", "--ref", ref, "--complexity", "standard",
                            "--risk", "low", "--provider", "pool-a", "--model", "claude-sonnet-5-5",
                            "--effort", "medium", *args)
        self.assertEqual(rc, 0, out)

    def handback(self, report, *flags, now=NOW):
        self.report.write_text(report, encoding="utf-8")
        rc, out = self.orch("handback", "--ref", "task", "--report", self.report,
                            "--candidates", self.candidates, *flags, now=now)
        self.assertEqual(rc, 0, out)
        return out, self.action(out)

    def action(self, out):
        lines = out.splitlines()
        self.assertEqual([line for line in lines if line.startswith("action: ")], lines[-1:], out)
        self.assertTrue(lines[-1].startswith("action: "), out)
        return lines[-1].removeprefix("action: ")

    def test_classification_uses_leading_status_and_delivery_evidence(self):
        cases = (
            ("STATUS: DONE\nStill looking", True, "done"),
            ("STATUS: ESCALATE\nAssessment", True, "unknown"),
            ("Partial changes", False, "unknown"),
            ("Partial changes\nSTATUS: DONE", True, "incomplete"),
            ("PR https://forge.example/team/repo/pull/17", True, "unknown"),
            ("PR https://forge.example/team/repo/-/merge_requests/17", True, "unknown"),
            ("Commit 123abcd", True, "unknown"),
            ("Commit " + "a" * 40, True, "unknown"),
        )
        for report, expect_pr, expected in cases:
            with self.subTest(report=report, expect_pr=expect_pr):
                out, _ = self.handback(report, *(("--expect-pr",) if expect_pr else ()))
                self.assertIn(f"handback: {expected}\n", out)
        self.assertFalse(self.ledger.exists())

    def test_records_selection_and_continued_turn_then_escalates(self):
        self.select("first")
        _, action = self.handback("Partial changes", "--expect-pr")
        self.assertIn(f"continue once on {self.rung}", action)
        _, action = self.handback("STATUS: INCOMPLETE\nPR https://forge.example/team/repo/pull/17",
                                  "--run-id", "second", "--effective", self.rung)
        command = shlex.split(action)
        self.assertEqual(command[:2], ["orch.py", "escalate"])
        self.assertEqual(command[command.index("--cause") + 1], "status")
        self.assertEqual(command[command.index("--available") + 1], self.candidates)
        rc, out = self.orch(*command[1:-4])
        self.assertEqual(rc, 0, out)
        self.assertIn("rerun select --role implementer", out)
        self.assertEqual([row["run_id"] for row in self.rows() if row["event"] == "complete"], ["first", "second"])

    def test_replay_and_blocked_question_preserve_one_row_per_run(self):
        self.select("first")
        self.handback("STATUS: INCOMPLETE")
        for _ in range(2):
            _, action = self.handback("STATUS: BLOCKED\nQuestion: Which design should we use?",
                                      "--run-id", "second", "--effective", self.rung)
            self.assertEqual(action, "decide Question: Which design should we use?; then continue or escalate")
        self.assertEqual([row["run_id"] for row in self.rows() if row["event"] == "complete"], ["first", "second"])

    def test_distinct_recent_turns_use_the_configured_window(self):
        with self.assets.open("a", encoding="utf-8") as assets:
            assets.write("preferences: {select: {early_handback_window_hours: 1}}\n")
        self.select("first")
        self.handback("STATUS: BLOCKED")
        _, action = self.handback("STATUS: INCOMPLETE", "--run-id", "second", "--effective", self.rung,
                                  now="2026-11-20T23:00:00Z")
        self.assertTrue(action.startswith("continue once"), action)

    def test_disabled_auto_recording_prints_runnable_command(self):
        with self.assets.open("a", encoding="utf-8") as assets:
            assets.write("preferences: {handback: {auto_classify: false}}\n")
        self.select("first")
        _, action = self.handback("STATUS: INCOMPLETE")
        self.assertEqual(len(self.rows()), 1)
        rc, out = self.orch(*shlex.split(action)[1:-4])
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.rows()[-1]["run_id"], "first")

    def test_ambiguity_never_picks_a_run_or_rung(self):
        self.select("first")
        self.select("parallel")
        _, action = self.handback("STATUS: INCOMPLETE")
        self.assertIn("--run-id '<run-id>' --effective '<provider:model@effort>'", action)
        self.assertEqual(len(self.rows()), 2)
        _, action = self.handback("STATUS: INCOMPLETE", "--run-id", "parallel")
        self.assertTrue(action.startswith("continue once"), action)
        self.assertEqual(self.rows()[-1]["run_id"], "parallel")

    def test_dispatch_receipt_supplies_run_and_effective(self):
        repo = self.root.name
        self.select(ref="task")
        with self.ledger.open("a", encoding="utf-8") as ledger:
            ledger.write(json.dumps({"event": "dispatch", "repo": repo, "role": "implementer", "ref": "task",
                                     "run_id": "dispatched", "effective": self.rung, "ts": NOW}) + "\n")
        _, action = self.handback("STATUS: INCOMPLETE")
        self.assertTrue(action.startswith("continue once"), action)
        self.assertEqual(self.rows()[-1]["run_id"], "dispatched")

    def test_verified_managed_dispatch_binds_its_run_to_the_selection(self):
        self.git("init", "-q")
        self.git("remote", "add", "origin", f"https://github.com/org/{self.root.name}.git")
        self.select()
        plan = self.root / "work.md"
        plan.write_text(f"Repo: org/{self.root.name}\n\n## Current state\n- Owner thread: owner-a\n\n"
                        "| ID | Item | State | Needs owner |\n|---|---|---|---|\n"
                        "| task | Work | pending | no |\n", encoding="utf-8")
        dispatch = ("item", plan, "task", "--dispatch", "implementation")
        rc, out = self.orch(*dispatch)
        self.assertEqual(rc, 0, out)
        rc, out = self.orch(*dispatch, "--thread", "worker-a", "--thread-harness", "t3", "--worker-run", "run-a",
                            "--expected", self.rung, "--provider", "pool-a", "--model", "claude-sonnet-5-5",
                            "--effort", "medium", "--service-tier", "default")
        self.assertEqual(rc, 0, out)
        self.assertIn("dispatch-check: ok", out)
        _, action = self.handback("STATUS: INCOMPLETE")
        self.assertTrue(action.startswith("continue once"), action)
        self.assertEqual(self.rows()[-1]["run_id"], "run-a")

    def test_log_corrects_all_missing_flags_in_one_action(self):
        args = ("log", "--event", "complete", "--outcome", "incomplete", "--handback")
        rc, out = self.orch(*args)
        self.assertEqual(rc, 1, out)
        self.assertIn("--handback, --ref, --run-id, --effective", out)
        action = self.action(out)
        self.assertIn("--role implementer --outcome incomplete --ref '<item-ref>'", action)
        self.assertIn("--run-id '<run-id>' --effective '<provider:model@effort>'", action)
        self.select("first")
        self.select("other", ref="unrelated")
        rc, out = self.orch(*args, "--run-id", "first")
        self.assertEqual(rc, 1, out)
        action = self.action(out)
        self.assertIn(f"--ref task --run-id first --effective {self.rung}", action)
        self.assertEqual(len(self.rows()), 2)
