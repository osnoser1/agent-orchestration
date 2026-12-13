"""CLI coverage for the review-round cap."""

import json
import shlex

from tests._isolation import isolate_module
from tests.test_retro_stack import RetroWorkspace

setUpModule = isolate_module


class ReviewCapTests(RetroWorkspace):
    def seed_rounds(self, count=3):
        (self.root / "AGENTS.md").write_text("## Orchestration\n- Repo-name: app\n")
        rows = [dict(event="review-round", repo="app", ref="PR-7", run_id=f"review-{n}",
                     result="findings", finding_classes={"security": 1}) for n in range(count)]
        self.ledger.write_text("".join(json.dumps(row) + "\n" for row in rows))

    def test_round_four_dispatch_and_selection_are_refused(self):
        self.seed_rounds()
        commands = (
            ("dispatch-check", "--expected", "pool-a:gpt-6-2-sol@high"),
            ("select", "--complexity", "standard", "--risk", "low", "--available", "pool-a:gpt-6-2-sol"),
        )
        for command in commands:
            with self.subTest(command=command[0]):
                rc, out = self.orch(*command, "--ref", "PR-7")
                self.assertEqual(rc, 3, out)
                self.assertIn("action: run orch.py review-round --cap --ref PR-7", out)

    def test_default_escalation_cap_routes_to_review_policy(self):
        self.seed_rounds()
        with self.ledger.open("a") as stream:
            for _ in range(2):
                stream.write(json.dumps(dict(event="escalate", ref="PR-7", repo="app", role="implementer")) + "\n")
        rc, out = self.escalate()
        self.assertEqual(rc, 3, out)
        self.assertNotIn("report it to the user", out)
        self.assertIn("orch.py review-round --cap --ref PR-7", out)

    def test_ask_escalation_cap_reports_to_user(self):
        self.seed_rounds()
        self.assets.write_text("preferences: {review: {on_cap: ask}}\n")
        with self.ledger.open("a") as stream:
            for _ in range(2):
                stream.write(json.dumps(dict(event="escalate", ref="PR-7", repo="app", role="implementer")) + "\n")
        rc, out = self.escalate()
        self.assertEqual(rc, 3, out)
        self.assertIn("report it to the user", out)
        self.assertIn("orch.py review-round --cap --ref PR-7", out)

    def escalate(self):
        return self.orch("escalate", "--role", "implementer", "--ref", "PR-7", "--current", "pool-a:gpt-6-2-sol@medium",
                         "--cause", "rework", "--complexity", "standard", "--risk", "low",
                         "--available", "pool-a:gpt-6-2-sol")

    def checkout(self):
        self.git("init", "-q")
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "--allow-empty", "-qm", "Base")
        base = self.git("rev-parse", "HEAD")
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "--allow-empty", "-qm", "Head")
        return base, self.git("rev-parse", "HEAD")

    def test_final_review_claim_is_bound_to_one_run_and_range(self):
        self.seed_rounds()
        base, head = self.checkout()
        args = ("--ref", "PR-7")
        rc, out = self.orch("review-round", "--cap", *args, "--base", base, "--head", head)
        self.assertEqual(rc, 0, out)
        self.assertIn("regressions vs base, security issues, data loss, false passes, or hangs", out)
        dispatch = ("dispatch-check", *args, "--final-review", "--role", "reviewer",
                    "--expected", "pool-a:gpt-6-2-sol@high")
        for run, expected in (("final", 0), ("final", 0), ("other", 3)):
            rc, out = self.orch(*dispatch, "--worker-run", run)
            self.assertEqual(rc, expected, out)
        record = ("review-round", *args, "--run-id", "final", "--reviewer", "pool-a:gpt-6-2-sol@high",
                  "--implementer", "claude-sonnet-5-5", "--evidence", "tests:passed")
        rc, out = self.orch(*record, "--base", head, "--head", base, "--result", "clean")
        self.assertEqual(rc, 1, out)
        self.assertIn("full review of the pinned range", out)
        rc, out = self.orch(*record, "--base", base, "--head", head, "--result", "findings", "--finding-class", "hang")
        self.assertEqual(rc, 0, out)
        self.assertIn("close or park the PR, keep the base behavior, and file a redesign issue", out)
        self.assertEqual(self.rows()[-1]["cap_decision"], "close-and-redesign")
        self.assertEqual(self.orch(*dispatch, "--worker-run", "other")[0], 3)

    def test_repo_policy_overrides_assets_and_records_decision(self):
        self.seed_rounds()
        self.assets.write_text("preferences: {review: {on_cap: ask}}\n")
        with (self.root / "AGENTS.md").open("a") as stream:
            stream.write('- Review-options: {"on_cap":"close-and-redesign"}\n')
        rc, out = self.orch("review-round", "--cap", "--ref", "PR-7")
        self.assertEqual(rc, 0, out)
        self.assertIn("close or park the PR", out)
        self.assertNotIn("report it to the user", out)
        self.assertEqual(self.rows()[-1]["decision"], "close-and-redesign")
        self.assertEqual(self.orch("review-round", "--cap", "--ref", "PR-7")[0], 0)
        self.assertEqual(len(self.rows()), 4)

    def test_recording_an_extra_round_requires_the_cap_decision(self):
        self.seed_rounds()
        rc, out = self.orch("review-round", "--ref", "PR-7", "--run-id", "fourth", "--result", "clean")
        self.assertNotEqual(rc, 0, out)
        self.assertIn("action: run orch.py review-round --cap --ref PR-7", out)
        self.assertEqual(len(self.rows()), 3)

    def test_forge_spellings_share_the_cap(self):
        self.seed_rounds()
        command = ("dispatch-check", "--expected", "pool-a:gpt-6-2-sol@high")
        for ref in ("pr-7", "#7", "app#7", "owner/App#7"):
            with self.subTest(ref=ref):
                rc, out = self.orch(*command, "--ref", ref)
                self.assertEqual(rc, 3, out)
                self.assertIn("orch.py review-round --cap --ref PR-7 --repo-name app", out)

    def test_cap_cannot_start_early(self):
        self.seed_rounds(1)
        base, head = self.checkout()
        rc, out = self.orch("review-round", "--cap", "--ref", "PR-7", "--base", base, "--head", head)
        self.assertNotEqual(rc, 0, out)
        self.assertIn("1/3", out)
        self.assertEqual(len(self.rows()), 1)

    def test_landing_routes_at_cap_are_runnable(self):
        self.seed_rounds()
        base, head = self.checkout()
        ref = ("--ref", "PR-7")
        old_range = ("--base", base, "--head", head)
        land = ("land-check", *ref, "--risk", "low", "--repo", self.root)
        filing = ("review-round", "--cap", *ref, *old_range)
        rounds = self.rows()
        rounds[-1].update(base=base, head=head, dirty=False, evidence=["tests:passed"])
        self.ledger.write_text("".join(json.dumps(row) + "\n" for row in rounds))
        rc, out = self.orch(*land, *old_range)
        self.assertEqual(rc, 3, out)
        self.assertIn("action: hold landing; run orch.py review-round --cap", out)
        self.assertNotIn("fix the findings and re-review the delta", out)
        self.assertEqual(self.orch(*filing)[0], 0)
        self.assertEqual(self.orch("dispatch-check", *ref, "--final-review", "--role", "reviewer", "--worker-run",
                                   "final", "--expected", "pool-a:gpt-6-2-sol@high")[0], 0)
        rc, out = self.orch("review-round", *ref, *old_range, "--run-id", "final", "--result", "findings", "--finding-class", "other=2",
                            "--reviewer", "pool-a:gpt-6-2-sol@high", "--implementer", "claude-sonnet-5-5",
                            "--evidence", "tests:passed")
        self.assertEqual(rc, 0, out)
        self.assertIn("file 2 follow-up issue(s)", out)
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "--allow-empty", "-qm", "Update")
        changed = self.git("rev-parse", "HEAD")
        dispatch = ("dispatch-check", *ref, "--expected", "pool-a:gpt-6-2-sol@high")
        repeat = ("review-round", *ref, "--run-id", "extra", "--result", "clean")
        for command in (dispatch, repeat, ("review-round", "--cap", *ref, "--head", changed),
                        (*land, "--base", base, "--head", changed)):
            with self.subTest(command=command[0]):
                rc, out = self.orch(*command)
                self.assertNotEqual(rc, 0, out)
                self.assertIn("--close-and-redesign", out.splitlines()[-1])
        action = out.splitlines()[-1]
        self.assertIn("--close-and-redesign", action)
        rc, out = self.orch(*shlex.split(action.split("run orch.py ", 1)[1]))
        self.assertEqual(rc, 0, out)
        self.assertIn("close or park the PR", out)
