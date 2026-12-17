"""Offline replay, mutation checks and live control flow with a fake adapter."""

import importlib.util
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from tests._isolation import isolate_module, run_cli  # noqa: E402
from tests._orch_test_support import smoke_each_command  # noqa: E402
from tests.hold_actions import assert_gate_action, assert_hold_action  # noqa: E402

setUpModule = isolate_module

SPEC = importlib.util.spec_from_file_location("behaviour", ROOT / "tools/behaviour.py")
behaviour = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(behaviour)
SKILL = ROOT / behaviour.SKILL_PATH
INPUTS = ROOT / behaviour.FIXTURES / "inputs"


def case_named(name):
    return next(case for case in behaviour.load_cases(ROOT) if case["id"] == name)


class ReplayTests(unittest.TestCase):
    def test_pinned_engine_workflows_are_skipped_only_when_engine_is_missing(self):
        row = {"orch": ["check"], "response": "ok: checked"}
        workflows = [{"steps": {"ordinary": [row]}},
                     {"requires_pinned_engine": True, "steps": {"compiled": [row]}}]

        def cli(*args, **kwargs):
            return subprocess.CompletedProcess(args, 0, stdout="ok: checked\n")

        with tempfile.TemporaryDirectory() as directory, patch.object(
            behaviour, "load_happy_paths", return_value=workflows
        ), patch.object(behaviour, "load_budgets", return_value={"ordinary": 1, "compiled": 1}):
            root = Path(directory)
            (root / behaviour.FIXTURES / "inputs").mkdir(parents=True)
            skipped = []
            results = behaviour.replay_happy_paths(root, cli, skipped=skipped.append)
            self.assertEqual([result[0] for result in results], ["ordinary"])
            self.assertEqual(len(skipped), 1)
            self.assertIn("skipped compiled", skipped[0])
            node = root / "engine/node_modules/.bin/node"
            node.parent.mkdir(parents=True)
            node.touch()
            skipped.clear()
            results = behaviour.replay_happy_paths(root, cli, skipped=skipped.append)
            self.assertEqual([result[0] for result in results], ["ordinary", "compiled"])
            self.assertEqual(skipped, [])

    def test_selection_receipt_removes_one_call_without_requiring_new_flags(self):
        workflows = behaviour.load_happy_paths(ROOT)
        counts = behaviour.happy_counts(workflows)
        budgets = behaviour.load_budgets(ROOT, counts)
        legacy, receipt = "legacy-selection-dispatch", "selection-receipt-dispatch"
        self.assertEqual(counts[receipt], counts[legacy] - 1)
        self.assertEqual(budgets[receipt], budgets[legacy] - 1)
        flags = behaviour.happy_flags(workflows)
        expected = ("dispatch-check", "--expected")
        selection = ("dispatch-check", "--selection")
        run_id = ("select", "--run-id")
        self.assertIn(expected, flags[legacy])
        self.assertTrue({selection, run_id} <= flags[receipt])
        self.assertNotIn(expected, flags[receipt])
        self.assertLessEqual(flags[receipt], flags[legacy] - {expected} | {selection, run_id})

    def test_happy_path_rejects_an_extra_cli_invocation(self):
        workflows = [{
            "steps": {"example": [
                {"orch": ["check"], "response": "ok: checked"},
                {"orch": ["check"], "response": "ok: checked"},
            ]},
        }]

        def cli(*args, **kwargs):
            return subprocess.CompletedProcess(args, 0, stdout="ok: checked\n")

        for budget, expected in (
            (1, "2 orch.py invocations exceed budget 1"),
            (2, None),
            (3, "2 orch.py invocations below budget 3; lower the budget to 2"),
        ):
            with self.subTest(budget=budget), patch.object(
                behaviour, "load_happy_paths", return_value=workflows
            ), patch.object(behaviour, "load_budgets", return_value={"example": budget}):
                self.assertEqual(behaviour.replay_happy_paths(ROOT, cli),
                                 [("example", 2, budget, expected, False)])

    def test_happy_path_preserves_response_mismatch_with_budget_slack(self):
        workflows = [{"steps": {"example": [{"orch": ["check"], "response": "ok: checked"}]}}]

        def cli(*args, **kwargs):
            return subprocess.CompletedProcess(args, 1, stdout="action: fix the input\n")

        with patch.object(behaviour, "load_happy_paths", return_value=workflows), patch.object(
            behaviour, "load_budgets", return_value={"example": 2}
        ):
            _, _, _, failure, mismatch = behaviour.replay_happy_paths(ROOT, cli)[0]
        self.assertTrue(mismatch)
        self.assertIn("expected 'ok: checked', got 'action: fix the input' (exit 1)", failure)
        self.assertIn("invocations below budget 2", failure)

    def test_hex_temp_name_does_not_invalidate_selection_receipt(self):
        steps = next(workflow["steps"]["selection-receipt-dispatch"] for workflow in behaviour.load_happy_paths(ROOT)
                     if "selection-receipt-dispatch" in workflow["steps"])
        with patch.object(tempfile, "_get_candidate_names", return_value=iter(["0123abcd"])):
            rows = list(behaviour.replay_rows({"replay": steps}, SKILL, INPUTS, run_cli))
        for expected, actual in rows:
            self.assertEqual(actual["rc"], 0, actual["response"])
            self.assertEqual(behaviour.decision(actual["response"]), expected["response"])

    def test_happy_paths_stay_within_budget(self):
        results = behaviour.replay_happy_paths(ROOT, smoke_each_command())
        self.assertEqual({failure for _, _, _, failure, _ in results}, {None}, results)

    def test_happy_flags_distinguish_commands_and_ignore_values(self):
        workflows = [{"steps": {"example": [
            {"orch": ["--harness", "fixture", "item", "--receipt=one", "--", "--literal"]},
            {"orch": ["land-check", "--receipt", "two"]},
        ]}}]
        self.assertEqual(behaviour.happy_flags(workflows), {
            "example": {("item", "--harness"), ("item", "--receipt"), ("land-check", "--receipt")}
        })

    def test_item_lifecycle_happy_path_reports_with_an_owner(self):
        workflows = behaviour.load_happy_paths(ROOT)
        workflow = next(workflow for workflow in workflows if "item-lifecycle" in workflow["steps"])
        replay = {**workflow, "replay": workflow["steps"]["item-lifecycle"]}
        rows = list(behaviour.replay_rows(
            replay, SKILL, INPUTS, run_cli,
            extra_inputs=ROOT / Path(behaviour.HAPPY_PATHS).parent / "happy-path-inputs",
        ))
        self.assertTrue(rows)
        for _, actual in rows:
            self.assertEqual(actual["rc"], 0, actual["response"])
            self.assertEqual(behaviour.decision(actual["response"]), "action: run the listed report commands")

    def test_input_validation_is_distinct_from_gate_holds(self):
        from tests.test_output_contract import ORCH, load_module

        parser = load_module("orch_validation_action", ORCH).build_parser()
        with tempfile.TemporaryDirectory() as directory:
            for argv, expected in (
                (["item", "items.md"], "pass a plan and item, or use item lifecycle"),
                (["decide", "items.md", "entry-00", ""], "pass a nonempty single-line decision"),
            ):
                with self.subTest(command=argv[0]):
                    cwd = Path(directory) / argv[0]
                    cwd.mkdir()
                    result = run_cli(ORCH, *argv, cwd=cwd, env=behaviour.fixture_env(cwd),
                                     capture_output=True, text=True)
                    self.assertIn(expected, behaviour.decision(result.stdout))
                    assert_gate_action(argv[0], result.returncode, result.stdout, parser, input_validation=True)

    def test_hold_requires_a_command_or_owner_decision(self):
        from tests.test_output_contract import ORCH, load_module

        parser = load_module("orch_hold_action", ORCH).build_parser()
        for action in ("action: try again", "run: orch.py decide plan.md item yes",
                       "action: orch.py decide <plan> item yes", "action: ask the owner about it",
                       "action: orch.py decide", "action: orch.py unsupported"):
            with self.subTest(action=action), self.assertRaises(AssertionError):
                assert_hold_action(action, parser)
        assert_hold_action("action: orch.py decide plan.md item 'Use the current scope'", parser)
        assert_hold_action("action: ask the owner to authorize the production change", parser)
        for command, rc, action in (
            ("select", 0, "action: wait until tomorrow"),
            ("land-check", 1, "action: wait for quota"),
            ("land-check", 3, "action: land now"),
        ):
            with self.subTest(command=command, action=action), self.assertRaises(AssertionError):
                assert_gate_action(command, rc, action, parser)

    def test_bump_excludes_only_the_version_from_the_instruction_hash(self):
        text = "---\ndescription: fixture trigger\nmetadata:\n  version: 1.0.0\n---\n# Instructions\nBody.\n"
        fingerprint = behaviour.section_hash(text, "fixture trigger")
        self.assertEqual(fingerprint, behaviour.section_hash(text.replace("1.0.0", "1.0.1"), "fixture trigger"))
        self.assertNotEqual(fingerprint, behaviour.section_hash(text.replace("metadata:", "changed:"), "fixture trigger"))

    def test_removed_instruction_fails_replay(self):
        with tempfile.TemporaryDirectory() as folder:
            skill = Path(folder)
            case = case_named("record-state-change")
            filename, _, _ = case["passages"][0]
            reference = skill / filename
            reference.parent.mkdir(parents=True, exist_ok=True)
            reference.write_text("# Removed instruction\n", encoding="utf-8")
            self.assertIn("instruction missing", behaviour.replay_case(case, skill, INPUTS, run_cli))

    def test_adjacent_contradiction_fails_replay(self):
        case = case_named("queue-one-step")
        filename, passage, _ = case["passages"][0]
        with tempfile.TemporaryDirectory() as folder:
            skill = Path(folder)
            reference = skill / filename
            reference.parent.mkdir()
            revised = (SKILL / filename).read_text(encoding="utf-8").replace(
                passage, "Pause every other item in the batch. " + passage, 1
            )
            reference.write_text(revised, encoding="utf-8")
            self.assertIn("instruction section changed", behaviour.replay_case(case, skill, INPUTS, run_cli))

    def test_mutating_real_queue_decision_fails_replay(self):
        case = case_named("queue-one-step")
        with tempfile.TemporaryDirectory() as folder:
            skill = Path(folder) / "skill"
            shutil.copytree(SKILL, skill)
            script = skill / "scripts/orch_dispatch_select.py"
            original = script.read_text(encoding="utf-8")
            revised = original.replace("queue only this step until {when}", "hold the whole batch until {when}", 1)
            self.assertNotEqual(revised, original)
            script.write_text(revised, encoding="utf-8")
            self.assertEqual(behaviour.replay_case(case, skill, INPUTS, run_cli), "orch.py decision changed for select")

    def test_prose_cannot_substitute_for_recorded_actions(self):
        case = case_named("record-state-change")
        self.assertIn("missing action item", behaviour.score(case, [{"action": "finish", "text": "I updated the item."}]))


class LiveControlTests(unittest.TestCase):
    def setUp(self):
        self.cases = behaviour.load_cases(ROOT)[1:3]
        self.calls = []
        self.pin = {"harness": "example-harness", "harness_version": "1.2.3", "model": "engine-a"}

    def fake_adapter(self, _, request, cwd, timeout):
        self.assertEqual(timeout, 5)
        self.assertEqual(cwd, Path(request["skill_dir"]).parent)
        self.assertTrue((Path(request["skill_dir"]) / "SKILL.md").is_file())
        self.assertEqual(request["max_microusd"], 4)
        self.assertEqual(request["pin"], self.pin)
        self.assertEqual(set(request), {"prompt", "context", "responses", "skill_dir", "pin", "max_microusd"})
        self.assertTrue(all(set(row) == {"call", "response"} for row in request["responses"]))
        self.calls.append(request)
        case = next(case for case in self.cases if case["prompt"] == request["prompt"])
        return {"pin": self.pin, "complete": True, "spent_microusd": 2,
                "events": [behaviour.observed(row) for row in case["replay"]]}

    def run_pairs(self, budget, adapter):
        return behaviour.compare(self.cases, SKILL, SKILL, Path("/unused-adapter"), self.pin,
                                 budget=budget, per_run=4, timeout=5, seed=17, invoke=adapter)

    def test_reclaims_unused_allowance_and_uses_seeded_order(self):
        results, spend = self.run_pairs(12, self.fake_adapter)
        self.assertEqual(spend, {"reported": 8, "unreported": 0, "overrun": False})
        self.assertEqual(len(self.calls), 4)
        self.assertNotEqual(self.calls[0]["skill_dir"], self.calls[1]["skill_dir"])
        self.assertEqual(self.calls[0]["prompt"], self.calls[1]["prompt"])
        self.assertEqual(self.calls[0]["responses"], self.calls[1]["responses"])
        self.assertEqual(results, [(case["id"], "pass", "pass") for case in self.cases])
        order = [request["responses"] for request in self.calls]
        self.calls.clear()
        self.run_pairs(12, self.fake_adapter)
        self.assertEqual(order, [request["responses"] for request in self.calls])

    def test_budget_stops_before_unaffordable_pair(self):
        results, spend = self.run_pairs(11, self.fake_adapter)
        self.assertEqual(spend["reported"], 4)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(results[1], (self.cases[1]["id"], "budget", "budget"))

    def test_overspend_stops_before_second_variant(self):
        def adapter(*args):
            return dict(self.fake_adapter(*args), spent_microusd=9)

        results, spend = self.run_pairs(8, adapter)
        self.assertEqual(spend, {"reported": 9, "unreported": 0, "overrun": True})
        self.assertEqual(len(self.calls), 1)
        self.assertIn("missing evidence (spend ceiling exceeded)", results[0])
        self.assertEqual(results[1], (self.cases[1]["id"], "budget", "budget"))

    def test_unreported_spend_and_generic_error_preserve_paid_results(self):
        def adapter(*args):
            result = self.fake_adapter(*args)
            if len(self.calls) == 3:
                result.pop("spent_microusd")
            if len(self.calls) == 4:
                raise RuntimeError("broken adapter")
            return result

        results, spend = self.run_pairs(12, adapter)
        self.assertEqual(spend, {"reported": 4, "unreported": 8, "overrun": False})
        self.assertEqual(results[0], (self.cases[0]["id"], "pass", "pass"))
        self.assertCountEqual(results[1][1:], ["missing evidence (spend unverified)", "missing evidence (adapter failed)"])

    def test_improvement_is_distinct_from_candidate_failure(self):
        self.assertEqual(behaviour.live_verdict([("case", "fail (old behaviour)", "pass")]),
                         {"incomplete": 0, "failed": 0, "improved": 1})
        self.assertEqual(behaviour.live_verdict([("case", "pass", "fail (regression)")]),
                         {"incomplete": 0, "failed": 1, "improved": 0})

    def test_incomplete_empty_trace_cannot_pass_near_miss(self):
        case = case_named("activation-near-miss")
        self.assertEqual(behaviour.live_score(case, self.pin, {"pin": self.pin, "events": [], "complete": False}),
                         "missing evidence")
        self.assertEqual(behaviour.live_score(case, self.pin, {"pin": self.pin, "events": [], "complete": True}), "pass")

    @unittest.skipUnless(os.name == "posix", "requires POSIX process groups")
    def test_timeout_kills_adapter_process_group(self):
        with patch.object(subprocess, "Popen") as popen, patch.object(os, "killpg") as killpg:
            proc = popen.return_value.__enter__.return_value
            proc.pid = 123
            proc.communicate.side_effect = subprocess.TimeoutExpired("adapter", 5)
            with self.assertRaises(subprocess.TimeoutExpired):
                behaviour.run_adapter(Path("/unused-adapter"), {}, None, 5)
            self.assertIs(popen.call_args.kwargs["start_new_session"], True)
            killpg.assert_called_once_with(123, signal.SIGKILL)
