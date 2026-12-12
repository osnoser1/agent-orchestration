"""Persisted owner pauses across orchestration entry points."""

import json
import unittest

from tests._isolation import isolate_module
from tests._plan_items_fixture import PlanItemsFixture


setUpModule = isolate_module


class OwnerPause(PlanItemsFixture, unittest.TestCase):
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
