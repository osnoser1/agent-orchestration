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
        (self.root / "change.txt").write_text("Reviewed change\n")
        self.git("add", "change.txt")
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-qm", "Head")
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

    def test_legacy_repo_label_cannot_reset_the_review_cap(self):
        self.seed_rounds(0)
        base, head = self.checkout()
        history = ("--base", base, "--result", "findings", "--finding-class", "security", "--evidence", "checks:green")
        for i in range(3):
            if i:
                (self.root / "change.txt").write_text(f"Reviewed change {i}\n")
                self.git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-qam", f"Update {i}")
                head = self.git("rev-parse", "HEAD")
            rc, out = self.orch("review-round", "--ref", "example#7", "--head", head, "--run-id", f"review-{i}", *history)
            self.assertEqual(rc, 0, out)
            self.assertIn(f"round: {i + 1}/3", out)
        refs = [row["ref"] for row in self.rows() if row["event"] == "review-round"]
        self.assertEqual(refs, ["example#7"] * 3)

        self.git("remote", "add", "origin", "https://github.com/team/example.git")
        self.git("update-ref", "refs/remotes/origin/main", base)
        self.git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        ref = "github.com/team/example#7"
        rc, out = self.orch("review-round", "--ref", ref, "--base", base, "--head", head,
                            "--run-id", "fresh", "--result", "clean", "--evidence", "checks:green")
        self.assertEqual(rc, 1, out)
        self.assertIn(f"review-round --cap --ref '{ref}'", out)
        rc, out = self.orch("land-check", "--ref", ref, "--base", base, "--head", head, "--risk", "low")
        self.assertEqual(rc, 3, out)
        self.assertIn(f"review-round --cap --ref '{ref}'", out)
        self.assertEqual([row["ref"] for row in self.rows() if row["event"] == "review-round"], refs)
        rc, out = self.orch("review-round", "--cap", "--ref", ref, "--base", base, "--head", head)
        self.assertEqual(rc, 0, out)
        rc, out = self.orch("dispatch-check", "--final-review", "--ref", "https://github.com/Team/Example/pull/7",
                            "--role", "reviewer", "--expected", "pool-a:gpt-6-2-sol@high", "--worker-run", "final")
        self.assertEqual(rc, 0, out)
        self.assertEqual([row["ref"] for row in self.rows() if row["event"] == "review-cap"], [ref, ref])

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
        (self.root / "change.txt").write_text("Changed after review\n")
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-qam", "Update")
        changed = self.git("rev-parse", "HEAD")
        dispatch = ("dispatch-check", *ref, "--expected", "pool-a:gpt-6-2-sol@high")
        rc, out = self.orch(*dispatch)
        self.assertEqual(rc, 3, out)
        self.assertIn("review-round --cap", out)
        self.assertNotIn("--close-and-redesign", out)
        repeat = ("review-round", *ref, "--run-id", "extra", "--result", "clean",
                  "--base", base, "--head", changed, "--evidence", "tests:passed")
        for command in (repeat, ("review-round", "--cap", *ref, "--head", changed),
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

    def test_final_review_routes_stale_base_to_full_review(self):
        self.seed_rounds()
        base, head = self.checkout()
        rounds = self.rows()
        rounds[-1].update(base=base, head=head, dirty=False)
        self.ledger.write_text("".join(json.dumps(row) + "\n" for row in rounds))
        self.assets.write_text("preferences: {review: {cross_family_high_risk: true}}\n")
        ref = ("--ref", "PR-7")
        author = ("--author", "pool-b:claude-sonnet-5-5@high", "--author-role", "implementer")
        identity = ("--reviewer", "pool-a:gpt-6-2-sol@high", "--implementer", "claude-sonnet-5-5")
        land = ("land-check", *ref, "--repo", self.root, "--risk", "high")
        self.assertEqual(self.orch("review-round", "--cap", *ref, "--base", base, "--head", head)[0], 0)
        self.assertEqual(self.orch("dispatch-check", *ref, "--role", "reviewer", "--final-review",
                                   "--expected", "pool-a:gpt-6-2-sol@high", "--worker-run", "final")[0], 0)
        rc, out = self.orch("review-round", *ref, "--base", base, "--head", head, "--run-id", "final",
                            "--result", "clean", "--evidence", "tests:passed", *identity)
        self.assertEqual(rc, 0, out)
        self.git("update-ref", "refs/remotes/origin/main", base)
        self.git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        rc, out = self.orch(*land, "--base", base, "--head", head)
        self.assertEqual(rc, 3, out)
        self.assertIn("action: hold landing; record scope", out)
        self.assertEqual(self.orch("scope", *ref, "--base", base, *author)[0], 0)

        self.git("checkout", "--detach", base)
        (self.root / "upstream.txt").write_text("Unrelated upstream change\n")
        self.git("add", "upstream.txt")
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-qm", "Upstream")
        tip = self.git("rev-parse", "HEAD")
        self.git("update-ref", "refs/remotes/origin/main", tip)
        self.git("checkout", "--detach", head)
        rc, out = self.orch(*land, "--base", base, "--head", head)
        self.assertEqual(rc, 3, out)
        self.assertIn(f"rebase --onto {tip} {base}", out)
        self.assertNotIn("--rebase-from", out)
        self.assertNotIn("--close-and-redesign", out)
        self.assertIn(f"land-check --base {tip}", out)

        self.git("update-ref", "refs/remotes/origin/main", base)
        rc, out = self.orch(*land, "--base", base, "--head", head)
        self.assertEqual(rc, 0, out)
        self.assertIn("action: land now", out)
        self.assertNotIn("review cap land", out)
        self.assertNotIn("exceed cap", out)

        snapshot = self.plans / "cap.threads.json"
        snapshot.write_text(json.dumps({"repo": "app", "threads": [
            {"id": "worker", "role": "reviewer", "ref": "PR-7", "state": "idle", "review_rounds": 4},
        ]}))
        self.assertNotIn("exceed cap", self.orch("tick", snapshot)[1])

        self.git("update-ref", "refs/remotes/origin/main", tip)
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.com", "rebase", "--onto", tip, base)
        rebased = self.git("rev-parse", "HEAD")
        rc, out = self.orch(*land, "--base", tip, "--head", rebased)
        self.assertEqual(rc, 3, out)
        self.assertIn("select --role reviewer", out)
        self.assertNotIn("--close-and-redesign", out)
        self.assertEqual(self.orch("scope", *ref, "--base", tip, *author)[0], 0)
        rc, out = self.orch("review-round", *ref, "--base", tip, "--head", rebased,
                            "--rebase-from", f"{base}..{head}", "--run-id", "verification",
                            "--result", "findings", "--evidence", "range-diff:findings", *identity)
        self.assertEqual(rc, 1, out)
        self.assertIn("select --role reviewer", out)
        rc, out = self.orch("review-round", *ref, "--base", tip, "--head", rebased,
                            "--rebase-from", f"{base}..{head}", "--run-id", "verification",
                            "--result", "clean", "--evidence", "range-diff:passed", *identity)
        self.assertEqual(rc, 1, out)
        self.assertIn("select --role reviewer", out)
        rc, out = self.orch(*land, "--base", tip, "--head", rebased)
        self.assertEqual(rc, 3, out)
        self.assertIn(f"--base {tip} --head {rebased}", out)
