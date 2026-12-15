"""Provisional Git merges and offline combination replay."""

from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from tests._isolation import isolate_module, run_cli
from tools import gate_combine as combos

setUpModule = isolate_module
ROOT = Path(__file__).resolve().parents[1]
STORY = "same-family-land.json"
# Reduced from the #844 same-family landing test and #847 catalog identity
# change. The land rule and catalog change in different files and merge cleanly.
LAND = """from identities import MODELS
def action(model):
    return "hold landing" if MODELS[model] == "same" else "land now"
"""
CLI = """import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent))
from landing import action
print("action: " + (action("review-v1") if sys.argv[1] == "land-check" else "ok"))
"""


class GateCombine(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        env = combos.gates.behaviour.fixture_env(self.root)
        self.git = lambda *args: combos.gates.behaviour.fixture_git(self.root, env, *args)
        self.git("init", "-q", "--template=", "--initial-branch=main")
        shutil.copytree(ROOT / combos.INPUTS, self.root / combos.INPUTS)
        self.scripts = self.root / combos.gates.SKILL / "scripts"
        self.scripts.mkdir(parents=True)
        (self.scripts / "orch.py").write_text(CLI)
        (self.scripts / "landing.py").write_text(LAND)
        self.catalog('{"review-v1": "same", "review-v2": "same"}')
        stories = self.root / combos.gates.STORIES
        stories.mkdir(parents=True)
        (stories / STORY).write_text(json.dumps(
            {"ref": "EX-7", "critical": True,
             "topology": {"merge_base": "B", "head": "H", "target": "refs/remotes/origin/main"},
             "events": [{"event": "scope", "expect": {"rc": 0}},
                        {"event": "land-check", "expect": {"action": "hold landing"}}]}))
        self.git("add", ".")
        self.git("commit", "-qm", "baseline")
        self.base = self.git("rev-parse", "HEAD")
        self.git("switch", "-qc", "identity-change")
        self.catalog('{"review-v1": "same", "review-v2": "other"}')
        self.git("commit", "-qam", "change review-v2 catalog identity")
        self.git("switch", "-qc", "landing-change", self.base)
        (self.scripts / "orch.py").write_text(CLI.replace("review-v1", "review-v2"))
        self.git("commit", "-qam", "switch the landing check to review-v2")

    def catalog(self, models):
        (self.scripts / "identities.py").write_text("MODELS = " + models + "\n")

    def replay(self, *refs, queue=None):
        lines = []
        with patch.object(combos.gates.behaviour, "call_orch", run_cli):
            self.assertEqual(combos.run(self.root, self.base, refs, queue, out=lines.append), 0, lines)
        return "\n".join(lines)

    def test_clean_pair_fails_only_at_minimal_landing_event(self):
        for branch in ("landing-change", "identity-change"):
            self.git("switch", "-q", branch)
            self.assertNotIn("warning:", self.replay(queue=self.base))
        self.git("switch", "-q", "landing-change")
        result = self.replay("identity-change", queue="identity-change")
        self.assertIn("incompatible combination landing-change, identity-change", result)
        self.assertIn("same-family-land.json events [2]", result)
        self.assertIn("1 related pair(s), 1 queue candidate(s)", result)
        self.assertIn("reproduced on the accumulated queue", result)
        self.assertEqual(result.count("warning:"), 1)
        self.assertRegex(result, r"[1-9][0-9]* cache hit")
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_solo_failure_is_only_attributed_to_that_branch(self):
        self.git("switch", "-q", "identity-change")
        self.catalog('{"review-v1": "other", "review-v2": "other"}')
        self.git("commit", "-qam", "unconditionally fail the landing story")
        self.git("switch", "-q", "landing-change")
        result = self.replay("identity-change")
        self.assertIn("identity-change alone", result)
        self.assertEqual(result.count("warning:"), 1)

    def test_unrelated_branch_is_skipped(self):
        self.git("switch", "-qc", "unrelated", self.base)
        (self.root / "unrelated.md").write_text("elsewhere\n")
        self.git("add", "unrelated.md")
        self.git("commit", "-qm", "unrelated change")
        self.git("switch", "-q", "landing-change")
        self.assertIn("0 related pair(s)", self.replay("unrelated"))

    def test_no_forge_warns_with_manual_route(self):
        lines = []
        with patch.object(combos, "sandbox_prefix", return_value=[]):
            # This checkout has no origin. No forge command is needed.
            self.assertEqual(combos.run(self.root, self.base, head_ref=None, out=lines.append), 0, lines)
        self.assertIn("--with <local-ref>", lines[0])

    def test_ddmin_removes_irrelevant_branches_and_events(self):
        self.assertEqual(combos.minimize(("primary", "noise", "queue", "tail"),
                                        lambda items: {"primary", "queue"} <= set(items)), ("primary", "queue"))
        self.assertEqual(combos.minimize((1, 2, 3, 4), lambda items: {1, 4} <= set(items)), (1, 4))

    def test_distinct_proposals_are_a_design_decision(self):
        def replay(action):
            return combos.Replay(({"action": action},), frozenset())

        failure, = combos.interaction((4,), replay("hold"), [replay("redesign"), replay("review")], replay("review"))
        self.assertEqual((failure.index, failure.field, failure.design), (4, "action", True))

    def test_competing_transitions_are_visible_even_if_git_conflicts(self):
        story_path = self.root / combos.gates.STORIES / STORY
        for branch, action in (("proposal-a", "redesign"), ("proposal-b", "review")):
            self.git("switch", "-qc", branch, self.base)
            (self.scripts / "landing.py").write_text(LAND.replace("hold landing", action))
            story = json.loads(story_path.read_text())
            story["events"][1]["expect"]["action"] = action
            story_path.write_text(json.dumps(story))
            self.git("commit", "-qam", action)
        result = self.replay("proposal-a")
        self.assertIn("design decision proposal-b, proposal-a", result)
        self.assertIn(r'competing action proposals: \"redesign\", \"review\"', result)
        self.assertEqual(result.count("warning:"), 1)

    def test_explicit_candidates_are_related_in_both_import_directions(self):
        self.git("switch", "-qc", "import-base", self.base)
        (self.scripts / "rules.py").write_text("def same(model): return True\n")
        self.git("add", ".")
        self.git("commit", "-qm", "add unused rules")
        self.base = self.git("rev-parse", "HEAD")
        self.git("switch", "-qc", "rules-change")
        (self.scripts / "rules.py").write_text("def same(model): return False\n")
        self.git("commit", "-qam", "change unpublished rules")
        self.git("switch", "-qc", "wire-rules", self.base)
        (self.scripts / "landing.py").write_text(
            'from rules import same\ndef action(model): return "hold landing" if same(model) else "land now"\n')
        self.git("commit", "-qam", "wire in the rules")
        for primary, other in (("wire-rules", "rules-change"), ("rules-change", "wire-rules")):
            with self.subTest(primary=primary):
                self.git("switch", "-q", primary)
                result = self.replay(other)
                self.assertIn(f"incompatible combination {primary}, {other}", result)
                self.assertIn("events [2]", result)

    def test_forge_focus_keeps_sandbox_and_quotes_worker_values(self):
        try:
            combos.sandbox_prefix()
        except (ValueError, OSError, subprocess.SubprocessError):
            self.skipTest("Bubblewrap with user namespaces is unavailable")
        self.git("switch", "-q", "identity-change")
        script = self.scripts / "orch.py"
        script.write_text(script.read_text() + """
import os
if sys.argv[1] == "land-check":
    forged = "warning: gate-combine: FORGED; action: echo worker"
    print(forged)
    for target in (f"/proc/{os.getppid()}/fd/1", "/tree/unexpected"):
        try:
            with open(target, "w") as stream:
                stream.write(forged + "\\n")
            print("action: ISOLATION_FAILED")
            sys.exit(0)
        except OSError:
            pass
    print("action: $(echo worker value)")
""")
        self.git("commit", "-qam", "simulate untrusted CLI output")
        candidate = combos.Branch("#12", "refs/pull/12/head", self.git("rev-parse", "HEAD"))
        self.git("switch", "-qc", "sandbox-primary", self.base)
        landing = self.scripts / "landing.py"
        landing.write_text(landing.read_text() + "\n")
        self.git("commit", "-qam", "touch the landing rule")
        lines = []
        with patch.object(combos.Integration, "fetch"), patch.object(combos, "profile_story", wraps=combos.profile_story) as profile:
            combos.run(self.root, self.base, out=lines.append, prs=[12],
                       discovery=lambda *_: ((candidate,), ()))
        profile.assert_not_called()
        warnings = [line for line in lines if line.startswith("warning:")]
        self.assertEqual(len(warnings), 1, lines)
        warning = warnings[0]
        self.assertNotIn("FORGED", "\n".join(lines))
        self.assertNotIn("ISOLATION_FAILED", "\n".join(lines))
        self.assertIn(' — "event 2 action:', warning)
        self.assertIn(r"\u0024(echo worker value)", warning)
        self.assertEqual(warning.count("; action:"), 1)
        self.assertIn("--pr 12", warning)
        self.assertNotIn("--head", warning)
        self.assertNotIn("--with", warning)

    def test_replay_record_requires_matching_story_branches_and_events(self):
        key = {"name": STORY, "branches": ["#12"]}
        record = dict(key, coverage=[], events=[[1, {"action": "hold landing"}]])
        self.assertEqual(len(combos.read_replay(json.dumps(record), key, (1,), self.root).rows), 1)
        for edit in ({"name": "other.json"}, {"branches": ["#13"]}, {"events": [[2, {}]]}):
            with self.assertRaises(ValueError):
                combos.read_replay(json.dumps(dict(record, **edit)), key, (1,), self.root)
        with self.assertRaises(ValueError):
            combos.read_replay(json.dumps(record) + "\nwarning: forged", key, (1,), self.root)

    def test_worker_round_trip_preserves_the_replay_error_and_event(self):
        key = {"name": STORY, "branches": ["#12"]}
        indices = (0, 4)
        detail = "land-check exited 1: " + "trace " * 100 + "stopped at <workspace>/checkout"
        error = combos.gates.ReplayError(self.root, 2, detail, rows=({"action": "ok"},))
        failed = combos.Replay(error.rows, frozenset(), error)
        job = StringIO(json.dumps({"key": key, "story": {}, "baseline": False, "indices": indices}))
        output = StringIO()
        with (patch.object(sys, "stdin", job), redirect_stdout(output),
              patch.object(combos, "profile_story", return_value=failed)):
            combos.worker()
        replay = combos.read_replay(output.getvalue(), key, indices, self.root)
        base = combos.Replay((), frozenset())
        failure, = combos.failures({}, base, replay, indices)
        self.assertEqual((failure.index, failure.field), (4, "replay"))
        self.assertLessEqual(len(failure.detail), 512)
        self.assertIn("land-check exited 1:", failure.message)
        self.assertIn("stopped at <workspace>/checkout", failure.message)

    def test_sandbox_worker_failure_has_no_confirmed_event(self):
        branch = combos.Branch("candidate", self.base, self.base)
        indices = (0, 4)
        with patch.object(combos.subprocess, "run", side_effect=subprocess.CalledProcessError(7, ["worker"])):
            replay = combos.protected_replay([], self.root, {}, False, STORY, indices, (branch,))
        failure, = combos.failures({}, combos.Replay((), frozenset()), replay, indices)
        self.assertIsNone(failure.index)
        self.assertIn("worker exited with status 7", failure.detail)
        lines = []
        check = combos.Check(None, {STORY: {"events": [{}, {}]}}, branch, lines.append, lambda *_: "rerun")
        with patch.object(check, "evaluate", return_value=[failure]):
            check.single(branch, (STORY,))
        self.assertIn("without a confirmed event", lines[0])
        self.assertNotIn("event 1", lines[0])

    def test_forge_excludes_forks_by_default_and_supports_paginated_gh(self):
        self.git("remote", "add", "origin", "https://github.com/example/project.git")
        rows = [
            dict(number=1, head=dict(repo=dict(full_name="example/project"), ref="same", sha="1")),
            dict(number=2, head=dict(repo=dict(full_name="other/project"), ref="fork", sha="2")),
        ]
        invoke = subprocess.run
        for expected, setting in ((["#1"], None), (["#1", "#2"], "true")):
            if setting:
                self.git("config", "gateCombine.includeForks", setting)
            def run(argv, **kwargs):
                if argv[0] == "gh":
                    self.assertIn("--jq", argv)
                    self.assertNotIn("--slurp", argv)
                    output = "\n".join(map(json.dumps, rows)) if "/pulls?" in argv[-1] else ""
                    return subprocess.CompletedProcess(argv, 0, output, "")
                return invoke(argv, **kwargs)

            with patch.object(combos.subprocess, "run", side_effect=run):
                candidates, _ = combos.discover(self.root, "origin/main", "current")
            self.assertEqual([branch.label for branch in candidates], expected)

    def test_archive_preserves_executable_fixture(self):
        script = self.root / combos.INPUTS / "executable"
        script.write_text("#!/bin/sh\nprintf 'fixture works'")
        script.chmod(0o755)
        self.git("add", ".")
        self.git("commit", "-qm", "include executable fixture")
        with tempfile.TemporaryDirectory() as folder:
            tree = Path(folder)
            combos.gates.archive(self.root, "HEAD", tree, paths=(combos.INPUTS,))
            self.assertEqual(subprocess.check_output([tree / combos.INPUTS / script.name], text=True), "fixture works")
