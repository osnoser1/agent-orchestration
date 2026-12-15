"""Contracts for pairwise gate generation, reduction and replayable assertions."""

from itertools import combinations, product
from pathlib import Path
import unittest
from unittest.mock import patch

from tools import gate_diff, gate_fuzz

ROOT = Path(__file__).resolve().parents[1]


class GateFuzzTests(unittest.TestCase):
    def test_pairwise_covers_every_value_pair(self):
        domains = (("short", "url", "linked"), ("raw", "encoded", "reused"),
                   ("first", "late"), (1, 2))
        rows = gate_fuzz.pairwise(domains)
        self.assertLess(len(rows), len(list(product(*domains))))
        self.assertEqual(rows, gate_fuzz.pairwise(domains))
        for i, j in combinations(range(len(domains)), 2):
            self.assertEqual({(row[i], row[j]) for row in rows}, set(product(domains[i], domains[j])))

    def test_run_only_variants_preserve_the_other_inputs(self):
        cases = list(gate_fuzz.variants(ROOT, {gate_fuzz.RUN}))
        reviewer = [story for name, _, story in cases if name == gate_fuzz.REVIEW]
        self.assertEqual(len(reviewer), len(gate_fuzz.RUNS))
        for story, run in zip(reviewer, gate_fuzz.RUNS, strict=True):
            self.assertEqual(story["max_rounds"], 1)
            self.assertEqual([event["event"] for event in story["events"]],
                             ["scope", "report", "cap", "dispatch", "dispatch", "report", "follow"])
            self.assertEqual([story["events"][i]["run"] for i in (3, 5)], [run, run])
        observations = [story for name, _, story in cases if name == gate_fuzz.OBSERVE]
        self.assertEqual([story["events"][0]["observation"]["runId"] for story in observations],
                         [gate_fuzz.RAW_RUN, gate_fuzz.ENCODED_RUN])

    def test_targets_tracked_and_untracked_rule_modules(self):
        scripts = gate_diff.SKILL / "scripts"
        paths = (str(scripts / "orch_scope.py") + "\0" + str(scripts / "orch_board.py") + "\0").encode()
        with patch.object(gate_diff, "git", return_value=paths):
            names, dimensions = gate_fuzz.dimensions(ROOT, "base", {scripts / "orch_selection_receipts.py"})
        self.assertEqual(names, ["orch_scope", "orch_selection_receipts"])
        self.assertEqual(dimensions, {gate_fuzz.REF, gate_fuzz.RUN, gate_fuzz.ORDER})

    def test_reduce_keeps_trigger_and_dependency_and_emits_partial_expectations(self):
        scope = {"event": "scope"}
        bind = {"event": "dispatch", "run": "final"}
        trigger = {"event": "report", "run": "other", "result": "clean"}
        story = {"events": [scope, bind, dict(trigger, run="unrelated"), trigger, {"event": "land-check"}]}

        def compare(candidate):
            events = candidate["events"]
            if not any(event is bind for event in events):
                raise ValueError("unbound")
            index = next(i for i, event in enumerate(events) if event is trigger)
            base = [{"action": "ok"}] * index + [{"rc": 3, "action": "cap"}]
            branch = base[:index] + [{"rc": 0, "action": "ok"}]
            return gate_fuzz.Divergence(index, "rc", base, branch)

        reduced, failure = gate_fuzz.shrink(story, compare(story), compare)
        regression = gate_fuzz.as_regression(reduced, failure)
        self.assertEqual(regression["events"], [
            dict(bind, expect={"action": "ok"}),
            dict(trigger, expect={"action": "cap", "rc": 3}),
        ])

    def test_ledger_only_changes_are_compared_and_noise_is_ignored(self):
        action = "ok"
        row = {"event": "scope", "ref": "EX-7", "author": "seed", "ts": "today", "idempotency_key": "one"}
        left = gate_diff.observe(0, "action: ok", action, [row])
        right = gate_diff.observe(0, "action: ok", action, [dict(row, ts="tomorrow", idempotency_key="two")])
        self.assertEqual(left, right)
        right = gate_diff.observe(0, "action: ok", action, [dict(row, author="other")])
        with patch.object(gate_diff, "replay_story", side_effect=([left], [right])):
            result = gate_fuzz.first_divergence(ROOT, ROOT / "base", ROOT / "branch", {})
        self.assertEqual(result.field, "ledger_delta")
        self.assertEqual(result.values[0], [{"event": "scope", "ref": "EX-7", "author": "seed"}])

    def test_expected_absence_is_replayable(self):
        self.assertFalse(list(gate_diff.mismatches({"rc": gate_diff.MISSING}, {"action": "missing select"})))
        self.assertEqual(list(gate_diff.mismatches({"rc": gate_diff.MISSING}, {"rc": 0})),
                         [("rc", gate_diff.MISSING, 0)])
