"""Contracts for pairwise gate generation, reduction and replayable assertions."""

from itertools import combinations, product
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from tests._isolation import isolate_module, run_cli
from tools import gate_diff, gate_fuzz

ROOT = Path(__file__).resolve().parents[1]
setUpModule = isolate_module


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
            names, dimensions, unknown = gate_fuzz.dimensions(ROOT, "base", {scripts / "orch_selection_receipts.py"})
        self.assertEqual(names, ["orch_scope", "orch_selection_receipts"])
        self.assertEqual(dimensions, {gate_fuzz.REF, gate_fuzz.RUN, gate_fuzz.ORDER})
        self.assertEqual(unknown, [])

    def test_every_orch_module_is_classified(self):
        present = {path.stem for path in (ROOT / gate_diff.SKILL / "scripts").glob("orch*.py")}
        self.assertEqual(present, gate_fuzz.MODULES.keys() | gate_fuzz.EXEMPT)
        self.assertFalse(gate_fuzz.MODULES.keys() & gate_fuzz.EXEMPT)
        self.assertLessEqual(gate_fuzz.EXTRA_SEEDS.keys(), gate_fuzz.MODULES.keys())

    def test_unknown_module_warns_and_runs_all_dimensions(self):
        scripts = gate_diff.SKILL / "scripts"
        lines, diagnostics = [], []
        trees = (ROOT / "base", ROOT / "branch", "base", "head", {scripts / "orch_unclassified.py"})
        with (patch.object(gate_diff, "stage_trees", return_value=trees),
              patch.object(gate_diff, "git", return_value=b""),
              patch.object(gate_fuzz, "first_divergence", return_value=None) as probe):
            self.assertEqual(gate_fuzz.run(ROOT, "HEAD", out=lines.append, diagnostics=diagnostics.append), 0)
        self.assertIn("dimensions order, phase, ref, run", lines[0])
        self.assertIn("seeds alias-switch, capped-rebase-resolution, empty-delta-blocking-resolution", lines[0])
        self.assertIn("action: add orch_unclassified to MODULES or EXEMPT in tools/gate_fuzz.py", diagnostics[0])
        self.assertGreater(probe.call_count, 1)

    def test_decision_preferred_across_variants_and_prefixes(self):
        def replay(_root, tree, story):
            if tree.name == "base":
                return [{"rc": 0, "action": "ok", "text": "before"}, {"rc": 3, "action": "hold"}]
            return [{"rc": 0, "action": "ok", "text": "after"},
                    {"rc": 0, "action": "go"} if story.get("decision") else {"rc": 3, "action": "hold"}]

        events = [{"event": "scope"}, {"event": "land-check"}]
        cases = [("field", {}, {"events": events}), ("decision", {}, {"events": events, "decision": True})]
        trees = (ROOT / "base", ROOT / "branch", "base", "head", set())
        with (patch.object(gate_diff, "stage_trees", return_value=trees),
              patch.object(gate_diff, "git", return_value=b""),
              patch.object(gate_diff, "replay_story", side_effect=replay),
              patch.object(gate_fuzz, "variants", return_value=cases),
              patch.object(gate_fuzz, "shrink", side_effect=lambda story, result, _: (story, result))):
            _, _, _, _, failure = gate_fuzz.evaluate_variants(ROOT, "HEAD", ROOT, self.fail)
        self.assertEqual(failure[0], "decision")
        self.assertEqual((failure[-1].index, failure[-1].field, failure[-1].values), (1, "rc", (3, 0)))

    def test_shrink_preserves_non_decision_values(self):
        story = {"events": [{"event": "scope"}, {"event": "land-check"}]}
        original = gate_fuzz.Divergence(1, "text", [{}, {"text": "before"}], [{}, {"text": "after"}])
        different = gate_fuzz.Divergence(0, "text", [{"text": "before"}], [{"text": "other"}])
        reduced, result = gate_fuzz.shrink(story, original, lambda _: different)
        self.assertEqual(reduced, story)
        self.assertEqual(result, original)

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


class GateFuzzIntegration(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.env = gate_diff.behaviour.fixture_env(self.root)
        shutil.copytree(ROOT / gate_diff.SKILL, self.root / gate_diff.SKILL, ignore=shutil.ignore_patterns("__pycache__"))
        inputs = Path(gate_diff.behaviour.FIXTURES) / "inputs"
        shutil.copytree(ROOT / inputs, self.root / inputs)
        shutil.copytree(ROOT / gate_diff.STORIES, self.root / gate_diff.STORIES)
        self.git("init", "-q", "--template=")
        self.rule = self.root / gate_diff.SKILL / "scripts/orch_review_cap.py"
        self.original = self.rule.read_text()

    def git(self, *args):
        return gate_diff.behaviour.fixture_git(self.root, self.env, *args)

    def commit_baseline(self):
        self.git("add", str(gate_diff.SKILL))
        self.git("commit", "-qm", "baseline")

    def run_counterexample(self):
        lines, diagnostics = [], []
        with patch.object(gate_diff.behaviour, "call_orch", run_cli):
            code = gate_fuzz.run(self.root, "HEAD", out=lines.append, diagnostics=diagnostics.append)
        self.assertEqual(code, 1, diagnostics)
        return json.loads(lines[0]), diagnostics

    def test_alias_crash_on_base_produces_a_counterexample(self):
        signature = "def cap_ref_key(core, ref):\n"
        self.assertEqual(self.original.count(signature), 1)
        self.rule.write_text(self.original.replace(signature, signature +
            '    if ref and ref.startswith("github.com/"):\n        raise RuntimeError("alias ref crash")\n'))
        self.commit_baseline()
        self.rule.write_text(self.original)
        story, diagnostics = self.run_counterexample()
        self.assertIn("changed replay_error", diagnostics[-1])
        self.assertIn("alias ref crash", diagnostics[-1])
        self.assertEqual(story["events"][-1]["expect"]["replay_error"], gate_diff.MISSING)
        self.assertIn("action", story["events"][-1]["expect"])

    def test_missing_bound_run_check_is_found_and_shrunk(self):
        self.commit_baseline()
        guard = ' or decision.get("worker_run") != row["run_id"]'
        self.assertEqual(self.original.count(guard), 1)
        self.rule.write_text(self.original.replace(guard, ""))
        story, diagnostics = self.run_counterexample()
        self.assertIn("8 -> 3 events", diagnostics[-1])
        self.assertIn("changed rc: 1 -> 0", diagnostics[-1])
        committed = ROOT / gate_diff.STORIES / "interposed-reviewer-report.json"
        self.assertEqual(story, json.loads(committed.read_text()))
