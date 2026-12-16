"""Pure decisions over captured Git facts for the #991 target table."""

import json
import unittest

from tests._isolation import isolate_module
from tests._orch_test_support import orch

setUpModule = isolate_module
gate = orch._sibling_module("orch_gate_target")


def tip(branch="main", *, risk="index.txt", name="repo", excluded=False, fresh=True, error=""):
    policy = {"High risk": [{"kind": "glob", "value": risk}], "Repo-name": name}
    return gate.Tip(branch, branch + "-tip", excluded, fresh, "B", json.dumps(policy), error)


def project(*tips, **kwargs):
    return gate.project_target("origin", "H", kwargs.pop("base", "B"), tips, "main", **kwargs)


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
        self.assertEqual(missing.action, "git fetch origin && git remote set-head origin --auto")

    def test_remote_order(self):
        for names, pref, matches, expected in (
            ([], None, (), None),
            (["alice", "origin"], None, (), "origin"),
            (["origin", "upstream"], "upstream", ("origin",), "upstream"),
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
        for other in (None, upstream._replace(effective="{}"), upstream._replace(effective='{"Prod-remote":"origin"}')):
            with self.subTest(other=other):
                self.assertIn("preferences.prod_remote", gate.confirmed_target(anchor, other).missing.action)

    def test_forge_branch(self):
        self.assertEqual(project(tip(), branch="release").missing.action, "git fetch origin release")
        self.assertIn("already in target", project(tip(excluded=True), branch="main").missing.action)
        self.assertEqual(project(tip(), tip("release"), branch="release").tip, "release-tip")

    def test_release_and_siblings(self):
        self.assertEqual(project(tip(fresh=False), tip("release")).tip, "release-tip")
        mixed = project(tip(), tip("side", risk="other.txt"))
        self.assertFalse(mixed.missing.holds_review)
        self.assertIn("--adapter github", mixed.missing.action)
        self.assertEqual(len(mixed.policy["High risk"]), 2)
        conflict = project(tip(), tip("side", name="other"))
        self.assertTrue(conflict.missing.holds_review)
        self.assertIn("git branch -dr origin/side", conflict.missing.action)

    def test_invalid_policy(self):
        self.assertEqual(project(tip(error="repair Review-options")).missing.action, "repair Review-options")

    def test_eligibility_precedes_counting(self):
        topic = tip("topic", excluded=True)
        self.assertEqual(project(topic, tip()).tip, "main-tip")
        self.assertIsNone(project(topic).tip)
        self.assertIsNone(project(tip(excluded=True), base=None).tip)
        stale = project(tip(fresh=False), topic, stale_base=tip("base", risk="other.txt"))
        self.assertEqual(len(stale.policy["High risk"]), 2)
        self.assertFalse(stale.missing.holds_review)
        self.assertIn("git fetch origin", stale.warnings)
