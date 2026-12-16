"""CLI advisories for protocol steps missing from the ledger."""

import json
import unittest

from tests._isolation import isolate_module
from tests._output_contract import ORCH_FINAL, Case, assert_contract
from tests._plan_items_fixture import PlanItemsFixture
from tools import behaviour

setUpModule = isolate_module


class ProtocolAdvisories(PlanItemsFixture, unittest.TestCase):
    def seed(self, *rows):
        with (self.root / "ledger.jsonl").open("a", encoding="utf-8") as ledger:
            for row in rows:
                ledger.write(json.dumps({"repo": "app", **row}) + "\n")

    def assert_advisory_contract(self, args, expected, *, want=0):
        case = Case(args, 3, ORCH_FINAL, rc=want, shows=(expected,))
        output = self.run_orch(*args, want=want)
        full = self.run_orch(*args, "--full", want=want)
        assert_contract(self, case, want, output.splitlines(), want, full.splitlines())
        return output

    def test_blocked_item_advises_without_refusing_or_writing_friction(self):
        self.plan.write_text("## Current state\n- Owner thread: plan-owner\n")
        task = json.loads(self.run_orch("item", "sample", "Task", "--new", "--json"))["data"]["id"]
        output = self.assert_advisory_contract(("item", "sample", "Task", "--state", "blocked"), f"advisory: item {task}")
        self.assertIn(f"run: orch.py log --event friction --ref {task}", output)
        self.assertIn("| blocked |", self.plan.read_text())
        self.assertFalse((self.root / "ledger.jsonl").exists())
        page = json.loads(self.run_orch("item", "sample", task, "--state", "blocked", "--json"))
        row = page["data"]
        self.assertIn("run: orch.py log", row["advisory"])
        self.assertEqual(page["decision"]["next"], output.splitlines()[-1].removeprefix("action: "))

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
        self.assertEqual(sum("orch.py escalate" in note for note in board["warnings"]), 1)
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

    def test_review_overrun_and_decision_are_visible_without_an_active_worker(self):
        snapshot = self.plans / "sample.threads.json"
        snapshot.write_text(json.dumps({"repo": "app", "threads": [
            {"id": "lead", "ref": "other", "role": "orchestrator", "state": "idle"},
        ]}))
        self.seed(*(dict(event="review-round", ref="PR-42", run_id=run, result="clean")
                    for run in ("", "review-1", "review-2", "review-3")),
                  dict(event="review-cap", ref="PR-42", decision="close-and-redesign"))
        notes = json.loads(self.run_orch("board", "--json"))["warnings"]
        tick = self.run_orch("tick", snapshot)
        for output in ("\n".join(notes), tick):
            self.assertIn("PR-42: 4 review rounds exceed cap 3", output)
            self.assertIn("PR-42: review cap close-and-redesign", output)
        self.assertNotIn("orch.py escalate", tick)

    def test_tick_counts_one_overrun_for_ledger_and_snapshot_spellings(self):
        snapshot = self.plans / "sample.threads.json"
        snapshot.write_text(json.dumps({"repo": "app", "threads": [
            {"id": "lead", "ref": "pr-42", "role": "orchestrator", "state": "idle", "review_rounds": 5},
        ]}))
        self.seed(*(dict(event="review-round", ref="PR-42", run_id=f"r-{n}", result="clean") for n in range(4)))
        out = self.run_orch("tick", snapshot)
        self.assertEqual(out.count("review rounds exceed cap"), 1, out)

    def test_block_window_survives_item_edits_and_resets_on_reopen(self):
        self.plan.write_text("## Current state\n- Repo: example/app\n"
                             "| ID | Item | State | Needs owner | PR / issue | Updated |\n"
                             "|---|---|---|---|---|---|\n"
                             "| task | Task | pending | no | #42, #43 | 2026-11-20T19:00:00Z |\n")
        self.seed(dict(event="failure", ref="PR-43", ts="2026-11-20T20:00:00Z"))
        self.run_orch("item", "sample", "task", "--note", "Unrelated edit", now="2026-11-20T20:30:00Z")
        self.assertNotIn("friction logged", self.run_orch("item", "sample", "task", "--state", "blocked"))
        self.run_orch("item", "sample", "task", "--note", "Waiting", now="2026-11-20T21:01:00Z")
        self.assertNotIn("friction logged", self.run_orch("item", "sample", "task", "--needs-owner", "Proceed?",
                                                   now="2026-11-20T21:02:00Z"))
        self.run_orch("item", "sample", "task", "--state", "pending", "--no-needs-owner", now="2026-11-20T22:00:00Z")
        self.seed(dict(event="friction", ref="PR-42", ts="2026-11-20T22:00:30Z"))
        self.run_orch("item", "sample", "task", "--note", "Edited after new friction", now="2026-11-20T22:01:00Z")
        output = self.run_orch("item", "sample", "task", "--state", "blocked", now="2026-11-20T22:02:00Z")
        self.assertNotIn("friction logged", output)
        self.run_orch("item", "sample", "task", "--state", "pending", now="2026-11-20T22:03:00Z")
        output = self.run_orch("item", "sample", "task", "--state", "blocked", now="2026-11-20T22:04:00Z")
        self.assertNotIn("Block window", self.plan.read_text())
        self.assertIn("advisory: item task", output)

    def test_block_warning_can_be_disabled(self):
        self.assets.write_text("preferences:\n  plans:\n    warn_blocked_without_friction: false\n")
        row = json.loads(self.run_orch("item", "sample", "Task", "--new",
                                       "--needs-owner", "Proceed?", "--json"))["data"]
        self.assertNotIn("advisory", row)
        self.assertNotIn("Block window", self.plan.read_text())
        self.assertIn("yes: Proceed?", self.plan.read_text())

    def test_non_ranged_commands_without_remote_head(self):
        checkout = self.root / "checkout"
        checkout.mkdir()
        env = behaviour.fixture_env(self.root)
        behaviour.fixture_checkout(checkout, env)
        behaviour.fixture_git(checkout, env, "remote", "add", "origin", str(self.root / "absent.git"))
        for command, options, status, expected in (
            ("select", ("--complexity", "hard", "--risk", "medium", "--available", "pool-a:gpt-6.2-sol"), 0, "dispatch"),
            ("dispatch-check", ("--expected", "pool-a:gpt-6.2-sol@high", "--provider", "pool-b",
                                "--model", "gpt-6.2-sol", "--effort", "high"), 3, "action:"),
            ("review-round", ("--run-id", "note", "--result", "clean"), 0, "review complete"),
        ):
            with self.subTest(command=command):
                output = self.run_orch(command, "--ref", "item-a", *options, cwd=checkout, want=status)
                self.assertIn(expected, output)
                self.assertNotIn("cannot verify target policy", output)

    def test_land_check_uses_ledger_context_and_stops_after_escalation(self):
        self.assets.write_text("preferences:\n  escalation:\n    findings: 2\n")
        ref = "PR-42"
        repo = "agent-orchestration"
        checkout = self.root / repo
        checkout.mkdir()
        env = behaviour.fixture_env(self.root)
        base, _ = behaviour.fixture_checkout(checkout, env)
        behaviour.fixture_target(checkout, env, base)
        self.seed(dict(event="select", repo=repo, ref=ref, effective="codex:gpt-6-2-sol@medium",
                       complexity="standard", risk="high"),
                  dict(event="review-round", repo=repo, ref=ref, run_id="review-1", result="findings",
                       implementer="gpt-6-2-sol", finding_classes={"security": 2}))
        args = ("land-check", "--repo-name", repo, "--ref", ref, "--risk", "low",
                "--available", "codex:gpt-6-2-sol", "--repo-dir", checkout.name, "--base", "HEAD",
                "--ledger", "ledger.jsonl")
        output = self.assert_advisory_contract(args, "advisory: review-1 for PR-42; run: orch.py escalate", want=3)
        self.assertIn("--findings 2 --complexity standard --risk high --available codex:gpt-6-2-sol", output)
        rows = list(map(json.loads, (self.root / "ledger.jsonl").read_text().splitlines()))
        gate = next(row for row in rows if row["event"] == "gate")
        expected = [] if gate["reason"] == "review-findings" else [f"hold:land-check:{gate['reason']}"]
        self.assertEqual([row["signature"] for row in rows if row["event"] == "friction"], expected)
        self.seed(dict(event="escalate", repo=repo, ref=ref, role="reviewer"))
        self.assertIn("orch.py escalate", self.run_orch(*args, want=3))
        self.seed(dict(event="escalate", repo=repo, ref=ref, role="implementer"))
        self.assertNotIn("orch.py escalate", self.run_orch(*args, want=3))

    def test_tick_escalation_advisory_does_not_interrupt_quiet_supervision(self):
        snapshot = self.plans / "sample.threads.json"
        snapshot.write_text(json.dumps({"repo": "app", "threads": [
            {"id": "worker", "ref": "PR-42", "role": "implementer", "state": "running"},
        ]}))
        self.plan.unlink()
        review = dict(event="review-round", ref="PR-42", run_id="findings-1", result="findings",
                      implementer="gpt-6-2-sol", finding_classes={"security": 3})
        self.assertEqual(self.run_orch("tick", snapshot).splitlines()[-1], "action: none")
        self.seed(review)
        output = self.run_orch("tick", snapshot, now="2026-11-20T21:30:00Z")
        self.assertIn("advisory: findings-1", output)
        self.assertEqual(output.splitlines()[-1], "action: none")
        state = json.loads(snapshot.with_name("sample.tick.json").read_text())
        self.assertEqual(state["quiet"], 2)
        self.assertEqual(state["active"], [])
