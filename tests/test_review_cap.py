"""CLI coverage for the review-round cap."""

import json
import shlex
import unittest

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
        if (self.root / "AGENTS.md").exists():
            self.git("add", "AGENTS.md")
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "--allow-empty", "-qm", "Base")
        base = self.git("rev-parse", "HEAD")
        self.git("remote", "add", "origin", ".")
        self.git("update-ref", "refs/remotes/origin/main", base)
        self.git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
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
        # The target contains this --head, so review-round checks --base against the fetched default tip, as main does.
        self.assertIn(f"--base {head} is outside the fetched target history at {base}", out)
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
        self.assets.write_text('preferences: {review: {followup_target: "#123"}}\n')
        rc, out = self.orch("review-round", *ref, *old_range, "--run-id", "final", "--result", "findings", "--finding-class", "other=2",
                            "--reviewer", "pool-a:gpt-6-2-sol@high", "--implementer", "claude-sonnet-5-5",
                            "--evidence", "tests:passed")
        self.assertEqual(rc, 0, out)
        self.assertIn("group 2 follow-up finding(s)", out)
        self.assertIn("comment on #123 for minor findings", out)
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
        for row in rounds:
            row["ref"] = "EX-7"
        rounds[-1].update(base=base, head=head, dirty=False)
        self.ledger.write_text("".join(json.dumps(row) + "\n" for row in rounds))
        self.assets.write_text("preferences: {review: {cross_family_high_risk: true}}\n")
        ref = ("--ref", "EX-7")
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
            {"id": "worker", "role": "reviewer", "ref": "EX-7", "state": "idle", "review_rounds": 4},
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

    def test_equivalent_ref_cannot_reassign_evidence(self):
        self.seed_rounds(0)
        base, head = self.checkout()
        args = ("review-round", "--run-id", "same", "--base", base, "--result", "clean", "--evidence", "tests:passed",
                "--reviewer", "pool-a:gpt-6-2-sol@high", "--implementer", "claude-sonnet-5-5")
        self.assertEqual(self.orch(*args, "--ref", "PR-7", "--head", head)[0], 0)
        before = self.rows()
        self.assertEqual(self.orch(*args, "--ref", "PR-7", "--head", head)[0], 0)
        self.assertEqual(self.rows(), before)
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "--allow-empty", "-qm", "New")
        rc, out = self.orch(*args, "--ref", "app#7", "--head", self.git("rev-parse", "HEAD"))
        self.assertEqual(rc, 1, out)
        self.assertIn(f"action: review turn same is already recorded for app PR-7 at head {head} with other evidence", out)
        self.assertIn("dispatch a fresh reviewer turn and record it with orch.py review-round", out)
        self.assertIn("--ref 'app#7' --base", out)
        self.assertIn('--run-id "$REVIEW_RUN_ID"', out)
        self.assertEqual(self.rows(), before)

    def _reuse(self, first, second, *, other_head, result="clean"):
        self.seed_rounds(0)
        args = ("review-round", "--run-id", "same", "--base", self.base, "--evidence", "tests:passed",
                "--reviewer", "pool-a:gpt-6-2-sol@high", "--implementer", "claude-sonnet-5-5")
        self.assertEqual(self.orch(*args, "--ref", first, "--head", self.head, "--result", "clean")[0], 0)
        self.second = (*args, "--ref", second, "--head", self.other if other_head else self.head, "--result", result)
        return self.orch(*self.second)

    def _reuse_checkout(self):
        self.base, self.head = self.checkout()
        self.git("remote", "set-url", "origin", "https://github.com/org/app.git")
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "--allow-empty", "-qm", "New")
        self.other = self.git("rev-parse", "HEAD")

    def test_run_cannot_move_between_equivalent_refs(self):
        self._reuse_checkout()
        pairs = (("app#7", "github.com/org/app#7"), ("github.com/org/app#7", "app#7"), ("PR-7", "#7"),
                 ("github.com/org/app#7", "PR-7"), ("app#7", "PR-7"), ("pr-7", "PR-07"))
        for first, second in pairs:
            for other_head, result in ((True, "clean"), (False, "findings")):
                with self.subTest(first=first, second=second, other_head=other_head):
                    rc, out = self._reuse(first, second, other_head=other_head, result=result)
                    self.assertEqual(rc, 1, out)
                    self.assertIn(f"already recorded for app {first} at head {self.head} with other evidence", out)
                    self.assertEqual(len(self.rows()), 1)

    def test_identical_evidence_replays_under_an_equivalent_ref(self):
        self._reuse_checkout()
        for first, second in (("PR-7", "github.com/org/app#7"), ("app#7", "PR-7")):
            with self.subTest(first=first, second=second):
                rc, out = self._reuse(first, second, other_head=False)
                self.assertEqual(rc, 0, out)
                self.assertEqual([r["ref"] for r in self.rows()], [first, second])
                before = self.rows()
                rc, out = self.orch(*self.second)
                self.assertEqual(rc, 0, out)
                self.assertEqual(self.rows(), before)
                rc, out = self.orch(*[("next" if arg == "same" else self.other if arg == self.head else arg) for arg in self.second])
                self.assertEqual(rc, 0, out)
                self.assertEqual([r["run_id"] for r in self.rows()], ["same", "same", "next"])

    def test_stack_review_reuses_a_turn_across_prs(self):
        self._reuse_checkout()
        for first, second in (("PR-7", "PR-8"), ("PR-7", "unrelated"), ("app#7", "github.com/org/app#8")):
            with self.subTest(first=first, second=second):
                rc, out = self._reuse(first, second, other_head=True)
                self.assertEqual(rc, 0, out)
                self.assertEqual([(r["ref"], r["head"]) for r in self.rows()], [(first, self.head), (second, self.other)])

    @unittest.expectedFailure
    def test_url_ref_reuse_needs_the_ref_identity_layer(self):
        """Known failure, owned by #908: only its ref resolution equates PR-7 with the pull URL."""
        self._reuse_checkout()
        rc, out = self._reuse("PR-7", "https://github.com/org/app/pull/7", other_head=True)
        self.assertEqual(rc, 1, out)

    def test_failure_accepts_encoded_run(self):
        rc, out = self.orch("failure", 'stop_reason: "refusal"', "--provider", "pool-a", "--model", "claude-sonnet-5-5",
                            "--ref", "PR-7", "--role", "reviewer", "--run-id", "r%253Ax")
        self.assertEqual(rc, 0, out)
        self.assertTrue(any(r.get("run_id") == "r%253Ax" for r in self.rows()))
