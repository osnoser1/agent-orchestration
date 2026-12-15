"""Persisted owner pauses across orchestration entry points."""

import json
import unittest

from tests._isolation import isolate_module, run_cli
from tests._plan_items_fixture import HEADER, ORCH, PlanItemsFixture


setUpModule = isolate_module


class OwnerPause(PlanItemsFixture, unittest.TestCase):
    def test_resuming_one_url_does_not_release_another_with_query_or_fragment_identity(self):
        for template in ("https://bugzilla.example/show_bug.cgi?id={}", "https://review.example.org/#/c/{}/",
                         "https://jira.example/secure/ViewIssue.jspa?key=ABC-{}"):
            with self.subTest(template=template):
                first, second = (template.format(number) for number in (101, 202))
                for ref in (first, second):
                    self.run_orch("pause", "--plan", "sample", "--ref", ref, "--reason", "Await approval")
                self.run_orch("resume", "--plan", "sample", "--ref", first)
                out = self.run_orch("select", "--ref", second, "--available", "pool:model")
                self.assertIn(f"action: hold ref sample/{second} until the owner resumes it", out)

    def test_legacy_pauses_apply_to_sanitized_refs_and_can_be_resumed(self):
        forge = "https://github.com/team/example/pull/7"
        bug = "https://bugzilla.example/show_bug.cgi?id=101"
        for original, clean in (
            (forge + "#discussion_r1", forge),
            ("https://FAKE-TOKEN@github.com/team/example/pull/7", forge),
            (bug, bug),
            (bug + "&access_token=FAKE-TOKEN", bug),
        ):
            with self.subTest(ref=original):
                snapshot = HEADER + f'<!-- orch:paused {json.dumps({"ref " + original: "Await approval"})} -->\n'
                self.plan.write_text(snapshot)
                out = self.run_orch("select", "--ref", clean, "--available", "pool:model")
                self.assertIn(" until the owner resumes it", out)
                self.assertNotIn("FAKE-TOKEN", out)
                self.assertEqual(self.plan.read_text(), snapshot)
                out = self.run_orch("resume", "--plan", "sample", "--ref", clean)
                self.assertIn("resumed:", out)
                self.assertNotIn("FAKE-TOKEN", out)
                self.assertNotIn("orch:paused", self.plan.read_text())

    def test_failed_pause_and_resume_retries_use_sanitized_argv(self):
        self.plan.with_name("sample.md.items.lock").mkdir()
        raw = "https://FAKE-TOKEN@github.com/team/example/pull/7?private_token=FAKE-TOKEN"
        clean = "https://github.com/team/example/pull/7"
        for command, args in (("pause", ("--reason", "Await approval")), ("resume", ())):
            with self.subTest(command=command):
                result = run_cli(ORCH, command, "--plan", "sample", f"--ref={raw}", *args,
                                 "--assets", str(self.assets), cwd=self.root, text=True, capture_output=True)
                self.assertEqual(result.returncode, 1)
                self.assertIn(f"action: orch.py {command} --plan sample --ref={clean}", result.stdout)
                self.assertNotIn("FAKE-TOKEN", result.stdout + result.stderr)
                self.assertEqual(result.stderr.count("advisory: removed URL credentials"), 1)

    def test_plan_pause_survives_item_edit_and_shadows_item_resume(self):
        self.run_orch("item", "sample", "api", "--new", "--ref", "#42")
        self.run_orch("pause", "--plan", "sample", "--item", "api", "--reason", "Check scope")
        self.run_orch("pause", "--plan", "sample", "--reason", "Wait for owner")
        self.run_orch("item", "sample", "api", "--state", "running", "--thread", "child-api")
        resumed = self.run_orch("resume", "--plan", "sample", "--item", "api")
        self.assertTrue(resumed.endswith("action: hold plan sample until the owner resumes it\n"), resumed)
        for command, flags in (
            ("select", ("--available", "pool:model", "--ref", "#42")),
            ("dispatch-check", ("--ref", "#42", "--expected", "pool:model@high")),
            ("board", ()),
        ):
            with self.subTest(command=command):
                output = self.run_orch(command, *flags)
                self.assertIn("action: hold plan sample until the owner resumes it", output)
        self.run_orch("resume", "--plan", "sample")
        self.assertNotIn("until the owner resumes it", self.run_orch("board"))

    def test_ref_pause_lists_running_children_and_blocks_tick(self):
        self.run_orch("item", "sample", "api", "--new", "--state", "running",
                      "--ref", "#42", "--thread", "child-api", "--thread-harness", "t3")
        snapshot = self.plans / "sample.threads.json"
        snapshot.write_text(json.dumps({"repo": "app", "threads": [
            {"id": "child-api", "ref": "api", "role": "implementer", "state": "running"},
            {"id": "child-other", "ref": "other", "role": "implementer", "state": "done"},
        ]}), encoding="utf-8")
        args = ("--plan", "sample", "--ref", "#42")
        output = self.run_orch("pause", *args, "--reason", "Review scope")
        self.assertIn("child-api", output)
        self.assertNotIn("child-other", output)
        self.assertEqual(output.count("action: "), 1)
        self.assertIn("action: cancel", output)
        self.assertTrue(self.run_orch("tick", snapshot).endswith(
            "action: hold ref sample/#42 until the owner resumes it\n"))
        self.assertEqual(self.board()["items"][0]["hold"], "hold ref sample/#42 until the owner resumes it")
        self.run_orch("resume", *args)
        self.assertNotIn("until the owner resumes it", self.run_orch("tick", snapshot))

    def test_rebalance_matches_pool_pacing_and_honors_pause(self):
        self.assets.write_text(
            "preferences: {rebalance: auto, quota: {pacing: on}}\n"
            "providers:\n"
            "  - id: reserve\n    policy: normal\n    window: 5h\n    used_percent: 91\n"
            "    resets_at: 2026-11-20T21:10:00Z\n    observed_at: 2026-11-20T21:00:00Z\n"
            "  - id: free\n    policy: preserve\n", encoding="utf-8",
        )
        self.run_orch("item", "sample", "api", "--new", "--ref", "#42", "--thread", "child-api")
        snapshot = self.plans / "sample.threads.json"
        snapshot.write_text(json.dumps({"repo": "app", "threads": [
            {"id": "child-api", "ref": "#42", "role": "implementer", "state": "idle",
             "current": "reserve:claude-opus-5-5@high", "can_switch": True},
        ]}), encoding="utf-8")
        available = ("--available", "reserve:claude-opus-5-5,free:claude-opus-5-5")
        self.assertIn("action: dispatch free/", self.run_orch("select", *available, "--complexity", "hard", "--risk", "low"))
        self.run_orch("pause", "--plan", "sample", "--item", "api", "--reason", "Review scope")
        paused = self.run_orch("rebalance", snapshot, *available)
        self.assertRegex(paused, r"^action: hold item sample/[^ ]+ until the owner resumes it\n$")
        self.assertNotIn("move:", paused)
        data = json.loads(snapshot.read_text(encoding="utf-8"))
        data["threads"].extend(
            {**data["threads"][0], "id": child, "ref": ref} for child, ref in (("child-other", "#43"), ("child-paused", "#44"))
        )
        snapshot.write_text(json.dumps(data), encoding="utf-8")
        self.run_orch("pause", "--plan", "sample", "--ref", "#44", "--reason", "Review another item")
        mixed = self.run_orch("rebalance", snapshot, *available)
        self.assertIn(paused.replace("action: hold", "note: hold").strip(), mixed)
        self.assertIn("note: hold ref sample/#44 until the owner resumes it", mixed)
        self.assertNotIn("move: child-api", mixed)
        self.assertNotIn("move: child-paused", mixed)
        self.assertIn("move: child-other -> free:claude-opus-5-5@high", mixed)
        self.assertEqual(mixed.count("action:"), 1)
        self.run_orch("resume", "--plan", "sample", "--item", "api")
        output = self.run_orch("rebalance", snapshot, *available)
        self.assertIn("move: child-api -> free:claude-opus-5-5@high", output)
        self.assertIn("action: apply the marked moves", output)

    def test_due_followups_are_listed_then_held_until_explicit_release(self):
        self.run_orch("item", "sample", "api", "--new", "--ref", "#42")
        self.assets.write_text("providers:\n  - id: claude\n    status: ok\n", encoding="utf-8")
        for ref in ("#42", "#43"):
            self.run_orch("followups", "--add", "--kind", "resume", "--ref", ref, "--needs", "any")
        discovery = ("--available", "claude:claude-opus-5-5")
        out = self.run_orch("pause", "--plan", "sample", "--reason", "Await approval", *discovery)
        self.assertIn("followup due: [resume] #42", out)
        self.assertNotIn("#43", out)
        out = self.run_orch("followups", "--due", *discovery)
        self.assertNotIn("#42", out)
        self.assertIn("#43", out)
        self.assertIn("action: hold plan sample until the owner resumes it", out)
        self.run_orch("resume", "--plan", "sample")
        out = self.run_orch("followups", "--due", *discovery)
        self.assertIn("#42", out)
        self.assertIn("#43", out)

    def test_batch_tick_excludes_held_children_and_routes_independent_alerts(self):
        self.run_orch("item", "sample", "api", "--new", "--state", "running", "--thread", "held-worker", "--ref", "#42")
        self.run_orch("item", "sample", "web", "--new", "--state", "running", "--thread", "web-worker")
        self.run_orch("pause", "--plan", "sample", "--ref", "#42", "--reason", "Await approval")
        snapshot = self.root / "observations.json"
        snapshot.write_text(json.dumps({"threads": [
            {"id": worker, "status": "idle", "last_activity_at": "2026-11-20T20:00:00Z", "last_run_outcome": "failed"}
            for worker in ("held-worker", "web-worker")
        ]}), encoding="utf-8")
        out = self.run_orch("tick", "--snapshot", snapshot)
        self.assertNotIn("held-worker", out)
        self.assertIn("web-worker", out)
        self.assertIn("action: hold ref sample/#42 until the owner resumes it", out)

    def test_pause_error_names_invalid_value_and_prints_one_command(self):
        out = self.run_orch("pause", "--plan", "sample", "--item", "missing", "--reason", "Await approval", want=1)
        self.assertIn("'missing'", out)
        self.assertEqual([line for line in out.splitlines() if line.startswith("action: ")],
                         ["action: orch.py pause --help"])

    def test_bare_followup_and_resume_match_qualified_ref_outside_items(self):
        self.assets.write_text("providers:\n  - id: claude\n    status: ok\n", encoding="utf-8")
        discovery = ("--available", "claude:claude-opus-5-5")
        self.run_orch("followups", "--add", "--kind", "resume", "--ref", "#99", "--needs", "any")
        out = self.run_orch("pause", "--plan", "sample", "--ref", "other/repo#99", "--reason", "Await approval",
                            *discovery)
        self.assertIn("followup due: [resume] #99", out)
        out = self.run_orch("followups", "--due", *discovery)
        self.assertNotIn("followup due:", out)
        self.assertIn("action: hold ref sample/other/repo#99 until the owner resumes it", out)
        self.run_orch("resume", "--plan", "sample", "--ref", "#99")
        self.assertIn("#99", self.run_orch("followups", "--due", *discovery))

    def test_bare_ref_uses_plan_repo_and_mismatched_resume_lists_active_scopes(self):
        self.plan.write_text(self.plan.read_text() + "- Repository: example/app\n", encoding="utf-8")
        self.run_orch("pause", "--plan", "sample", "--ref", "#99", "--reason", "Await approval")
        out = self.run_orch("resume", "--plan", "sample", "--ref", "other/repo#99", want=1)
        self.assertIn("error:", out)
        self.assertIn("other/repo#99", out)
        self.assertIn("example/app#99", out.splitlines()[-1])
        self.assertIn("action: hold ref sample/example/app#99 until the owner resumes it",
                      self.run_orch("dispatch-check", "--ref", "example/app#99", "--expected", "pool:model@high"))
        out = self.run_orch("dispatch-check", "--ref", "other/repo#99", "--expected", "pool:model@high")
        self.assertNotIn("until the owner resumes it", out)
        self.run_orch("resume", "--plan", "sample", "--ref", "example/app#99")

    def test_ambiguous_bare_resume_preserves_both_qualified_scopes(self):
        for ref in ("example/app#99", "other/repo#99"):
            self.run_orch("pause", "--plan", "sample", "--ref", ref, "--reason", "Await approval")
        out = self.run_orch("resume", "--plan", "sample", "--ref", "#99", want=1)
        for ref in ("example/app#99", "other/repo#99"):
            self.assertIn(ref, out.splitlines()[-1])
            self.assertIn("hold ref sample/" + ref, self.run_orch("board"))

    def test_unrelated_bad_plans_are_reported_without_blocking_selection_or_board(self):
        (self.plans / "00-directory.md").mkdir()
        (self.plans / "01-invalid-utf8.md").write_bytes(b"\xff")
        (self.plans / "02-broken.md").write_text("## Current state\n<!-- orch:paused { -->\n", encoding="utf-8")
        self.run_orch("pause", "--plan", "sample", "--ref", "api", "--reason", "Await approval")
        out = self.run_orch("select", "--ref", "api", "--available", "pool:model")
        for path in ("00-directory.md", "01-invalid-utf8.md", "02-broken.md"):
            self.assertIn(path, out)
        self.assertTrue(out.endswith("action: hold ref sample/api until the owner resumes it\n"), out)
        page = json.loads(self.run_orch("board", "--json"))
        board = page["data"]
        self.assertEqual(board["unreadable"], ["00-directory", "01-invalid-utf8", "02-broken"])
        self.assertEqual([plan["plan"] for plan in board["plans"]], ["sample"])
        self.assertIn("hold ref sample/api", page["decision"]["next"])
        self.assertIn("02-broken.md", self.run_orch("board"))
        snapshot = self.root / "batch.json"
        snapshot.write_text('{"threads": []}', encoding="utf-8")
        out = self.run_orch("tick", "--snapshot", snapshot)
        self.assertIn("02-broken.md", out)
        self.assertTrue(out.endswith("action: hold ref sample/api until the owner resumes it\n"), out)
        out = self.run_orch("select", "--ref", "web", "--complexity", "standard", "--risk", "low",
                            "--available", "claude:claude-opus-5-5")
        self.assertIn("02-broken.md", out)
        self.assertIn("action: dispatch ", out)
        out = self.run_orch("select", "--plan", "02-broken", "--ref", "api", "--available", "pool:model", want=1)
        self.assertIn("02-broken.md", out)

    def test_deleted_item_pause_can_be_resumed_by_id(self):
        item = json.loads(self.run_orch("item", "sample", "api", "--new", "--json"))["data"]["id"]
        self.run_orch("pause", "--plan", "sample", "--item", item, "--reason", "Await approval")
        text = self.plan.read_text()
        self.plan.write_text("".join(line for line in text.splitlines(keepends=True)
                                     if not line.startswith(f"| {item} |")), encoding="utf-8")
        out = self.run_orch("resume", "--plan", "sample", "--item", item)
        self.assertIn(f"resumed: item {item}", out)
        self.assertNotIn("until the owner resumes it", self.run_orch("board"))
