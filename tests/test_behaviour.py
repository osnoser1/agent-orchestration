"""Offline coverage for the replay checker and the live runner's control flow."""

import importlib.util
from pathlib import Path
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("behaviour", ROOT / "tools/behaviour.py")
behaviour = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(behaviour)


class ReplayTests(unittest.TestCase):
    def test_replay_accepts_expected_actions_and_rejects_regressions(self):
        results = behaviour.replay(ROOT)
        self.assertTrue(results)
        self.assertEqual({status for _, status in results}, {"pass"})

    def test_removed_instruction_fails_replay(self):
        with tempfile.TemporaryDirectory() as folder:
            skill = Path(folder)
            case = next(case for case in behaviour.load_cases(ROOT) if case["id"] == "record-state-change")
            (skill / "SKILL.md").write_text("# Agent orchestration\n", encoding="utf-8")
            self.assertIn("instruction missing", behaviour.replay_case(case, skill))

    def test_changed_queue_decision_fails_replay(self):
        case = next(case for case in behaviour.load_cases(ROOT) if case["id"] == "queue-one-step")
        case["replay"][0]["response"] = "action: hold the entire batch"
        self.assertEqual(behaviour.replay_case(case, ROOT / behaviour.SKILL_PATH), "missing action select")

    def test_prose_cannot_substitute_for_recorded_actions(self):
        case = next(case for case in behaviour.load_cases(ROOT) if case["id"] == "record-state-change")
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
        self.calls.append(request)
        case = next(case for case in self.cases if case["prompt"] == request["prompt"])
        return {"pin": self.pin, "complete": True, "events": [behaviour.observed(row) for row in case["replay"]]}

    def run_pairs(self, budget, adapter):
        skill = ROOT / behaviour.SKILL_PATH
        return behaviour.compare(self.cases, skill, skill, Path("/unused-adapter"), self.pin,
                                 budget=budget, per_run=4, timeout=5, invoke=adapter)

    def test_budget_stops_before_unaffordable_pair(self):
        results, reserved = self.run_pairs(15, self.fake_adapter)
        self.assertEqual(reserved, 8)
        self.assertEqual(len(self.calls), 2)
        self.assertNotEqual(self.calls[0]["skill_dir"], self.calls[1]["skill_dir"])
        self.assertEqual(self.calls[0]["prompt"], self.calls[1]["prompt"])
        self.assertCountEqual(self.calls[0]["responses"], self.calls[1]["responses"])
        self.assertEqual(results, [(self.cases[0]["id"], "pass", "pass"),
                                   (self.cases[1]["id"], "budget", "budget")])

    def test_missing_trace_and_observed_failure_stay_distinct(self):
        def adapter(path, request, cwd, timeout):
            result = self.fake_adapter(path, request, cwd, timeout)
            if len(self.calls) % 2:
                result["pin"] = {**self.pin, "model": "different-engine"}
            else:
                result["events"] = []
            return result

        results, reserved = self.run_pairs(16, adapter)
        self.assertEqual(reserved, 16)
        self.assertTrue(all(any(status.startswith("missing evidence") for status in outcomes)
                            and any(status.startswith("fail") for status in outcomes)
                            for _, *outcomes in results))

    def test_incomplete_empty_trace_cannot_pass_near_miss(self):
        case = next(case for case in behaviour.load_cases(ROOT) if case["id"] == "activation-near-miss")
        self.assertEqual(behaviour.live_score(case, self.pin, {"pin": self.pin, "events": [], "complete": False}),
                         "missing evidence")
        self.assertEqual(behaviour.live_score(case, self.pin, {"pin": self.pin, "events": [], "complete": True}), "pass")
