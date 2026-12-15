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
    def test_generated_review_cycle_is_stable_across_replays(self):
        story = json.loads((ROOT / gates.STORIES / "reviewer-replacement.json").read_text())
        story["events"] = story["events"][:4]
        with patch.object(gates.behaviour, "call_orch", run_cli):
            before = gates.replay_story(ROOT, ROOT, story)
            after = gates.replay_story(ROOT, ROOT, story)
        self.assertEqual(before, after)
        self.assertEqual([step["ledger_delta"][0]["cycle"] for step in before[2:]], ["{cycle-1}", "{cycle-1}"])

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
        warnings, errors = gates.compare_story(Path("a.json"), story, before, after, "rule.py")
        self.assertFalse(errors)
        self.assertIn("budget", warnings[0])
        story["known_failure"] = "#123"
        event["known_actual"] = {"rc": 1}
        warnings, errors = gates.compare_story(Path("a.json"), story, before, before, "")
        self.assertFalse(errors)
        self.assertIn("known failure #123", warnings[0])
        warnings, errors = gates.compare_story(Path("a.json"), story, before, after, "")
        self.assertFalse(errors)
        self.assertIn("drop known_failure", warnings[-1])

    def test_known_failure_requires_same_prefix_field_and_value_on_both_trees(self):
        story = {"known_failure": "#123", "events": [
            {"event": "report", "expect": {"budget": "1/3"}},
            {"event": "observe", "expect": {"interrupt": {"stop": True, "runId": "raw"}},
             "known_actual": {"interrupt.runId": gates.MISSING}},
        ]}
        original = [{"budget": "1/3"}, {"interrupt": {"stop": True}}]
        for field, changed in (
            ("budget", [{"budget": "3/3"}, original[1]]),
            ("interrupt.stop", [original[0], {"interrupt": {"stop": False}}]),
            ("interrupt.runId", [original[0], {"interrupt": {"stop": True, "runId": "decoded"}}]),
        ):
            with self.subTest(changed=changed):
                _, errors = gates.compare_story(Path("a.json"), story, original, changed, "rule.py")
                self.assertIn(field, " ".join(errors))
        passing = [original[0], {"interrupt": {"stop": True, "runId": "raw"}}]
        _, errors = gates.compare_story(Path("a.json"), story, passing, original, "rule.py")
        self.assertTrue(errors)

    def test_action_tail_and_scope_are_part_of_decision(self):
        for initial, changed in (
            ("land now", "land now; the review stays queued"),
            ("hold landing; run orch.py select; dispatch for B..H (full)",
             "hold landing; run orch.py select; dispatch for H (delta only)"),
        ):
            story = {"events": [{"event": "land-check", "expect": {"rc": 0}}]}
            rows = [gates.observe(0, "action: " + text, text, []) for text in (initial, changed)]
            lines, errors = gates.compare_story(Path("a.json"), story, rows[:1], rows[1:], "rule.py")
            self.assertFalse(errors)
            self.assertIn(changed, lines[0])
            self.assertIn("assert the intended change", lines[0])

    def test_dirty_skill_includes_staged_unstaged_deleted_and_new_files(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            env = gates.behaviour.fixture_env(root)
            git = gates.behaviour.fixture_git
            git(root, env, "init", "-q", "--template=")
            skill = root / gates.SKILL
            skill.mkdir(parents=True)
            for name in ("a", "b", "c"):
                (skill / name).write_text("base")
            git(root, env, "add", str(gates.SKILL))
            git(root, env, "commit", "-qm", "base")
            (skill / "a").write_text("staged")
            git(root, env, "add", str(gates.SKILL))
            (skill / "b").write_text("unstaged")
            (skill / "c").unlink()
            (skill / "d").write_text("new")
            target = root / "snapshot"
            gates.archive(root, "HEAD", target)
            gates.overlay_worktree(root, target)
            self.assertEqual({p.name: p.read_text() for p in (target / gates.SKILL).iterdir()},
                             {"a": "staged", "b": "unstaged", "d": "new"})

    def test_new_flag_preserves_later_decisions_and_checks_existing_story_help(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for tree in ("base", "branch"):
                script = root / tree / gates.SKILL / "scripts/orch.py"
                script.parent.mkdir(parents=True)
                option = 'p.add_argument("--new-option", action="store_true")' if tree == "branch" else ""
                tail = "; review deferred" if tree == "branch" else ""
                script.write_text(f'import argparse\np = argparse.ArgumentParser()\n{option}\n'
                                  'p.add_argument("--existing", action="store_true")\n'
                                  'p.add_argument("command")\na = p.parse_args()\n'
                                  f'print("action: ok" if a.command == "scope" else "action: land now{tail}")\n')
            event = {"event": "scope", "requires": "--new-option", "expect": {"rc": 0}}
            land = {"event": "land-check", "expect": {"action": "land now"}}
            path = root / "new.json"
            file = gates.STORIES / path.name

            def evaluate(base_stories=None):
                path.write_text(json.dumps({"topology": {"merge_base": "B", "head": "H",
                                "target": "refs/remotes/origin/main"}, "ref": "EX-7", "events": [event, land]}))
                return gates.evaluate_story(ROOT, root / "base", root / "branch", "rule.py", False, path,
                                            base_stories=base_stories or {})

            def arguments(row):
                return ["scope", row.get("requires", "--new-option")] if row["event"] == "scope" else ["land-check"]

            with patch.object(gates.behaviour, "call_orch", run_cli), patch.object(
                    gates.History, "arguments", side_effect=arguments):
                lines, errors = evaluate()
                self.assertFalse(errors, errors)
                self.assertIn("first difference 2", lines[0])
                self.assertIn("review deferred", lines[0])
                self.assertIn("replayed base without --new-option", lines[1])
                land["expect"]["text"] = "land now"
                self.assertIn("prefix 2", evaluate()[1][0])
                original = json.dumps({"events": [{"event": "scope"}, land]}).encode()
                with patch.object(gates, "git", return_value=original) as read_base:
                    _, errors = evaluate({str(file): "base-sha"})
                read_base.assert_called_once_with(ROOT, "show", f"base-sha:{file}")
                self.assertEqual(errors, [
                    f"new.json: prefix 1: declare --new-option in a new story and keep {file} comparable on both trees",
                ])
                event["requires"] = "--existing"
                original = json.dumps({"events": [event, land]}).encode()
                with patch.object(gates, "git", return_value=original):
                    self.assertIn("remove requires", evaluate({str(file): "base-sha"})[1][0])
                event["requires"] = "--absent"
                self.assertIn("branch prefix 1", evaluate()[1][0])
                del event["requires"]
                self.assertIn("base prefix 1", evaluate()[1][0])
                lines = []
                with patch.object(gates, "evaluate", return_value=(1, [], evaluate()[1])):
                    self.assertEqual(gates.run(root, "HEAD", lines.append), 1)
                self.assertEqual(len("\n".join(lines).splitlines()), 2)
                self.assertTrue(all("action:" in line for line in lines))

    def test_same_pinned_exit_different_recovery_holds(self):
        story = {"known_failure": "#909", "events": [
            {"event": "follow", "expect": {"rc": 0}, "known_actual": {"rc": 1}}]}
        old, new = [{"rc": 1, "text": "retry"}], [{"rc": 1, "text": "redesign"}]
        lines, errors = gates.compare_story(Path("a.json"), story, old, new, "rule.py", advisory=True)
        self.assertTrue(errors)
        self.assertIn("redesign", lines[0])
        self.assertNotIn("#909", lines)

    def test_partial_recovery_names_the_pin_to_remove(self):
        story = {"known_failure": "#909", "events": [
            {"event": "follow", "expect": {"rc": 0}, "known_actual": {"rc": 1}},
            {"event": "report", "expect": {"rc": 0}, "known_actual": {"rc": 1}}]}
        old, new = [{"rc": 1}, {"rc": 1}], [{"rc": 0}, {"rc": 1}]
        lines, errors = gates.compare_story(Path("a.json"), story, old, new, "rule.py")
        self.assertFalse(errors)
        self.assertIn("prefix 1 (follow) no longer fails rc", lines[1])
        self.assertIn("drop those known_actual entries", lines[1])

    def test_follow_select_auto_needs_a_stable_run(self):
        history = gates.History.__new__(gates.History)
        history.risk = "low"
        history.actions = {"select": ["select", "--run-id", "auto"]}
        with self.assertRaisesRegex(ValueError, "set run on the follow select event"):
            history.follow({"command": "select"})
        self.assertEqual(history.follow({"command": "select", "run": "stable"}), ["select", "--run-id", "stable"])

    def test_checkout_cwd_drops_only_the_checkout_option(self):
        history = gates.History.__new__(gates.History)
        history.ref, history.base, history.head, history.names = "EX-7", "base", "head", {}
        args = history.arguments({"event": "report", "cwd": "checkout", "run": "r1", "result": "clean"})
        self.assertNotIn("--repo-dir", args)
        self.assertEqual(args[args.index("--ledger") + 1], "../ledger.jsonl")
        for event in ({"event": "scope", "cwd": "other"}, {"event": "follow", "cwd": "checkout"},
                      {"event": "land-check", "cwd": "checkout", "forge_target": "x"}):
            with self.assertRaisesRegex(ValueError, "cwd"):
                history.arguments(event)

    def test_missing_follow_command_with_required_flag(self):
        history = gates.History.__new__(gates.History)
        history.ref, history.base, history.head = "EX-7", "base", "head"
        history.actions = {}
        event = {"event": "follow", "command": "select", "requires": "--new-option"}
        self.assertEqual(history.run(None, event), {"action": "missing select"})

    def test_optional_run_id_accepts_only_absence_or_original_value(self):
        expected = {"runId": {"$optional": "x%3Ay"}}
        for actual in ({}, {"runId": "x%3Ay"}):
            self.assertFalse(list(gates.mismatches(expected, actual)))
        for value in ("x:y", None):
            self.assertTrue(list(gates.mismatches(expected, {"runId": value})))

    def test_follow_preserves_quoted_arguments(self):
        action = "hold landing; run orch.py select --repo 'example repo'; run orch.py land-check --risk low"
        self.assertEqual(gates.action_commands(action), {
            "select": ["select", "--repo", "example repo"],
            "land-check": ["land-check", "--risk", "low"],
        })

    def test_nested_expectations_ignore_extra_fields_but_require_named_keys(self):
        actual = {"interrupt": {"stop": True, "threadId": "t"}}
        expected = {"interrupt": {"stop": True}}
        self.assertEqual(list(gates.mismatches(expected, actual)), [])
        expected["interrupt"]["runId"] = "r"
        self.assertEqual(list(gates.mismatches(expected, actual)), [("interrupt.runId", "r", gates.MISSING)])

    def test_advisory_groups_unchanged_failures_and_reports_recovery(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / gates.STORIES).mkdir(parents=True)
            for issue in (1, 2):
                story = {"known_failure": f"#{issue}", "events": [
                    {"event": "report", "expect": {"rc": 0}, "known_actual": {"rc": 1}}]}
                (root / gates.STORIES / f"{issue}.json").write_text(json.dumps(story))
            lines = []
            with patch.object(gates, "archive"), patch.object(gates, "git", return_value=b""), patch.object(
                    gates, "replay_story", return_value=[{"rc": 1}]):
                self.assertEqual(gates.run(root, "HEAD", lines.append, advisory=True), 0)
            self.assertEqual(lines, ["note: gate-diff: 2 unchanged known failure(s) (#1, #2)"])
            warnings, errors = gates.compare_story(Path("a.json"), story, [{"rc": 1}], [{"rc": 0}], "", advisory=True)
            self.assertFalse(errors)
            self.assertIn("drop known_failure", warnings[-1])

    def test_advisory_never_holds_even_for_invalid_story(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / gates.STORIES).mkdir(parents=True)
            (root / gates.STORIES / "invalid.json").write_text(json.dumps({"events": []}))
            lines = []
            with patch.object(gates, "archive"), patch.object(gates, "git", return_value=b""):
                self.assertEqual(gates.run(root, "HEAD", lines.append, advisory=True), 0)
            self.assertIn("warning: gate-diff: invalid.json: empty history", lines[0])
