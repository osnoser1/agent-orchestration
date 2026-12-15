"""Mutation control and reporting contracts for offline gate replay."""

import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from tests._isolation import isolate_module, run_cli
from tools import gate_diff as gates

setUpModule = isolate_module
ROOT = Path(__file__).resolve().parents[1]


class GateDiff(unittest.TestCase):
    def test_empty_delta_mutation(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            env = gates.behaviour.fixture_env(root)
            git = gates.behaviour.fixture_git
            git(root, env, "init", "-q", "--template=")
            shutil.copytree(ROOT / gates.SKILL, root / gates.SKILL, ignore=shutil.ignore_patterns("__pycache__"))
            inputs = Path(gates.behaviour.FIXTURES) / "inputs"
            (root / inputs).mkdir(parents=True)
            for name in ("pools.yaml", "catalog.yaml"):
                shutil.copy(ROOT / inputs / name, root / inputs)
            shutil.copytree(ROOT / inputs / "checkout", root / inputs / "checkout")
            (root / gates.STORIES).mkdir(parents=True)
            story = "empty-delta-blocking-resolution.json"
            shutil.copy(ROOT / gates.STORIES / story, root / gates.STORIES)
            git(root, env, "add", str(gates.SKILL))
            git(root, env, "commit", "-qm", "baseline")
            rule = root / gates.SKILL / "scripts/orch_review_receipts.py"
            original = rule.read_text()
            self.assertEqual(original.count("if status == 1:"), 1)
            rule.write_text(original.replace("if status == 1:", "if status in (0, 1):"))
            git(root, env, "commit", "-qam", "accept empty delta")
            lines = []
            with patch.object(gates.behaviour, "call_orch", run_cli):
                self.assertEqual(gates.run(root, "HEAD^", lines.append), 1, lines)
            delta = next(line for line in lines if line.startswith("warning:"))
            self.assertIn("empty-delta-blocking-resolution prefix 6 (report), first difference 6", delta)
            self.assertIn(rule.name, delta)
            self.assertIn("action: 'hold review' -> 'review complete'", delta)
            self.assertIn("gate-diff --base", lines[-1])

    def test_expectations_are_partial_and_branch_only(self):
        event = {"event": "report", "expect": {"rc": 0}}
        story = {"events": [event]}
        before, after = [{"rc": 1}], [{"rc": 0, "budget": "1/3"}]
        warnings, errors = gates.compare_story(Path("a.json"), story, before, after, "rule.py", "retry")
        self.assertFalse(errors)
        self.assertIn("budget", warnings[0])
        story["known_failure"] = "#123"
        warnings, errors = gates.compare_story(Path("a.json"), story, before, before, "", "retry")
        self.assertFalse(errors)
        self.assertIn("known failure #123", warnings[0])
        warnings, errors = gates.compare_story(Path("a.json"), story, before, after, "", "retry")
        self.assertFalse(errors)
        self.assertIn("drop known_failure", warnings[-1])

    def test_follow_preserves_quoted_arguments(self):
        action = "hold landing; run orch.py select --repo 'example repo'; run orch.py land-check --risk low"
        self.assertEqual(gates.action_commands(action), {
            "select": ["select", "--repo", "example repo"],
            "land-check": ["land-check", "--risk", "low"],
        })

    def test_nested_expectations_ignore_extra_fields_but_require_named_keys(self):
        actual = {"interrupt": {"stop": True, "threadId": "t"}}
        expected = {"interrupt": {"stop": True}}
        self.assertEqual(list(gates.differences(expected, actual, subset=True)), [])
        expected["interrupt"]["runId"] = "r"
        self.assertEqual(list(gates.differences(expected, actual, subset=True)), ["interrupt.runId: 'r' -> None"])

    def test_advisory_never_holds_even_for_invalid_story(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / gates.STORIES).mkdir(parents=True)
            (root / gates.STORIES / "invalid.json").write_text(json.dumps({"events": []}))
            lines = []
            with patch.object(gates, "archive"), patch.object(gates, "git", return_value=b""):
                self.assertEqual(gates.run(root, "HEAD", lines.append, advisory=True), 0)
            self.assertIn("warning: gate-diff: invalid.json: empty history", lines[0])
