"""Provisional Git merges and offline combination replay."""

import json
from pathlib import Path
import shutil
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
        self.assertIn('competing action proposals: "redesign", "review"', result)
        self.assertEqual(result.count("warning:"), 1)
