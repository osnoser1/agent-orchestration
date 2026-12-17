"""Plan-file integrity: behaviours that keep a live plan from being corrupted."""
from contextlib import contextmanager
from datetime import datetime
from hashlib import sha256
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from tests._isolation import isolate_module, run_cli
from tests._orch_test_support import ORCH, orch

setUpModule = isolate_module

NOW = "2026-11-20T21:00:00Z"
HEADER = "# Sample plan\n\n## Current state\n\n"
FULL = ("| ID | Item | State | PR / issue | Needs owner | Note | After | Updated |\n"
        "|---|---|---|---|---|---|---|---|\n")
SHORT = "| ID | Item | State | PR / issue | Needs owner |\n|---|---|---|---|---|\n"
ROW_A = "| a | Alpha | pending | acme/app#1 | no |  |  |  |\n"
CLOSED = "<!-- orch:closed 2026-11-19T00:00:00+00:00 -->\n"


class PlanIntegrity(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.assets = self.root / "assets.yaml"
        self.plans = self.root / "plans"
        self.plans.mkdir()
        self.plan = self.plans / "sample.md"
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.install_gh('raise SystemExit("unexpected gh invocation")\n')
        self.env = {**os.environ, "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}"}

    def install_gh(self, script):
        gh = self.bin / "gh"
        gh.write_text(f"#!{sys.executable}\n{script}", encoding="utf-8")
        gh.chmod(0o755)

    def write(self, text):
        self.plan.write_bytes(text.encode())

    def text(self):
        return self.plan.read_bytes().decode()

    def cli(self, *args, now=NOW, want=0, input=None, evidence=False):
        p = run_cli(ORCH, *map(str, args), "--assets", str(self.assets), "--now", now,
                    cwd=self.root, env=self.env, capture_output=True, text=True, input=input)
        self.assertEqual(p.returncode, want, p.stdout + p.stderr)
        if evidence:
            self.assertRegex(p.stderr, r"\A(?:evidence: [^\n]+\n)?\Z")
        else:
            self.assertEqual(p.stderr, "")
        return p.stdout

    def receipts(self):
        return json.loads(Path(f"{self.plan}.dispatch.json").read_text())

    def row(self, item):
        return next(line for line in self.text().splitlines() if line.startswith(f"| {item} |"))

    def test_update_keeps_other_rows_separator_and_optional_columns(self):
        other = "|b|Beta|pending||no||| |\n"
        table = FULL.replace("|---|---|---|", "|:--|:-:|--:|")
        self.write(HEADER + table + ROW_A + other)
        self.cli("item", "sample", "a", "--state", "running")
        self.assertIn(other, self.text())
        self.assertIn(table, self.text())

    def test_appending_after_an_unterminated_last_row_keeps_both_rows(self):
        self.write(HEADER + FULL + ROW_A.rstrip("\n"))
        self.cli("item", "sample", "Beta item", "--new")
        self.assertIn(ROW_A, self.text())

    def test_ragged_row_stays_visible_to_plan_check_when_columns_are_added(self):
        self.write(HEADER + SHORT + "| a | Alpha | pending |  | no |\n| r | Ragged | pending |\n")
        self.cli("item", "sample", "a", "--state", "running")
        result = run_cli(ORCH, "plan-check", str(self.plan), cwd=self.root, env=self.env,
                         capture_output=True, text=True)
        out = result.stdout
        self.assertIn("cell count differs", out)

    def test_ragged_rows_reject_updates_and_plan_close(self):
        self.write(HEADER + SHORT + "| r | Ragged | pending |\n")
        before = self.text()
        self.cli("item", "sample", "r", "--state", "running", want=1)
        self.cli("plan", "close", "sample", "--note", "bye", want=1)
        self.assertEqual(self.text(), before)

    def test_created_table_is_separated_from_the_next_heading(self):
        self.write(HEADER + "## Log\n")
        self.cli("item", "sample", "Alpha item", "--new")
        self.assertIn("|\n\n## Log\n", self.text())

    def test_new_title_goes_to_the_what_column(self):
        self.write(HEADER + "| ID | Item | What | State | Needs owner |\n|---|---|---|---|---|\n")
        self.cli("item", "sample", "New work", "--new")
        row = next(line for line in self.text().splitlines() if "New work" in line)
        self.assertEqual(row.split("|")[3].strip(), "New work")

    def test_legacy_upgrade_fills_the_added_item_column(self):
        self.write(HEADER + "| What | State | Needs owner |\n|---|---|---|\n| Old work | pending | no |\n")
        self.cli("item", "sample", "Old work", "--state", "running")
        row = next(line for line in self.text().splitlines() if "Old work" in line)
        self.assertEqual(row.count("Old work"), 2)

    def test_update_does_not_add_columns_nobody_wrote(self):
        self.write(HEADER + FULL + ROW_A)
        self.cli("item", "sample", "a", "--state", "running")
        self.assertNotIn("Failure class", self.text())
        self.assertNotIn("Threads", self.text())

    def test_invalid_utf8_is_never_rewritten(self):
        data = (HEADER + FULL + ROW_A).encode() + b"note \xff\n"
        self.plan.write_bytes(data)
        self.cli("item", "sample", "a", "--state", "running", want=1)
        self.assertEqual(self.plan.read_bytes(), data)

    def test_close_clears_owner_questions_on_done_rows_and_retires_dispatches(self):
        self.write(HEADER + FULL + ROW_A + "| d | Done | done |  | yes: still? |  |  |  |\n")
        self.cli("item", "sample", "a", "--dispatch", "impl")
        self.cli("plan", "close", "sample", "--note", "bye", evidence=True)
        self.assertNotIn("yes: still?", self.text())
        self.assertEqual([r.get("retired") for r in self.receipts().values()], ["item closed"])

    def test_reopen_removes_every_closure_marker(self):
        self.write(HEADER + CLOSED + CLOSED + FULL + ROW_A)
        self.cli("plan", "reopen", "sample")
        self.assertNotIn("orch:closed", self.text())

    def test_closed_plan_rejects_item_updates_and_lifecycle_events(self):
        self.write(HEADER + CLOSED + FULL + ROW_A)
        before = self.text()
        self.cli("item", "sample", "a", "--state", "running", want=1)
        event = {"item": "a", "worker": "w", "harness": "t3", "run_id": "r1", "kind": "terminal", "state": "done"}
        out = self.cli("item", "lifecycle", "sample", "--event-file", "-", input=json.dumps(event))
        self.assertIn("plan closed", out)
        self.assertEqual(self.text(), before)

    def test_repeating_a_question_keeps_when_it_was_first_asked(self):
        self.write(HEADER + FULL + ROW_A)
        self.cli("item", "sample", "a", "--needs-owner", "Ship?")
        self.cli("item", "sample", "a", "--needs-owner", "Ship?", now="2026-11-21T21:00:00Z")
        self.assertIn("2026-11-20T21:00:00.000000+00:00", self.text())

    def test_recording_a_child_keeps_a_state_changed_after_the_reservation(self):
        self.write(HEADER + FULL + ROW_A)
        self.cli("item", "sample", "a", "--dispatch", "impl")
        self.cli("item", "sample", "a", "--state", "blocked")
        self.cli("item", "sample", "a", "--dispatch", "impl", "--thread", "w", "--thread-harness", "t3")
        self.assertIn("| blocked |", self.row("a"))

    def test_replayed_completion_keeps_a_newer_state(self):
        self.write(HEADER + "| ID | Item | State | Needs owner | Threads |\n|---|---|---|---|---|\n"
                   "| a | Alpha | blocked | no | w |\n")
        key = "complete-" + sha256(json.dumps(("a", "w", "r1")).encode()).hexdigest()[:32]
        record = {"item": "a", "thread": "w", "step": "r1", "state": "in progress", "target": "done"}
        Path(f"{self.plan}.dispatch.json").write_text(json.dumps({key: record}))
        self.cli("item", "sample", "a", "--thread", "w", "--complete-event", "r1", "--state", "done")
        self.assertIn("| blocked |", self.row("a"))

    def bound_worker(self):
        self.write(HEADER + FULL + ROW_A)
        self.cli("item", "sample", "a", "--dispatch", "impl")
        self.cli("item", "sample", "a", "--dispatch", "impl", "--thread", "w", "--thread-harness", "t3",
                 "--worker-run", "r1")
        return {"item": "a", "worker": "w", "harness": "t3", "run_id": "r1", "kind": "milestone",
                "event_id": "e1", "state": "review"}

    def test_milestone_cannot_reopen_a_done_item(self):
        event = self.bound_worker()
        self.cli("item", "sample", "a", "--state", "done")
        self.cli("item", "lifecycle", "sample", "--event-file", "-", input=json.dumps(event), want=1)
        self.assertIn("| done |", self.row("a"))

    def test_milestone_is_marked_applied_only_after_the_plan_write(self):
        event = self.bound_worker()
        path = self.root / "event.json"
        path.write_text(json.dumps(event))
        argv = ["orch.py", "item", "lifecycle", str(self.plan), "--event-file", str(path),
                "--assets", str(self.assets), "--now", NOW]
        with patch.object(orch, "_write_items", side_effect=OSError("disk full")), \
                patch.object(orch, "_CURRENT_HARNESS", None), patch.object(sys, "argv", argv), patch("sys.stdout"):
            self.assertEqual(orch.main(), 1)
        applied = [r.get("applied") for k, r in self.receipts().items() if k.startswith("milestone-")]
        self.assertEqual(applied, [None])

    def sync_while(self, mutation):
        self.write("Repo: demo/app\n" + HEADER + FULL + "| a | Alpha | review | #4 | no |  |  |  |\n")
        self.assets.write_text("preferences: {board: {forge_cache_ttl_seconds: 0}}\n")
        self.install_gh(
            "from pathlib import Path\nimport json\n"
            f"plan = Path({str(self.plan)!r})\ntext = plan.read_text()\nplan.write_text({mutation})\n"
            "print(json.dumps({'data': {'repository': {'r4': {'pullState': 'MERGED'}}}}))\n"
        )
        return self.cli("item", "sync", "sample", "--apply")

    def test_sync_skips_a_row_whose_state_changed_during_the_lookup(self):
        self.sync_while("text.replace('| review |', '| in progress |')")
        self.assertIn("| in progress |", self.row("a"))

    def test_sync_preserves_text_added_during_the_lookup(self):
        self.sync_while("text + '- added meanwhile\\n'")
        self.assertIn("| done |", self.row("a"))
        self.assertIn("- added meanwhile", self.text())

    def test_sync_leaves_a_plan_closed_during_the_lookup(self):
        out = self.sync_while("text.replace('## Current state\\n', '## Current state\\n<!-- orch:closed x -->\\n')")
        self.assertIn("plan closed", out)
        self.assertIn("| review |", self.row("a"))

    def assert_mutates_under_items_lock(self, *args, operation):
        lock_held = False
        lock = orch._file_lock

        @contextmanager
        def track_lock(path):
            nonlocal lock_held
            with lock(path):
                if path != f"{self.plan}.items.lock":
                    yield
                    return
                lock_held = True
                try:
                    yield
                finally:
                    lock_held = False

        def under_lock(name):
            original = getattr(orch, name)

            def check_lock(*args, **kwargs):
                self.assertTrue(lock_held, f"{name} must hold the plan's Items lock")
                return original(*args, **kwargs)

            return check_lock

        argv = ["orch.py", "item", str(self.plan), "a", *args, "--assets", str(self.assets), "--now", NOW]
        with (
            patch.object(orch, "_file_lock", track_lock),
            patch.object(orch, "_read_plan", side_effect=under_lock("_read_plan")) as read,
            patch.object(orch, operation, side_effect=under_lock(operation)) as mutate,
            patch.object(orch, "_CURRENT_HARNESS", None),
            patch.object(sys, "argv", argv),
            patch("sys.stdout"),
        ):
            self.assertEqual(orch.main(), 0)
            read.assert_called_once()
            mutate.assert_called_once()

    def test_item_update_writes_under_the_items_lock(self):
        self.write(HEADER + FULL + ROW_A)
        self.assert_mutates_under_items_lock("--state", "running", operation="_write_items")

    def test_item_dispatch_reserves_under_the_items_lock(self):
        self.write(HEADER + FULL + ROW_A)
        self.assert_mutates_under_items_lock("--dispatch", "impl", operation="_item_dispatch")

    def test_new_item_with_state_and_ref_beside_existing_rows_reports_normally(self):
        self.write(HEADER + FULL + ROW_A)
        out = self.cli("item", "sample", "Beta item", "--state", "pending", "--ref", "acme/app#2")
        self.assertIn("Beta item -> pending", out)
        self.assertIn("action: ", out)
        self.assertIn("| Beta item | pending | acme/app#2 | no |", self.text())

    def test_new_item_routes_a_decision_pending_on_the_same_ref(self):
        self.write(HEADER + FULL + ROW_A)
        (self.plans / "other.md").write_text(
            "## Current state\n- Owner thread: owner-b\n\n" + FULL + ROW_A.replace("| no |", "| yes: When? |"),
            encoding="utf-8",
        )
        out = self.cli("item", "sample", "Beta item", "--state", "pending", "--ref", "acme/app#1")
        self.assertIn("decision route: owner-b", out)


    def test_a_later_nudge_claim_keeps_earlier_claims(self):
        text = "## Current state\n- Owner thread: o\n\n" + FULL + ROW_A.replace("pending", "running")
        modified = datetime.fromisoformat("2029-12-30T00:00:00Z").timestamp()
        for name, now in (("first", "2030-01-01T00:00:00Z"), ("second", "2030-01-01T01:00:00Z")):
            path = self.plans / f"{name}.md"
            path.write_text(text)
            os.utime(path, (modified, modified))
            self.cli("board", "--nudge", now=now)
        days = json.loads((self.plans / ".board-nudges.json").read_text())["days"]
        self.assertEqual(set(days), {"first", "second"})

    def assert_redacted(self, title, secret):
        self.write(HEADER + FULL + f"| a | {title} | pending |  | no |  |  |  |\n")
        out = self.cli("item", "ready", "sample")
        self.assertIn("<redacted>", out)
        self.assertNotIn(secret, out)

    def test_ready_redacts_private_key_blocks(self):
        self.assert_redacted("key -----BEGIN RSA " + "PRIVATE KEY----- MIIEshort", "MIIEshort")

    def test_ready_redacts_url_credentials(self):
        self.assert_redacted("clone https://alice:hunter2" + "@example.invalid/x", "hunter2")

    def test_ready_redacts_long_opaque_values(self):
        value = "Zm9vYmFy" * 6
        self.assert_redacted("use " + value, value)


if __name__ == "__main__":
    unittest.main()
