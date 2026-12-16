"""Target projection and consumer contracts for the #991 table."""

import json
from pathlib import Path
import unittest

from tools import gate_diff
from tests._isolation import isolate_module, run_cli
from tests._orch_test_support import orch

setUpModule = isolate_module
gate = orch._sibling_module("orch_gate_target")


def tip(branch="main", *, risk="index.txt", name="repo", excluded=False, fresh=True, error=""):
    policy = {"High risk": [{"kind": "glob", "value": risk}], "Repo-name": name}
    return gate.Tip(branch, branch + "-tip", excluded, fresh, "B", json.dumps(policy), error)


def project(*tips, **kwargs):
    target = gate.project_target("origin", "H", kwargs.pop("base", "B"), tips, "main", **kwargs)
    choices = tuple(tip("base", risk="other.txt") if t.branch == "base" else t for t in target.candidates)
    return gate._apply_policy(target, choices, ".")


class TargetPolicy(unittest.TestCase):
    def test_default_and_candidate_edits(self):
        for risk in ("index.txt", "other.txt"):
            with self.subTest(risk=risk):
                result = project(tip(risk=risk))
                self.assertEqual(result.policy["High risk"][0]["value"], risk)
                self.assertEqual(result.tip, "main-tip")
                self.assertIsNone(result.missing)
                result.policy.clear()
                self.assertTrue(result.policy)

    def test_ci_missing_default(self):
        missing = gate.project_target("origin", "H", "B", (), None).missing
        self.assertFalse(missing.holds_review)
        self.assertEqual(missing.action, "git -C . fetch origin && git -C . remote set-head origin --auto")

    def test_remote_order(self):
        for names, pref, matches, expected in (
            ([], None, (), None),
            (["alice", "origin"], None, (), "origin"),
            (["origin", "upstream"], "upstream", ("origin",), "origin"),
            (["origin", "upstream"], None, ("upstream",), "upstream"),
            (["upstream"], None, (), "upstream"),
            (["alice", "upstream"], None, (), None),
        ):
            with self.subTest(names=names, pref=pref, matches=matches):
                self.assertEqual(gate.remote_choice(names, pref, matches)[0], expected)

    def test_redirect_requires_the_second_policy_to_confirm(self):
        anchor = project(tip())._replace(effective='{"Prod-remote":"upstream"}')
        upstream = anchor._replace(remote="upstream")
        self.assertEqual(gate.confirmed_target(anchor, upstream), upstream)
        self.assertIn("absent", gate.confirmed_target(anchor, None).warnings[0])
        for other in (upstream._replace(effective="{}"), upstream._replace(effective='{"Prod-remote":"origin"}')):
            with self.subTest(other=other):
                self.assertIn("preferences.prod_remote", gate.confirmed_target(anchor, other).missing.action)

    def test_forge_branch(self):
        self.assertEqual(project(tip(), branch="release").missing.action, "git -C . fetch origin release")
        self.assertIn("already in target", project(tip(excluded=True), branch="main").missing.action)
        self.assertEqual(project(tip(), tip("release"), branch="release").tip, "release-tip")

    def test_release_and_siblings(self):
        self.assertEqual(project(tip(fresh=False), tip("release")).tip, "release-tip")
        self.assertEqual(project(tip(), tip("side", name="other")).branch, "main")
        mixed = project(tip("release"), tip("side", risk="other.txt"))
        self.assertFalse(mixed.missing.holds_review)
        self.assertIn("--adapter github", mixed.missing.action)
        self.assertEqual(len(mixed.policy["High risk"]), 2)
        conflict = project(tip("release"), tip("side", name="other"))
        self.assertTrue(conflict.missing.holds_review)
        self.assertIn("git -C . branch -dr origin/side", conflict.missing.action)

    def test_invalid_policy(self):
        target = project(tip(error="repair Review-options"))
        self.assertTrue(target.invalid)
        self.assertIsNone(target.missing)
        self.assertIn("repair Review-options", target.warnings)

    def test_remote_plan_and_missing_facts(self):
        def choose(names, pref=None, matches=(), facts=None):
            return gate.project_remote(names, pref, matches, facts or {}, "H", "B", "a checkout", "forge/team/repo")

        self.assertIn("https://forge/team/repo.git", choose([]).missing.setup)
        self.assertIn("preferences.prod_remote", choose(["x", "y"]).missing.action)
        self.assertEqual(choose(["x", "y"], "y", ("x", "y")), "y")
        self.assertEqual(choose(["x", "y"], "y", ("x",)), "x")
        anchor = project(tip())
        absent = choose(["origin"], "missing", facts={"origin": anchor})
        self.assertIn("preferences.prod_remote missing", absent.warnings[0])
        self.assertEqual(absent.tip, anchor.tip)
        redirect = anchor._replace(effective='{"Prod-remote":"upstream"}')
        self.assertEqual(choose(["origin", "upstream"], facts={"origin": redirect}), "upstream")
        self.assertIn("Prod-remote upstream", choose(["origin"], facts={"origin": redirect}).warnings[0])
        self.assertIn("fetch origin main", project(tip(), branch="main", expected="moved").missing.action)

    def test_eligibility_precedes_counting(self):
        topic = tip("topic", excluded=True)
        self.assertEqual(project(topic, tip()).tip, "main-tip")
        self.assertIsNone(project(topic).tip)
        self.assertIsNone(project(tip(excluded=True), base=None).tip)
        stale = project(tip(fresh=False), topic)
        self.assertEqual(len(stale.policy["High risk"]), 2)
        self.assertFalse(stale.missing.holds_review)
        self.assertIn("git -C . fetch origin", stale.warnings)

    def test_recoverable_targets_warn_all_consumers(self):
        root = Path(__file__).resolve().parents[1]
        for name, warning in (("absent-preference", "preferences.prod_remote upstream"),
                              ("maintainer", "Prod-remote upstream"), ("invalid", "Review-options")):
            with self.subTest(name=name):
                story = json.loads((root / gate_diff.STORIES / f"target-{name}.json").read_text())
                rows = gate_diff.replay_story(root, root, story, invoke=run_cli)
                for row in rows[1:]:
                    self.assertEqual(row["rc"], 0, row["output"])
                    self.assertTrue(any(line.startswith("warning:") and warning in line for line in row["output"]),
                                    row["output"])

    def test_invalid_target_requires_cross_family_even_for_low_risk_repairs(self):
        root = Path(__file__).resolve().parents[1]
        story = json.loads((root / gate_diff.STORIES / "target-invalid.json").read_text())
        story["events"][2]["args"] = ["--reviewer", "pool-c:engine-z@high"]
        result = gate_diff.replay_story(root, root, story, invoke=run_cli)[-1]
        self.assertEqual(result["rc"], 3)
        self.assertIn("record a cross-family review", result["text"])
