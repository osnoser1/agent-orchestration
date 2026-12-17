"""Plan rows, owner decisions, and plan lifecycle."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
import re
import shlex
import shutil
import stat
import unittest

from tests._isolation import isolate_module, run_cli
from tests._plan_items_fixture import PlanItemsFixture, HEADER, ORCH

setUpModule = isolate_module


class PlanItems(PlanItemsFixture, unittest.TestCase):
    def test_ref_lists_keep_other_items_and_sanitize_urls_in_every_position(self):
        url = "https://github.com/demo/library/pull/7"
        secret = "https://FAKE-USER:FAKE-TOKEN@github.com/demo/library/pull/7"
        for raw, expected in (
            (url + ", #5", url + ", #5"),
            (url + " #5", url + " #5"),
            (url + "?diff=split, #5", url + ", #5"),
            (f"(see {url}#discussion).", f"(see {url})."),
            (f"see {url}#discussion. #5", f"see {url}. #5"),
            (secret + ", #5", url + ", #5"),
            ("#5; " + secret, "#5; " + url),
            (f"[#7]({secret}#discussion)", f"[#7]({url})"),
            ("https://bugzilla.example/show_bug.cgi?id=(101)&access_token=FAKE-TOKEN, #5",
             "https://bugzilla.example/show_bug.cgi?id=(101), #5"),
            ("https://FAKE-USER@example.test/x?id=1&private_token=FAKE-TOKEN;#5", "https://example.test/x?id=1;#5"),
            ("https://FAKE(USER):FAKE-TOKEN@[2001:db8::1]/g/r/pull/7, #5",
             "https://[2001:db8::1]/g/r/pull/7, #5"),
        ):
            with self.subTest(ref=raw):
                result = run_cli(ORCH, "item", "sample", "Item one", "--ref", raw, "--json",
                                 "--assets", str(self.assets), cwd=self.root, text=True, capture_output=True)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn(expected, self.plan.read_text())
                self.assertNotIn("FAKE-", result.stdout + result.stderr + self.plan.read_text())
                self.assertEqual(result.stderr.count("advisory:"), int(raw != expected))

    def test_owner_guidance_uses_harness_override(self):
        env = {**os.environ, "T3CODE_THREAD_ID": "t3-owner", "CODEX_THREAD_ID": " codex-owner ",
               "AGENT_ORCHESTRATION_HARNESS": "codex"}
        output = self.run_orch("item", "sample", "Work", "--new", env=env)
        self.assertIn("action: add Owner thread: codex-owner", output)

    def test_reuses_answers_across_plans_and_routes_foreign_updates(self):
        header = ("## Current state\n- Owner thread: {owner}\n"
                  "| ID | Item | State | Needs owner | PR / issue |\n|---|---|---|---|---|\n")
        self.plan.write_text(header.format(owner="owner-a") + "| task | Task | pending | yes: When? | acme/app#12 |\n")
        other = self.plans / "other.md"
        other.write_text(header.format(owner="owner-b") + "| task | Task | pending | yes: When? | https://github.com/acme/app/issues/12 |\n")
        board = self.run_orch("board", "--mine", "owner-a")
        self.assertIn("owner-a", board)
        self.assertIn("other", board)
        output = self.run_orch("item", "other", "task", "--state", "blocked")
        self.assertIn("decide", output)
        self.assertIn("owner-a", output)
        self.run_orch("decide", "other", "task", "Tomorrow")
        board = self.run_orch("board", "--mine", "owner-a")
        self.assertIn("Tomorrow", board)
        self.assertIn("action: reuse decision", board)
        selected = self.run_orch("select", "--plan", "sample", "--ref", "task",
                                 "--complexity", "standard", "--risk", "low",
                                 "--available", "codex:gpt-6-2-sol")
        self.assertIn("action: reuse decision", selected)
        board_json = json.loads(self.run_orch("board", "--mine", "owner-a", "--json"))["data"]
        self.assertEqual(board_json["needs_owner"], 0)
        self.assertEqual(board_json["plans"][0]["items"][0]["reuse_decision"], "Tomorrow")
        selected = self.run_orch("select", "--ref", "acme/app#12", "--complexity", "standard",
                                 "--risk", "low", "--available", "codex:gpt-6-2-sol")
        self.assertIn("action: reuse decision", selected)
        command = next(line.removeprefix("apply: ") for line in selected.splitlines() if line.startswith("apply: "))
        self.run_orch("decide", "--reject", "sample", "task")
        self.run_orch(*shlex.split(command)[1:], want=1)
        self.assertIn("1 need the owner", self.run_orch("board", "--mine", "owner-a"))
        self.run_orch("item", "other", "task", "--needs-owner", "When?", now="2026-11-21T21:00:00Z")
        self.run_orch("decide", "other", "task", "Friday", now="2026-11-21T22:00:00Z")
        self.assertIn("Friday", self.run_orch("board", "--mine", "owner-a"))

    def test_legacy_merge_answer_does_not_suppress_a_rollback_question(self):
        header = ("## Current state\n| ID | Item | State | Needs owner | PR / issue |\n"
                  "|---|---|---|---|---|\n")
        self.plan.write_text(header + "| task | Task | pending | no | acme/app#12 |\n")
        other = self.plans / "other.md"
        other.write_text(header + "| copy | Task | pending | no | acme/app#12 |\n")
        self.run_orch("decide", "other", "copy", "Yes, merge it", now="2026-09-01T00:00:00Z")
        self.run_orch("item", "sample", "task", "--needs-owner", "Rollback the release?")
        board = self.run_orch("board")
        self.assertIn("1 need the owner", board)
        self.assertIn("note: earlier decision 2026-09-01 may apply", board)
        selected = self.run_orch("select", "--ref", "acme/app#12", "--complexity", "standard",
                                 "--risk", "low", "--available", "codex:gpt-6-2-sol")
        self.assertIn("note: earlier decision 2026-09-01 may apply", selected)
        self.assertNotIn("action: reuse decision", selected)
        self.run_orch("decide", "--reject", "sample", "task")
        self.assertNotIn("earlier decision", self.run_orch("board"))
        self.assertIn("1 need the owner", self.run_orch("board"))
        self.run_orch("item", "sample", "task", "--needs-owner", "What next?", now="2026-11-22T00:00:00Z")
        other.write_text(header + "| task | Task | pending | yes: What next? | acme/app#12 |\n")
        self.run_orch("decide", "other", "task", "Finish the rollout", now="2026-11-21T00:00:00Z")
        board = self.run_orch("board")
        self.assertIn("note: earlier decision 2026-11-21 may apply", board)
        self.assertNotIn("action: reuse decision", board)

    def test_closing_plan_preserves_audit_and_hides_it_from_board(self):
        row = json.loads(self.run_orch("item", "sample", "Open work", "--needs-owner", "When?",
                                       "--note", "Existing context", "--json"))["data"]
        (self.plans / "brief.md").write_text("# Brief\n")
        output = self.run_orch("board")
        self.assertNotIn("skipped", output)
        self.run_orch("plan", "close", "sample", "--outcome", "dropped", "--note", "Scope dropped", evidence=True)
        stored = self.plan.read_text()
        self.assertIn("| dropped |", stored)
        self.assertIn("Existing context", stored)
        self.assertIn("Scope dropped", stored)
        self.assertNotIn("yes: When?", stored)
        self.assertEqual(json.loads(self.run_orch("board", "--json"))["data"]["plans"], [])
        self.run_orch("plan", "close", "sample", "--outcome", "dropped", "--note", "Scope dropped")
        self.assertEqual(self.plan.read_text(), stored)
        closed = json.loads(self.run_orch("item", "sample", row["id"], "--json"))["data"]
        self.assertEqual(closed["state"], "dropped")
        self.run_orch("plan", "reopen", "sample")
        reopened = self.board()["items"][0]
        self.assertEqual(reopened["state"], "dropped")
        self.assertIn("Scope dropped", reopened["note"])

    def test_child_progress_reports_only_meaningful_changes_by_default(self):
        item = json.loads(self.run_orch("item", "sample", "Work", "--new", "--json"))["data"]["id"]
        output = self.run_orch("item", "sample", item, "--from", "child-a", "--note", "Started")
        self.assertRegex(output.splitlines()[-1], r"^action: add Owner thread: .+; then silent$")
        self.plan.write_text(self.plan.read_text().replace("## Current state\n", "## Current state\n- Owner thread: owner-a\n", 1))
        for flags, want in (([], "silent"), (["--note", "Progress"], "silent"),
                            (["--state", "in progress"], "report"), (["--state", "IN  PROGRESS: 3/5"], "silent"),
                            (["--failure-class", "tool"], "report"), (["--failure-class", "tool"], "silent"),
                            (["--needs-owner", "When?"], "report")):
            output = self.run_orch("item", "sample", item, "--from", "child-a", *flags)
            self.assertEqual(output.splitlines()[-1], "action: " + want)

    def test_child_reports_changed_blocked_reason(self):
        item = json.loads(self.run_orch("item", "sample", "Work", "--new", "--json"))["data"]["id"]
        self.plan.write_text(self.plan.read_text().replace("## Current state\n", "## Current state\n- Owner thread: owner-a\n", 1))
        self.run_orch("item", "sample", item, "--from", "child-a", "--state", "blocked: waiting CI")
        out = self.run_orch("item", "sample", item, "--from", "child-a", "--state", "blocked: owner must pick scope")
        self.assertEqual(out.splitlines()[-1], "action: report")

    def test_expire_followups_uses_age_and_protects_future_work(self):
        self.assets.write_text("providers: []\nfollowups:\n"
                               "  - kind: resume\n    ref: old\n    needs: any\n    recorded_at: 2026-11-01T00:00:00Z\n"
                               "  - kind: resume\n    ref: future\n    needs: any\n    after: 2027-01-01T00:00:00Z\n"
                               "  - kind: resume\n    ref: undated\n    needs: any\n")
        output = self.run_orch("select", "--complexity", "standard", "--risk", "low",
                               "--available", "codex:gpt-6-2-sol", "--ref", "next-item")
        self.assertIn("note: 1 stale follow-up(s); run orch.py followups --stale", output)
        due = [line for line in output.splitlines() if line.startswith("followup due:")]
        self.assertTrue(any("undated" in line for line in due), output)
        self.assertFalse(any("old" in line for line in due), output)
        stamped = self.assets.read_text()
        self.assertIn("ref: old", stamped)
        self.assertIn("seen_at: 2026-11-20T21:00:00+00:00", stamped)
        output = self.run_orch("followups", "--stale", now="2026-11-30T00:00:00Z")
        self.assertIn("stale: [resume] undated", output)
        self.assertEqual(stamped, self.assets.read_text())
        archive = self.assets.with_name("followups-archive.jsonl")
        archive.mkdir()
        self.run_orch("followups", "--expire", want=1)
        self.assertEqual(stamped, self.assets.read_text())
        archive.rmdir()
        output = self.run_orch("followups", "--expire")
        self.assertIn("archived: [resume] old", output)
        self.assertNotIn("ref: old", self.assets.read_text())
        self.assertIn("ref: future", self.assets.read_text())
        self.assertIn("ref: undated", self.assets.read_text())
        self.assertEqual(json.loads(archive.read_text())["followup"]["ref"], "old")
        self.assertIn("restored: [resume] old", self.run_orch("followups", "--restore", "old"))
        restored = self.assets.read_text()
        self.assertIn("ref: old", restored)
        self.assertIn("already active", self.run_orch("followups", "--restore", "old"))
        self.assertEqual(restored, self.assets.read_text())

    def test_board_repeats_version_notice_until_explicit_acknowledgement(self):
        self.plan.write_text(HEADER + "- Owner thread: owner-a\n")
        state = self.plans / ".skill-versions.json"
        state.write_text(json.dumps({"owner-a": "0.59.0"}), encoding="utf-8")
        for _ in range(2):
            output = self.run_orch("board", "--mine", "owner-a", "--full")
            self.assertRegex(output, r"skill updated v[\d.]+→v[\d.]+; re-read SKILL.md")
            self.assertIn("Time-only quota resets use preferences.quota_reset_timezone", output)
            self.assertIn("Explicit service tier on every dispatch and resume", output)
            self.assertIn("acknowledge: orch.py board --ack-version", output)
        version = re.search(r"skill updated v[\d.]+→v([\d.]+)", output)[1]
        self.run_orch("board", "--mine", "owner-a", "--ack-version", version)
        self.assertNotIn("skill updated", self.run_orch("board", "--mine", "owner-a"))
        self.assertEqual(json.loads(state.read_text())["owner-a"], version)

    def test_board_acknowledgement_delivers_only_due_owner_questions(self):
        self.plan.write_text(
            HEADER + "- Owner thread: owner-a\n"
            "| ID | Item | State | Needs owner | PR / issue |\n|---|---|---|---|---|\n"
            "| first | First | pending | yes: When? | - |\n"
            "| second | Second | pending | yes: Which? | - |\n"
        )
        version = re.search(r'(?m)^  version: "([^"]+)"', (ORCH.parent.parent / "SKILL.md").read_text())[1]
        scoped = ("board", "--mine", "owner-a")
        ack = (*scoped, "--ack-version", version)
        state = self.plans / ".board-nudges.json"
        state.write_text(json.dumps({"days": {"sample": "2026-11-20"}}))

        self.assertIn("action: bring the 2 owner decision(s)", self.run_orch(*scoped))
        self.assertEqual(self.run_orch(*ack).splitlines()[-1],
                         "action: none; version acknowledged, 2 unchanged owner decision(s) already reported")
        self.assertEqual(self.run_orch(*ack, now="2026-11-21T20:59:59Z").splitlines()[-1],
                         "action: none; version acknowledged, 2 unchanged owner decision(s) already reported")
        self.assertIn("action: bring the 2 owner decision(s)", self.run_orch(*ack, now="2026-11-21T21:00:00Z"))
        self.assertEqual(json.loads(state.read_text())["days"], {"sample": "2026-11-20"})

        self.plan.write_text(self.plan.read_text().replace("When?", "Where?"))
        changed = self.run_orch(*ack, now="2026-11-21T21:00:01Z")
        self.assertIn("action: bring the 1 owner decision(s)", changed)
        self.assertIn("yes, Where?", changed)
        self.assertNotIn("Which?", changed)
        full = self.run_orch(*ack, "--full", now="2026-11-21T21:00:01Z")
        self.assertIn("already reported: Which?", full)
        self.assertEqual(full.splitlines()[-1],
                         "action: none; version acknowledged, 2 unchanged owner decision(s) already reported")

        self.plan.write_text(self.plan.read_text().replace("pending | yes: Which?", "blocked | yes: Which?"))
        changed = self.run_orch(*ack, now="2026-11-21T21:00:02Z")
        self.assertIn("action: bring the 1 owner decision(s)", changed)
        self.assertIn("yes, Which?", changed)
        self.assertNotIn("Where?", changed)

        self.assets.write_text("preferences:\n  board:\n    owner_question_reminder_hours: 2\n")
        self.assertIn("action: bring the 2 owner decision(s)", self.run_orch(*ack, now="2026-11-21T23:00:02Z"))

    def _owner_question_board(self):
        self.plan.write_text(
            HEADER + "- Owner thread: owner-a\n"
            "| ID | Item | State | Needs owner | PR / issue |\n|---|---|---|---|---|\n"
            "| first | First | pending | yes: When? | - |\n"
        )
        version = re.search(r'(?m)^  version: "([^"]+)"', (ORCH.parent.parent / "SKILL.md").read_text())[1]
        return ("board", "--mine", "owner-a", "--ack-version", version)

    def test_board_delivers_reopened_question_without_an_intermediate_board(self):
        board = self._owner_question_board()
        self.assertIn("action: bring the 1 owner decision(s)", self.run_orch(*board))
        self.run_orch("item", "sample", "first", "--state", "done", now="2026-11-20T21:01:00Z")
        self.run_orch("item", "sample", "first", "--state", "pending", now="2026-11-20T21:02:00Z")
        self.assertIn("action: bring the 1 owner decision(s)", self.run_orch(*board, now="2026-11-20T21:03:00Z"))
        self.run_orch("decide", "sample", "first", "Tomorrow", now="2026-11-20T21:04:00Z")
        self.run_orch("item", "sample", "first", "--needs-owner", "When?", now="2026-11-20T21:05:00Z")
        self.assertIn("action: bring the 1 owner decision(s)", self.run_orch(*board, now="2026-11-20T21:06:00Z"))

    def test_board_records_delivery_only_after_successful_publish(self):
        board = self._owner_question_board()
        bad_target = self.plans / "missing" / "board.json"
        output = self.run_orch(*board, "--publish", bad_target, want=1)
        self.assertIn(repr(str(bad_target)), output)
        self.assertEqual(len(output.splitlines()), 1)
        self.assertTrue(output.startswith("error: 1 problem(s); action:"))
        self.assertFalse((self.plans / ".board-nudges.json").exists())

        target = self.root / "board.json"
        self.run_orch(*board, "--publish", target)
        self.assertIn("action: bring the 1 owner decision(s)", json.loads(target.read_text())["decision"])
        self.assertIn("1 unchanged owner decision(s) already reported", self.run_orch(*board))

    def test_board_redelivers_a_question_recorded_in_the_future(self):
        board = self._owner_question_board()
        self.run_orch(*board, now="2026-11-21T21:00:00Z")
        output = self.run_orch(*board, now="2026-11-20T21:00:00Z")
        self.assertIn("action: bring the 1 owner decision(s)", output)

    def test_board_falls_back_on_invalid_reminder_and_honors_repo_override(self):
        board = self._owner_question_board()
        self.assets.write_text("preferences:\n  board:\n    owner_question_reminder_hours: tomorrow\n")
        self.assertIn("preferences.board.owner_question_reminder_hours", self.run_orch("check", want=1))
        self.assertEqual(json.loads(self.run_orch("board", "--json"))["data"]["needs_owner"], 1)
        self.assertIn("action: bring the 1 owner decision(s)", self.run_orch("board"))
        self.assertIn("action: bring the 1 owner decision(s)", self.run_orch(*board))
        self.assertIn("1 unchanged owner decision(s) already reported",
                      self.run_orch(*board, now="2026-11-20T23:00:00Z"))

        (self.root / "AGENTS.md").write_text('## Orchestration\n- Board: {"owner_question_reminder_hours": 2}\n')
        self.assertIn("action: bring the 1 owner decision(s)",
                      self.run_orch(*board, "--repo-dir", self.root, now="2026-11-20T23:00:00Z"))

    def test_board_rejects_wrong_version_before_delivering_questions(self):
        output = self.run_orch("board", "--mine", "owner-a", "--ack-version", "wrong", want=1)
        self.assertEqual(len(output.splitlines()), 1)
        self.assertTrue(output.startswith("action: cannot acknowledge 'wrong'"))
        self.assertFalse((self.plans / ".board-nudges.json").exists())

    def test_board_auto_acknowledges_only_quiet_updates(self):
        skill = self.root / "skill"
        shutil.copytree(ORCH.parent.parent, skill)
        entry = skill / "SKILL.md"
        entry.write_text(re.sub(r'(?m)^  version: "[^"]+"', '  version: "1.0.2"', entry.read_text()), encoding="utf-8")
        (skill / "references/changelog.md").write_text(
            "# Changelog\n\n## 1.0.2\n\n- No orchestrator-facing changes.\n", encoding="utf-8")
        (skill / "references/changelog-archive-1.0.1.md").write_text(
            "# Changelog\n\n## 1.0.1\n\n- Updated the dispatch instructions.\n", encoding="utf-8")
        self.plan.write_text(HEADER + "- Owner thread: owner-a\n")
        state = self.plans / ".skill-versions.json"

        def board_from(previous):
            state.write_text(json.dumps({"owner-a": previous}), encoding="utf-8")
            result = run_cli(skill / "scripts/orch.py", "board", "--mine", "owner-a", "--assets", self.assets,
                             cwd=self.root, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            return result.stdout, json.loads(state.read_text())["owner-a"]

        quiet, acknowledged = board_from("1.0.1")
        self.assertNotIn("skill updated", quiet)
        self.assertNotIn("--ack-version", quiet)
        self.assertEqual(acknowledged, "1.0.2")
        mixed, acknowledged = board_from("1.0.0")
        self.assertIn("Updated the dispatch instructions.", mixed)
        self.assertIn("--ack-version 1.0.2", mixed)
        self.assertNotIn("No orchestrator-facing changes.", mixed)
        self.assertEqual(acknowledged, "1.0.0")

    def test_finished_plan_age_and_supervision_override(self):
        self.assets.write_text("preferences:\n  board: {close_after_days: 1}\n"
                               "  supervision: {report_progress: always}\nproviders: []\n")
        row = json.loads(self.run_orch("item", "sample", "Finish rollout", "--state", "done", "--json"))["data"]
        self.assertNotIn("close due", self.run_orch("board"))
        self.assertIn("close due: sample", self.run_orch("board", now="2026-11-21T21:00:00Z"))
        self.assertTrue(self.run_orch("item", "sample", row["id"], "--from", "worker").endswith("action: report\n"))

    def test_decide_routes_and_records_an_answer_without_overwriting_item_fields(self):
        self.plan.write_text(HEADER + "- Owner thread: owner-a\n", encoding="utf-8")
        row = json.loads(self.run_orch("item", "sample", "Prepare rollout", "--needs-owner", "Which scope?",
                                       "--note", "Keep this note", "--thread", "worker-a", "--json"))["data"]
        item = row["id"]
        self.assertIn(f"plan {self.plan}", self.run_orch("board"))
        args = ("decide", "sample", item, r"Use A | B\C", "--source", "other-thread")
        result = self.run_orch(*args)
        self.assertIn(r"Use A | B\C", result)
        self.assertEqual(result.splitlines()[-1], "action: send the message above to owner-a")
        self.run_orch(*args, now="2026-11-20T22:00:00Z")
        row = self.board()["items"][0]
        self.assertFalse(row["needs_owner"])
        self.assertEqual((row["state"], row["note"], row["threads"]), ("pending", "Keep this note", ["worker-a"]))
        self.assertEqual(row["decisions"], [
            {"at": "2026-11-20T21:00:00.000000+00:00", "text": r"Use A | B\C", "source": "other-thread", "question": "Which scope?"},
        ])
        self.assertEqual(json.loads(self.run_orch("item", "sample", item, "--json"))["data"]["decisions"], row["decisions"])
        self.assertIn("owner decision:", self.run_orch("board", "--mine", "owner-a"))
        self.run_orch("item", "sample", item, "--needs-owner", "When?")
        self.run_orch("decide", "sample", item, "Tomorrow", now="2026-11-21T21:00:00Z")
        self.assertEqual([entry["text"] for entry in self.board()["items"][0]["decisions"]],
                         [r"Use A | B\C", "Tomorrow"])

    def test_decide_rejects_bad_input_and_reports_a_missing_owner(self):
        item = json.loads(self.run_orch("item", "sample", "Prepare rollout", "--needs-owner", "When?", "--json"))["data"]["id"]
        before = self.plan.read_bytes()
        for argv in (("missing", "Tomorrow"), (item, "line\nbreak"), (item, "Yes", "--source", "a b")):
            self.run_orch("decide", "sample", *argv, want=1)
            self.assertEqual(self.plan.read_bytes(), before)
        output = self.run_orch("decide", "sample", item, "Tomorrow")
        self.assertIn("action: add Owner thread:", output)
        self.assertFalse(self.board()["items"][0]["needs_owner"])

    def test_decide_routes_to_owner_even_if_the_plan_cannot_be_written(self):
        self.plan.write_text(HEADER + "- Owner thread: owner-a\n", encoding="utf-8")
        row = json.loads(self.run_orch("item", "sample", "Prepare rollout", "--needs-owner", "When?", "--json"))["data"]
        self.plan.with_suffix(".md.items.lock").unlink(missing_ok=True)
        self.plan.with_suffix(".md.items.lock").mkdir()
        before = self.plan.read_bytes()
        result = self.run_orch("decide", "sample", row["id"], "Tomorrow", "--source", "other-thread", want=1)
        self.assertIn(": Tomorrow", result)
        self.assertIn("Record this decision on the item", result)
        self.assertEqual(result.splitlines()[-1], "action: send the message above to owner-a")
        self.assertEqual(self.plan.read_bytes(), before)

    def test_decide_routes_when_decisions_cell_is_corrupt_or_plan_is_missing(self):
        self.plan.write_text(HEADER + "- Owner thread: owner-a\n"
                             "| ID | Item | State | Needs owner | Decisions |\n"
                             "|---|---|---|---|---|\n"
                             "| task | Task | blocked | yes: When? | broken |\n")
        before = self.plan.read_bytes()
        result = self.run_orch("decide", "sample", "task", "Tomorrow", want=1)
        self.assertIn("repair the item's Decisions cell", result)
        self.assertIn("message: Owner decision for sample.md/task: Tomorrow", result)
        self.assertEqual(result.splitlines()[-1], "action: send the message above to owner-a")
        self.assertEqual(self.plan.read_bytes(), before)
        result = self.run_orch("decide", "missing", "task", "Tomorrow", want=1)
        self.assertIn("note: plan not found.", result)
        self.assertIn("message: Owner decision for missing.md/task: Tomorrow", result)

    def test_decide_prints_the_full_unsaved_decision_in_compact_output(self):
        decision = "Use the current scope. " * 30 + "End."
        result = self.run_orch("decide", "missing", "task", decision, want=1)
        message = "".join([result.splitlines()[1], *(line[2:] for line in result.splitlines()[2:-1])])
        self.assertIn(decision, message)

    def test_decide_uses_configured_blocked_state_for_an_owner_wait(self):
        self.plan.write_text(HEADER + "- Owner thread: owner-a\n", encoding="utf-8")
        self.assets.write_text("preferences: {board: {state_prefixes: {needs-owner: [ask], blocked: [paused]}}}\n",
                               encoding="utf-8")
        row = json.loads(self.run_orch("item", "sample", "Prepare rollout", "--state", "ask", "--json"))["data"]
        self.run_orch("decide", "sample", row["id"], "Use the current scope", "--source", "owner-a")
        updated = self.board()["items"][0]
        self.assertEqual((updated["state"], updated["readiness"]), ("paused", "blocked"))
        self.assertFalse(updated["needs_owner"])

    def test_create_update_and_use_dependency_ids(self):
        self.run_orch("item", "sample", "Prepare API", "--state", "pending")
        first = self.board()["items"][0]
        self.run_orch("item", self.plan, "Read API", "--after", first["id"])
        self.run_orch("item", self.plan, first["id"], "--state", "failed", "--note", r"retry A | check B")
        prepare, read = self.board()["items"]
        self.assertEqual(prepare["id"], first["id"])
        self.assertEqual(prepare["note"], "retry A | check B")
        self.assertEqual(read["readiness"], "blocked")
        self.assertIn(first["id"], str(read["blockers"]))
        self.run_orch("item", self.plan, first["id"], "--state", "done")
        self.assertEqual(self.board()["items"][1]["readiness"], "ready")

    def test_legacy_upgrade_preserves_sections_and_escaped_cells_even_without_final_newline(self):
        original = ("# Title\r\n\r\n## Current state\r\n"
                    "| Code | What | Status | Link | Needs owner | Extra |\r\n"
                    "| --- | --- | --- | --- | --- | --- |\r\n"
                    "| A | Old item | running | #6 | yes: choose | keep |")
        self.plan.write_bytes(original.encode())
        legacy = self.board()["items"][0]
        self.run_orch("item", self.plan, legacy["id"], "--no-needs-owner", "--note", r"branch \ | tag")
        self.run_orch("item", self.plan, "New item", "--after", legacy["id"])
        result = self.plan.read_bytes()
        self.assertTrue(result.startswith(b"# Title\r\n\r\n## Current state\r\n"))
        self.assertIn(b"| keep |", result)
        self.assertNotIn(b"\n", result.replace(b"\r\n", b""))
        old, new = self.board()["items"]
        self.assertEqual((old["id"], old["needs_owner"], old["note"]), (legacy["id"], False, r"branch \ | tag"))
        self.assertEqual(new["after"], [legacy["id"]])

    def test_dependency_projection_reports_missing_duplicate_and_cycles(self):
        self.plan.write_text(HEADER + "| ID | Item | State | Needs owner | After |\n|---|---|---|---|---|\n"
                             "| start | Baseline | done | no | |\n"
                             "| next | Unblocked | pending | no | start |\n"
                             "| a | Cycle one | pending | no | b |\n"
                             "| b | Cycle two | pending | no | a |\n"
                             "| c | Missing | pending | no | removed |\n"
                             "| d | Duplicate | done | no | |\n"
                             "| d | Duplicate two | pending | no | |\n"
                             "| e | Ambiguous prereq | pending | no | d |\n", encoding="utf-8")
        rows = self.board()["items"]
        self.assertEqual([r["readiness"] for r in rows], ["finished", "ready"] + ["blocked"] * 6)
        self.assertIn("dependency cycle", rows[2]["blockers"])
        self.assertIn("missing dependency removed", rows[4]["blockers"])
        self.assertIn("duplicate item ID d", rows[5]["blockers"])
        self.assertIn("ambiguous dependency d", rows[7]["blockers"])
        before = self.plan.read_bytes()
        for change in (["next", "--after", "next"], ["next", "--after", "start,start"], ["next", "--after", "missing"]):
            self.run_orch("item", self.plan, *change, want=1)
        self.assertEqual(self.plan.read_bytes(), before)

    def test_simultaneous_item_updates_do_not_lose_rows(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            outputs = list(pool.map(lambda name: self.run_orch("item", self.plan, name, "--new"), ["One", "Two"]))
        self.assertTrue(all("action: add Owner thread:" in out for out in outputs))
        self.assertEqual({r["title"] for r in self.board()["items"]}, {"One", "Two"})

    def test_unknown_id_requires_correct_id_or_explicit_creation(self):
        self.run_orch("item", self.plan, "Existing work")
        foreign = self.plans / "foreign.md"
        foreign.write_text(HEADER, encoding="utf-8")
        self.run_orch("item", foreign, "Another plan")
        foreign_id = next(row for row in json.loads(self.run_orch("board", "--json"))["data"]["plans"]
                          if row["plan"] == "foreign")["items"][0]["id"]
        before = self.plan.read_bytes()
        for selector, flags, hint in (("i-00000000", (), "ID"), (foreign_id, ("--new",), "title"), ("deploy", (), "--new")):
            with self.subTest(selector=selector):
                out = self.run_orch("item", self.plan, selector, "--state", "done", *flags, want=1)
                self.assertIn(f"no item {selector}", out.splitlines()[-1])
                self.assertIn(hint, out.splitlines()[-1])
        self.assertEqual(before, self.plan.read_bytes())
        self.run_orch("item", self.plan, "deploy", "--new")

    def test_item_and_board_share_checkout_policy_and_allow_localized_prefixes(self):
        (self.root / ".agents").mkdir()
        (self.root / ".agents/orchestration.md").write_text(
            '- Board: {"state_prefixes":{"pending":["planned","à faire"],"done":["shipped","terminé"]}}\n', encoding="utf-8")
        self.run_orch("item", self.plan, "Localizable work", "--state", "à faire")
        row = self.board()["items"][0]
        self.assertEqual((row["state"], row["readiness"]), ("à faire", "ready"))
        env = {**os.environ, "HOME": str(self.root)}
        self.assertEqual(self.board("--repo", "~", env=env)["items"][0]["readiness"], "ready")
        self.run_orch("item", self.plan, row["id"], "--state", "terminé")
        self.assertEqual(self.board()["items"][0]["group"], "done")

    def test_item_preserves_every_byte_outside_table_and_file_mode(self):
        before = "# Title\u2028continued\fmore\r\n\r\n## Current state\r\n\r\n### Items\r\n".encode()
        after = "\r\n## Follow-up\r\n- Keep line one\u2029and line two\vhere.\r\nEnd".encode()
        self.plan.write_bytes(before + b"| Item | State | Needs owner |\r\n|---|---|---|\r\n| Work | pending | no |\r\n" + after)
        if os.name != "nt":
            self.plan.chmod(0o664)
        self.run_orch("item", self.plan, "Work", "--state", "running")
        result = self.plan.read_bytes()
        self.assertTrue(result.startswith(before))
        self.assertTrue(result.endswith(after))
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(self.plan.stat().st_mode), 0o664)
