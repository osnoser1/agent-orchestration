"""Execution surface selection and policy."""

import json
from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
from tests._isolation import isolate_module  # noqa: E402
from tests.test_retro_stack import RetroWorkspace  # noqa: E402

setUpModule = isolate_module


class SurfaceTests(RetroWorkspace):
    def test_surface_is_deterministic_and_respects_policy_and_capability(self):
        cases = (
            ((), 0, "subagent", "bounded-work"),
            (("--phases", "3"), 3, "conversation", "phases"),
            (("--children", "4"), 3, "conversation", "children"),
            (("--stacked",), 3, "conversation", "stacked"),
            (("--expected-hours", "4"), 3, "conversation", "hours"),
            (("--repo", "other"), 3, "conversation", "other-repo"),
            (("--owner-steers",), 3, "conversation", "owner-steers"),
            (("--owner-steers", "--no-conversations"), 0, "subagent", "harness"),
        )
        for args, expected, surface, rule in cases:
            with self.subTest(args=args):
                rc, out = self.orch("surface", *args)
                self.assertEqual(rc, expected, out)
                self.assertIn(f"surface: {surface}\n", out)
                self.assertIn(f"rule: {rule}\n", out)
        self.assets.write_text("preferences: {new_conversations: allow, surface: {orchestrator_min_phases: 2}}\n")
        (self.root / ".agents").mkdir()
        policy = self.root / ".agents/orchestration.md"
        self.assertEqual(self.orch("surface", "--phases", "2")[0], 0)
        policy.write_text('- Surface: {"orchestrator_min_phases":5}\n- Conversations: ask\n')
        self.assertIn("rule: bounded-work", self.orch("surface", "--phases", "4")[1])
        self.assertEqual(self.orch("surface", "--phases", "5")[0], 3)
        self.assertEqual(self.orch("surface", "--phases", "5", "--approved")[0], 0)
        self.assertEqual(self.orch("surface", "--expected-hours", "nan")[0], 1)

    def test_surface_compares_repo_names_and_aliases_without_case(self):
        (self.root / ".agents").mkdir()
        (self.root / ".agents/orchestration.md").write_text("- Repo-name: Example-App\n")
        self.assets.write_text("preferences: {ledger: {repo_aliases: {Legacy-App: example-app}}}\n")
        for repo in ("EXAMPLE-APP", "legacy-APP"):
            with self.subTest(repo=repo):
                rc, out = self.orch("surface", "--repo", repo)
                self.assertEqual(rc, 0, out)
                self.assertIn("rule: bounded-work", out)
        checkout = self.root / "wt-fixture"
        checkout.mkdir()
        rc, out = self.orch("surface", "--repo", "example-app", cwd=checkout)
        self.assertEqual(rc, 0, out)
        self.assertIn("note: current repository name is unknown", out)
        self.assertIn("rule: bounded-work", out)

    def test_surface_rule_is_carried_through_selection_history_and_board(self):
        model = "gpt-6-2-sol"
        selection = ("--role", "orchestrator", "--ref", "work", "--surface-rule", "phases")
        for available in (f"pool-one:{model}", f"pool-one:{model},pool-two:{model}"):
            rc, out = self.orch("select", *selection, "--coordination", "0", "--available", available)
            self.assertEqual(rc, 0, out)
            self.assertIn("surface: conversation (phases)", out)
        rc, out = self.orch("log", *selection, "--complexity", "standard", "--risk", "low",
                            "--provider", "pool-one", "--model", model, "--effort", "high")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.rows()[-1]["surface"], "conversation")
        self.assertIn("conversation (phases)", self.orch("history", "--ref", "work")[1])
        (self.plans / "sample.threads.json").write_text(json.dumps({
            "repo": self.root.name,
            "threads": [{"ref": "work", "role": "orchestrator", "state": "running", "id": "thread-1"}],
        }))
        rc, out = self.orch("board", "--json")
        self.assertEqual(rc, 0, out)
        thread = json.loads(out)["data"]["plans"][0]["threads"][0]
        self.assertEqual((thread["surface"], thread["surface_rule"]), ("conversation", "phases"))
