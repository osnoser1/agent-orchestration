from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from hashlib import sha256
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
from pathlib import Path
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
from tests._isolation import isolate_module as setUpModule, run_cli  # noqa: E402, F401

ORCH = REPO_ROOT / "skills/agent-orchestration/scripts/orch.py"
NOW = "2026-11-20T21:00:00Z"
HEADER = "# Sample plan\n\n## Current state\n\n"


class PlanItems(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.assets = self.root / "assets.yaml"
        self.plans = self.root / "plans"
        self.plans.mkdir()
        self.plan = self.plans / "sample.md"
        self.plan.write_text(HEADER, encoding="utf-8")

    def run_orch(self, command, *args, now=NOW, want=0, env=None, input=None, cwd=None):
        if env is None:
            env = dict(os.environ)
            for marker in ("AGENT_ORCHESTRATION_HARNESS", "T3CODE_THREAD_ID", "CODEX_THREAD_ID"):
                env.pop(marker, None)
        p = run_cli(ORCH, command, *map(str, args), "--assets", str(self.assets), "--now", now,
                    cwd=cwd or self.root, env=env, capture_output=True, text=True, input=input)
        self.assertEqual(p.returncode, want, p.stdout + p.stderr)
        self.assertEqual(p.stderr, "")
        return p.stdout

    def board(self, *args, **kwargs):
        return json.loads(self.run_orch("board", "--json", *args, **kwargs))["plans"][0]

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
        board_json = json.loads(self.run_orch("board", "--mine", "owner-a", "--json"))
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
                                       "--note", "Existing context", "--json"))
        (self.plans / "brief.md").write_text("# Brief\n")
        output = self.run_orch("board")
        self.assertNotIn("skipped", output)
        self.run_orch("plan", "close", "sample", "--outcome", "dropped", "--note", "Scope dropped")
        stored = self.plan.read_text()
        self.assertIn("| dropped |", stored)
        self.assertIn("Existing context", stored)
        self.assertIn("Scope dropped", stored)
        self.assertNotIn("yes: When?", stored)
        self.assertEqual(json.loads(self.run_orch("board", "--json"))["plans"], [])
        self.run_orch("plan", "close", "sample", "--outcome", "dropped", "--note", "Scope dropped")
        self.assertEqual(self.plan.read_text(), stored)
        closed = json.loads(self.run_orch("item", "sample", row["id"], "--json"))
        self.assertEqual(closed["state"], "dropped")
        self.run_orch("plan", "reopen", "sample")
        reopened = self.board()["items"][0]
        self.assertEqual(reopened["state"], "dropped")
        self.assertIn("Scope dropped", reopened["note"])

    def test_child_progress_reports_only_meaningful_changes_by_default(self):
        item = json.loads(self.run_orch("item", "sample", "Work", "--new", "--json"))["id"]
        output = self.run_orch("item", "sample", item, "--from", "child-a", "--note", "Started")
        self.assertRegex(output.splitlines()[-1], r"^action: add Owner thread: .+; then silent$")
        self.plan.write_text(self.plan.read_text().replace("## Current state\n", "## Current state\n- Owner thread: owner-a\n", 1))
        for flags, want in (([], "silent"), (["--note", "Progress"], "silent"),
                            (["--state", "in progress"], "report"), (["--state", "IN  PROGRESS: 3/5"], "silent"),
                            (["--failure-class", "tool"], "report"), (["--failure-class", "tool"], "silent"),
                            (["--needs-owner", "When?"], "report")):
            output = self.run_orch("item", "sample", item, "--from", "child-a", *flags)
            self.assertEqual(output.splitlines()[-1], "action: " + want)

    def test_expire_followups_uses_age_and_protects_future_work(self):
        self.assets.write_text("providers: []\nfollowups:\n"
                               "  - kind: resume\n    ref: old\n    needs: any\n    recorded_at: 2026-11-01T00:00:00Z\n"
                               "  - kind: resume\n    ref: future\n    needs: any\n    after: 2027-01-01T00:00:00Z\n"
                               "  - kind: resume\n    ref: undated\n    needs: any\n")
        output = self.run_orch("select", "--complexity", "standard", "--risk", "low",
                               "--available", "codex:gpt-6-2-sol")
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

    def test_board_auto_acknowledges_only_quiet_updates(self):
        skill = self.root / "skill"
        shutil.copytree(ORCH.parent.parent, skill)
        entry = skill / "SKILL.md"
        entry.write_text(re.sub(r'(?m)^  version: "[^"]+"', '  version: "1.0.2"', entry.read_text()), encoding="utf-8")
        (skill / "references/changelog.md").write_text(
            "# Changelog\n\n## 1.0.2\n\n- No orchestrator-facing changes.\n"
            "\n## 1.0.1\n\n- Updated the dispatch instructions.\n", encoding="utf-8")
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
        row = json.loads(self.run_orch("item", "sample", "Finish rollout", "--state", "done", "--json"))
        self.assertNotIn("close due", self.run_orch("board"))
        self.assertIn("close due: sample", self.run_orch("board", now="2026-11-21T21:00:00Z"))
        self.assertTrue(self.run_orch("item", "sample", row["id"], "--from", "worker").endswith("action: report\n"))

    def test_decide_routes_and_records_an_answer_without_overwriting_item_fields(self):
        self.plan.write_text(HEADER + "- Owner thread: owner-a\n", encoding="utf-8")
        row = json.loads(self.run_orch("item", "sample", "Prepare rollout", "--needs-owner", "Which scope?",
                                       "--note", "Keep this note", "--thread", "worker-a", "--json"))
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
        self.assertEqual(json.loads(self.run_orch("item", "sample", item, "--json"))["decisions"], row["decisions"])
        self.assertIn("owner decision:", self.run_orch("board", "--mine", "owner-a"))
        self.run_orch("item", "sample", item, "--needs-owner", "When?")
        self.run_orch("decide", "sample", item, "Tomorrow", now="2026-11-21T21:00:00Z")
        self.assertEqual([entry["text"] for entry in self.board()["items"][0]["decisions"]],
                         [r"Use A | B\C", "Tomorrow"])

    def test_decide_rejects_bad_input_and_reports_a_missing_owner(self):
        item = json.loads(self.run_orch("item", "sample", "Prepare rollout", "--needs-owner", "When?", "--json"))["id"]
        before = self.plan.read_bytes()
        for argv in (("missing", "Tomorrow"), (item, "line\nbreak"), (item, "Yes", "--source", "a b")):
            self.run_orch("decide", "sample", *argv, want=1)
            self.assertEqual(self.plan.read_bytes(), before)
        output = self.run_orch("decide", "sample", item, "Tomorrow")
        self.assertIn("action: add Owner thread:", output)
        self.assertFalse(self.board()["items"][0]["needs_owner"])

    def test_decide_routes_to_owner_even_if_the_plan_cannot_be_written(self):
        self.plan.write_text(HEADER + "- Owner thread: owner-a\n", encoding="utf-8")
        row = json.loads(self.run_orch("item", "sample", "Prepare rollout", "--needs-owner", "When?", "--json"))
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

    def test_tick_requires_matching_assignment_harness_and_contiguous_t3_pages(self):
        self.plan.write_text(HEADER + "- Owner thread: owner-a\n")
        workers = ["00000000-0000-4000-8000-00000000000" + str(i) for i in range(1, 4)]
        for tag, worker in zip(("t3", "codex", None), workers):
            flags = ("--thread-harness", tag) if tag else ()
            self.run_orch("item", "sample", worker, "--new", "--state", "running", "--thread", worker, *flags)
        pages = []
        for cursor, next_cursor in ((0, 10), (10, 20), (20, None)):
            page = self.root / f"page-{cursor}.json"
            page.write_text(json.dumps({"cursor": cursor, "structuredContent": {"threads": [], "nextCursor": next_cursor}}))
            pages.append(page)
        for incomplete in ((pages[0], pages[2]), (pages[2],)):
            output = self.run_orch("tick", "--from", "t3", *incomplete)
            self.assertIn("3 unobserved", output)
            self.assertNotIn("not open", output)
        output = self.run_orch("tick", "--from", "t3", *reversed(pages))
        self.assertIn("1 not open, 2 unobserved", output)
        self.assertIn("Worker ID: " + workers[0], output)
        sessions = self.root / "sessions"
        sessions.mkdir()
        output = self.run_orch("tick", "--from", "codex", sessions)
        self.assertIn("1 not open, 2 unobserved", output)
        self.assertIn("Worker ID: " + workers[1], output)

    def test_decide_uses_configured_blocked_state_for_an_owner_wait(self):
        self.plan.write_text(HEADER + "- Owner thread: owner-a\n", encoding="utf-8")
        self.assets.write_text("preferences: {board: {state_prefixes: {needs-owner: [ask], blocked: [paused]}}}\n",
                               encoding="utf-8")
        row = json.loads(self.run_orch("item", "sample", "Prepare rollout", "--state", "ask", "--json"))
        self.run_orch("decide", "sample", row["id"], "Use the current scope", "--source", "owner-a")
        updated = self.board()["items"][0]
        self.assertEqual((updated["state"], updated["readiness"]), ("paused", "blocked"))
        self.assertFalse(updated["needs_owner"])

    def test_dispatch_workspace_and_target_repository(self):
        host = self.root / "host"
        for name in ("host", "app"):
            checkout = self.root / name
            subprocess.run(["git", "init", "-q", str(checkout)], check=True)
            subprocess.run(["git", "-C", str(checkout), "remote", "add", "upstream",
                            f"git@github.com:acme/{name}.git"], check=True)
        for name, ref, repo, fallback in (
            ("Local", "acme/host#1", "github.com/acme/host", None),
            ("Remote", "acme/app#2", "github.com/acme/app", "gh pr create -R acme/app"),
            ("Other", "FORGE.EXAMPLE/team/tool#3", "forge.example/team/tool",
             "example-cli open forge.example/team/tool"),
        ):
            with self.subTest(ref=ref):
                self.run_orch("item", "sample", name, "--new", "--ref", ref)
                self.assets.write_text(
                    f"preferences:\n  workspace:\n    root: {self.root / 'my worktrees'}\n"
                    "    pr_commands:\n      forge.example: [example-cli, open]\n"
                    if name == "Other" else ""
                )
                rows = self.board()["items"]
                item = next(row["id"] for row in rows if row["title"] == name)
                output = self.run_orch("item", "sample", item, "--dispatch", "implement", cwd=host)
                receipt = json.loads(self.plan.with_name(self.plan.name + ".dispatch.json").read_text())
                record = next(record for record in receipt.values() if record["item"] == item)
                self.assertEqual(record["repo"], repo)
                if fallback:
                    self.assertIn("WORKSPACE:", output)
                    expected_path = (self.root / "my worktrees" if name == "Other"
                                     else self.root / "app-wt") / item
                    command = next(line.removeprefix("Create: ") for line in output.splitlines()
                                   if line.startswith("Create: "))
                    self.assertIn("worktree add", command)
                    self.assertIn(str(expected_path), shlex.split(command))
                    if name == "Other":
                        self.assertIn(f"https://{repo}.git", shlex.split(command))
                    else:
                        self.assertIn("fetch -- upstream HEAD", command)
                        self.assertNotIn("clone", shlex.split(command))
                    self.assertIn(fallback, output)
                else:
                    self.assertNotIn("WORKSPACE:", output)
                    self.assertNotIn("route", record)
                self.assets.unlink()

    def test_cross_repo_dispatch_route_and_receipt(self):
        self.plan.write_text(HEADER + "- Owner thread: plan-owner\n")
        self.assets.write_text(
            "harnesses:\n"
            "  target-aware:\n"
            "    adapters:\n"
            "      cross_repo: {subagent: true, thread: true}\n"
        )
        self.run_orch("item", "sample", "Work", "--new", "--ref", "acme/app#4")
        receipts = self.plan.with_name(self.plan.name + ".dispatch.json")
        args = ("item", "sample", self.board()["items"][0]["id"], "--dispatch")
        cases = (
            ("target-aware", "subagent", (), ""),
            ("t3", "thread", ("subagent",), ""),
            ("unrecognized", "shared-worktree", ("subagent", "thread"), ""),
            ("target-aware", "thread", (), "preferences:\n  dispatch:\n"
             "    cross_repo_routes: [thread, shared-worktree, subagent]\n"),
            ("t3", "shared-worktree", ("subagent",), "preferences:\n  dispatch:\n"
             "    cross_repo_routes: [subagent, shared-worktree]\n"),
        )
        base = self.assets.read_text()
        for index, (harness, route, skipped, override) in enumerate(cases):
            with self.subTest(harness=harness, route=route, override=override):
                self.assets.write_text(base + override)
                prepare = ("--harness", harness, *args, f"step-{index}")
                env = {"T3CODE_THREAD_ID": "active-coordinator"} if harness == "t3" else None
                output = self.run_orch(*prepare, env=env)
                record, = json.loads(receipts.read_text()).values()
                self.assertEqual(record["route"], route)
                self.assertEqual(tuple(record["route_skipped"]), skipped)
                action = output.splitlines()[-1]
                self.assertIn(f"route {route}", action)
                for name in skipped:
                    self.assertIn(f"{name}: {record['route_skipped'][name]}", action)
                self.assertEqual("WORKSPACE:" in output, route == "shared-worktree")
                self.assertEqual("COORDINATOR:" in output, route == "thread")
                if route == "thread":
                    coordinator = "active-coordinator" if harness == "t3" else "plan-owner"
                    self.assertEqual(record["coordinator"], coordinator)
                    self.assertIn(f"COORDINATOR: {coordinator}", output)
                    self.assertIn("PR <full URL>, head <SHA>, checks and reviews <state>", output)
                self.assets.write_text("preferences:\n  dispatch:\n    cross_repo_routes: [shared-worktree]\n")
                replay = self.run_orch(*prepare)
                self.assertIn(f"route {route}", replay.splitlines()[-1])
                self.assertIn("reconcile", replay.splitlines()[-1])
                if route == "thread":
                    self.assertIn(f"COORDINATOR: {coordinator}", replay)
                receipts.unlink()

    def test_cross_repo_dispatch_missing_coordinator_and_invalid_order(self):
        self.run_orch("item", "sample", "Work", "--new", "--ref", "acme/app#4")
        prepare = ("--harness", "t3", "item", "sample", self.board()["items"][0]["id"], "--dispatch", "implement")
        for order in ("[]", "[duplicate, shared-worktree]", "[thread, thread, shared-worktree]",
                      "[thread]", "shared-worktree", "null"):
            with self.subTest(order=order):
                self.assets.write_text(f"preferences:\n  dispatch:\n    cross_repo_routes: {order}\n")
                self.assertIn("preferences.dispatch.cross_repo_routes", self.run_orch(*prepare, want=1))
                self.assertIn("preferences.dispatch.cross_repo_routes", self.run_orch("check", want=1))
                self.assertFalse(self.plan.with_name(self.plan.name + ".dispatch.json").exists())
        self.assets.unlink()
        output = self.run_orch(*prepare)
        self.assertIn("route shared-worktree", output.splitlines()[-1])
        self.assertIn("thread: coordinator ID unavailable", output.splitlines()[-1])

    def test_cross_repo_dispatch_validates_adapter_flags(self):
        self.assets.write_text(
            "harnesses:\n  t3:\n    adapters:\n      cross_repo: {thread: maybe}\n"
        )
        self.run_orch("item", "sample", "Work", "--new", "--ref", "acme/app#4")
        item = self.board()["items"][0]["id"]
        error = "adapters.cross_repo.thread: expected true or false"
        self.assertIn(error, self.run_orch("check", want=1))
        result = self.run_orch("--harness", "t3", "item", "sample", item, "--dispatch", "implement", want=1)
        self.assertIn(error, result)
        self.assertFalse(self.plan.with_name(self.plan.name + ".dispatch.json").exists())

    def test_dispatch_workspace_command_reuses_existing_branch_and_worktree(self):
        projects = self.root / "project files"
        host, source = projects / "host", projects / "app"
        projects.mkdir()
        for checkout in (host, source):
            subprocess.run(["git", "init", "-q", str(checkout)], check=True)
        git = ["git", "-C", str(source)]
        subprocess.run([*git, "remote", "add", "origin", "https://github.com/acme/app.git"], check=True)
        subprocess.run([*git, "-c", "user.name=Test", "-c", "user.email=test@example.test",
                        "commit", "-q", "--allow-empty", "-m", "Initial"], check=True)
        self.assets.write_text("preferences:\n  workspace:\n    branch_prefix: dispatch/\n    base: main\n")
        self.run_orch("item", "sample", "Work", "--new", "--ref", "acme/app#4")
        item = self.board()["items"][0]["id"]
        args = ("item", "sample", item, "--dispatch", "implement")
        output = self.run_orch(*args, cwd=host)
        command = next(line.removeprefix("Create: ") for line in output.splitlines() if line.startswith("Create: "))
        self.assertIn("fetch -- origin main", command)
        subprocess.run([*git, "branch", f"dispatch/{item}"], check=True)
        for _ in range(2):
            subprocess.run(["sh", "-c", command], check=True, capture_output=True)
        replay = self.run_orch(*args, cwd=host)
        self.assertIn("Create: " + command, replay)
        self.assertIn("reconcile", replay)

    def test_dispatch_workspace_reports_unresolved_targets_and_configuration(self):
        host = self.root / "host"
        host.mkdir()
        (self.root / "app").mkdir()
        cases = (
            ("Collision", "acme/app#1", "", "belongs to another checkout"),
            ("Ambiguous", "acme/app#1, acme/other#2", "", "use one target repository"),
            ("Mixed forges", "acme/app#1, forge.example/acme/tool#3", "", "use one target repository"),
            ("Missing adapter", "forge.example/acme/tool#3", "", "workspace.pr_commands for forge.example"),
            ("Invalid root", "acme/tool#1", "preferences:\n  workspace:\n    root: relative\n",
             f"{self.assets}: assets preferences.workspace.root"),
            ("Unknown", "#7", "", "target repository unknown"),
        )
        for title, ref, config, expected in cases:
            with self.subTest(title=title):
                self.assets.write_text(config)
                self.run_orch("item", "sample", title, "--new", "--ref", ref)
                item = next(row["id"] for row in self.board()["items"] if row["title"] == title)
                result = self.run_orch("item", "sample", item, "--dispatch", "implement",
                                       cwd=host, want=0 if title == "Unknown" else 1)
                self.assertIn(expected, result)
                self.assertNotIn("WORKSPACE:", result)

    def test_dispatch_replays_and_replacement_preserve_peer_harnesses(self):
        codex_id = "00000000-0000-4000-8000-000000000001"
        self.run_orch("item", "sample", "Task", "--new")
        item = self.board()["items"][0]["id"]
        for step, worker, tag in (("first", "worker-a", "t3"), ("second", codex_id, "codex")):
            command = ("item", "sample", item, "--dispatch", step)
            self.run_orch(*command)
            record = (*command, "--thread", worker)
            self.run_orch(*record)
            self.run_orch(*record, "--thread-harness", tag)
            self.assertIn("dispatch already recorded", self.run_orch(*record, "--thread-harness", tag))
        self.assertEqual(self.board()["items"][0]["thread_harnesses"], {"worker-a": "t3", codex_id: "codex"})
        updated = json.loads(self.run_orch("item", "sample", item, "--replace-thread", "worker-a",
                                          "--thread", "worker-b", "--thread-harness", "t3", "--json"))
        self.assertEqual(updated["thread_harnesses"], {"worker-b": "t3", codex_id: "codex"})
        updated = json.loads(self.run_orch("item", "sample", item, "--thread", "", "--json"))
        self.assertEqual(updated["threads"], [])
        self.assertNotIn("thread_harnesses", updated)

    def test_open_listings_route_missing_workers_per_item_and_day(self):
        worker = "00000000-0000-4000-8000-000000000009"
        for harness in ("t3", "codex"):
            with self.subTest(harness=harness):
                plans = self.root / f"{harness}-plans"
                plans.mkdir()
                plan = plans / "plan.md"
                plan.write_text(HEADER + "- Owner thread: owner-a\n"
                                "| ID | Item | State | Needs owner | Threads |\n|---|---|---|---|---|\n"
                                "| first | First | running | no | |\n"
                                "| second | Second | running | no | |\n"
                                "| done | Done | done | no | done-worker |\n", encoding="utf-8")
                for item in ("first", "second"):
                    self.run_orch("item", plan, item, "--thread", worker, "--thread-harness", harness)
                if harness == "t3":
                    listing = self.root / "listing.json"
                    listing.write_text(json.dumps({"threads": [], "nextCursor": 1, "total": 1}))
                    partial = self.run_orch("tick", "--plans-dir", plans, "--from", harness, listing)
                    self.assertIn("refresh the snapshot", partial)
                    self.assertNotIn("not open", partial)
                    listing.write_text(json.dumps({"threads": [], "nextCursor": None, "total": 0}))
                else:
                    listing = self.root / "sessions"
                    listing.mkdir()
                args = ("tick", "--plans-dir", plans, "--from", harness, listing)
                output = self.run_orch(*args)
                self.assertIn("action: send these steps to owner-a", output)
                self.assertEqual(output.count("not open: confirm the outcome and update the item"), 2)
                for item in ("first", "second"):
                    self.assertIn(f"{item} --state '<state>'", output)
                self.assertNotIn("refresh the snapshot", output)
                self.assertNotIn("done-worker", output)
                self.assertNotIn("orchestrator:", self.run_orch(*args))
                self.assertIn("plan/second | not open:", self.run_orch(*args, now="2026-11-21T21:00:00Z"))
                snapshot = self.root / f"{harness}-snapshot.json"
                self.run_orch("snapshot", "--from", harness, listing, "--out", snapshot)
                restored = self.run_orch("tick", "--plans-dir", plans, "--snapshot", snapshot,
                                         now="2026-11-22T21:00:00Z")
                self.assertEqual(restored.count(" | not open:"), 2)

    def test_managed_launch_and_resume_check_plan(self):
        for title in ("API", "UI"):
            self.run_orch("item", "sample", title, "--new")
        (self.root / "brief.md").write_text("Coordinate the batch.\n")
        spec = self.root / "batch.yaml"
        spec.write_text(
            "role: orchestrator\nbrief: brief.md\nplan: plans/sample.md\nmulti_item: true\n"
            "available: [codex:gpt-6.2-sol]\n"
            "rubric: {size: 0, uncertainty: 0, deps: 0, consequences: 0, verification: 0, coordination: 0}\n"
        )
        output = self.run_orch("launch", spec, "--no-probe")
        self.assertIn("payload:", output)
        payload = json.loads((self.root / "batch.payload.json").read_text())
        self.assertIn("item handoff", payload["message"])
        self.assertIn("--multi-item", payload["message"])
        nested = self.plans / "nested"
        nested.mkdir()
        nested_plan = nested / self.plan.name
        nested_plan.write_bytes(self.plan.read_bytes())
        spec.write_text(spec.read_text().replace("plans/sample", "plans/nested/sample"))
        self.assertTrue(self.run_orch("launch", spec, "--no-probe", want=1).splitlines()[-1].startswith("action: move the plan"))
        self.assertFalse((self.root / "batch.payload.json").exists())
        self.assertIn("action: move the plan", self.run_orch("item", "handoff", nested_plan, "--multi-item", want=1))
        self.plan.write_text("## Current state\n")
        self.assertIn("action: add an Items table", self.run_orch("item", "handoff", self.plan, "--multi-item", want=1))
        direct = run_cli(ORCH, "plan-check", str(self.plan), "--plans-dir", str(self.plans), "--multi-item",
                         cwd=self.root, capture_output=True, text=True)
        self.assertEqual(direct.returncode, 1)
        self.assertIn("action: add an Items table", direct.stdout)
        self.assertIn("action: no remaining work recorded", self.run_orch("item", "handoff", self.plan))

    def test_lost_response_replayed_then_visible_to_all_plans_tick(self):
        first, second = [json.loads(self.run_orch("item", "sample", title, "--new", "--json"))["id"]
                         for title in ("API", "UI")]
        prepare = ("item", "sample", first, "--dispatch", "implementation")
        key = self.run_orch(*prepare).splitlines()[0]
        harness = {key: "worker-api"}
        self.assertIn(key, self.run_orch(*prepare))
        self.assertIn(key, self.run_orch("item", "handoff", "sample", "--multi-item"))
        self.assertIn(key, self.run_orch("item", "sample", first, "--dispatch", "another-step"))
        self.run_orch(*prepare, "--thread", harness[key])
        snapshot = self.root / "threads.json"
        snapshot.write_text('{"threads": []}\n')
        self.assertIn("worker-api", self.run_orch("tick", "--snapshot", snapshot))
        before = self.plan.read_bytes()
        self.run_orch(*prepare, "--thread", "worker-api")
        self.run_orch(*prepare, "--thread", "other-worker", want=1)
        self.assertEqual(self.plan.read_bytes(), before)
        self.assertEqual(self.board()["items"][1]["id"], second)
        self.assertEqual(self.board()["items"][1]["threads"], [])
        self.run_orch("item", "sample", first, "--state", "done", "--thread", "")
        terminal = self.plan.read_bytes()
        self.run_orch(*prepare, "--thread", "worker-api")
        self.assertEqual(self.plan.read_bytes(), terminal)

    def test_closed_item_retires_orphan_dispatch_and_unblocks_handoff(self):
        api, ui = [json.loads(self.run_orch("item", "sample", title, "--new", "--json"))["id"]
                   for title in ("API", "UI")]
        prepare = ("item", "sample", api, "--dispatch", "implementation")
        self.run_orch(*prepare)
        receipt = self.plan.with_name(self.plan.name + ".dispatch.json")
        pending = receipt.read_bytes()
        closed = self.run_orch("item", "sample", api, "--state", "cancelled")
        self.assertIn("retired 1 pending dispatch receipt", closed)
        settled = json.loads(receipt.read_text())
        self.assertEqual(next(iter(settled.values()))["retired"], "item closed")
        self.assertIn("dispatch retired (item closed)", self.run_orch(*prepare))
        self.assertIn(f"action: take {ui}", self.run_orch("item", "handoff", "sample", "--multi-item"))
        receipt.write_bytes(pending)
        self.assertIn(f"action: take {ui}", self.run_orch("item", "handoff", "sample", "--multi-item"))
        self.assertIn("dispatch retired (item closed)", self.run_orch(*prepare))

    def test_abandon_dispatch_keeps_item_ready_for_a_new_step(self):
        item = json.loads(self.run_orch("item", "sample", "API", "--new", "--json"))["id"]
        prepare = ("item", "sample", item, "--dispatch", "before")
        original = self.run_orch(*prepare).splitlines()[0]
        for _ in range(2):
            self.assertIn("dispatch retired (no child found)", self.run_orch(*prepare, "--abandon-dispatch"))
        self.assertIn(f"action: take {item}", self.run_orch("item", "handoff", "sample"))
        self.run_orch(*prepare, "--thread", "worker", want=1)
        new = self.run_orch("item", "sample", item, "--dispatch", "after")
        self.assertNotIn(original, new)
        self.assertIn("dispatch with the printed request ID", new)

    def test_termination_between_plan_write_and_receipt_ack(self):
        item = json.loads(self.run_orch("item", "sample", "API", "--new", "--json"))["id"]
        prepare = ("item", "sample", item, "--dispatch", "implementation")
        self.run_orch(*prepare)
        receipt = self.plan.with_name(self.plan.name + ".dispatch.json")
        pending = receipt.read_bytes()
        self.run_orch(*prepare, "--thread", "worker-api")
        receipt.write_bytes(pending)
        assigned = self.plan.read_bytes()
        self.run_orch(*prepare, "--thread", "worker-api")
        self.assertEqual(self.plan.read_bytes(), assigned)
        self.assertEqual(self.board()["items"][0]["threads"], ["worker-api"])
        self.assertIn("dispatch already recorded", self.run_orch(*prepare))

    def test_late_receipt_preserves_terminal_state(self):
        item = json.loads(self.run_orch("item", "sample", "API", "--new", "--json"))["id"]
        prepare = ("item", "sample", item, "--dispatch", "implementation")
        self.run_orch(*prepare)
        self.run_orch("item", "sample", item, "--state", "done")
        self.run_orch(*prepare, "--thread", "worker-api")
        row = json.loads(self.run_orch("item", "sample", item, "--json"))
        self.assertEqual((row["state"], row["threads"]), ("done", ["worker-api"]))

    def test_completion_recovery_from_report_and_racing_tick(self):
        api = json.loads(self.run_orch("item", "sample", "API", "--new", "--thread", "worker", "--state", "running", "--json"))["id"]
        ui = json.loads(self.run_orch("item", "sample", "UI", "--new", "--after", api, "--json"))["id"]
        snapshot = self.plans / "sample.threads.json"

        def observe(*threads):
            snapshot.write_text(json.dumps({"repo": "sample", "threads": threads}))
            return self.run_orch("tick", "--managed", snapshot)

        stopped = {"id": "parent", "ref": "phase", "role": "orchestrator", "state": "quota", "run_id": "parent-run"}
        finished = {"id": "worker", "ref": api, "role": "implementer", "state": "done", "run_id": "worker-run", "notifies": True}
        self.assertIn("allowed unbound route", observe(stopped, finished))
        running = {**stopped, "state": "idle"}
        self.assertIn("worker-run", observe(running, finished))
        report = ("report", "--event", "worker-run", "--kind", "update", "--repo", self.root)
        self.run_orch(*report)
        self.assertIn("action: none", self.run_orch(*report))
        self.assertIn("worker-run", observe(running, finished))
        complete = ("item", "sample", api, "--complete-event", "worker-run", "--thread", "worker", "--state", "done")
        once = self.run_orch(*complete)
        self.assertIn(f"ready: {ui}", once)
        self.assertIn("orch.py item ready", observe(running, finished))
        step = ("item", "sample", ui, "--dispatch", "implementation")
        request = self.run_orch(*step).splitlines()[0].removeprefix("request: ")
        self.assertIn(request, self.run_orch(*complete))
        self.assertIn(request, self.run_orch(*step))
        self.run_orch(*step, "--thread", "worker-ui")
        self.assertIn("action: none", self.run_orch(*complete))
        self.assertIn("action: none", observe(running, finished))
        self.run_orch("item", "sample", ui, "--state", "done")
        self.assertIn("stop supervision; all items closed", observe(stopped, finished))

    def lifecycle_dispatch(self, item, *, step="implement", worker="worker", run="run-1"):
        dispatch = ("item", "sample", item, "--dispatch", step)
        request = self.run_orch(*dispatch).splitlines()[0].removeprefix("request: ")
        if run:
            self.run_orch(*dispatch, "--thread", worker, "--thread-harness", "fixture", "--worker-run", run)
        return request

    def lifecycle_input(self, name, data):
        path = self.root / (name + ".json")
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def test_lifecycle_terminal_notice_and_snapshot_share_event_and_successor_reservation(self):
        item = json.loads(self.run_orch("item", "sample", "API", "--new", "--json"))["id"]
        successor = json.loads(self.run_orch("item", "sample", "UI", "--new", "--after", item, "--json"))["id"]
        unrelated = json.loads(self.run_orch("item", "sample", "Other", "--new", "--json"))["id"]
        self.lifecycle_dispatch(item)
        native_event = {"item": item, "worker": "worker", "harness": "fixture",
                        "run_id": "run-1", "kind": "terminal", "state": "done"}
        notice = self.lifecycle_input("native", native_event)
        snapshot = self.lifecycle_input("sample.threads", {"repo": "sample", "threads": [
            {"id": "worker", "ref": item, "harness": "fixture", "run_id": "run-1",
             "state": "done", "role": "implementer", "verified": {"state": "done"}}
        ]})
        args = ("item", "lifecycle", "sample")
        managed_snapshot = self.plans / snapshot.name
        managed_snapshot.write_bytes(snapshot.read_bytes())
        self.assertIn("item lifecycle", self.run_orch("tick", "--managed", managed_snapshot))
        with ThreadPoolExecutor(max_workers=2) as pool:
            native = pool.submit(self.run_orch, *args, "--event-file", notice)
            recovered = pool.submit(self.run_orch, *args, "--snapshot", snapshot)
            outputs = [native.result(), recovered.result()]
        event, reserve = (next(line for line in outputs[0].splitlines() if line.startswith(prefix))
                          for prefix in ("event: ", "reserve: "))
        self.assertIn(event, outputs[1])
        self.assertIn(reserve, outputs[1])
        self.assertIn(successor, reserve)
        self.assertNotIn(unrelated, outputs[0])
        self.assertIn("item lifecycle", self.run_orch("tick", "--managed", managed_snapshot))
        self.assertIn(event, self.run_orch(*args, "--event-file", "-", input=json.dumps(native_event)))
        shortcut = self.run_orch("item", "sample", item, "--complete-event", "run-1", "--thread", "worker", "--state", "done")
        self.assertIn(event, shortcut)
        self.assertIn(reserve, shortcut)
        self.assertIn(next(line for line in outputs[0].splitlines() if line.startswith("report: ")), shortcut)
        receipt = self.plan.with_name(self.plan.name + ".dispatch.json")
        records = json.loads(receipt.read_text())
        records[event.removeprefix("event: ")].pop("applied")
        receipt.write_text(json.dumps(records))
        recovered = self.run_orch(*args, "--snapshot", snapshot)
        self.assertIn(event, recovered)
        self.assertIn(reserve, recovered)
        dispatch = shlex.split(reserve.removeprefix("reserve: "))[1:]
        with ThreadPoolExecutor(max_workers=2) as pool:
            attempts = list(pool.map(lambda _: self.run_orch(*dispatch), range(2)))
        self.assertEqual(sum("dispatch with the printed request" in out for out in attempts), 1)
        self.assertIn(attempts[0].splitlines()[0], attempts[1])
        self.assertIn("reconcile", self.run_orch(*args, "--snapshot", snapshot))
        self.run_orch(*dispatch, "--thread", "worker-ui")
        duplicate = self.run_orch(*args, "--event-file", notice)
        self.assertIn(event, duplicate)
        self.assertNotIn("reserve: ", duplicate)
        self.assertIn("orch.py item ready", self.run_orch("tick", "--managed", managed_snapshot))
        self.assertEqual(self.run_orch("tick", "--managed", managed_snapshot), "action: none\n")

    def test_lifecycle_dispatch_action_binds_the_verified_run(self):
        item = json.loads(self.run_orch("item", "sample", "API", "--new", "--json"))["id"]
        result = self.run_orch("item", "sample", item, "--dispatch", "implementation")
        command = shlex.split(result.splitlines()[-1].partition(", then run ")[2])
        self.assertIn("--worker-run=<run-id>", command)
        self.assertIn("--expected=<P:M@E,tier>", command)
        self.assertIn("--observed=<file>", command)
        observed = self.lifecycle_input("settings", {"provider": "codex", "model": "gpt-6-2-sol",
                                                     "effort": "high", "service_tier": "default"})
        bindings = {"<child-id>": "worker", "<harness>": "fixture", "<run-id>": "run-1",
                    "<P:M@E,tier>": "codex:gpt-6-2-sol@high,default", "<file>": str(observed)}
        arguments = [flag.partition("=")[0] + "=" + bindings[flag.partition("=")[2]]
                     if flag.partition("=")[2] in bindings else flag for flag in command[1:]]
        self.assertIn("dispatch-check: ok", self.run_orch(*arguments))
        event = {"item": item, "worker": "worker", "harness": "fixture",
                 "run_id": "run-1", "kind": "terminal", "state": "done"}
        notice = self.lifecycle_input("native", event)
        self.assertIn("event: complete-", self.run_orch("item", "lifecycle", "sample", "--event-file", notice))

    def test_lifecycle_rejects_foreign_worker_harness_and_run(self):
        item = json.loads(self.run_orch("item", "sample", "API", "--new", "--json"))["id"]
        self.lifecycle_dispatch(item)
        self.lifecycle_dispatch(item, step="rerun", run="run-2")
        before = self.plan.read_bytes()
        event = {"item": item, "worker": "worker", "harness": "fixture",
                 "run_id": "run-2", "kind": "terminal", "state": "done"}
        for field, foreign in (("worker", "stranger"), ("harness", "other"), ("run_id", "run-1")):
            with self.subTest(field=field):
                notice = self.lifecycle_input("native", {**event, field: foreign})
                result = self.run_orch("item", "lifecycle", "sample", "--event-file", notice, want=1)
                self.assertIn("dispatch", result)
                self.assertIn("--worker-run", result)
                self.assertEqual(self.plan.read_bytes(), before)

    def test_lifecycle_milestone_during_dispatch_and_interrupted_delivery(self):
        self.plan.write_text(HEADER + "- Owner thread: owner\n")
        item = json.loads(self.run_orch("item", "sample", "API", "--new", "--json"))["id"]
        request = self.lifecycle_dispatch(item, run=None)
        args = ("item", "lifecycle", "sample", "--event-file")
        event = {"item": item, "worker": "worker", "harness": "fixture", "run_id": "run-1",
                 "event_id": "published", "kind": "milestone", "request_id": request,
                 "state": "blocked", "owner": "yes: Approve rollout?", "ref": "demo/app#42"}
        notice = self.lifecycle_input("native", event)
        reserved_plan = self.plan.read_bytes()
        receipt = self.plan.with_name(self.plan.name + ".dispatch.json")
        reservation = json.loads(receipt.read_text())[request]
        result = self.run_orch(*args, notice)
        self.assertIn("report --event", result)
        records = json.loads(receipt.read_text())
        event_key = next(line.removeprefix("event: ") for line in result.splitlines() if line.startswith("event: "))
        # The plan was written and the process stopped before its application receipt/action.
        records[event_key].pop("applied")
        receipt.write_text(json.dumps(records))
        before = self.plan.read_bytes()
        self.assertEqual(self.run_orch(*args, notice), result)
        self.assertEqual(self.plan.read_bytes(), before)
        # A matching dispatch acknowledgement can also finish a journaled milestone.
        self.plan.write_bytes(reserved_plan)
        records[request] = reservation
        receipt.write_text(json.dumps(records))
        self.run_orch("item", "sample", item, "--dispatch", "implement",
                      "--thread", "worker", "--thread-harness", "fixture", "--worker-run", "run-1")
        self.assertEqual(self.run_orch(*args, notice), result)
        row = self.board()["items"][0]
        self.assertEqual((row["state"], row["threads"], row["ref"]), ("blocked", ["worker"], "demo/app#42"))
        self.assertIn("Approve rollout?", self.plan.read_text())
        quiet = {k: event[k] for k in ("item", "worker", "harness", "run_id", "kind")}
        quiet.update(event_id="progress-1", note="Checks running")
        notice = self.lifecycle_input("native", quiet)
        self.assertIn("action: silent", self.run_orch(*args, notice))
        self.assets.write_text("preferences: {supervision: {report_progress: always}}\n")
        notice = self.lifecycle_input("native", {**quiet, "event_id": "progress-2"})
        self.assertIn("report --event", self.run_orch(*args, notice))
        policy = self.root / ".agents" / "orchestration.md"
        policy.parent.mkdir()
        policy.write_text('- Supervision: {"report_progress": "on-state-change"}\n')
        notice = self.lifecycle_input("native", {**quiet, "event_id": "progress-3"})
        self.assertIn("action: silent", self.run_orch(*args, notice, "--repo", self.root))

    def test_lifecycle_interrupted_milestone_preserves_unrelated_edits_and_snapshot_progress(self):
        first = json.loads(self.run_orch("item", "sample", "API", "--new", "--json"))["id"]
        second = json.loads(self.run_orch("item", "sample", "UI", "--new", "--json"))["id"]
        self.lifecycle_dispatch(first)
        self.lifecycle_dispatch(second, worker="worker-ui")
        event = {"item": first, "worker": "worker", "harness": "fixture", "run_id": "run-1",
                 "event_id": "published", "kind": "milestone", "ref": "demo/app#42"}
        notice = self.lifecycle_input("native", event)
        args = ("item", "lifecycle", "sample", "--event-file", notice)
        previous = self.plan.read_bytes()
        result = self.run_orch(*args, "--owner-thread", "owner")
        self.assertIn("add Owner thread: owner", result)
        journal = self.plan.with_name(self.plan.name + ".dispatch.json")
        records = json.loads(journal.read_text())
        key = next(line.removeprefix("event: ") for line in result.splitlines() if line.startswith("event: "))
        del records[key]["applied"]
        journal.write_text(json.dumps(records))
        self.plan.write_bytes(previous)
        self.run_orch("item", "sample", first, "--note", "New local note")
        self.run_orch(*args)
        self.assertIn("demo/app#42", self.plan.read_text())
        self.assertIn("New local note", self.plan.read_text())

        journal.write_text(json.dumps(records))
        self.run_orch("item", "sample", first, "--ref", "demo/app#99")
        snapshot = self.lifecycle_input("recovery", {"repo": "sample", "threads": [
            {"id": "worker", "ref": first, "harness": "fixture", "run_id": "run-1", "state": "running",
             "role": "implementer", "verified": {"event_id": "published", "ref": "demo/app#42"}},
            {"id": "worker-ui", "ref": second, "harness": "fixture", "run_id": "run-1", "state": "done",
             "role": "implementer", "verified": {"state": "done"}}
        ]})
        out = self.run_orch("item", "lifecycle", "sample", "--snapshot", snapshot, want=1)
        self.assertIn("reconcile", out)
        self.assertIn("event: complete-", out)
        self.assertIn("demo/app#99", self.plan.read_text())
        self.assertEqual(json.loads(self.run_orch("item", "sample", second, "--json"))["state"], "done")

    def test_lifecycle_batch_receipt_uses_current_row_after_forge_lookup(self):
        self.plan.write_text("Repo: demo/app\n- Owner thread: owner\n" + HEADER)
        item = json.loads(self.run_orch("item", "sample", "API", "--new", "--ref", "#4", "--json"))["id"]
        env, calls = self.fake_forge({"demo/app": {4: {"pullState": "MERGED"}, 5: {"pullState": "MERGED"}}})
        args = ("item", "sync", "sample", "--receipt")
        out = self.run_orch(*args, env=env)
        self.assertTrue(calls.exists(), "explicit sync must read the forge under default preferences")
        self.assertEqual([json.loads(line) for line in calls.read_text().splitlines()], [["demo/app", [4]]])
        self.assertIn('"state":"pending"', out)
        self.assertIn('"observations":[["demo/app",4,"merged"]]', out)
        self.assertIn("1 lagging", out)
        args = (*args, "--apply")
        self.assets.write_text("preferences: {board: {forge_cache_ttl_seconds: 0}}\n")
        fake_gh = self.root / "bin" / "gh"
        script = fake_gh.read_text()
        fake_gh.write_text(script.replace("print(json.dumps", """plan = Path(os.environ['AO_TEST_PLAN'])
tmp = plan.with_suffix('.tmp')
tmp.write_text(plan.read_text().replace('#4 |', '#5 |'))
tmp.replace(plan)
print(json.dumps"""))
        out = self.run_orch(*args, env={**env, "AO_TEST_PLAN": str(self.plan)})
        self.assertIn("rerun item sync", out)
        self.assertNotIn("plan receipt:", out)
        self.assertIn("#5", self.plan.read_text())
        self.assertIn("pending", self.plan.read_text())
        fake_gh.write_text(script)
        out = self.run_orch(*args, env=env)
        receipt = json.loads(next(line.removeprefix("plan receipt: ") for line in out.splitlines()
                                  if line.startswith("plan receipt: ")))
        row = receipt["items"][0]
        self.assertEqual((row["id"], row["state"], row["ref"]), (item, "done", "#5"))
        self.assertEqual(receipt["observations"], [["demo/app", 5, "merged"]])

    def test_managed_tick_reports_stalled_pool_holder_with_ready_work_once(self):
        worker = json.loads(self.run_orch("item", "sample", "API", "--new", "--thread", "worker",
                                         "--state", "running", "--json"))["id"]
        queued = json.loads(self.run_orch("item", "sample", "UI", "--new", "--json"))["id"]
        result = self.run_orch("defer", "--ref", queued, "--plan", self.plan, "--complexity", "trivial",
                               "--risk", "low", "--available", "codex:gpt-6.2-sol", "--pool-busy", "codex=1",
                               "--pool-cap", "1")
        self.assertIn("at cap 1/1", result)
        snapshot = self.plans / "sample.threads.json"
        snapshot.write_text(json.dumps({"repo": "sample", "threads": [
            {"id": "worker", "ref": worker, "role": "implementer", "state": "running",
             "run_id": "worker-run", "progress_at": "2026-11-19T10:00:00Z"}
        ]}))
        first = self.run_orch("tick", "--managed", snapshot)
        self.assertIn("worker: no progress for 2100 min", first)
        self.assertIn("orch.py item ready", first)
        second = self.run_orch("tick", "--managed", snapshot, now="2026-11-20T21:30:00Z")
        self.assertEqual(second, "action: none\n")
        snapshot.write_text(snapshot.read_text().replace('"state": "running"', '"state": "idle"'))
        reopened = self.run_orch("tick", "--managed", snapshot, now="2026-11-20T22:00:00Z")
        self.assertIn("orch.py item ready", reopened)
        self.assertNotIn("no progress", reopened)

    def test_managed_tick_stops_after_closing_batch_with_orphan_dispatch(self):
        api = json.loads(self.run_orch("item", "sample", "API", "--new", "--thread", "worker",
                                      "--state", "running", "--json"))["id"]
        orphan = json.loads(self.run_orch("item", "sample", "UI", "--new", "--json"))["id"]
        self.run_orch("item", "sample", orphan, "--dispatch", "implementation")
        receipt = self.plan.with_name(self.plan.name + ".dispatch.json")
        pending = receipt.read_bytes()
        self.run_orch("item", "sample", orphan, "--state", "cancelled")
        self.run_orch("item", "sample", api, "--complete-event", "run", "--thread", "worker", "--state", "done")
        snapshot = self.plans / "sample.threads.json"
        snapshot.write_text(json.dumps({"repo": "sample", "threads": [
            {"id": "worker", "ref": api, "role": "implementer", "state": "done", "run_id": "run"}
        ]}))
        for restore in (False, True):
            if restore:
                # Model interruption after the close was written but before the orphan's retirement was saved.
                records = json.loads(receipt.read_text())
                records.update(json.loads(pending))
                receipt.write_text(json.dumps(records))
            self.assertEqual(self.run_orch("item", "ready", "sample"), "action: none\n")
            self.assertIn("stop supervision; all items closed", self.run_orch("tick", "--managed", snapshot))

    def test_completion_recovers_when_plan_write_preceded_ack(self):
        item = json.loads(self.run_orch("item", "sample", "API", "--new", "--thread", "worker", "--state", "running", "--json"))["id"]
        complete = ("item", "sample", item, "--complete-event", "run", "--thread", "worker", "--state", "done")
        self.run_orch(*complete)
        receipt = self.plan.with_name(self.plan.name + ".dispatch.json")
        records = json.loads(receipt.read_text())
        next(iter(records.values())).pop("applied")
        receipt.write_text(json.dumps(records))
        snapshot = self.plans / "sample.threads.json"
        snapshot.write_text(json.dumps({"repo": "sample", "threads": [
            {"id": "worker", "ref": item, "role": "implementer", "state": "done", "run_id": "run"}
        ]}))
        self.assertIn("route the listed completions", self.run_orch("tick", "--managed", snapshot))
        plan = self.plan.read_bytes()
        self.run_orch(*complete)
        self.assertEqual(self.plan.read_bytes(), plan)
        self.assertIn("stop supervision", self.run_orch("tick", "--managed", snapshot))

    def test_managed_defer_advances_independent_items_and_preserves_hold(self):
        api, ui = [json.loads(self.run_orch("item", "sample", title, "--new", "--json"))["id"]
                   for title in ("API", "UI")]
        dependent = json.loads(self.run_orch("item", "sample", "Later", "--new", "--after", api, "--json"))["id"]
        select_args = ("--ref", api, "--plan", self.plan)
        hold = self.run_orch("defer", *select_args, "--user-hold", "--needs", "T2", "--after", "2026-11-21T00:00:00Z")
        self.assertIn(f"hold {api} as the user asked", hold)
        self.assertIn(f"independent: {ui}", hold)
        self.assertNotIn(f"independent: {dependent}", hold)
        common = ("--complexity", "trivial", "--risk", "low", "--available", "codex:gpt-6.2-sol")
        capped = self.run_orch("defer", *select_args, *common, "--pool-busy", "codex=2")
        self.assertIn("at cap 2/2", capped)
        self.assertIn(f"independent: {ui}", capped)
        ready = self.run_orch("item", "ready", "sample", "--skip", api)
        self.assertIn(f"ready: {ui}", ready)
        self.assertNotIn(f"ready: {api}", ready)

    def test_managed_stage_preserves_reset_and_advances_without_usage_for_other_item(self):
        api, ui = [json.loads(self.run_orch("item", "sample", title, "--new", "--json"))["id"]
                   for title in ("API", "UI")]
        self.assets.write_text(
            "version: 1\nproviders:\n"
            "  - id: claudeAgent\n    status: exhausted\n    exhausted_until: 2026-11-22T06:50:00+00:00\n"
            "  - id: codex\n    status: ok\n"
        )
        stage = self.run_orch("select", "--plan", self.plan, "--ref", api, "--complexity", "hard", "--risk", "high",
                              "--available", "claudeAgent:claude-opus-5-5,codex:gpt-6.2-sol")
        self.assertIn("2026-11-22T06:52:00+00:00", stage)
        self.assertIn("stage: dispatch Phase 1", stage)
        self.assertIn(f"independent: {ui}", stage)
        independent = self.run_orch("select", "--plan", self.plan, "--ref", ui, "--complexity", "trivial",
                                   "--risk", "low", "--available", "codex:gpt-6.2-sol")
        self.assertIn("action: dispatch", independent)

    def test_orchestrator_launch_and_closure_use_same_ledger_ref(self):
        (self.root / "brief.md").write_text("Coordinate the batch.\n")
        spec = self.root / "phase.yaml"
        spec.write_text(
            "role: orchestrator\nbrief: brief.md\nrepo: .\n"
            "available: [codex:gpt-6.2-sol]\n"
            "rubric: {size: 0, uncertainty: 0, deps: 0, consequences: 0, verification: 0, coordination: 0}\n"
        )
        output = self.run_orch("launch", spec, "--no-probe")
        command = next(line for line in output.splitlines() if line.startswith("log: "))
        flags = shlex.split(command)[3:]
        supplied = [*flags, "--effective", "codex:gpt-6.2-sol@unknown"]
        if "--assets" in supplied:
            pos = supplied.index("--assets")
            del supplied[pos:pos + 2]
        ref = flags[flags.index("--ref") + 1]
        payload = json.loads((self.root / "phase.payload.json").read_text())
        self.assertIn(f"--role orchestrator --ref {ref}", payload["message"])
        self.assertIn("native notices in the same turn", payload["message"])
        select = ("log", *supplied)
        close = ("log", "--ref", ref, "--role", "orchestrator", "--outcome", "ok", "--handback", "--repo", self.root.name)
        self.run_orch(*select)
        self.run_orch(*close)
        self.assertIn("select already logged", self.run_orch(*select))
        self.assertIn("complete already logged", self.run_orch(*close))
        history = self.run_orch("history", "--role", "orchestrator", "--by", "model,effort")
        self.assertIn("unknown", history)
        ledger = [json.loads(line) for line in (self.root / "ledger.jsonl").read_text().splitlines()]
        target_effort = supplied[supplied.index("--effort") + 1]
        self.assertEqual([(r["event"], r["effort"], r["effective"], r["surface"]) for r in ledger],
                         [(ev, target_effort, "codex:gpt-6-2-sol@unknown", "conversation")
                          for ev in ("select", "complete")])
        self.assertTrue(ledger[-1]["handback"])
        self.assertIn("handback", self.run_orch("history", "--role", "orchestrator"))
        self.assertNotIn("without complete", self.run_orch("ledger-check", "--repo", self.root.name))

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

    def test_item_thread_associations_replace_and_clear(self):
        self.run_orch("item", "sample", "Analyze changes", "--state", "in progress")
        entry = self.board()["items"][0]
        self.assertEqual(entry["threads"], [])
        out = self.run_orch("item", "sample", entry["id"], "--thread", "worker-a", "--thread", "worker-b",
                            "--thread", "worker-a", "--json")
        self.assertEqual(json.loads(out)["threads"], ["worker-a", "worker-b"])
        self.run_orch("item", "sample", entry["id"], "--note", "Keep both assignments")
        self.assertEqual(self.board()["items"][0]["threads"], ["worker-a", "worker-b"])
        original = self.plan.read_bytes()
        out = self.run_orch("item", "sample", entry["id"], "--json", now="2026-11-21T21:00:00Z")
        self.assertEqual(json.loads(out)["threads"], ["worker-a", "worker-b"])
        self.assertEqual(self.plan.read_bytes(), original)
        self.run_orch("item", "sample", entry["id"], "--thread", "")
        self.assertEqual(self.board()["items"][0]["threads"], [])

    def test_delegated_thread_ids_and_replacement_keep_other_workers(self):
        worker = "thread:delegated-task:command%3Amcp%3Aabc%3Adelegate-task%3Areview-1"
        self.plan.write_text(HEADER + f"- Owner thread: {worker}\n", encoding="utf-8")
        result = self.run_orch("item", "sample", "Analyze changes", "--state", "in progress",
                               "--thread", worker, "--thread=-é", "--json")
        entry = json.loads(result)
        self.assertEqual(entry["threads"], [worker, "-é"])

        new = "worker@replacement"
        self.run_orch("item", "sample", entry["id"], "--replace-thread", worker, "--thread", new)
        self.run_orch("item", "sample", entry["id"], "--replace-thread", worker, "--thread", new)
        self.assertEqual(self.board()["items"][0]["threads"], [new, "-é"])
        self.run_orch("item", "sample", entry["id"], "--replace-thread", worker, "--thread", "different", want=1)
        self.assertEqual(self.board()["items"][0]["threads"], [new, "-é"])

    def test_thread_id_length_and_empty_replacements(self):
        self.run_orch("item", "sample", "Analyze changes", "--thread=worker-a", "--thread=worker-b")
        item = self.board()["items"][0]["id"]
        original = self.plan.read_bytes()
        for bad in ("", "x" * 201):
            with self.subTest(length=len(bad)):
                self.run_orch("item", "sample", item, "--replace-thread=worker-a", "--thread=" + bad, want=1)
                self.assertEqual(self.plan.read_bytes(), original)
        limit = "x" * 200
        self.run_orch("item", "sample", item, "--thread=" + limit)
        self.assertEqual(self.board()["items"][0]["threads"], [limit])
        self.assets.write_text("preferences: {board: {thread_id_max_chars: 250}}\n", encoding="utf-8")
        override = "x" * 250
        self.run_orch("item", "sample", item, "--thread=" + override)
        self.assertEqual(self.board()["items"][0]["threads"], [override])
        self.run_orch("item", "sample", item, "--thread=" + override + "x", want=1)
        (self.root / ".agents").mkdir()
        (self.root / ".agents/orchestration.md").write_text(
            '- Board: {"thread_id_max_chars": 260}\n', encoding="utf-8")
        self.run_orch("item", "sample", item, "--repo", self.root, "--thread=" + "x" * 260)

    def test_batch_tick_classifies_and_routes_once_per_day(self):
        self.assets.write_text("preferences:\n  ledger: {usage_enabled: true}\n", encoding="utf-8")
        self.plan.write_text(HEADER + "- Owner thread: owner-a\n", encoding="utf-8")
        other = self.plans / "second.md"
        other.write_text(HEADER, encoding="utf-8")
        (self.plans / "second.threads.json").write_text(json.dumps({"repo": "app", "threads": [
            {"id": "owner-b", "ref": "plan", "role": "orchestrator", "state": "idle"},
        ]}), encoding="utf-8")
        recent = "2026-11-20T20:55:00Z"
        old = "2026-11-20T19:59:00Z"
        reset = "2026-11-21T08:30:00Z"
        specs = {
            "healthy": ("running", recent, "unknown", {}),
            "slow": ("running", old, "failed", {}),
            "stalled": ("idle", old, "completed", {"pending_background_work": True}),
            "failed": ("idle", old, "failed", {}),
            "interrupted": ("idle", old, "interrupted", {}),
            "cancelled": ("idle", old, "cancelled", {}),
            "quota": ("idle", old, "quota", {"reset_at": reset}),
            "finished": ("idle", recent, "completed", {}),
            "waiting": ("idle", old, "quota", {"wait_kind": "provider-reset"}),
            "building": ("idle", old, "unknown", {"wait_kind": "command", "pending_background_work": True}),
            "approval": ("waiting", old, "failed", {"wait_kind": "approval"}),
        }
        snapshot = self.root / "snapshot.json"
        snapshot.write_text(json.dumps({"threads": [
            {"id": worker, "status": status, "last_activity_at": stamp, "last_run_outcome": outcome, **extra}
            for worker, (status, stamp, outcome, extra) in specs.items()
        ]}), encoding="utf-8")
        rows = {}
        for worker in (*specs, "unlisted", "missing"):
            flags = ("--thread", worker) if worker != "missing" else ()
            out = self.run_orch("item", "sample", f"Work {worker}", "--state", "in progress", "--json", *flags)
            rows[worker] = json.loads(out)["id"]
        self.run_orch("item", other, "Second failure", "--state", "in progress", "--thread", "failed")
        self.run_orch("item", "sample", "Shared failure", "--state", "in progress", "--thread", "failed")
        self.run_orch("item", "sample", "Finished item", "--state", "done", "--thread", "slow")
        args = ("--plans-dir", self.plans, "--snapshot", snapshot)
        first = self.run_orch("tick", *args)
        self.assertIn("orchestrator: owner-a", first)
        self.assertIn("orchestrator: owner-b", first)
        self.assertEqual(first.count("  action: send these steps"), 2)
        self.assertIn("If the failure reports quota", first)
        self.assertIn("decide whether to keep the worker stopped or authorize a replacement", first)
        self.assertIn("Worker ID: cancelled", first)
        self.assertIn("orch.py select --role '<role>' --complexity '<complexity>' --risk '<risk>'", first)
        self.assertIn("--available '<available>'", first)
        self.assertIn("'--replace-thread=<worker-id>' '--thread=<new-id>'", first)
        self.assertIn("fill <worker-id> from Worker ID", first)
        self.assertIn("Worker ID: stalled", first)
        self.assertIn("Worker ID: interrupted", first)
        self.assertIn("resume the worker", first)
        self.assertIn("select", first)
        self.assertIn(reset.replace("Z", "+00:00"), first)
        self.assertIn("collect", first)
        self.assertIn("--thread", first)
        for count in ("4 healthy", "1 slow", "1 unobserved"):
            self.assertIn(count, first)
        same_day = self.run_orch("tick", *args)
        ledger = self.root / "ledger.jsonl"
        claim, = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines()]
        self.assertEqual((claim["event"], claim["classification"], claim["ref"]),
                         ("stalled-tick", "stalled", rows["stalled"]))
        self.assertEqual(claim["thread_key"], sha256(b"owner-a").hexdigest())
        self.assertNotIn("orchestrator:", same_day)
        self.assertIn("provide verified observations for unlisted", same_day.splitlines()[-1])
        board = json.loads(self.run_orch("board", "--json"))
        alerts = board["stalled_conversations"]
        self.assertEqual({r["classification"] for r in alerts},
                         {"stalled", "failed", "interrupted", "cancelled", "quota", "finished-unreported", "no-thread"})
        self.assertEqual({r["item"] for r in alerts if r["plan"] == "sample"} & set(rows.values()),
                         {rows[k] for k in ("stalled", "failed", "interrupted", "cancelled", "quota", "finished", "missing")})
        self.run_orch("item", "sample", rows["stalled"], "--thread", "worker-replacement")
        self.run_orch("item", "sample", rows["finished"], "--state", "done")
        alerts = json.loads(self.run_orch("board", "--json"))["stalled_conversations"]
        self.assertFalse(any(r["thread"] in ("stalled", "finished") for r in alerts))
        self.assertIn("Worker ID: interrupted", self.run_orch("tick", *args, now="2026-11-21T21:00:00Z"))

    def test_owner_can_inspect_alerts_without_claiming_another_owners_work(self):
        worker = "thread:delegated-task:command%3Amcp%3A" + "1234567890abcdef" * 8 + "%3Adelegate-task%3Aworker"
        self.plan.write_text(HEADER + "- Owner thread: owner-a\n", encoding="utf-8")
        second = self.plans / "other.md"
        second.write_text(HEADER + "- Owner thread: owner-b\n", encoding="utf-8")
        self.run_orch("item", self.plan, "First task", "--state", "running", "--thread", worker)
        self.run_orch("item", second, "Second task", "--state", "running", "--thread", "worker-b")
        pages = [self.root / "page1.json", self.root / "page2.json"]
        old = "2026-11-20T19:00:00Z"
        first_row = dict(threadId=worker, status="idle", updatedAt=old)
        pages[0].write_text(json.dumps({"threads": [first_row], "nextCursor": 1}))
        pages[1].write_text(json.dumps({"structuredContent": {"threads": [
            first_row, dict(threadId="worker-b", status="rolled_back", updatedAt=old),
            dict(threadId="waiting", status="idle", updatedAt=old, pendingBackgroundTasks=[{"awaited": True}]),
            dict(threadId="blocked", status="failed", updatedAt=old, blockedOnThreadWait=True),
            dict(threadId="starting", status="starting", updatedAt=old, pendingBackgroundTasks=[]),
        ], "nextCursor": None}}))
        snapshot = self.root / "snapshot.json"
        self.run_orch("snapshot", "--from", "t3", *pages, "--out", snapshot)
        streamed = run_cli(ORCH, "snapshot", "--from", "t3", *map(str, pages), "--assets", str(self.assets),
                           cwd=self.root, check=True, capture_output=True, text=True)
        payload = json.loads(snapshot.read_text())
        self.assertEqual(json.loads(streamed.stdout), payload)
        self.assertIn("action:", streamed.stderr)
        rows = {t["id"]: t for t in payload["threads"]}
        self.assertEqual(len(rows), 5)
        self.assertEqual(rows[worker]["last_activity_at"], old)
        self.assertEqual(rows["worker-b"]["last_run_outcome"], "interrupted")
        self.assertEqual(rows["waiting"]["status"], "waiting")
        self.assertTrue(rows["waiting"]["pending_background_work"])
        self.assertEqual(rows["blocked"]["status"], "waiting")
        self.assertEqual(rows["starting"]["status"], "queued")
        self.assertFalse(rows["starting"]["pending_background_work"])

        focused = self.run_orch("tick", "--from", "t3", *pages, "--mine", "owner-a")
        self.assertIn("Worker ID: " + worker, focused)
        self.assertNotIn("owner-b", focused)
        view = self.run_orch("board", "--mine", "owner-a")
        self.assertIn("stalled | activity 120m ago | recipient owner-a", view)
        self.assertNotIn("Second task", view)
        full = self.run_orch("board", "--mine", "owner-a", "--full")
        self.assertIn("Worker ID: " + worker, full)
        self.assertIn("resume the worker", full)
        board = json.loads(self.run_orch("board", "--mine", "owner-b", "--json"))
        self.assertEqual([p["plan"] for p in board["plans"]], ["other"])
        self.assertEqual([r["thread"] for r in board["stalled_conversations"]], ["worker-b"])
        remaining = self.run_orch("tick", "--snapshot", snapshot)
        self.assertIn("orchestrator: owner-b", remaining)
        self.assertNotIn("orchestrator: owner-a", remaining)

    def test_t3_snapshot_keeps_the_latest_observation_across_pages(self):
        pages = [self.root / "page1.json", self.root / "page2.json"]
        snapshot = self.root / "snapshot.json"
        newer = "2026-11-20T19:30:00-01:00"
        pages[0].write_text(json.dumps({"threads": [
            {"threadId": "worker-a", "status": "interrupted", "updatedAt": "2026-11-20T20:00:00Z"},
            {"threadId": "worker-b", "status": "starting"},
        ], "nextCursor": 1}), encoding="utf-8")
        pages[1].write_text(json.dumps({"threads": [
            {"threadId": "worker-a", "status": "running", "updatedAt": newer},
            {"threadId": "worker-b", "status": "waiting", "updatedAt": newer},
        ], "nextCursor": None}), encoding="utf-8")
        expected = [
            {"id": "worker-a", "status": "running", "last_activity_at": newer, "last_run_outcome": "unknown", "harness": "t3"},
            {"id": "worker-b", "status": "waiting", "last_activity_at": newer, "last_run_outcome": "unknown", "harness": "t3"},
        ]
        for order in (pages, pages[::-1]):
            with self.subTest(first_page=order[0].name):
                out = self.run_orch("snapshot", "--from", "t3", *order, "--out", snapshot)
                self.assertNotIn("duplicate conversation ID", out)
                self.assertEqual(json.loads(snapshot.read_text(encoding="utf-8"))["threads"], expected)

    def test_codex_rollouts_drive_owner_tick_and_board(self):
        sessions = REPO_ROOT / "tests/fixtures/golden/input/codex-sessions"
        files = sorted(sessions.rglob("rollout-*.jsonl"))
        snapshot = self.root / "codex.json"
        self.run_orch("snapshot", "--from", "codex", sessions, files[0], "--out", snapshot)
        rows = json.loads(snapshot.read_text())["threads"]
        self.assertEqual([(row["status"], row["last_run_outcome"]) for row in rows],
                         [("idle", "quota"), ("idle", "interrupted"), ("idle", "completed"), ("running", "completed")])
        self.assertNotIn("reset_at", rows[0])
        self.assertEqual(rows[3]["last_activity_at"], "2026-11-20T19:04:00+00:00")
        self.plan.write_text(HEADER + "- Owner thread: example-owner\n", encoding="utf-8")
        for row in rows:
            self.run_orch("item", self.plan, f"Work {row['id'][-1]}", "--state", "in progress", "--thread", row["id"])
        report = self.run_orch("tick", "--from", "codex", sessions, "--mine", "example-owner", "--full")
        self.assertIn("1 finished-unreported, 1 interrupted, 1 quota, 1 slow", report)
        self.assertIn("""codex exec resume -c 'service_tier="<tier>"' """ + rows[1]["id"], report)
        self.assertIn("confirm the worker is still stopped on quota", report)
        self.assertIn("""codex exec resume -c 'service_tier="<tier>"' """ + rows[1]["id"],
                      self.run_orch("board", "--mine", "example-owner", "--full"))
        self.assertIn("action: none", self.run_orch("tick", "--snapshot", snapshot, "--mine", "example-owner"))

    def test_codex_ignores_unassigned_logs_and_incomplete_tail(self):
        sessions = REPO_ROOT / "tests/fixtures/golden/input/codex-sessions"
        files = sorted(sessions.rglob("rollout-*.jsonl"))
        explicit = self.root / "renamed.jsonl"
        explicit.write_bytes(files[2].read_bytes() + b'{"text":"\xc2')
        unassigned = self.root / "rollout-2026-11-20T19-00-00-00000000-0000-4000-8000-000000000099.jsonl"
        unassigned.write_text("invalid\n")
        self.run_orch("item", self.plan, "Completed", "--new", "--state", "running",
                      "--thread", "00000000-0000-4000-8000-000000000003")
        reverted = self.root / ("rollout-2026-11-20T19-00-00-00000000-0000-4000-8000-000000000003_"
                                "00000000-0000-4000-8000-000000000097.jsonl")
        explicit.rename(reverted)
        report = self.run_orch("tick", "--from", "codex", self.root)
        self.assertIn("1 finished-unreported", report)
        reverted.rename(explicit)
        self.assertNotIn("invalid", report)
        self.assertIn("skipped 1 unreadable or invalid Codex rollout",
                      self.run_orch("snapshot", "--from", "codex", self.root, explicit, "--out", self.root / "out.json"))

    def test_codex_explicit_offsets_and_review_end(self):
        worker = "00000000-0000-4000-8000-000000000001"
        rollout = self.root / "rollout.jsonl"
        source = next((REPO_ROOT / "tests/fixtures/golden/input/codex-sessions").rglob(f"*{worker}.jsonl"))
        events = [json.loads(line) for line in source.read_text().splitlines()]
        terminal = events[-1]["payload"]
        terminal["error"]["message"] = "Usage limit reached. Try again at 2026-11-21T08:02:00-05:00."
        output = self.root / "codex.json"
        rollout.write_text("\n".join(map(json.dumps, events)))
        self.run_orch("snapshot", "--from", "codex", rollout, "--out", output)
        self.assertEqual(json.loads(output.read_text())["threads"][0]["reset_at"], "2026-11-21T08:02:00-05:00")

        del terminal["error"]
        terminal.update(type="turn_aborted", reason="review_ended")
        rollout.write_text("\n".join(map(json.dumps, events)))
        self.run_orch("snapshot", "--from", "codex", rollout, "--out", output)
        self.assertEqual(json.loads(output.read_text())["threads"][0]["last_run_outcome"], "completed")

    def test_batch_tick_uses_work_type_bounds_and_skips_bad_snapshot_rows(self):
        worker = "thread:delegated-task:command%3Amcp%3Aabc%3Adelegate-task%3Areview-1"
        self.plan.write_text(HEADER + "- Owner thread: owner-a\n", encoding="utf-8")
        self.assets.write_text("preferences: {tick: {stall_minutes: 100, stall_minutes_by_work_type: {verify: 20}}}\n",
                               encoding="utf-8")
        for thread in (worker, "other", "bad-status"):
            self.run_orch("item", "sample", f"Work {thread}", "--state", "in progress", "--thread", thread)
        snapshot = self.root / "snapshot.json"
        idle = {"status": "idle", "last_activity_at": "2026-11-20T20:40:00Z", "last_run_outcome": "unknown"}
        threads = [
            {"id": worker, "work_type": "verify", **idle},
            {"id": "other", **idle},
            {"id": "other", **idle, "last_run_outcome": "failed"},
            {"id": "id,with|delimiters", **idle},
            {"id": "", **idle},
            {"id": "x" * 201, **idle},
            {"id": "bad-status", **idle, "status": "invalid"},
        ]
        args = ("--plans-dir", self.plans, "--snapshot", snapshot)
        snapshot.write_text(json.dumps({"threads": threads}), encoding="utf-8")
        out = self.run_orch("tick", *args)
        self.assertIn("Worker ID: " + worker, out)
        self.assertNotIn("Worker ID: other", out)
        self.assertIn("note: skipped 4 invalid snapshot row(s)", out)
        self.assertIn("duplicate conversation ID", out)
        self.assertIn("provide verified observations for other, bad-status", out.splitlines()[-1])
        snapshot.write_text("{}", encoding="utf-8")
        self.assertIn("provide a threads array", self.run_orch("tick", *args, want=1))

    def test_handoff_extracts_verified_head_and_redacts_values(self):
        head = "0123456789abcdef0123456789abcdef01234567"
        self.plan.write_text(HEADER + f"- Verified head: `{head}`\n"
                             "- Remaining checks: run the contract suite\n"
                             "- Approvals: rollout to staging; API key: seeded-value\n"
                             "- Artifacts: reports/checks.md\n- Skills: integration-testing\n", encoding="utf-8")
        self.run_orch("item", self.plan, "Check integration", "--needs-owner", "scope for staging")
        self.run_orch("item", self.plan, "Read contract")
        out = self.run_orch("item", "handoff", self.plan)
        for text in (head, "contract suite", "rollout to staging", "scope for staging", "reports/checks.md",
                     "integration-testing", "Read contract"):
            self.assertIn(text, out)
        self.assertNotIn("seeded-value", out)
        self.assertIn("action:", out.splitlines()[-1])

    def fake_forge(self, response):
        fake_bin = self.root / "bin"
        fake_bin.mkdir()
        fake_gh = fake_bin / "gh"
        fake_gh.write_text(f"#!{sys.executable}\n"
                           "import json, os, re, sys\n"
                           "from pathlib import Path\n"
                           "args = dict(sys.argv[i+1].split('=', 1) for i, arg in enumerate(sys.argv) if arg == '-f')\n"
                           "repo = args['owner'] + '/' + args['name']\n"
                           "numbers = re.findall(r'issueOrPullRequest\\(number:([0-9]+)\\)', args['query'])\n"
                           "with open(os.environ['AO_TEST_FORGE_CALLS'], 'a') as fh:\n"
                           "    fh.write(json.dumps([repo, list(map(int, numbers))]) + '\\n')\n"
                           "fixture = json.loads(Path(os.environ['AO_TEST_FORGE_RESPONSE']).read_text())\n"
                           "nodes = fixture.get(repo)\n"
                           "print(json.dumps({'data': {'repository': {f'r{n}': nodes.get(n) for n in numbers} if nodes else None}}))\n"
                           "sys.exit(0 if nodes else 1)\n", encoding="utf-8")
        fake_gh.chmod(0o755)
        fixture = self.root / "forge-response.json"
        fixture.write_text(json.dumps(response), encoding="utf-8")
        calls = self.root / "forge-calls.jsonl"
        return {**os.environ, "PATH": str(fake_bin) + os.pathsep + os.environ["PATH"],
                "AO_TEST_FORGE_RESPONSE": str(fixture), "AO_TEST_FORGE_CALLS": str(calls)}, calls

    def test_sync_batches_real_graphql_arguments_by_repo_and_replays_exact_commands(self):
        env, calls = self.fake_forge({
            "demo/app": {1: {"issueState": "CLOSED"}, 2: {"pullState": "MERGED"}, 3: {"issueState": "OPEN"}},
            "demo/library": {7: {"pullState": "CLOSED"}},
        })
        self.assets.write_text("preferences:\n  board:\n    forge_cache_ttl_seconds: 60\n", encoding="utf-8")
        self.plan.write_text(HEADER.replace("# Sample plan\n", "# Sample plan\n\nRepo: demo/app\n"), encoding="utf-8")
        self.run_orch("item", self.plan, "All terminal", "--ref", "#1–#2 demo/library #7", "--state", "queued demo/app #99")
        self.run_orch("item", self.plan, "Mixed refs", "--ref", "#1, #3")
        self.run_orch("item", self.plan, "Open or missing", "--ref", "[#8](https://github.com/demo/library/issues/8)")
        self.assertFalse(self.board(env=env)["lag_count"])
        self.assertFalse(calls.exists(), "board opts in to forge access")
        projected = self.board("--reconcile", env=env)
        self.assertEqual(projected["lag_count"], 1)
        self.assertEqual([r["group"] for r in projected["items"]], ["done", "pending", "pending"])
        self.assertEqual(projected["items"][0]["state"], "queued demo/app #99")
        self.assertEqual([json.loads(line) for line in calls.read_text().splitlines()],
                         [["demo/app", [1, 2, 3]], ["demo/library", [7, 8]]])
        before = self.plan.read_bytes()
        sync = self.run_orch("item", "sync", self.plan, env=env)
        self.assertEqual(self.plan.read_bytes(), before)
        self.assertEqual(sync.count("note: forge"), 1)
        command = shlex.split(sync.splitlines()[0])
        self.assertEqual(command[:3], ["orch.py", "item", "sample"])
        self.assertNotIn(str(self.root), sync)
        p = run_cli(ORCH, *command[1:], cwd=self.root, env=env, capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(self.board()["items"][0]["ref"], "#1–#2 demo/library #7")
        self.assertEqual([json.loads(line) for line in calls.read_text().splitlines()][2:],
                         [["demo/library", [8]]], "sync reuses the known states and retries the missing ref")

        self.run_orch("item", self.plan, "All terminal", "--state", "queued")
        self.run_orch("item", "sync", self.plan, "--apply", env=env, now="2026-11-20T21:01:00Z")
        self.assertEqual([(r["state"], r["updated_at"]) for r in self.board()["items"]][:2],
                         [("done", "2026-11-20T21:01:00+00:00"), ("pending", "2026-11-20T21:00:00+00:00")])
        self.assertEqual(len(calls.read_text().splitlines()), 5, "TTL elapsed at exactly one minute")

    def test_policy_overrides_preferences_and_offline_sync_leaves_the_plan_intact(self):
        env, calls = self.fake_forge({})
        (self.root / ".agents").mkdir()
        (self.root / ".agents/orchestration.md").write_text(
            '- Board: {"default_repo":"primary/app","stale_hours":2,"state_prefixes":{"pending":["planned"],"done":["shipped"]}}\n',
            encoding="utf-8")
        for providers in (
            "",
            "providers: [{id: pool-a, status: ok}]\n",
            "providers: [{id: pool-a, probe: {kind: codex}}, {id: pool-b, probe: {kind: codex}}]\n",
        ):
            with self.subTest(providers=providers):
                self.plan.write_text(HEADER, encoding="utf-8")
                self.assets.write_text("preferences:\n  board:\n    default_repo: fallback/app\n    stale_hours: 48\n" + providers,
                                       encoding="utf-8")
                self.run_orch("item", self.plan, "Item one", "--repo", self.root, "--ref", "#5")
                by_board = self.board("--repo", self.root)
                self.assertEqual(by_board["items"][0]["state"], "planned")
                self.assertEqual(by_board["items"][0]["group"], "pending")
                self.run_orch("item", self.plan, "Item one", "--state", "done", "--repo", self.root, want=1)
                ts = datetime.fromisoformat("2026-11-20T18:30:00+00:00").timestamp()
                os.utime(self.plan, (ts, ts))
                self.assertTrue(self.board("--repo", self.root)["stale"])
                before = self.plan.read_bytes()
                out = self.run_orch("item", "sync", self.plan, "--repo", self.root, "--apply", env=env)
                self.assertEqual(out.count("note: forge"), 1)
                self.assertEqual(before, self.plan.read_bytes())
        self.assertEqual([json.loads(line) for line in calls.read_text().splitlines()], [["primary/app", [5]]] * 3)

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

    def test_nudge_age_tracks_plan_even_with_fresh_threads_and_claims_once_per_day(self):
        self.assets.write_text("preferences:\n  ledger: {usage_enabled: true}\n", encoding="utf-8")
        ledger = self.root / "ledger.jsonl"
        self.run_orch("item", self.plan, "Item one")
        ts = datetime.fromisoformat("2026-11-19T21:00:00+00:00").timestamp()
        os.utime(self.plan, (ts, ts))
        snapshot = self.plans / "sample.threads.json"
        snapshot.write_text(json.dumps({"repo": "sample", "updated_at": NOW, "threads": [
            {"id": "worker", "ref": "W", "role": "implementer", "state": "running"},
            {"id": "owner-thread", "ref": "O", "role": "orchestrator", "state": "running"}]}), encoding="utf-8")
        self.assertFalse(self.board(now="2026-11-20T20:59:59Z")["stale"])
        display = self.board()
        self.assertEqual((display["age_hours"], display["stale"], display["owning_thread"]), (24, True, "owner-thread"))
        self.assertFalse(ledger.exists())
        claim = self.board("--nudge")
        self.assertEqual(claim["nudge"]["key"], display["nudge"]["key"])
        self.assertEqual(claim["nudge"]["thread"], "owner-thread")
        self.assertIsNone(self.board("--nudge")["nudge"])
        self.assertIsNone(self.board()["nudge"])
        event, = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines()]
        self.assertEqual((event["event"], event["reason"], event["ts"]),
                         ("board-nudge", "stale", "2026-11-20T21:00:00+00:00"))
        self.assertEqual(event["thread_key"], sha256(b"owner-thread").hexdigest())
        tomorrow = self.board("--nudge", now="2026-11-21T00:00:00Z")
        self.assertNotEqual(tomorrow["nudge"]["key"], claim["nudge"]["key"])
        out = self.run_orch("tick", snapshot)
        self.assertIn("record the current state", out.splitlines()[-1])
        self.assertIn("orch.py item", out.splitlines()[-1])
        self.assertNotIn("item sync", out)
        self.assertNotIn("orch.py item", self.run_orch("tick", snapshot))

    def test_quality_claim_io_failure_preserves_board_and_tick_decisions(self):
        self.assets.write_text("preferences:\n  ledger: {usage_enabled: true}\n", encoding="utf-8")
        (self.root / "ledger.jsonl").mkdir()
        self.plan.write_text(HEADER + "- Owner thread: owner-a\n", encoding="utf-8")
        self.run_orch("item", self.plan, "Stalled task", "--state", "in progress", "--thread", "idle-worker")
        old = "2026-11-19T20:00:00Z"
        stamp = datetime.fromisoformat(old).timestamp()
        os.utime(self.plan, (stamp, stamp))
        board = json.loads(self.run_orch("board", "--nudge", "--json"))
        self.assertIsNotNone(board["plans"][0]["nudge"])
        self.assertIn("send the listed daily nudges", board["decision"])
        self.assertTrue(any("quality claim telemetry could not be written" in note for note in board["notes"]))
        self.assertIsNone(self.board("--nudge")["nudge"])

        snapshot = self.root / "snapshot.json"
        snapshot.write_text(json.dumps({"threads": [
            {"id": "idle-worker", "status": "idle", "last_activity_at": old,
             "last_run_outcome": "completed", "pending_background_work": True},
        ]}), encoding="utf-8")
        out = self.run_orch("tick", "--plans-dir", self.plans, "--snapshot", snapshot)
        self.assertIn("quality claim telemetry could not be written", out)
        self.assertIn("action: route the listed blocks", out.splitlines()[-1])
        self.assertNotIn("quality claim telemetry", self.run_orch("tick", "--plans-dir", self.plans, "--snapshot", snapshot))

    def test_quality_claims_follow_usage_for_invalid_or_unreadable_ledger_policy(self):
        self.assets.write_text("preferences:\n  ledger: {usage_enabled: true}\n", encoding="utf-8")
        self.plan.write_text(HEADER + "- Owner thread: owner-a\n", encoding="utf-8")
        self.run_orch("item", self.plan, "Stalled task", "--state", "in progress", "--thread", "idle-worker")
        stamp = datetime.fromisoformat("2026-11-19T20:00:00Z").timestamp()
        os.utime(self.plan, (stamp, stamp))
        (self.root / ".agents").mkdir()
        policy = self.root / ".agents" / "orchestration.md"
        ledger = self.root / "ledger.jsonl"
        for day, contents in enumerate((b'- Ledger: {"usage_enabled":"no"}\n', b"\xff"), 20):
            with self.subTest(day=day):
                policy.write_bytes(contents)
                now = f"2026-11-{day}T21:00:00Z"
                usage = self.run_orch("usage", "--from", "manual", "--role", "orchestrator",
                                      "--run-id", "sample-run", now=now, want=1)
                self.assertTrue(usage.startswith("error: 1 problem(s); action: "), usage)
                self.assertIn("valid UTF-8 Ledger policy", usage)
                board = self.board("--nudge", now=now)
                self.assertIsNotNone(board["nudge"])
                self.assertFalse(ledger.exists())

    def test_report_repeats_item_hint_until_state_is_recorded(self):
        (self.root / ".agents").mkdir()
        (self.root / ".agents/orchestration.md").write_text("- Repo-name: sample\n", encoding="utf-8")
        self.run_orch("item", self.plan, "Item one")
        row = self.board()["items"][0]
        args = ("--event", "queued-event", "--kind", "update", "--plan", self.plan, "--item", row["id"], "--state", "queued")
        first = self.run_orch("report", *args)
        self.assertIn("orch.py item", first)
        self.assertIn("report once", first)
        self.assertIn("orch.py board --mine", first)
        self.assertIn("orch.py item", self.run_orch("report", *args))
        self.run_orch("item", self.plan, row["id"], "--state", "queued")
        self.assertEqual(self.run_orch("report", *args), "action: none\n")

    def test_simultaneous_item_updates_do_not_lose_rows(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            outputs = list(pool.map(lambda name: self.run_orch("item", self.plan, name, "--new"), ["One", "Two"]))
        self.assertTrue(all("action: add Owner thread:" in out for out in outputs))
        self.assertEqual({r["title"] for r in self.board()["items"]}, {"One", "Two"})

    def test_sync_uses_only_own_refs_and_preserves_named_blockers(self):
        env, calls = self.fake_forge({"demo/app": {12: {"pullState": "MERGED"}, 45: {"pullState": "MERGED"}}})
        self.plan.write_text("Repo: demo/app\n" + HEADER
                             + "| ID | Item | State | PR / issue | Needs owner |\n|---|---|---|---|---|\n"
                             + "| blocked | Migrate schema | blocked by #12 | | no |\n"
                             + "| later | Pending work | pending (after #12 lands) | | no |\n"
                             + "| waiting | In progress | running, waiting for #12 | #45 | no |\n",
                             encoding="utf-8")
        before = self.plan.read_bytes()
        self.assertEqual(self.board("--reconcile", env=env)["lag_count"], 0)
        self.assertEqual(self.run_orch("item", "sync", self.plan, "--apply", env=env), "action: none\n")
        self.assertFalse(calls.exists())
        self.assertEqual(before, self.plan.read_bytes())

    def test_sync_flags_closed_refs_while_waiting_for_review(self):
        env, _ = self.fake_forge({"demo/app": {45: {"pullState": "MERGED"}}})
        self.plan.write_text("Repo: demo/app\n" + HEADER)
        self.run_orch("item", self.plan, "Review pending", "--ref", "#45", "--state", "running, waiting for review")
        self.assertIn("1 lagging", self.run_orch("item", "sync", self.plan, env=env))

    def test_sync_leaves_unrecognized_states_untouched(self):
        env, calls = self.fake_forge({"demo/app": {
            45: {"pullState": "MERGED"}, 46: {"pullState": "CLOSED"}, 47: {"pullState": "MERGED"},
        }})
        self.plan.write_text("Repo: demo/app\n" + HEADER
                             + "| ID | Item | State | PR / issue | Needs owner |\n|---|---|---|---|---|\n"
                             + "| a | Localized blocker | bloqueado por #50 | #45 | no |\n"
                             + "| b | Abandoned | dropped, PR closed unmerged | #46 | no |\n"
                             + "| c | Localized completion | hecho | #47 | no |\n", encoding="utf-8")
        before = self.plan.read_bytes()
        self.assertEqual(self.run_orch("item", "sync", self.plan, "--apply", env=env), "action: none\n")
        self.assertEqual(self.plan.read_bytes(), before)
        self.assertFalse(calls.exists())

    def test_unknown_id_requires_correct_id_or_explicit_creation(self):
        self.run_orch("item", self.plan, "Existing work")
        foreign = self.plans / "foreign.md"
        foreign.write_text(HEADER, encoding="utf-8")
        self.run_orch("item", foreign, "Another plan")
        foreign_id = next(row for row in json.loads(self.run_orch("board", "--json"))["plans"]
                          if row["plan"] == "foreign")["items"][0]["id"]
        before = self.plan.read_bytes()
        for selector, flags, hint in (("i-00000000", (), "ID"), (foreign_id, ("--new",), "title"), ("deploy", (), "--new")):
            with self.subTest(selector=selector):
                out = self.run_orch("item", self.plan, selector, "--state", "done", *flags, want=1)
                self.assertIn(f"no item {selector}", out.splitlines()[-1])
                self.assertIn(hint, out.splitlines()[-1])
        self.assertEqual(before, self.plan.read_bytes())
        self.run_orch("item", self.plan, "deploy", "--new")

    def test_report_suggests_one_item_update_per_day_for_stale_plan(self):
        (self.root / ".agents").mkdir()
        (self.root / ".agents/orchestration.md").write_text("- Repo-name: sample\n", encoding="utf-8")
        self.run_orch("item", self.plan, "Item one")
        ts = datetime.fromisoformat("2026-11-19T20:00:00+00:00").timestamp()
        os.utime(self.plan, (ts, ts))
        args = ("--kind", "update", "--plan", self.plan)
        first = self.run_orch("report", *args, "--event", "first")
        self.assertIn("record the current state", first)
        self.assertIn("orch.py item", first)
        self.assertNotIn("item sync", first)
        self.assertEqual(self.run_orch("report", *args, "--event", "first"), "action: none\n")
        self.assertNotIn("orch.py item", self.run_orch("report", *args, "--event", "second"))
        self.assertIn("orch.py item", self.run_orch("report", *args, "--event", "third", now="2026-11-21T00:00:00Z"))

    def test_missing_forge_states_can_recover_without_waiting_for_cache(self):
        env, calls = self.fake_forge({"demo/app": {4: {"issueState": "CLOSED"}}})
        self.plan.write_text("Repo: demo/app\n" + HEADER, encoding="utf-8")
        self.run_orch("item", self.plan, "Some work", "--ref", "#4 #5", "--needs-owner", "confirm rollout")
        first = self.run_orch("item", "sync", self.plan, "--apply", env=env)
        self.assertIn("note: forge", first)
        Path(env["AO_TEST_FORGE_RESPONSE"]).write_text(json.dumps({"demo/app": {5: {"pullState": "MERGED"}}}), encoding="utf-8")
        second = self.run_orch("item", "sync", self.plan, "--apply", env=env)
        self.assertIn("applied:", second)
        self.assertIn("still need the owner", second)
        self.assertEqual([json.loads(line) for line in calls.read_text().splitlines()], [["demo/app", [4, 5]], ["demo/app", [5]]])

    def test_handoff_keeps_approval_scope_and_redacts_credential_formats(self):
        seeds = [
            ("Google key", "AIza" + "aB1_-" * 7, "{}"),
            ("Slack webhook", "https://hooks.slack.com/services/TDEMO/BDEMO/placeholder", "{}"),
            ("GitLab token", "glpat-fixture-12345678", "{}"),
            ("Slack token", "xapp-fixture-12345678", "{}"),
            ("pass label", "fixture-pass-567", "pass: {}"),
            ("password assignment", "fixture-password-567", "password={}"),
            ("basic header", "fixture-basic-123", "Authorization: Basic {}"),
            ("PEM", "fixture-pem-value", "-----BEGIN RSA PRIVATE KEY-----\n  - {}\n  - -----END RSA PRIVATE KEY-----"),
        ]
        approvals = "- Approvals:\n  - merge authorization: owner\n"
        self.plan.write_text(HEADER + approvals + "- Phase: password reset flow ships next\n" + "".join("  - " + fmt.format(seed) + "\n" for _, seed, fmt in seeds),
                             encoding="utf-8")
        out = self.run_orch("item", "handoff", self.plan)
        self.assertIn("approval: merge authorization: owner", out)
        self.assertIn("phase: password reset flow ships next", out)
        for name, seed, _ in seeds:
            with self.subTest(name=name):
                self.assertNotIn(seed, out)

    def test_handoff_redacts_space_separated_password_values_and_preserves_prose(self):
        self.plan.write_text(HEADER
                             + "- Phase: password reset flow ships next\n"
                             + "- Phase: password reset-flow starts today\n"
                             + "- Phase: fixture --password mockpass42\n"
                             + "- Phase: fixture --password sampleword\n"
                             + "- Phase: fixture --pwd sample_word\n"
                             + "- Phase: fixture --passwd -p otherword\n"
                             + "- Phase: fixture --password anotherword -p extra_word\n"
                             + "- Phase: fixture --pwd 'quoted sample'\n"
                             + "- Phase: fixture -p public\n"
                             + "- Phase: password mockpass73\n"
                             + "- Phase: pwd 'sample words'\n"
                             + "- Phase: passwd mock!value\n", encoding="utf-8")
        out = self.run_orch("item", "handoff", self.plan, "--full")
        for text in ("password reset flow ships next", "password reset-flow starts today",
                     "fixture --password <redacted>", "fixture --pwd <redacted>", "fixture --passwd -p <redacted>",
                     "fixture --password <redacted> -p <redacted>", "fixture -p public",
                     "password <redacted>", "pwd <redacted>", "passwd <redacted>"):
            self.assertIn(f"phase: {text}\n", out)
        for secret in ("mockpass42", "mockpass73", "sample words", "mock!value", "sampleword", "sample_word",
                       "otherword", "anotherword", "extra_word", "quoted sample"):
            self.assertNotIn(secret, out)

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

    def test_corrupt_nudge_state_leaves_read_only_board_available(self):
        self.run_orch("item", self.plan, "Some work")
        ts = datetime.fromisoformat("2026-11-19T20:00:00+00:00").timestamp()
        os.utime(self.plan, (ts, ts))
        (self.plans / "sample.threads.json").write_text(json.dumps({"repo": "sample", "threads": [
            {"id": "owner-thread", "ref": "O", "role": "orchestrator", "state": "running"}]}), encoding="utf-8")
        claims = self.plans / ".board-nudges.json"
        for invalid in ("{broken", "[]", '{"days": {"sample": 5}}'):
            with self.subTest(invalid=invalid):
                claims.write_text(invalid, encoding="utf-8")
                out = self.run_orch("board")
                self.assertEqual(out.count("note: board nudge state"), 1)
                doc = json.loads(self.run_orch("board", "--json"))
                self.assertTrue(doc["plans"][0]["stale"])
                self.assertEqual(len(doc["notes"]), 1)
                export = self.root / "board.json"
                self.run_orch("board", "--publish", export)
                self.assertEqual(json.loads(export.read_text())["notes"], doc["notes"])
                self.run_orch("board", "--nudge", want=1)
                self.assertEqual(claims.read_text(), invalid)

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

    def test_lagging_board_and_tick_commands_keep_the_custom_plan_folder(self):
        env, _ = self.fake_forge({"demo/app": {4: {"pullState": "MERGED"}}})
        custom = self.root / "custom plans"
        custom.mkdir()
        self.plan = custom / "sample.md"
        self.plan.write_text("Repo: demo/app\n" + HEADER, encoding="utf-8")
        self.assets.write_text("preferences: {board: {reconcile: true}}\n", encoding="utf-8")
        self.run_orch("item", self.plan, "Some work", "--state", "queued", "--ref", "#4")
        snapshot = custom / "sample.threads.json"
        snapshot.write_text(json.dumps({"repo": "sample", "threads": [
            {"id": "owner-thread", "ref": "O", "role": "orchestrator", "state": "running",
             "progress_at": "2026-11-20T18:00:00Z"}]}), encoding="utf-8")

        action = self.board("--plans-dir", custom, env=env)["nudge"]["action"]
        self.assertIn("item sync", action)
        self.assertIn("--plans-dir 'custom plans'", action)
        tick = self.run_orch("tick", snapshot, env=env)
        self.assertIn("item sync", tick)
        self.assertIn("confirm stop", tick.splitlines()[-1])
        for directive in (action, tick.splitlines()[-1]):
            command = shlex.split(directive.partition("; run ")[2])
            result = run_cli(ORCH, *command[1:], "--now", NOW, cwd=self.root, env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("1 lagging", result.stdout)
