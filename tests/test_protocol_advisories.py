"""CLI advisories for protocol steps missing from the ledger."""

import json
import unittest

from tests._isolation import isolate_module
from tests._plan_items_fixture import PlanItemsFixture, REPO_ROOT

setUpModule = isolate_module


class ProtocolAdvisories(PlanItemsFixture, unittest.TestCase):
    def seed(self, *rows):
        with (self.root / "ledger.jsonl").open("a", encoding="utf-8") as ledger:
            for row in rows:
                ledger.write(json.dumps({"repo": "app", **row}) + "\n")

    def test_blocked_item_advises_without_refusing_or_writing_friction(self):
        task = json.loads(self.run_orch("item", "sample", "Task", "--new", "--json"))["id"]
        output = self.run_orch("item", "sample", "Task", "--state", "blocked")
        self.assertIn(f"warning: item {task}", output)
        self.assertIn(f"action: log it: orch.py log --event friction --ref {task}", output)
        self.assertIn("| blocked |", self.plan.read_text())
        self.assertFalse((self.root / "ledger.jsonl").exists())

    def test_tick_names_skipped_steps_once_per_review_run(self):
        snapshot = self.plans / "sample.threads.json"
        snapshot.write_text(json.dumps({"repo": "app", "threads": [
            {"id": "worker", "ref": "PR-42", "role": "implementer", "state": "running"},
        ]}))
        review = dict(event="review-round", ref="PR-42", run_id="review-1", result="design-gap",
                      implementer="gpt-6-2-sol", finding_classes={"security": 3})
        self.seed(dict(event="select", ref="PR-42", effective="codex:gpt-6-2-sol@medium",
                       complexity="standard", risk="high"), review, review)
        board = json.loads(self.run_orch("board", "--json"))
        self.assertEqual(sum("orch.py escalate" in note for note in board["notes"]), 1)
        output = self.run_orch("tick", snapshot)
        self.assertEqual(output.count("orch.py escalate"), 1)
        self.assertIn("--current codex:gpt-6-2-sol@medium --cause findings --findings 3", output)
        self.assertIn("redesign review-1:", output)
        self.assertNotIn("orch.py escalate", self.run_orch("tick", snapshot))
        self.run_orch("log", "--event", "friction", "--repo", "app", "--ref", "PR-42",
                      "--run-id", "review-1", "--note", "redesign: #73")
        self.seed(dict(event="escalate", ref="PR-42", role="implementer"))
        snapshot.with_name("sample.tick.json").unlink()
        output = self.run_orch("tick", snapshot)
        self.assertNotIn("orch.py escalate", output)
        self.assertNotIn("redesign review-1:", output)

    def test_block_window_survives_item_edits_and_resets_on_reopen(self):
        self.plan.write_text("## Current state\n- Repo: example/app\n"
                             "| ID | Item | State | Needs owner | PR / issue | Updated |\n"
                             "|---|---|---|---|---|---|\n"
                             "| task | Task | pending | no | #42, #43 | 2026-11-20T19:00:00Z |\n")
        self.seed(dict(event="failure", ref="PR-43", ts="2026-11-20T20:00:00Z"))
        self.assertNotIn("warning:", self.run_orch("item", "sample", "task", "--state", "blocked"))
        self.run_orch("item", "sample", "task", "--note", "Waiting", now="2026-11-20T21:01:00Z")
        self.assertNotIn("warning:", self.run_orch("item", "sample", "task", "--needs-owner", "Proceed?",
                                                   now="2026-11-20T21:02:00Z"))
        self.run_orch("item", "sample", "task", "--state", "pending", "--no-needs-owner", now="2026-11-20T22:00:00Z")
        output = self.run_orch("item", "sample", "task", "--state", "blocked", now="2026-11-20T22:01:00Z")
        self.assertIn("warning: item task", output)

    def test_block_warning_can_be_disabled(self):
        self.assets.write_text("preferences:\n  plans:\n    warn_blocked_without_friction: false\n")
        row = json.loads(self.run_orch("item", "sample", "Task", "--new",
                                       "--needs-owner", "Proceed?", "--json"))
        self.assertNotIn("warning", row)
        self.assertIn("yes: Proceed?", self.plan.read_text())

    def test_land_check_uses_ledger_context_and_stops_after_escalation(self):
        self.assets.write_text("preferences:\n  escalation:\n    findings: 2\n")
        ref = "PR-42"
        repo = "agent-orchestration"
        self.seed(dict(event="select", repo=repo, ref=ref, effective="codex:gpt-6-2-sol@medium",
                       complexity="standard", risk="high"),
                  dict(event="review-round", repo=repo, ref=ref, run_id="review-1", result="findings",
                       implementer="gpt-6-2-sol", finding_classes={"security": 2}))
        args = ("land-check", "--repo-name", repo, "--ref", ref, "--risk", "low",
                "--available", "codex:gpt-6-2-sol", "--repo-dir", REPO_ROOT, "--base", "HEAD")
        output = self.run_orch(*args, want=3)
        self.assertIn("action: review-1 for PR-42: run orch.py escalate", output)
        self.assertIn("--findings 2 --complexity standard --risk high --available codex:gpt-6-2-sol", output)
        events = {json.loads(line)["event"] for line in (self.root / "ledger.jsonl").read_text().splitlines()}
        self.assertNotIn("friction", events)
        self.seed(dict(event="escalate", repo=repo, ref=ref, role="reviewer"))
        self.assertIn("orch.py escalate", self.run_orch(*args, want=3))
        self.seed(dict(event="escalate", repo=repo, ref=ref, role="implementer"))
        self.assertNotIn("orch.py escalate", self.run_orch(*args, want=3))
