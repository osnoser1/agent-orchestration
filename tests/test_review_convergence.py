"""Review convergence, refusal recovery, and landing evidence."""

import json
from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
from tests._isolation import bind_orch, isolate_module  # noqa: E402
from tests.test_retro_stack import ORCH, NOW, RetroWorkspace  # noqa: E402

from tests._target_fixture import ReviewCheckout

setUpModule = isolate_module


class ReviewConvergenceTests(ReviewCheckout, RetroWorkspace):
    def rows(self):
        return [row for row in super().rows() if row["event"] != "gate" and not row.get("signature")]

    def set_target(self, checkout, base):
        if not self.git("remote", cwd=checkout):
            self.git("remote", "add", "origin", ".", cwd=checkout)
        self.git("update-ref", "refs/remotes/origin/main", base, cwd=checkout)
        self.git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main", cwd=checkout)

    def test_land_check_holds_a_repo_override_that_hides_recorded_findings(self):
        checkout = self.review_checkout()
        (checkout / "AGENTS.md").write_text("## Orchestration\n- Repo-name: example-app\n")
        self.assets.write_text("preferences: {ledger: {repo_aliases: {old-app: example-app, other: other-app}}}\n")
        base = self.review_commit(checkout, "base")
        head = self.review_commit(checkout, "change")
        rc, out = self.orch("review-round", "--repo-dir", checkout, "--ref", "EX-1", "--run-id", "review-1",
                            "--result", "findings", "--finding-class", "security",
                            "--base", base, "--head", head, "--evidence", "unit:passed")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.rows()[0]["repo"], "example-app")

        for risk in ("low", "medium", "high"):
            land = ("land-check", "--repo", checkout, "--ref", "EX-1", "--risk", risk)
            with self.subTest(risk=risk):
                baseline = self.orch(*land)
                self.assertEqual(baseline[0], 3)
                self.assertEqual(self.orch(*land, "--repo-name", "old-app"), baseline)
                rc, out = self.orch(*land, "--repo-name", "other")
                self.assertEqual(rc, 3, out)
                actions = [line for line in out.splitlines() if line.startswith("action:")]
                self.assertEqual(len(actions), 1, out)
                self.assertIn("map other-app to example-app", actions[0])
                self.assertNotIn("--repo-name=", actions[0])
                self.assertIn("repo_aliases", actions[0])

    def test_land_check_repo_identity_action_keeps_findings_after_a_rename_on_main(self):
        checkout = self.review_checkout()
        (checkout / "AGENTS.md").write_text("## Orchestration\n- Repo-name: old-app\n")
        base = self.review_commit(checkout, "base")
        head = self.review_commit(checkout, "change")
        rc, out = self.orch("review-round", "--repo-dir", checkout, "--ref", "EX-2", "--run-id", "review-1",
                            "--result", "findings", "--finding-class", "security",
                            "--base", base, "--head", head, "--evidence", "unit:passed")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.rows()[0]["repo"], "old-app")
        (checkout / "AGENTS.md").write_text("## Orchestration\n- Repo-name: new-app\n")

        for risk in ("low", "high"):
            land = ("land-check", "--repo", checkout, "--ref", "EX-2", "--risk", risk, "--repo-name", "old-app")
            with self.subTest(risk=risk):
                rc, out = self.orch(*land)
                self.assertEqual(rc, 3, out)
                actions = [line for line in out.splitlines() if line.startswith("action:")]
                self.assertEqual(len(actions), 1, out)
                self.assertNotIn("--repo-name=", actions[0])
                self.assertNotIn("land now", out)
                self.assets.write_text("preferences: {ledger: {repo_aliases: {old-app: new-app}}}\n")
                try:
                    for args in (land, land[:-2]):
                        rc, out = self.orch(*args)
                        self.assertEqual(rc, 3, out)
                        self.assertNotIn("land now", out)
                finally:
                    self.assets.write_text("")

    def test_review_evidence_pins_range_and_names_the_tree_diff_after_an_amend(self):
        self.assets.write_text("preferences: {review: {max_rounds: 4}}\n")
        checkout = self.review_checkout()
        base = self.review_commit(checkout, "base")
        self.set_target(checkout, base)
        first = self.review_commit(checkout, "first")
        review = ("review-round", "--ref", "PR-7", "--repo-dir", checkout, "--base", base, "--result", "clean",
                  "--evidence", "unit:passed", "--evidence", "https://example.invalid/checks/1")
        land = ("land-check", "--ref", "PR-7", "--repo", checkout, "--base", base, "--risk", "low")
        rc, out = self.orch(*review, "--run-id", "review-1", "--head", first)
        self.assertEqual(rc, 0, out)
        self.assertIn(f"{base}..{first} (full", out)
        self.assertEqual(self.rows()[0]["evidence"], ["unit:passed", "https://example.invalid/checks/1"])
        self.assertIn("action: land now", self.orch(*land)[1])
        self.git("reset", "--hard", base, cwd=checkout)
        head = self.review_commit(checkout, "rewritten")
        rc, out = self.orch(*land)
        self.assertEqual(rc, 3, out)
        self.assertIn("stale", out)
        self.assertIn(f"{first}..{head}", out)
        self.assertIn("hold landing; re-review the delta", out)
        self.assertEqual(self.orch(*review, "--run-id", "review-1", "--head", head)[0], 1)
        rc, out = self.orch(*review, "--run-id", "review-2", "--head", head, "--delta-from", first)
        self.assertEqual(rc, 0, out)
        self.assertIn(f"{first}..{head} (delta", out)
        self.assertEqual(self.rows()[-1]["base"], base)
        self.assertEqual(self.rows()[-1]["delta_from"], first)
        self.assertIn("action: land now", self.orch(*land)[1])
        self.assertEqual(self.orch(*review, "--run-id", "late-review", "--head", first)[0], 0)
        self.assertIn("action: land now", self.orch(*land)[1])
        self.set_target(checkout, first)
        self.assertIn("target moved since the branch base", self.orch("land-check", "--repo", checkout, "--ref", "PR-7",
                                                                    "--risk", "low", "--base", first)[1])

    def test_equivalent_rebase_reuses_reviews_and_keeps_parallel_findings_open(self):
        checkout = self.review_checkout()
        base = self.review_commit(checkout, "base")
        self.set_target(checkout, base)
        head = self.review_commit(checkout, "change")
        self.assets.write_text("preferences: {ledger: {repo_aliases: {old-name: example}}, review: {max_rounds: 4}}\n")
        review = ("review-round", "--ref", "PR-7", "--repo", "old-name", "--repo-dir", checkout,
                  "--base", base, "--head", head, "--evidence", "unit:passed")
        land = ("land-check", "--ref", "PR-7", "--repo", checkout, "--risk", "low")
        self.assertEqual(self.orch(*review, "--run-id", "angle-a", "--result", "findings")[0], 0)
        self.assertEqual(self.orch(*review, "--run-id", "angle-b", "--result", "clean")[0], 0)
        self.assertEqual(self.orch(*land, "--base", base)[0], 3)
        unaliased = ("review-round", "--ref", "PR-8", "--repo", "explicit-name", "--repo-dir", checkout,
                     "--base", base, "--head", head, "--evidence", "unit:passed")
        self.assertEqual(self.orch(*unaliased, "--run-id", "angle-c", "--result", "clean")[0], 0)
        named_land = ("land-check", "--ref", "PR-8", "--repo", checkout, "--risk", "low", "--base", base)
        rc, out = self.orch(*named_land)
        self.assertEqual(rc, 3, out)
        self.assertIn("map example to explicit-name", out)
        self.assertEqual(self.orch(*named_land, "--repo-name", "explicit-name")[0], 0)
        self.assets.write_text("preferences: {ledger: {repo_aliases: {old-name: example, explicit-name: example}}, review: {max_rounds: 4}}\n")
        self.assertEqual(self.orch(*named_land, "--repo-name", "explicit-name")[0], 0)

        self.git("reset", "--hard", base, cwd=checkout)
        (checkout / "other.txt").write_text("unrelated")
        self.git("add", "other.txt", cwd=checkout)
        new_base = self.review_commit(checkout, "base")
        self.set_target(checkout, new_base)
        new_head = self.review_commit(checkout, "change")
        self.assertEqual(self.orch(*land, "--base", new_base)[0], 3)
        self.assertEqual(self.orch(*review, "--run-id", "resolution", "--result", "clean", "--resolves", "angle-a")[0], 0)
        rc, out = self.orch(*land, "--base", new_base, "--head", new_head)
        self.assertEqual(rc, 0, out)
        self.assertIn("equivalent", out)
        whitespace_head = self.review_commit(checkout, "change ")
        rc, out = self.orch(*land, "--base", new_base, "--head", whitespace_head)
        self.assertEqual(rc, 3, out)
        self.assertIn(f"{base}..{head}", out)
        self.assertIn(f"{new_base}..{whitespace_head}", out)
        newline_head = self.review_commit(checkout, "change\n")
        self.assertEqual(self.orch(*land, "--base", new_base, "--head", newline_head)[0], 3)

    def test_tick_retains_a_design_gap_when_another_reviewer_reports_clean(self):
        checkout = self.review_checkout()
        base = self.review_commit(checkout, "base")
        head = self.review_commit(checkout, "change")
        review = ("review-round", "--ref", "PR-7", "--repo-dir", checkout, "--base", base,
                  "--head", head, "--evidence", "unit:passed")
        snapshot = self.plans / "work.threads.json"
        snapshot.write_text(json.dumps({"repo": checkout.name, "threads": [
            {"id": "worker", "ref": "PR-7", "role": "implementer", "state": "running"},
        ]}))
        self.assertEqual(self.orch(*review, "--run-id", "angle-a", "--result", "design-gap")[0], 0)
        self.assertEqual(self.orch(*review, "--run-id", "angle-b", "--result", "clean")[0], 0)
        self.assertIn("require redesign", self.orch("tick", snapshot)[1])

    def test_review_patch_id_distinguishes_binary_changes_and_mode_changes(self):
        checkout = self.review_checkout()
        target = checkout / "asset.bin"
        target.write_bytes(b"\x00base")
        self.git("add", target.name, cwd=checkout)
        base = self.review_commit(checkout, "base")
        self.set_target(checkout, base)
        target.write_bytes(b"\x00changed")
        self.git("add", target.name, cwd=checkout)
        head = self.review_commit(checkout, "base")
        review = ("review-round", "--ref", "PR-7", "--repo-dir", checkout, "--base", base,
                  "--head", head, "--evidence", "unit:passed", "--result", "clean", "--run-id", "binary")
        land = ("land-check", "--ref", "PR-7", "--repo", checkout, "--base", base, "--risk", "low")
        self.assertEqual(self.orch(*review)[0], 0)
        self.assertEqual(self.orch(*land)[0], 0)
        self.git("update-index", "--chmod=+x", target.name, cwd=checkout)
        mode_head = self.review_commit(checkout, "base")
        self.assertEqual(self.orch(*land, "--head", mode_head)[0], 3)
        self.git("reset", "--hard", head, cwd=checkout)
        target.write_bytes(b"\x00different")
        self.git("add", target.name, cwd=checkout)
        binary_head = self.review_commit(checkout, "base")
        self.assertEqual(self.orch(*land, "--head", binary_head)[0], 3)

    def test_dirty_and_uncovered_ranges_cannot_satisfy_landing(self):
        checkout = self.review_checkout()
        base = self.review_commit(checkout, "base")
        self.set_target(checkout, base)
        head = self.review_commit(checkout, "first")
        review = ("review-round", "--ref", "PR-7", "--repo-dir", checkout, "--base", base,
                  "--head", head, "--evidence", "unit:passed", "--result", "clean")
        land = ("land-check", "--ref", "PR-7", "--repo", checkout, "--base", base, "--risk", "low")
        self.assertIn("record a full review", self.orch(*land)[1])
        self.assertEqual(self.orch(*review, "--run-id", "invalid", "--delta-from", base)[0], 1)
        (checkout / "file.txt").write_text("uncommitted", encoding="utf-8")
        rc, out = self.orch(*review, "--run-id", "dirty")
        self.assertEqual(rc, 0, out)
        self.assertIn("dirty tree", out)
        self.assertTrue(self.rows()[-1]["dirty"])
        self.git("restore", "file.txt", cwd=checkout)
        self.assertIn("dirty tree", self.orch(*land)[1])
        self.assertEqual(self.orch(*review, "--run-id", "clean")[0], 0)
        self.assertIn("action: land now", self.orch(*land)[1])
        self.git("symbolic-ref", "--delete", "refs/remotes/origin/HEAD", cwd=checkout)
        self.assertEqual(self.orch("land-check", "--ref", "PR-7", "--repo", checkout, "--risk", "low")[0], 3)

    def test_review_detects_tracked_dirt_only_at_examined_head(self):
        checkout = self.review_checkout()
        base = self.review_commit(checkout, "base")
        head = self.review_commit(checkout, "reviewed")
        args = ("review-round", "--ref", "PR-7", "--repo-dir", checkout, "--base", base, "--head", head,
                "--evidence", "unit:passed", "--result", "clean")
        self.git("checkout", "-q", "--detach", base, cwd=checkout)
        (checkout / "file.txt").write_text("local edits", encoding="utf-8")
        (checkout / "scratch.txt").write_text("scratch", encoding="utf-8")
        rc, out = self.orch(*args, "--run-id", "different-checkout")
        self.assertEqual(rc, 0, out)
        self.assertFalse(self.rows()[-1]["dirty"], out)
        rc, out = self.orch(*args, "--run-id", "remote-dirty", "--dirty")
        self.assertEqual(rc, 0, out)
        self.assertTrue(self.rows()[-1]["dirty"], out)
        self.git("restore", "file.txt", cwd=checkout)
        self.git("checkout", "-q", "--detach", head, cwd=checkout)
        rc, out = self.orch(*args, "--run-id", "same-checkout")
        self.assertEqual(rc, 0, out)
        self.assertFalse(self.rows()[-1]["dirty"], out)

    def test_review_rejects_unstable_or_credentialed_evidence_urls(self):
        checkout = self.review_checkout()
        base = self.review_commit(checkout, "base")
        head = self.review_commit(checkout, "reviewed")
        args = ("review-round", "--ref", "PR-7", "--repo-dir", checkout, "--base", base, "--head", head,
                "--run-id", "review-1", "--result", "clean")
        for url, reason in (
            ("https://example.invalid/result?token=fixture", "a query"),
            ("https://example.invalid/result#fixture", "a fragment"),
            ("https://test-bot:fixture@example.invalid/result", "credentials"),
        ):
            with self.subTest(url=url):
                rc, out = self.orch(*args, "--evidence", url)
                self.assertEqual(rc, 1, out)
                self.assertIn(f"URL contains {reason}", out)
                for secret in ("fixture", "token=", "test-bot"):
                    self.assertNotIn(secret, out)
                self.assertFalse(self.ledger.exists())

    def test_range_evidence_keeps_the_exact_head_attestation_gate(self):
        checkout = self.review_checkout()
        (checkout / ".agents").mkdir()
        (checkout / ".agents/orchestration.md").write_text("- Review-signal: status:cross-review\n")
        self.git("add", ".agents", cwd=checkout)
        base = self.review_commit(checkout, "base")
        self.set_target(checkout, base)
        head = self.review_commit(checkout, "first")
        self.review_attempts(cwd=checkout)
        rc, out = self.orch("review-round", "--ref", "PR-7", "--run-id", "review-1", "--repo-dir", checkout,
                            "--base", base, "--head", head, "--result", "clean", "--reviewer", "pool-b:gpt-6-2-sol@high",
                            "--implementer", "claude-sonnet-5-5", "--report", "https://example.invalid/reviews/1")
        self.assertEqual(rc, 0, out)
        land = ("land-check", "--ref", "PR-7", "--risk", "low", "--repo", checkout, "--base", base, "--head", head)
        self.assertEqual(self.orch(*land)[0], 3)
        signal = self.root / "attestation.json"
        evidence = dict(signal="status:cross-review", run_id="review-1", author_run_id="review-1",
                        provider="pool-b", model="gpt-6-2-sol", head=base, posted_by="reviewer")
        signal.write_text(json.dumps(evidence))
        self.assertEqual(self.orch(*land, "--attestation", signal)[0], 3)
        signal.write_text(json.dumps(dict(evidence, head=head)))
        self.assertEqual(self.orch(*land, "--attestation", signal)[0], 0)
    def test_third_findings_round_stops(self):
        for n in range(1, 4):
            rc, out = self.orch("review-round", "--repo", "app", "--ref", "PR-7", "--run-id", f"review-{n}",
                                "--result", "findings", "--finding-class", "regression-vs-base")
            self.assertEqual(rc, 0, out)
            self.assertEqual("review-round --cap" in out, n == 3)
        self.assertEqual(len(self.rows()), 3)

    def test_only_reproduced_blocking_classes_hold_at_the_cap(self):
        self.assets.write_text("preferences: {review: {max_rounds: 1}}\n")
        for kind in ("regression-vs-base", "security", "data-loss", "other"):
            with self.subTest(kind=kind):
                args = ("review-round", "--ref", kind, "--run-id", f"review-{kind}", "--result", "findings")
                rc, out = self.orch(*args, "--finding-class", f"{kind}=2", "--finding-class", kind)
                self.assertEqual(rc, 0, out)
                self.assertEqual(self.rows()[-1]["finding_classes"], {kind: 3})
                action = "group 3 follow-up finding(s) by cause; search topic issue; otherwise file one issue per verifiable cause; add 0 line(s) to Accepted risk" if kind == "other" else "run orch.py review-round --cap"
                self.assertIn("action: " + action, out)
                self.assertIn("action: " + action, self.orch(*args)[1])
        self.assertEqual(len(self.rows()), 4)
        for kind in ("security=0", "other=-2", "unknown", "other=two"):
            with self.subTest(kind=kind):
                self.assertEqual(self.orch("review-round", "--ref", "bad", "--run-id", "invalid",
                                           "--finding-class", kind)[0], 1)
        self.assertEqual(len(self.rows()), 4)
        rc, out = self.orch("review-round", "--ref", "unclassified", "--run-id", "review-1", "--result", "findings")
        self.assertEqual(rc, 0, out)
        self.assertIn("action: run orch.py review-round --cap", out)

    def test_review_cap_counts_issues_and_accepted_risks(self):
        self.assets.write_text("preferences: {review: {max_rounds: 1}}\n")
        args = ("review-round", "--ref", "PR-7", "--run-id", "review-1", "--result", "findings")
        rc, out = self.orch(*args, "--finding-class", "follow-up=2", "--finding-class", "accepted-risk",
                            "--finding-class", "accepted-risk=2")
        self.assertEqual(rc, 0, out)
        action = "action: group 2 follow-up finding(s) by cause; search topic issue; otherwise file one issue per verifiable cause; add 3 line(s) to Accepted risk in the PR body for PR-7"
        self.assertIn(action + ", then run orch.py land-check --ref PR-7", out)
        self.assertEqual(self.orch(*args)[1].splitlines()[-1], out.splitlines()[-1])
        self.assertEqual([r["finding_classes"] for r in self.rows()], [{"follow-up": 2, "accepted-risk": 3}])

        other = ("review-round", "--ref", "PR-8", "--run-id", "review-2", "--finding-class", "accepted-risk=2")
        rc, out = self.orch(*other)
        self.assertEqual(rc, 0, out)
        self.assertIn("action: group 0 follow-up finding(s) by cause; search topic issue; otherwise file one issue per verifiable cause; add 2 line(s) to Accepted risk", out)
        rc, out = self.orch("review-round", "--ref", "PR-9", "--run-id", "review-3",
                            "--finding-class", "accepted-risk", "--finding-class", "security")
        self.assertEqual(rc, 0, out)
        self.assertIn("action: run orch.py review-round --cap", out)

    def test_review_cap_can_require_issues_for_accepted_risks(self):
        self.assets.write_text("preferences: {review: {max_rounds: 1, after_cap_nonblocking: [follow-up]}}\n")
        args = ("review-round", "--repo", "app", "--ref", "PR-7", "--run-id", "review-1",
                "--finding-class", "accepted-risk=2")
        rc, out = self.orch(*args)
        self.assertEqual(rc, 0, out)
        self.assertIn("action: group 2 follow-up finding(s) by cause; search topic issue; otherwise file one issue per verifiable cause; add 0 line(s) to Accepted risk", out)
        target = self.root / "target"
        (target / ".agents").mkdir(parents=True)
        policy = target / ".agents/orchestration.md"
        policy.write_text('- Review-options: {"after_cap_nonblocking":["follow-up","accepted-risk"]}\n')
        rc, out = self.orch(*args, "--repo-dir", target)
        self.assertEqual(rc, 0, out)
        self.assertIn("action: group 0 follow-up finding(s) by cause; search topic issue; otherwise file one issue per verifiable cause; add 2 line(s) to Accepted risk", out)
        self.assets.write_text("preferences: {review: {max_rounds: 1}}\n")
        policy.write_text('- Review-options: {"after_cap_nonblocking":["follow-up"]}\n')
        self.assertIn("action: group 2 follow-up finding(s) by cause; search topic issue; otherwise file one issue per verifiable cause; add 0 line(s) to Accepted risk",
                      self.orch(*args, "--repo-dir", target)[1])
        self.assertEqual([r["finding_classes"] for r in self.rows()], [{"accepted-risk": 2}])

    def test_self_review_counts_passes_separately_and_stops_idempotently(self):
        for ref, pools in (("PR-1", ""), ("PR-2", "providers: [{id: first}]\n"),
                           ("PR-3", "providers: [{id: first}, {id: second}]\n")):
            with self.subTest(ref=ref):
                self.assets.write_text(pools)
                base = ("review-round", "--ref", ref)
                args = (*base, "--self", "--run-id")
                passes = (("pass-1", 1), ("pass-1", 1), ("pass-2", 2), ("pass-3", 2), ("pass-1", 2))
                for pass_id, expected in passes:
                    rc, out = self.orch(*args, pass_id)
                    self.assertEqual(rc, 0, out)
                    self.assertIn(f"self-review: {expected}/2", out)
                    self.assertEqual("action: stop self-review; request the cross-family review" in out, expected == 2)
                rc, out = self.orch(*base, "--run-id", f"{ref}-review-1", "--result", "findings")
                self.assertEqual(rc, 0, out)
                self.assertIn("round: 1/3", out)
                self.assertEqual([r["run_id"] for r in self.rows() if r["ref"] == ref], ["pass-1", "pass-2", f"{ref}-review-1"])

    def test_review_caps_obey_target_policy_and_validate_types(self):
        self.assets.write_text("preferences: {review: {max_rounds: 1, max_self_passes: 1, after_cap_blocking: [security]}}\n")
        self.assertEqual(self.orch("check")[0], 0)
        args = ("review-round", "--ref", "PR-7", "--run-id", "review-1", "--finding-class", "security")
        self.assertIn("action: run orch.py review-round --cap", self.orch(*args, "--repo", "app")[1])
        target = self.root / "target"
        (target / ".agents").mkdir(parents=True)
        policy = target / ".agents/orchestration.md"
        policy.write_text('- Repo-name: app\n- Review-options: {"max_rounds":2,"max_self_passes":0,"after_cap_blocking":["data-loss"]}\n')
        self.assertEqual(self.orch("policy", "--repo", target)[0], 0)
        self.assertIn("action: fix the findings and re-review the delta", self.orch(*args, "--repo-dir", target)[1])
        rc, out = self.orch("review-round", "--repo-dir", target, "--ref", "PR-7", "--self", "--run-id", "pass-1")
        self.assertEqual(rc, 0, out)
        self.assertIn("self-review: 0/0", out)
        self.assertEqual(len(self.rows()), 1)
        self.assets.write_text("preferences: {review: {max_self_passes: -1, after_cap_blocking: [other],"
                               " after_cap_nonblocking: [accepted-risk]}}\n")
        rc, out = self.orch("check", "--full")
        self.assertEqual(rc, 1, out)
        self.assertIn("preferences.review.max_self_passes", out)
        self.assertIn("preferences.review.after_cap_blocking", out)
        self.assertIn("preferences.review.after_cap_nonblocking", out)
        policy.write_text('- Review-options: {"after_cap_blocking":"security","max_self_passes":true}\n')
        self.assertEqual(self.orch("policy", "--repo", target)[0], 1)
        policy.write_text('- Review-options: {"after_cap_nonblocking":["follow-up","follow-up"]}\n')
        self.assertEqual(self.orch("policy", "--repo", target)[0], 1)

    def test_review_round_idempotence_and_stop_options(self):
        self.assets.write_text("preferences: {review: {stop_on_regression: false, max_rounds: 5}}\n")
        options = ("review-round", "--repo", "app", "--ref", "PR-7")
        self.assertIn("action: diff-check", self.orch(*options, "--text-only")[1])
        self.assertFalse(self.ledger.exists())
        self.assertIn("action: fix the findings", self.orch(*options, "--run-id", "first", "--result", "regression")[1])
        self.orch(*options, "--run-id", "first", "--result", "regression")
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(self.orch(*options, "--run-id", "first", "--result", "clean")[0], 1)
        self.assertIn("stop-and-redesign", self.orch(*options, "--run-id", "next", "--result", "design-gap")[1])

    def test_review_round_keeps_recorded_result_when_classifying(self):
        self.assets.write_text("preferences: {review: {max_rounds: 1, stop_on_regression: false}}\n")
        args = ("review-round", "--ref", "PR-7", "--run-id", "review-1")
        rc, out = self.orch(*args, "--result", "regression")
        self.assertEqual(rc, 0, out)
        self.assertIn("action: run orch.py review-round --cap", out)
        rc, out = self.orch(*args, "--finding-class", "follow-up")
        self.assertEqual(rc, 0, out)
        self.assertIn("round: 1/1", out)
        self.assertIn("action: group 1 follow-up finding", out)
        self.assertEqual(self.rows()[-1]["result"], "regression")
        clean = ("review-round", "--ref", "PR-8", "--run-id", "review-2")
        self.assertEqual(self.orch(*clean, "--result", "clean")[0], 0)
        before = self.rows()
        rc, out = self.orch(*clean, "--finding-class", "accepted-risk")
        self.assertEqual(rc, 1, out)
        self.assertIn("action: pass --finding-class for a review with findings", out)
        self.assertEqual(self.rows(), before)
        self.assertEqual(self.orch(*clean, "--result", "findings", "--finding-class", "follow-up")[0], 1)
        self.assertEqual(self.rows(), before)

    def test_refusal_retries_reworded_brief_then_switches(self):
        options = ("failure", 'stop_reason: "refusal"', "--role", "reviewer", "--ref", "PR-7", "--provider", "pool-a", "--model", "claude-sonnet-5-5")
        rc, out = self.orch(*options, "--run-id", "review-1")
        self.assertEqual(rc, 0, out)
        self.assertIn("retry on the same provider instance in the same thread: reword the brief", out)
        self.assertEqual(self.rows()[0]["category"], "refusal")
        self.assertEqual(self.rows()[0]["family"], "anthropic")
        self.orch(*options, "--run-id", "review-1")
        self.assertEqual(len(self.rows()), 1)
        rc, out = self.orch(*options, "--run-id", "review-2")
        self.assertEqual(rc, 0, out)
        self.assertIn("plus --role reviewer --exclude-provider pool-a, then follow its action line", out)

    def test_refusal_skips_matching_path_and_keeps_cross_family(self):
        self.assets.write_text("providers: [{id: pool-a, policy: spend-first}, {id: pool-b, policy: preserve}]\n")
        (self.root / ".agents").mkdir()
        policy = self.root / ".agents/orchestration.md"
        policy.write_text('- Review-skip: pool-a -> auth/**/*.py\n- Refusal: {"retries":0}\n')
        rc, out = self.orch("failure", 'stop_reason: "refusal"', "--role", "reviewer", "--provider", "pool-a", "--model", "claude-sonnet-5-5",
                            "--ref", "PR-7", "--run-id", "review-1")
        self.assertEqual(rc, 0, out)
        self.assertIn("plus --role reviewer --exclude-provider pool-a, then follow its action line", out)
        args = ("select", "--role", "reviewer", "--risk", "low", "--complexity", "standard",
                "--implementer", "gpt-6-2-sol", "--available", "pool-a:claude-sonnet-5-5,pool-b:claude-sonnet-5-5")
        self.assertIn("dispatch reviewer pool-a", self.orch(*args)[1])
        rc, out = self.orch(*args, "--paths", r".\auth\token.py")
        self.assertEqual(rc, 0, out)
        self.assertIn("dispatch reviewer pool-b", out)
        self.assertNotIn("reviewer degraded", out)
        policy.write_text("- Review-skip: pool-a -> auth/*.py\n")
        self.assertIn("dispatch reviewer pool-a", self.orch(*args, "--paths", "auth/deep/token.py")[1])

    def test_refusals_require_structured_fields_and_extend_local_catalog(self):
        (self.root / "catalog.local.yaml").write_text("refusal_patterns: {anthropic: [custom_block]}\n")
        args = ("--ref", "PR-7", "--run-id", "review-1")
        for provider, message in (("codex", "TypeError: content_filter() failed"),
                                  ("antigravity", "context length exceeded while reading blocklist.json")):
            rc, out = self.orch("failure", message, "--role", "reviewer", "--provider", provider, *args)
            self.assertEqual(rc, 0, out)
            self.assertNotEqual(self.rows()[-1]["category"], "refusal")
        for provider, message in (("codex", "finish_reason: content_filter"), ("antigravity", "finishReason: PROHIBITED_CONTENT"),
                                  ("claudeAgent", 'stop_reason: "refusal"'), ("claudeAgent", "code: custom_block")):
            rc, out = self.orch("failure", message, "--role", "reviewer", "--provider", provider, "--ref", message.split()[-1])
            self.assertEqual(rc, 0, out)
            self.assertEqual(self.rows()[-1]["category"], "refusal", out)

    def test_refusals_match_complete_values_in_dotted_sdk_fields(self):
        cases = (
            ("codex", "choice.finish_reason=content_filter", True),
            ("antigravity", "candidate.finishReason=PROHIBITED_CONTENT", True),
            ("claudeAgent", 'message.stop_reason="refusal"', True),
            ("codex", "error.code: content_policy_violation", True),
            ("codex", 'code: "content_filter helper failed"', False),
            ("codex", "type=content_filter.NotAllowed", False),
            ("claudeAgent", "code=refusal()", False),
            ("claudeAgent", "code='refusal\"", False),
        )
        for i, (provider, message, refusal) in enumerate(cases):
            with self.subTest(message=message):
                rc, out = self.orch("failure", message, "--role", "reviewer", "--provider", provider, "--ref", f"PR-{i}")
                self.assertEqual(rc, 0, out)
                self.assertEqual(self.rows()[-1]["category"] == "refusal", refusal, out)

    def test_refusal_reports_unreadable_ledger(self):
        original = b"\xff\xfe\xfd"
        self.ledger.write_bytes(original)
        rc, out = self.orch("failure", 'stop_reason: "refusal"', "--role", "reviewer", "--provider", "claudeAgent", "--ref", "PR-7")
        self.assertEqual(rc, 1, out)
        self.assertEqual(out.splitlines()[-1], "action: restore ledger access and rerun failure to determine whether a retry remains")
        self.assertEqual(self.ledger.read_bytes(), original)

    def review_attempts(self, *, ref="PR-7", implementer="claude-sonnet-5-5", reviewer="gpt-6-2-sol", cwd=None):
        for role, provider, model in (("implementer", "pool-a", implementer), ("reviewer", "pool-b", reviewer)):
            observed = f"{provider}:{model}@high"
            rc, out = self.orch("log", "--event", "select", "--ref", ref, "--role", role, "--complexity", "standard",
                                "--risk", "low", "--provider", provider, "--model", model, "--effort", "high",
                                "--requested", observed, "--effective", observed, cwd=cwd)
            self.assertEqual(rc, 0, out)

    def test_reviewer_attestation_checks_actual_review_and_exact_head(self):
        (self.root / ".agents").mkdir()
        (self.root / ".agents/orchestration.md").write_text("- Review-signal: status:cross-review\n", encoding="utf-8")
        head = "a" * 40
        rc, out = self.orch("land-check", "--ref", "PR-7", "--risk", "low")
        self.assertEqual(rc, 3, out)
        rc, out = self.orch("review-round", "--ref", "PR-7", "--run-id", "review-1", "--result", "clean", "--head", head,
                            "--reviewer", "pool-b/gpt-6.2-sol @ high", "--implementer", "claude-sonnet-5-5")
        self.assertEqual(rc, 0, out)
        signal = self.root / "attestation.json"
        signal.write_text(json.dumps(dict(signal="status:cross-review", run_id="review-1", author_run_id="review-1",
                                          provider="pool-b", model="gpt-6-2-sol", head=head, posted_by="reviewer")))
        land = ("land-check", "--ref", "PR-7", "--risk", "low", "--attestation", signal)
        self.assertEqual(self.orch(*land, "--head", head)[0], 3)
        self.review_attempts(implementer="gpt-6-2-sol")
        self.assertEqual(self.orch(*land, "--head", head)[0], 3)
        self.review_attempts()
        signal.write_text(json.dumps({**json.loads(signal.read_text()), "model": "gpt-6.2-sol", "head": head.upper()}))
        self.assert_unknown_target(*land, "--head", head)
        self.assertEqual(self.orch(*land, "--head", "b" * 40)[0], 3)
        evidence = json.loads(signal.read_text())
        signal.write_text(json.dumps({**evidence, "author_run_id": "lead"}))
        self.assertEqual(self.orch(*land, "--head", head)[0], 3)
        self.orch("review-round", "--ref", "PR-7", "--run-id", "review-2", "--result", "findings")
        signal.write_text(json.dumps(evidence))
        self.assertEqual(self.orch(*land, "--head", head)[0], 3)

    def test_at_cap_follow_ups_keep_the_exact_head_attestation_gate(self):
        (self.root / ".agents").mkdir()
        (self.root / ".agents/orchestration.md").write_text('- Review-signal: status:cross-review\n- Review-options: {"max_rounds":1}\n')
        self.review_attempts()
        head = "a" * 40
        args = ("review-round", "--ref", "PR-7", "--result", "findings", "--head", head,
                "--reviewer", "pool-b:gpt-6-2-sol@high", "--implementer", "claude-sonnet-5-5")
        signal = self.root / "attestation.json"
        evidence = dict(signal="status:cross-review", run_id="review-1", author_run_id="review-1",
                        provider="pool-b", model="gpt-6-2-sol", head=head, posted_by="reviewer")
        signal.write_text(json.dumps(evidence))
        land = ("land-check", "--ref", "PR-7", "--risk", "low", "--attestation", signal)
        snapshot = self.plans / "active.threads.json"
        snapshot.write_text(json.dumps(dict(repo=self.root.name, threads=[
            dict(id="worker", ref="PR-7", role="implementer", state="running")])))
        rc, out = self.orch(*args, "--run-id", "review-1")
        self.assertEqual(rc, 0, out)
        self.assertIn("action: run orch.py review-round --cap", out)
        self.assertEqual(self.orch(*land, "--head", head)[0], 3)
        rc, out = self.orch(*args, "--run-id", "review-1", "--finding-class", "accepted-risk")
        self.assertEqual(rc, 0, out)
        self.assertIn("action: group 0 follow-up finding(s) by cause; search topic issue; otherwise file one issue per verifiable cause; add 1 line(s) to Accepted risk", out)
        self.assert_unknown_target(*land, "--head", head)
        self.assertEqual(self.orch(*land, "--head", "b" * 40)[0], 3)
        self.assertNotIn("require redesign", self.orch("tick", snapshot)[1])
        rc, out = self.orch(*args, "--run-id", "review-2", "--finding-class", "data-loss")
        self.assertEqual(rc, 1, out)
        self.assertIn("action: run orch.py review-round --cap", out)
        signal.write_text(json.dumps({**evidence, "run_id": "review-2", "author_run_id": "review-2"}))
        self.assertEqual(self.orch(*land, "--head", head)[0], 3)

    def test_design_gaps_and_regressions_still_block_at_the_cap(self):
        self.orch = bind_orch(ORCH, self.root, "--assets", str(self.assets), "--now", NOW)
        (self.root / ".agents").mkdir()
        (self.root / ".agents/orchestration.md").write_text(
            '- Review-signal: status:cross-review\n- Review-options: {"max_rounds":1,"stop_on_regression":true}\n')
        signal = self.root / "attestation.json"
        self.publish_policy()
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "--allow-empty", "-qm", "Candidate")
        head = self.git("rev-parse", "HEAD")
        cases = [(result, kind) for result in ("design-gap", "regression") for kind in (None, "accepted-risk", "follow-up")]
        for i, (result, kind) in enumerate(cases):
            ref = f"PR-{i + 10}"
            signal.write_text(json.dumps(dict(signal="status:cross-review", run_id=ref, author_run_id=ref,
                                              provider="pool-b", model="gpt-6-2-sol", head=head, posted_by="reviewer")))
            self.review_attempts(ref=ref)
            snapshot = self.plans / f"cap-{i}.threads.json"
            snapshot.write_text(json.dumps(dict(repo=self.root.name, threads=[
                dict(id="worker", ref=ref, role="implementer", state="running")])))
            review = ("review-round", "--ref", ref, "--run-id", ref, "--result", result, "--head", head,
                      "--reviewer", "pool-b:gpt-6-2-sol@high", "--implementer", "claude-sonnet-5-5", *(("--finding-class", kind) if kind else ()))
            land = ("land-check", "--ref", ref, "--risk", "low", "--head", head, "--attestation", signal)
            checks = ((review, 0, "action: run orch.py review-round --cap"),
                      (("tick", snapshot), 0, "1 review rounds require redesign"),
                      (land, 3, "action: hold landing"))
            for argv, expected_rc, expected_out in checks:
                with self.subTest(result=result, finding_class=kind, command=argv[0]):
                    rc, out = self.orch(*argv)
                    self.assertEqual(rc, expected_rc, out)
                    self.assertIn(expected_out, out)

    def test_attested_landing_applies_strictest_defaults_for_invalid_review_options(self):
        """Row 12 (#991 amendment 6): warn and apply the strictest defaults, so a cross-family review lands."""
        self.assets.write_text("preferences: {review: {max_rounds: 1, after_cap_blocking: []}}\n")
        (self.root / ".agents").mkdir()
        policy, signal = self.root / ".agents/orchestration.md", self.root / "attestation.json"
        signal_policy, invalid = "- Review-signal: status:cross-review\n", '- Review-options: {"after_cap_blocking":["data_loss"]}\n'
        policy.write_text(signal_policy)
        unknown = ("land-check", "--ref", "PR-7", "--risk", "low", "--head", "a" * 40)
        self.assert_unknown_target(*unknown)
        for number, text in enumerate((signal_policy + invalid, "- Review-signal: none\n" + invalid), 7):
            ref, run = f"PR-{number}", f"review-{number}"
            policy.write_text(text)
            self.publish_policy()
            base = self.git("rev-parse", "HEAD")
            self.git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "--allow-empty", "-qm", "Head")
            head = self.git("rev-parse", "HEAD")
            self.review_attempts(ref=ref)
            span = ("--ref", ref, "--base", base, "--head", head)
            for argv in (("scope", *span, "--author", "pool-a:claude-sonnet-5-5@high", "--author-role", "orchestrator"),
                         ("review-round", *span, "--run-id", run, "--finding-class", "follow-up", "--evidence",
                          "checks:green", "--reviewer", "pool-b:gpt-6-2-sol@high", "--implementer", "claude-sonnet-5-5")):
                self.assertEqual(self.orch(*argv)[0], 0, argv[0])
            signal.write_text(json.dumps(dict(signal="status:cross-review", run_id=run, author_run_id=run,
                                              provider="pool-b", model="gpt-6-2-sol", head=head, posted_by="reviewer")))
            rc, out = self.orch("land-check", *span, "--risk", "low", "--attestation", signal)
            self.assertEqual(rc, 0, out)
            self.assertIn("warning: repair Review-options in repo policy", out)
            self.assertIn("action: land now", out)
        self.git("remote", "remove", "origin")
        self.assert_unknown_target(*unknown)

    def test_review_signal_relay_requires_policy_and_recorded_report(self):
        (self.root / ".agents").mkdir()
        policy = self.root / ".agents/orchestration.md"
        policy.write_text("- Review-signal: label:cross review\n")
        head = "a" * 40
        link = "https://example.invalid/runs/1"
        self.review_attempts(implementer="gpt-6-2-sol", reviewer="claude-sonnet-5-5")
        self.assertEqual(self.orch("review-round", "--ref", "PR-7", "--run-id", "review-1", "--result", "clean", "--head", head,
                                   "--reviewer", "pool-b:claude-sonnet-5-5@high", "--implementer", "gpt-6-2-sol", "--report", link)[0], 0)
        signal = self.root / "attestation.json"
        evidence = dict(signal="label:cross review", run_id="review-1", posted_by="orchestrator", report=link,
                        provider="pool-b", model="claude-sonnet-5-5", head=head)
        signal.write_text(json.dumps(evidence))
        land = ("land-check", "--ref", "PR-7", "--risk", "low", "--attestation", signal, "--head", head)
        self.assertEqual(self.orch(*land)[0], 3)
        policy.write_text(policy.read_text() + "- Review-attest: orchestrator-with-run-id\n")
        self.assert_unknown_target(*land)
        signal.write_text(json.dumps({**evidence, "provider": "pool-a"}))
        self.assertEqual(self.orch(*land)[0], 3)

    def test_invalid_review_settings_fail_closed_and_check_names_them(self):
        self.assets.write_text("""preferences:
  review: {signal: 'status:', attest: invalid, stop_on_regression: never, max_rounds: false}
  refusal: {retries: -1}
  rebalance: invalid
  worker_self_review: complex
""")
        (self.root / "catalog.local.yaml").write_text("refusal_patterns: {google: ['[']}\n")
        self.assertEqual(self.orch("land-check", "--ref", "PR-7", "--risk", "low")[0], 3)
        rc, out = self.orch("check", "--full")
        self.assertEqual(rc, 1, out)
        for key in ("review.signal", "review.attest", "review.stop_on_regression", "review.max_rounds", "refusal.retries",
                    "rebalance", "worker_self_review", "refusal_patterns"):
            self.assertIn(key, out)

    def test_review_round_targets_repo_and_enriches_without_adding_round(self):
        target = self.root / "target"
        (target / ".agents").mkdir(parents=True)
        (target / ".agents/orchestration.md").write_text('- Repo-name: app\n- Review-options: {"max_rounds":1}\n')
        args = ("review-round", "--repo-dir", target, "--ref", "PR-2")
        self.assertEqual(self.orch(*args, "--text-only", "--run-id", "first", "--result", "findings")[0], 1)
        self.assertIn("review-round --cap", self.orch(*args, "--run-id", "first", "--result", "findings",
                                                    "--finding-class", "regression-vs-base")[1])
        self.assertEqual(self.rows()[0]["repo"], "app")
        out = self.orch(*args, "--run-id", "first", "--result", "findings", "--head", "b" * 40,
                        "--reviewer", "pool-b:gpt-6-2-sol@high", "--implementer", "claude-sonnet-5-5")[1]
        self.assertIn("round: 1/1", out)
        snapshot = self.plans / "review.threads.json"
        snapshot.write_text(json.dumps(dict(repo="app", threads=[dict(id="lead", ref="PR-2", role="orchestrator", state="idle")])))
        self.assertIn("review rounds", self.orch("tick", snapshot, "--repo", target)[1])
        rc, out = self.orch(*args, "--run-id", "second", "--result", "clean")
        self.assertEqual(rc, 1, out)
        self.assertIn("action: run orch.py review-round --cap", out)

    def test_review_round_treats_repo_as_name_even_when_a_subdirectory_exists(self):
        self.git("init", "-q")
        self.git("remote", "add", "origin", "https://example.invalid/team/monorepo.git")
        (self.root / "app").mkdir()
        (self.root / ".agents").mkdir()
        (self.root / ".agents/orchestration.md").write_text('- Review-options: {"max_rounds":1}\n')
        self.git("add", ".agents")
        self.set_target(self.root, self.review_commit(self.root, "base"))
        args = ("review-round", "--ref", "PR-9", "--result", "findings", "--run-id", "review-1")
        rc, out = self.orch(*args, "--repo", "app")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.rows()[0]["repo"], "app")
        self.assertIn("round: 1/3", out)
        self.assertIn("round: 1/1", self.orch(*args[:-1], "review-2", "--repo", "monorepo")[1])
        self.assertEqual(self.orch(*args, "--repo", "./app")[0], 1)

    def test_launch_targets_repo_for_worker_and_reviewer_policy(self):
        target = self.root / "target"
        (target / ".agents").mkdir(parents=True)
        (target / ".agents/orchestration.md").write_text("- Worker-self-review: full\n- Review-skip: claudeAgent -> auth/**\n")
        specs = self.root / "specs"
        specs.mkdir()
        spec = specs / "example.launch.yaml"
        payload = self.root / "payload.json"
        (specs / "brief.md").write_text("A brief.\n")
        for role in ("implementer", "orchestrator", "reviewer"):
            spec.write_text(f"version: 1\nrole: {role}\ntitle: Example\nrepo: ../target\nbrief: brief.md\n"
                            "rubric: {size: 0, uncertainty: 0, deps: 0, consequences: 0, verification: 0, coordination: 0}\n"
                            + ("implementer: gpt-6-2-sol\n" if role == "reviewer" else ""))
            args = ("launch", spec, "--out", payload, "--no-probe", "--available", "codex:gpt-6-2-sol,claudeAgent:claude-sonnet-5-5")
            if role == "reviewer":
                rc, out = self.orch(*args)
                self.assertEqual(rc, 0, out)
                self.assertEqual(json.loads(payload.read_text())["modelSelection"]["instanceId"], "claudeAgent")
                rc, out = self.orch(*args, "--paths", "auth/file.py", "--exclude-provider", "codex")
                self.assertEqual(rc, 3, out)
            else:
                rc, out = self.orch(*args, "--exclude-provider", "codex")
                self.assertEqual(rc, 0, out)
                data = json.loads(payload.read_text())
                self.assertEqual(data["modelSelection"]["instanceId"], "claudeAgent")
                if role == "implementer":
                    self.assertIn("worker self-review: full", data["message"])

    def test_launch_uses_subdirectory_policy_over_root(self):
        target = self.review_checkout()
        (target / "AGENTS.md").write_text("## Orchestration\n- Worker-self-review: cheap\n")
        nested = target / "nested"
        nested.mkdir()
        (nested / "AGENTS.md").write_text(
            "## Orchestration\n- Worker-self-review: full\n- Review-skip: claudeAgent -> auth/**\n")
        spec = self.root / "example.launch.yaml"
        (self.root / "brief.md").write_text("A brief.\n")
        payload = self.root / "payload.json"
        for role in ("implementer", "reviewer"):
            with self.subTest(role=role):
                self._assert_subdirectory_launch(role, spec, payload)

    def test_launch_without_repo_uses_root_policy_from_subdirectory(self):
        target = self.review_checkout()
        (target / "AGENTS.md").write_text("## Orchestration\n- Review-skip: claudeAgent -> auth/**\n")
        nested = target / "nested"
        nested.mkdir()
        (nested / "AGENTS.md").write_text("## Orchestration\n- Worker-self-review: cheap\n")
        spec = self.root / "example.launch.yaml"
        (self.root / "brief.md").write_text("A brief.\n")
        spec.write_text("version: 1\nrole: reviewer\ntitle: Example\nbrief: brief.md\nimplementer: gpt-6-2-sol\n"
                        "rubric: {size: 0, uncertainty: 0, deps: 0, consequences: 0, verification: 0, coordination: 0}\n")
        rc, out = self.orch("launch", spec, "--out", self.root / "payload.json", "--no-probe", "--available",
                            "codex:gpt-6-2-sol,claudeAgent:claude-sonnet-5-5", "--exclude-provider", "codex",
                            "--paths", "auth/file.py", cwd=nested)
        # Without an explicit checkout, the repository root's policy applies, as policy and prod-check show.
        self.assertEqual(rc, 3, out)

    def _assert_subdirectory_launch(self, role, spec, payload):
        spec.write_text(f"version: 1\nrole: {role}\ntitle: Example\nrepo: example/nested\nbrief: brief.md\n"
                        "rubric: {size: 0, uncertainty: 0, deps: 0, consequences: 0, verification: 0, coordination: 0}\n"
                        + ("implementer: gpt-6-2-sol\n" if role == "reviewer" else ""))
        args = ("launch", spec, "--out", payload, "--no-probe", "--available",
                "codex:gpt-6-2-sol,claudeAgent:claude-sonnet-5-5", "--exclude-provider", "codex")
        if role == "implementer":
            rc, out = self.orch(*args)
            self.assertEqual(rc, 0, out)
            self.assertIn("worker self-review: full", json.loads(payload.read_text())["message"])
        else:
            rc, out = self.orch(*args, "--paths", "auth/file.py")
            self.assertEqual(rc, 3, out)

    def test_rebalance_preserves_effort_and_matches_exact_model(self):
        self.assets.write_text("providers:\n  - id: reserve\n    policy: preserve\n  - id: first\n    policy: spend-first\n")
        snapshot = self.plans / "work.threads.json"
        snapshot.write_text(json.dumps(dict(repo="app", threads=[dict(id="worker-1", ref="PR-7", role="implementer",
                                    state="running", current="reserve:claude-sonnet-5-5@high", can_switch=True)])))
        rc, out = self.orch("rebalance", snapshot, "--available", "reserve:claude-sonnet-5-5,first:claude-sonnet-5-5")
        self.assertEqual(rc, 0, out)
        self.assertIn("first:claude-sonnet-5-5@high", out)
        self.assertIn("action: suggest", out)
        self.assertIn("ok: no better instance", self.orch("rebalance", snapshot, "--available", "reserve:claude-sonnet-5-5")[1])
        (self.root / ".agents").mkdir()
        policy = self.root / ".agents/orchestration.md"
        policy.write_text("- Rebalance: auto\n")
        available = "reserve:claude-sonnet-5-5,first:claude-sonnet-5-5,other:gpt-6-2-sol"
        self.assertIn("action: suggest", self.orch("rebalance", snapshot, "--available", available)[1])
        data = json.loads(snapshot.read_text())
        data["threads"][0].update(state="idle", current="reserve/claude-sonnet-5-5 @ high")
        snapshot.write_text(json.dumps(data))
        self.assertIn("action: apply the marked moves", self.orch("rebalance", snapshot, "--available", available)[1])
        data["threads"][0]["can_switch"] = False
        snapshot.write_text(json.dumps(data))
        self.assertIn("action: suggest", self.orch("rebalance", snapshot, "--available", available)[1])
        data["threads"][0]["current"] = "first:claude-sonnet-5-5@high"
        snapshot.write_text(json.dumps(data))
        self.assertIn("ok: no better instance", self.orch("rebalance", snapshot, "--available", "reserve:claude-sonnet-5-5")[1])
        self.assertEqual(self.orch("rebalance", snapshot, "--available", "not-a-pair")[0], 1)
        self.assets.write_text("preferences: {tier_floors: null}\n")
        rc, out = self.orch("rebalance", snapshot, "--available", available)
        self.assertEqual(rc, 0, out)
        self.assets.write_text("preferences: {tier_floors: {T3: invalid}}\n")
        self.assertIn("fix preferences.tier_floors", self.orch("rebalance", snapshot, "--available", available)[1])
        policy.write_text("- Rebalance: off\n")
        self.assertIn("ok: rebalancing is off", self.orch("rebalance", snapshot, "--available", available)[1])
