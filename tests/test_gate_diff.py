"""Mutation control and reporting contracts for offline gate replay."""

import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from tests._isolation import isolate_module, run_cli
from tools import gate_diff as gates, gate_fuzz

setUpModule = isolate_module
ROOT = Path(__file__).resolve().parents[1]


class GateDiff(unittest.TestCase):
    def test_target_topology_and_messages(self):
        def story(name):
            return json.loads((ROOT / gates.STORIES / f"target-{name}.json").read_text())

        with tempfile.TemporaryDirectory() as folder:
            history = gates.History(ROOT, Path(folder), story("stale"))
            self.assertEqual(history.git("rev-parse", "origin/HEAD"), history.git("rev-parse", "HEAD^^"))
            self.assertEqual(history.git("rev-parse", "origin/topic"), history.head)
            self.assertNotEqual(history.git("show", "HEAD:.agents/orchestration.md"),
                                history.git("show", "HEAD^:.agents/orchestration.md"))
        with tempfile.TemporaryDirectory() as folder:
            history = gates.History(ROOT, Path(folder), story("siblings"), invoke=run_cli)
            self.assertIn("index.txt", history.git("show", "origin/side:.agents/orchestration.md"))
            self.assertEqual(history.git("rev-parse", "origin/side^"), history.base)
            event = {"event": "select", "messages": ["dispatch reviewer", "absent message"]}
            self.assertEqual(history.run(ROOT / gates.SKILL / "scripts/orch.py", event)["messages"],
                             ["dispatch reviewer"])

    def test_target_parent_must_be_explicit_and_known(self):
        for spec in ({"policy": ""}, {"parent": "typo", "policy": ""}, {"parent": ["B"], "policy": ""},
                     {"parent": ["B", "typo"], "policy": ""}):
            with self.subTest(spec=spec), tempfile.TemporaryDirectory() as folder:
                story = json.loads((ROOT / gates.STORIES / "target-siblings.json").read_text())
                story["topology"]["commits"]["T"] = spec
                with self.assertRaisesRegex(ValueError, "topology.commits.T.parent"):
                    gates.History(ROOT, Path(folder), story)

    def test_forge_base_is_independent_of_the_review_base(self):
        story = json.loads((ROOT / gates.STORIES / "target-live-no-change.json").read_text())
        land = story["events"][2]
        with tempfile.TemporaryDirectory() as folder:
            history = gates.History(ROOT, Path(folder), story)
            args = history.arguments(land)
            state = json.loads((Path(folder) / "state.json").read_text())
            self.assertEqual(state["base"], history.names["T"])
            self.assertEqual(args[args.index("--base") + 1], history.base)
            with self.assertRaisesRegex(ValueError, "set forge_base"):
                history.arguments({k: v for k, v in land.items() if k != "forge_base"})

    def test_advertised_remote_serves_its_head_over_the_file_transport(self):
        story = json.loads((ROOT / gates.STORIES / "target-ci-real-new.json").read_text())
        with tempfile.TemporaryDirectory() as folder:
            history = gates.History(ROOT, Path(folder), story)
            advertised = subprocess.run(["git", "ls-remote", "--symref", "origin", "HEAD"], cwd=history.repo,
                                        env=history.env, capture_output=True, text=True, check=True).stdout
            self.assertIn("ref: refs/heads/main\tHEAD", advertised)
            self.assertIn(history.names["T"], advertised)
            self.assertEqual(history.git("rev-parse", "origin/main"), history.base)
            self.assertEqual(history.env["GIT_ALLOW_PROTOCOL"], "file")

    def test_server_only_commit_is_absent_until_fetched(self):
        story = json.loads((ROOT / gates.STORIES / "target-redirect-moved.json").read_text())
        with tempfile.TemporaryDirectory() as folder:
            history = gates.History(ROOT, Path(folder), story)
            tip = history.names["T"]

            def git(*args):
                return subprocess.run(["git", *args], cwd=history.repo, env=history.env, capture_output=True, text=True)

            self.assertNotEqual(git("cat-file", "-e", tip).returncode, 0)
            self.assertIn(tip, git("ls-remote", "--symref", "origin", "HEAD").stdout)
            self.assertEqual(history.git("rev-parse", "origin/main"), history.names["F"])
            self.assertEqual(git("fetch", "--quiet", "origin", "main").returncode, 0)
            self.assertEqual(git("cat-file", "-e", tip).returncode, 0)
            self.assertEqual(history.git("rev-parse", "origin/main"), tip)
        referenced = dict(story, topology=dict(story["topology"], branches={"refs/remotes/origin/main": "T"}))
        with tempfile.TemporaryDirectory() as folder, self.assertRaisesRegex(ValueError, "off the checkout's refs"):
            gates.History(ROOT, Path(folder), referenced)

    def test_failure_inputs_reach_the_commands(self):
        with tempfile.TemporaryDirectory() as folder:
            history = gates.History(ROOT, Path(folder), json.loads(
                (ROOT / gates.STORIES / "input-non-utf8-path.json").read_text()))
            changed = subprocess.run(["git", "diff", "--name-only", "-z", history.base, history.head],
                                     cwd=history.repo, env=history.env, capture_output=True, check=True).stdout
            self.assertIn(gates.NON_UTF8_PATH + b"\0", changed)
            tree = history.git("rev-parse", history.head + "^{tree}")
            blob = history.git("rev-parse", history.head + ":index.txt")
            for shape, value in (("tree", tree), ("blob", blob), ("unfetched", gates.UNFETCHED_SHA),
                                 ("missing-ref", gates.MISSING_REF), (None, history.head)):
                args = history.arguments({"event": "select", **({"head_input": shape} if shape else {})})
                self.assertEqual(args[args.index("--head") + 1], value)
            base_tree = history.git("rev-parse", history.base + "^{tree}")
            for shape, value in (("tree", base_tree), ("unfetched", gates.UNFETCHED_SHA), (None, history.base)):
                args = history.arguments({"event": "select", **({"base_input": shape} if shape else {})})
                self.assertEqual(args[args.index("--base") + 1], value)
            with self.assertRaisesRegex(ValueError, "head_input to tree, blob, unfetched or missing-ref"):
                history.arguments({"event": "select", "head_input": "branch"})
            with self.assertRaisesRegex(ValueError, "base_input to tree or unfetched"):
                history.arguments({"event": "select", "base_input": "blob"})
        story = json.loads((ROOT / gates.STORIES / "input-unreadable-policy.json").read_text())
        with tempfile.TemporaryDirectory() as folder:
            history = gates.History(ROOT, Path(folder), story)
            base = subprocess.run(["git", "show", history.base + ":.agents/orchestration.md"], cwd=history.repo,
                                  env=history.env, capture_output=True, check=True).stdout
            self.assertEqual(base, story["target_policy"].encode() + b"\xff")
            self.assertEqual((history.repo / ".agents/orchestration.md").read_text(), story["head_policy"])
        story.pop("target_policy")
        with tempfile.TemporaryDirectory() as folder, self.assertRaisesRegex(ValueError, "set target_policy"):
            gates.History(ROOT, Path(folder), story)

    def test_damaged_checkout_inputs(self):
        """#1012 review r1: shallow clones, merge commits, missing objects and remote names that are not UTF-8."""
        def story(name):
            return json.loads((ROOT / gates.STORIES / f"{name}.json").read_text())

        def git(history, *args):
            return subprocess.run(["git", *args], cwd=history.repo, env=history.env, capture_output=True)

        with tempfile.TemporaryDirectory() as folder:
            history = gates.History(ROOT, Path(folder), story("input-base-shallow"))
            self.assertEqual(history.git("rev-parse", "--is-shallow-repository"), "true")
            self.assertNotEqual(git(history, "merge-base", history.base, history.head).returncode, 0)
        with tempfile.TemporaryDirectory() as folder:
            history = gates.History(ROOT, Path(folder), story("target-advanced-base-merged"))
            parents = history.git("rev-list", "--parents", "-n", "1", history.names["M"]).split()[1:]
            self.assertEqual(parents, [history.names["T"], history.head])
            self.assertEqual(history.git("rev-parse", "origin/main"), history.names["M"])
        with tempfile.TemporaryDirectory() as folder:
            history = gates.History(ROOT, Path(folder), story("target-missing-object"))
            blob = history.git("rev-parse", history.base + ":.agents/orchestration.md")
            event = {"event": "select", "missing_objects": ["{B}:.agents/orchestration.md"]}
            history.arguments(event)
            self.assertNotEqual(git(history, "cat-file", "-e", blob).returncode, 0)
            self.assertEqual(git(history, "cat-file", "-e", history.base).returncode, 0)
            with self.assertRaisesRegex(ValueError, "set missing_objects to loose objects of the checkout"):
                history.arguments(event)
        with tempfile.TemporaryDirectory() as folder:
            history = gates.History(ROOT, Path(folder), story("target-undecodable-remote"))
            self.assertEqual(sorted(git(history, "remote").stdout.split()), [b"origin", gates.NON_UTF8_REMOTE])
        broken = story("input-base-shallow")
        broken["topology"]["shallow"] = "B"
        with tempfile.TemporaryDirectory() as folder, self.assertRaisesRegex(ValueError, "topology.shallow"):
            gates.History(ROOT, Path(folder), broken)

    def test_harness_select_records_quota_hold(self):
        story = json.loads((ROOT / gates.STORIES / "target-default.json").read_text())
        with tempfile.TemporaryDirectory() as folder:
            history = gates.History(ROOT, Path(folder), story)
            event = {"event": "select", "harness": "t3", "cwd": "checkout"}
            held = subprocess.CompletedProcess([], 4, "action: wait\n", "")
            with patch.object(history, "invoke", return_value=held) as invoke:
                self.assertEqual(history.run(ROOT / gates.SKILL / "scripts/orch.py", event)["rc"], 4)
            self.assertEqual(invoke.call_args.args[1][:3], ["--harness", "t3", "select"])
            self.assertEqual(invoke.call_args.args[2], history.repo)

    def test_generated_review_cycle_is_stable_across_replays(self):
        story = json.loads((ROOT / gates.STORIES / "reviewer-replacement.json").read_text())
        story["events"] = story["events"][:4]
        with patch.object(gates.behaviour, "call_orch", run_cli):
            before = gates.replay_story(ROOT, ROOT, story)
            after = gates.replay_story(ROOT, ROOT, story)
        self.assertEqual(before, after)
        self.assertEqual([step["ledger_delta"][0]["cycle"] for step in before[2:]], ["{cycle-1}", "{cycle-1}"])
        story["events"][2]["harness"] = "t3"
        scoped = gates.replay_story(ROOT, ROOT, story, invoke=run_cli)
        self.assertEqual([step["ledger_delta"][0]["cycle"] for step in scoped[2:]], ["{cycle-1}", "{cycle-1}"])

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

    def test_additive_gate_observations_are_summarized_across_stories(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        directory = root / gates.STORIES
        directory.mkdir(parents=True)
        row = {"event": "review-round", "ref": "example#7", "decision": "accept"}
        shadow = [{"reader": "review-round", "current": "distinct", "shadow": "same"}]
        advisory = "advisory: example#7 (review-round) current=distinct shadow=same"
        observed = dict(row, ref_shadow=shadow, ref_identity={"version": 1})
        old_rows = [
            gates.observe(0, "action: ok", "ok", [row, row]),
            gates.observe(0, "action: ok", "ok", [dict(row, ref_identity={"version": 1}, ref_shadow=shadow)]),
        ]
        new_rows = [
            gates.observe(0, f"action: ok\n{advisory}", "ok", [observed, observed]),
            gates.observe(0, "action: ok", "ok", [dict(row, ref_identity={"version": 1, "item_kind": "unknown"})]),
        ]
        story = {"events": [{"event": "report", "expect": {"ledger_delta": step["ledger_delta"]}}
                            for step in new_rows]}
        for name in ("first.json", "second.json"):
            (directory / name).write_text(json.dumps(story))

        def replay(_root, tree, _story, **_kwargs):
            return old_rows if tree.name == "base" else new_rows

        lines = []
        with (patch.object(gates, "archive"), patch.object(gates, "git", return_value=b""),
              patch.object(gates, "replay_story", side_effect=replay)):
            self.assertEqual(gates.run(root, "HEAD", lines.append, full=True), 0)
        self.assertEqual(lines, [
            "note: gate-diff: field item_kind added in 2 rows across 2 stories",
            "note: gate-diff: field ref_identity added in 4 rows across 2 stories",
            "note: gate-diff: field ref_shadow added in 4 rows across 2 stories and removed in 2 rows across 2 stories",
            "note: gate-diff: shadow advisory output added in 2 lines across 2 stories",
            "ok: 2 gate stories, 0 warning(s)",
        ])
        self.assertIsNone(gate_fuzz.first_divergence(old_rows, new_rows))

    def test_gate_observation_filter_preserves_real_changes(self):
        row = {"event": "review-round", "ref": "example#7", "decision": "accept"}
        advisory = "advisory: example#7 (review-round) current=distinct shadow=same"
        cases = (
            ("decision alongside telemetry", row, dict(row, decision="block", ref_shadow=[]), "", "ledger_delta"),
            ("unknown field", row, dict(row, new_field=True), "", "ledger_delta"),
            ("removed field", row, {"event": "review-round", "ref": "example#7"}, "", "ledger_delta"),
            ("removed row", row, None, "", "ledger_delta"),
            ("changed declared field", dict(row, ref_shadow=[]), dict(row, ref_shadow=[{}]), "", "ledger_delta"),
            ("nested undeclared field", dict(row, ref_identity={}), dict(row, ref_identity={"other": 1}),
             "", "ledger_delta"),
            ("changed item kind", dict(row, ref_identity={"item_kind": "issue"}),
             dict(row, ref_identity={"item_kind": "pr"}), "", "ledger_delta"),
            ("nested type change", dict(row, ref_identity={"version": 1}), dict(row, ref_identity={"version": True}),
             "", "ledger_delta"),
            ("unrelated advisory", row, row, "advisory: review is pending", "output"),
            ("unknown advisory reader", row, row, advisory.replace("review-round", "unrelated"), "output"),
            ("advisory with extra output", row, row, advisory + "; review still required", "output"),
        )
        story = {"events": [{"event": "report", "expect": {"rc": 0}}]}
        for name, old_row, new_row, extra, field in cases:
            with self.subTest(name=name):
                before = [gates.observe(0, "action: ok", "ok", [old_row])]
                after = [gates.observe(0, f"action: ok\n{extra}".rstrip(), "ok", [new_row] if new_row else [])]
                warnings, errors = gates.compare_story(Path("test.json"), story, before, after, "rule.py")
                self.assertFalse(errors)
                self.assertEqual(len(warnings), 1)
                self.assertIn(f"{field}:", warnings[0])
                self.assertEqual(gate_fuzz.first_divergence(before, after).field, field)

    def test_explicit_ledger_expectation_still_checks_observational_fields(self):
        row = {"event": "review-round"}
        before = [{"ledger_delta": [dict(row, ref_shadow=[])]}]
        after = [{"ledger_delta": [row]}]
        story = {"events": [{"event": "report", "expect": before[0]}]}
        warnings, errors = gates.compare_story(Path("test.json"), story, before, after, "rule.py")
        self.assertFalse(warnings)
        self.assertIn("ledger_delta", errors[0])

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
                lines, errors, _ = evaluate()
                self.assertFalse(errors, errors)
                self.assertIn("first difference 2", lines[0])
                self.assertIn("review deferred", lines[0])
                self.assertIn("replayed base without --new-option", lines[1])
                land["expect"]["text"] = "land now"
                self.assertIn("prefix 2", evaluate()[1][0])
                original = json.dumps({"events": [{"event": "scope"}, land]}).encode()
                with patch.object(gates, "git", return_value=original) as read_base:
                    _, errors, _ = evaluate({str(file): "base-sha"})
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


class GateObservationReview(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.path = ROOT / gates.STORIES / "reviewer-replacement.json"
        story = json.loads(cls.path.read_text())
        with patch.object(gates.behaviour, "call_orch", run_cli):
            rows = gates.replay_story(ROOT, ROOT, story)
        cls.report, cls.landing = rows[-2:]
        cls.report_event, cls.landing_event = story["events"][-2:]
        cls.advisory = "advisory: example#7 (checkout) current=same shadow=unresolved"
        assert cls.advisory in cls.landing["output"]
        assert cls.landing["ledger_delta"] == []

    def assert_divergence(self, event, before, after, field):
        warnings, errors = gates.compare_story(self.path, {"events": [event]}, [before], [after], "rule.py")
        self.assertFalse(errors)
        with self.subTest(command="gate-diff"):
            self.assertEqual(len(warnings), 1)
            self.assertIn(f"{field}:", warnings[0])
        with self.subTest(command="gate-fuzz"):
            divergence = gate_fuzz.first_divergence([before], [after])
            self.assertIsNotNone(divergence)
            self.assertEqual(divergence.field, field)

    def test_shadow_advisory_predicate_change_is_reported(self):
        for old, new in (("current=same", "current=distinct"), ("shadow=unresolved", "shadow=distinct")):
            with self.subTest(value=old):
                output = [line.replace(old, new) if line == self.advisory else line for line in self.landing["output"]]
                self.assert_divergence(self.landing_event, self.landing, dict(self.landing, output=output), "output")

    def test_shadow_advisory_reader_change_is_reported(self):
        output = [line.replace("(checkout)", "(cap)") if line == self.advisory else line for line in self.landing["output"]]
        self.assert_divergence(self.landing_event, self.landing, dict(self.landing, output=output), "output")

    def test_shadow_advisory_presence_is_summarized(self):
        output = [line for line in self.landing["output"] if line != self.advisory]
        bare = dict(self.landing, output=output)
        for before, after, direction in ((bare, self.landing, "added"), (self.landing, bare, "removed")):
            with self.subTest(direction=direction):
                changes, observations = gates.compare_decisions(before, after)
                self.assertFalse(changes)
                self.assertEqual(observations, {("shadow advisory output", direction): 1})
                self.assertIsNone(gate_fuzz.first_divergence([before], [after]))

    def test_top_level_item_kind_on_review_receipt_is_reported(self):
        row, = self.report["ledger_delta"]
        self.assertEqual(row["ref_identity"]["item_kind"], "unknown")
        self.assertNotIn("item_kind", row)
        updated = dict(self.report, ledger_delta=[dict(row, item_kind="issue")])
        self.assert_divergence(self.report_event, self.report, updated, "ledger_delta")


class QuotedGateActions(unittest.TestCase):
    def test_quoted_project_separator(self):
        import shlex
        from tools.repo_golden import decision_change

        for label in ('Project "A"; beta', "O'Brien; beta", "semi; colon; rest"):
            command = f"run orch.py select --repo {shlex.quote(label)}"
            action = f"hold {shlex.quote(label)}; {command}; run orch.py land-check --plan"
            decision = gates.observe(3, action, action, [])
            self.assertEqual(decision["action"], f"hold {shlex.quote(label)}")
            self.assertEqual(decision["next"], {"select": ["select", "--repo", label],
                                                "land-check": ["land-check", "--plan"]})
            changed = command.replace("beta", "new").replace("rest", "new")
            self.assertEqual(decision_change(command, changed), f"{command} -> {changed}")
