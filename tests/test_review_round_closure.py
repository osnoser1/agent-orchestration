"""Exercise review-round closure and land-check on committed ranges."""

import json
import shlex
import subprocess
from pathlib import Path
import unittest
from unittest import mock

from tests._isolation import isolate_module
from tests._orch_test_support import orch
from tests.test_land_receipts import ReceiptFixture
from tools import behaviour

setUpModule = isolate_module


class ReviewRoundClosure(ReceiptFixture, unittest.TestCase):
    def test_review_records_merge_base_when_target_has_a_release_commit(self):
        tip = behaviour.fixture_target_advance(self.checkout, self.env, self.base, self.head)
        behaviour.fixture_target(self.checkout, self.env, tip)

        self.scope()
        report = self.record("feature-review", self.head, base=tip)
        landing = self.land(rc=3)
        self.assertNotIn("review evidence: stale", landing)
        self.assertIn(f"review base: {tip} -> {self.base} (merge-base)", report)
        self.assertIn("review receipt: cross-family", landing)
        self.assertIn("target moved since the branch base", landing)
        self.record("feature-review", self.head, base=self.base)

    def test_divergent_base_without_fetched_target_holds_before_recording(self):
        tip = behaviour.fixture_target_advance(self.checkout, self.env, self.base, self.head)
        self.git("symbolic-ref", "--delete", "refs/remotes/origin/HEAD")

        out = self.record("unverified", self.head, base=tip, rc=1)
        self.assertIn(f"unique fetched target tip (merge-base {self.base})", out)
        self.assertIn(f"--head {self.head}", out)
        self.assertIn('--base "$REVIEW_BASE"', out)
        self.assertFalse(self.ledger.exists())

    def test_shallow_review_range_reports_unshallow_and_retry(self):
        tip = behaviour.fixture_target_advance(self.checkout, self.env, self.base, self.head)
        behaviour.fixture_target(self.checkout, self.env, tip)
        (self.checkout / ".git/shallow").write_text(self.head + "\n")

        out = self.record("shallow", self.head, base=tip, rc=1)
        self.assertIn(f"no unique merge-base for {tip}..{self.head}", out)
        self.assertIn(f"git -C {self.checkout} fetch --unshallow", out)
        self.assertIn(f'orch.py review-round --repo-dir {self.checkout}', out)
        self.assertIn(f"--head {self.head}", out)
        self.assertIn('--base "$REVIEW_BASE"', out)
        self.assertFalse(self.ledger.exists())

    def test_text_only_delta_accepts_fragments_and_rejects_code(self):
        self.configure_target('- Repo-name: example\n'
                               '- Review-options: {"changelog_fragment_dir": "changes"}\n')
        prior = self.head
        self.record("initial", prior)
        fragment = self.checkout / "changes" / "note.md"
        fragment.parent.mkdir()
        fragment.write_text("Clarify the release note.\n")
        self.git("add", "changes")
        self.git("commit", "-qm", "Clarify release note")
        args = ("review-round", "--repo-dir", str(self.checkout), "--ref", self.ref, "--text-only",
                "--base", self.base, "--delta-from", prior, "--head")
        text_head = self.git("rev-parse", "HEAD")
        out = self.cli(*args, text_head)
        self.assertIn("action: diff-check", out)
        self.assertIn(f"{prior}..{text_head}", out)
        self.range = ["--base", self.base, "--head", text_head]
        self.assertIn("review evidence: text-only delta", self.land(risk="low"))
        tip = behaviour.fixture_target_advance(self.checkout, self.env, self.base, text_head)
        behaviour.fixture_target(self.checkout, self.env, tip)
        advanced_args = tuple(tip if arg == self.base else arg for arg in args)
        out = self.cli(*advanced_args, text_head)
        self.assertIn(f"review base: {tip} -> {self.base} (merge-base)", out)
        self.assertIn(f"action: diff-check {prior}..{text_head}", out)
        behaviour.fixture_target(self.checkout, self.env, self.base)
        self.advance_policy('- Repo-name: example\n'
                               '- Review-options: {"changelog_fragment_dir": "changes", "text_only_paths": []}\n')
        self.assertIn("text_only_paths is explicitly set to []", self.cli(*args, text_head, rc=1))
        self.assertIn("re-review the delta", self.land(risk="low", rc=3))
        self.advance_policy('- Repo-name: example\n'
                               '- Review-options: {"text_only_paths": ["changes/"]}\n')
        code_head = self.advance("Change application code")
        out = self.cli(*args, code_head, rc=1)
        self.assertIn("action: index.txt", out)
        self.assertIn(f"--base {self.base} --head {code_head} --delta-from {prior}", out)
        self.assertIn('--from-report "$REVIEW_REPORT_FILE"', out)

    def test_fragment_front_matter_requires_normal_delta_review(self):
        self.check_fragment_front_matter("")

    def test_fragment_front_matter_with_bom_requires_normal_delta_review(self):
        self.check_fragment_front_matter("\ufeff")

    def check_fragment_front_matter(self, prefix):
        self.configure_target('- Repo-name: example\n- Review-options: {"text_only_paths": ["changes/"]}\n')
        fragment = self.checkout / "changes" / "note.md"
        fragment.parent.mkdir()
        fragment.write_text(prefix + "---\nbump: patch\n---\n- Initial text.\n")
        self.git("add", "changes")
        self.git("commit", "-qm", "Add fragment")
        prior = self.git("rev-parse", "HEAD")
        self.record("initial", prior)
        args = ("review-round", "--repo-dir", str(self.checkout), "--ref", self.ref, "--text-only",
                "--base", self.base, "--delta-from", prior, "--head")
        fragment.write_text(prefix + "---\nbump: patch\n---\n- Clarified text.\n")
        self.git("commit", "-qam", "Clarify fragment")
        self.assertIn("action: diff-check", self.cli(*args, self.git("rev-parse", "HEAD")))
        fragment.write_text(prefix + "---\nbump: minor\n---\n- Clarified text.\n")
        self.git("commit", "-qam", "Change bump")
        head = self.git("rev-parse", "HEAD")
        command = f"--base {self.base} --head {head} --delta-from {prior}"
        self.range = ["--base", self.base, "--head", head]
        for output in (self.cli(*args, head, rc=1), self.land(risk="low", rc=3)):
            self.assertIn("changes/note.md", output)
            self.assertIn("bump", output)
            self.assertIn(command, output)

    def test_text_only_rejections_explain_the_specific_precondition(self):
        prior = self.head
        self.record("initial", prior)
        head = self.advance("Change application code")
        args = ("review-round", "--repo-dir", str(self.checkout), "--ref", self.ref, "--text-only")

        def action(base=self.base, current=head, previous=prior):
            output = self.cli(*args, "--base", base, "--head", current, "--delta-from", previous, rc=1)
            self.assertNotIn("None", output)
            self.assertIn("action:", output)
            return output

        self.assertIn("neither text_only_paths nor a changelog fragment directory is configured", action())
        self.advance_policy('- Repo-name: example\n- Review-options: {"text_only_paths": true}\n')
        self.assertIn('repair Review-options', action())
        self.assertIn('"text_only_paths": true', action())
        self.advance_policy('- Repo-name: example\n- Review-options: {"text_only_paths": ["changes/"]}\n')
        self.assertIn(f"head {prior} equals the prior head", action(current=prior))
        self.assertIn("not a descendant", action(current=self.base))
        self.assertIn("no prior review row", action(previous=self.base))
        self.assertIn("cannot resolve base", action(base="a" * 40))

    def test_brief_resolves_reviewer_suite_preference(self):
        args = ("review-round", "--repo-dir", str(self.checkout), "--ref", self.ref, "--brief")
        out = self.cli(*args)
        self.assertIn(f"review head: {self.head}", out)
        self.assertIn("advisory: CI read unavailable (non-GitHub PR ref EX-7)", out)
        self.assertEqual(out.count("action:"), 1)
        self.assertIn("action: have the reviewer run the suites", out)
        self.assertIn("reviewer_runs_ci_suites: false", out)
        Path(self.env["AGENT_ORCHESTRATION_ASSETS"]).write_text(
            "preferences: {review: {reviewer_runs_ci_suites: true}}\n")
        self.assertIn("reviewer_runs_ci_suites: true", self.cli(*args))
        self.advance_policy('- Repo-name: example\n- Review-options: {"reviewer_runs_ci_suites": false}\n')
        self.assertIn("reviewer_runs_ci_suites: false", self.cli(*args))

    def test_github_checks_use_only_success_from_the_review_head(self):
        data = {"headRefOid": self.head, "statusCheckRollup": [
            {"name": "Unit tests", "conclusion": "SUCCESS"},
            {"context": "Build", "state": "SUCCESS", "isRequired": True},
            {"name": "Integration tests", "conclusion": "SKIPPED", "isRequired": False},
            {"context": "Lint", "state": "FAILURE"},
            {"name": "Lint", "conclusion": "SUCCESS"},
            {"name": "Unknown", "conclusion": "SUCCESS"},
            {"name": "Unknown"},
            {"name": "Unit tests", "conclusion": "SUCCESS"},
        ]}
        item = orch.ForgeItem("github.com/example/project", "42")
        adapter = orch._sibling_module("orch_landing")
        with mock.patch.object(adapter.subprocess, "run") as gh:
            gh.return_value.stdout = json.dumps(data)
            read = orch._review_rounds._passed_github_checks
            self.assertEqual(read(orch, item, self.head), (["Build", "Unit tests"], None))
            self.assertEqual(adapter.github_check_evidence(item, self.head), ([
                {"name": "Build", "status": "passed", "required": True},
                {"name": "Integration tests", "status": "skipped", "required": False},
                {"name": "Lint", "status": "failed"},
                {"name": "Unit tests", "status": "passed"},
                {"name": "Unknown", "status": "pending"},
            ], None))
            self.assertEqual(read(orch, item, self.base), ([], f"stale head {self.head}"))
            gh.return_value.stdout = json.dumps({"headRefOid": self.head, "statusCheckRollup": []})
            self.assertEqual(read(orch, item, self.head), ([], None))
            gh.side_effect = subprocess.CalledProcessError(1, "gh")
            self.assertEqual(read(orch, item, self.head), ([], "gh exit 1"))
            gh.side_effect = subprocess.TimeoutExpired("gh", 15)
            self.assertEqual(read(orch, item, self.head), ([], "gh timed out after 15 seconds"))

    def test_round_one_follow_ups_allow_landing(self):
        self.scope()
        out = self.record("follow-ups", self.head, "--finding-class", "follow-up", result="findings")
        self.assertIn("round: 1/3", out)
        self.assertIn("group 1 follow-up finding(s)", out)
        command = shlex.split(out.split("then run ")[-1])
        self.assertEqual(command[:2], ["orch.py", "land-check"])
        self.assertIn("action: land now", self.cli(*("low" if arg == "$REVIEW_RISK" else arg for arg in command[1:])))

    def test_mixed_findings_still_hold(self):
        self.record("mixed", self.head, "--finding-class", "follow-up", "--finding-class", "security",
                    result="findings")
        self.assertIn("review findings: mixed", self.land(risk="low", rc=3))

    def test_existing_blocking_findings_cannot_clear_landing_at_the_cap(self):
        self.review_limit(1)
        self.scope()
        self.record("historical", self.head, "--finding-class", "accepted-risk", result="findings")
        rows = [json.loads(line) for line in self.ledger.read_text().splitlines()]
        review = next(row for row in rows if row["event"] == "review-round")
        for kind in ("false-pass", "hang"):
            with self.subTest(kind=kind):
                review["finding_classes"] = {kind: 1, "accepted-risk": 1}
                self.ledger.write_text("".join(json.dumps(row) + "\n" for row in rows))
                out = self.land(risk="low", rc=3)
                self.assertIn("hold landing; run orch.py review-round --cap", out)

    def test_policy_can_keep_the_pre_cap_hold(self):
        assets = Path(self.env["AGENT_ORCHESTRATION_ASSETS"])
        self.configure_target("- Repo-name: example\n")
        self.record("follow-ups", self.head, "--finding-class", "follow-up", result="findings")
        assets.write_text("preferences: {review: {block_followups_before_cap: true}}\n")
        self.assertIn("review findings: follow-ups", self.land(risk="low", rc=3))
        self.configure_target('- Repo-name: example\n- Review-options: {"block_followups_before_cap": false}\n')
        self.record("overridden", self.head, "--finding-class", "follow-up", result="findings")
        self.assertIn("action: land now", self.land(risk="low"))
        assets.unlink()
        self.advance_policy('- Repo-name: example\n- Review-options: {"block_followups_before_cap": true}\n')
        self.assertIn("review findings: overridden", self.land(risk="low", rc=3))

    def test_clean_followups_obey_pre_cap_policy(self):
        self.scope()
        self.advance_policy('- Repo-name: example\n- Review-options: {"block_followups_before_cap": true}\n')
        out = self.record("clean-followups", self.head, "--finding-class", "follow-up")
        self.assertIn("action: fix the findings and re-review the delta", out)
        self.assertIn("review findings: clean-followups", self.land(risk="low", rc=3))
        behaviour.fixture_target(self.checkout, self.env, self.base)
        self.assertIn("action: land now", self.land(risk="low"))

    def test_resolution_source_cannot_resolve_redesign_finding(self):
        source = {"result": "findings", "finding_classes": {"follow-up": 1}}
        target = {"result": "findings", "finding_classes": {"security": 1}}
        options = {"max_rounds": 1, "stop_on_regression": True, "after_cap_blocking": ["security"]}
        issue = orch._review_rounds._resolution_issue(orch, source, target, 1, options)
        self.assertEqual(issue, "outcome redesign requires a clean independent review")

    def test_land_does_not_suggest_amending_disallowed_source(self):
        previous = self.head
        self.record("original", previous, result="findings")
        current = self.advance("Fix the finding")
        self.record("review", current, "--delta-from", previous, "--finding-class", "follow-up", result="findings")
        hold = self.land(rc=3)
        self.assertIn("--resolves original", hold)
        self.assertNotIn("amend with", hold)

    def test_resolution_rejection_names_each_reason(self):
        self.record("original", self.head, "--finding-class", "security", result="findings")
        for policy, kind, expected in ((True, "follow-up", (True, False)), (False, "other", (False, True)),
                                       (True, "other", (True, True))):
            with self.subTest(policy=policy, kind=kind):
                self.advance_policy('- Repo-name: example\n- Review-options: {"block_followups_before_cap": '
                                       + str(policy).lower() + '}\n')
                out = self.record("attempt", self.head, "--finding-class", kind, "--resolves", "original",
                                  result="findings", rc=1)
                self.assertEqual("block_followups_before_cap is enabled" in out, expected[0])
                self.assertEqual("remaining findings: other" in out, expected[1])
                self.assertIn("record this report with orch.py review-round", out)
    def review_rows(self):
        return [row for line in self.ledger.read_text().splitlines()
                if (row := json.loads(line)).get("event") == "review-round"]

    def test_clean_delta_amends_explicit_resolves_with_same_run_id(self):
        (self.root / "pools.yaml").write_text("preferences: {review: {max_rounds: 4}}\n")
        first = self.head
        self.record("first-findings", first, "--finding-class", "security", result="findings")
        middle = self.advance("First fix")
        self.record("second-findings", middle, "--delta-from", first, "--finding-class", "data-loss", result="findings")
        current = self.advance("Second fix")
        out = self.record("verified", current, "--delta-from", middle, "--resolves", "second-findings")
        self.assertIn("resolved findings: second-findings", out)
        self.assertNotIn("first-findings", out)
        hold = self.land(rc=3)
        command = shlex.split(hold.split("amend with ", 1)[1].split("; otherwise ", 1)[0])
        self.assertEqual(command[:2], ["orch.py", "review-round"])
        self.assertEqual(command[command.index("--run-id") + 1], "verified")
        self.assertEqual(command[command.index("--resolves") + 1], "first-findings")
        original = self.review_rows()[-1]
        out = self.cli(*command[1:], "--now", "2026-11-21T21:00:00Z")
        self.assertIn("round: 3/4", out)
        amendment = self.review_rows()[-1]
        self.assertEqual(amendment["resolves"], ["second-findings", "first-findings"])
        self.assertEqual(amendment["resolves_added"], ["first-findings"])
        self.assertEqual(amendment["resolves_amended_at"], "2026-11-21T21:00:00+00:00")
        self.assertEqual({k: v for k, v in amendment.items() if k not in (
            "resolves_added", "resolves_amended_at", "resolves", "idempotency_key",
        )}, {k: v for k, v in original.items() if k not in ("resolves", "idempotency_key")})
        self.assertEqual(self.review_rows()[-2], original)
        recorded = self.ledger.read_bytes()
        self.cli(*command[1:])
        self.assertEqual(self.ledger.read_bytes(), recorded)
        self.assertIn("action: land now", self.land())

    def test_nonblocking_can_amend_a_classified_follow_up(self):
        self.configure_target('- Repo-name: example\n'
                               '- Review-options: {"max_rounds": 2, "block_followups_before_cap": true}\n')
        previous = self.head
        self.record("follow-up", previous, "--finding-class", "follow-up", result="findings")
        current = self.advance("Address the follow-up")
        self.record("review", current, "--delta-from", previous, "--finding-class", "accepted-risk", result="findings")
        self.assertIn("action: hold landing; run orch.py review-round --cap", self.land(rc=3))
        out = self.record("review", current, "--delta-from", previous, "--finding-class", "accepted-risk",
                          "--resolves", "follow-up", result="findings")
        self.assertIn("resolved findings: follow-up", out)
        self.assertEqual(self.review_rows()[-1]["resolves_added"], ["follow-up"])
        self.assertIn("review-round --cap", self.land(rc=3))

    def test_amend_rejects_changed_result_or_evidence(self):
        previous = self.head
        self.record("findings", previous, "--finding-class", "security", result="findings")
        current = self.advance("Fix findings")
        self.record("verified", current, "--delta-from", previous)
        saved = self.ledger.read_bytes()
        for extra in (("--result", "findings"), ("--evidence", "different:result")):
            with self.subTest(extra=extra):
                out = self.record("verified", current, "--delta-from", previous, "--resolves", "findings", *extra, rc=1)
                self.assertIn("original result and evidence", out)
                self.assertEqual(self.ledger.read_bytes(), saved)

    def test_late_finding_requires_a_new_verification_with_explicit_resolution(self):
        (self.root / "pools.yaml").write_text("preferences: {review: {max_rounds: 5}}\n")
        previous = self.head
        self.record("original", previous)
        current = self.advance("Update the index")
        self.record("reviewed", current, "--delta-from", previous)
        self.record("late-security", previous, "--finding-class", "security", result="findings")
        self.assertIn("--resolves late-security", self.land(rc=3))
        out = self.record("reviewed", current, "--delta-from", previous, "--resolves", "late-security", rc=1)
        self.assertIn("late-security was recorded after review reviewed", out)
        self.record("later", current, "--delta-from", previous)
        self.assertIn("--resolves late-security", self.land(rc=3))
        self.record("later", current, "--delta-from", previous, "--resolves", "late-security")
        self.assertIn("action: land now", self.land())

    def test_nonblocking_cannot_close_unclassified_findings(self):
        previous = self.head
        self.record("unclassified", previous, result="findings")
        current = self.advance("Update the index")
        out = self.record("follow-up", current, "--delta-from", previous, "--finding-class", "follow-up",
                          "--resolves", "unclassified", result="findings", rc=1)
        self.assertIn("unclassified", out)
        self.assertIn("clean independent review", out)
        self.record("follow-up", current, "--delta-from", previous, "--finding-class", "follow-up", result="findings")
        with self.ledger.open("a", encoding="utf-8") as history:
            history.write(json.dumps({**self.review_rows()[-1], "resolves": ["unclassified"]}) + "\n")
        hold = self.land(rc=3)
        self.assertIn("--resolves unclassified", hold)
        self.assertNotIn("amend with", hold)
        self.record("verified", current, "--delta-from", previous, "--resolves", "unclassified")
        self.assertIn("action: land now", self.land())

    def test_cap_preserves_other_resolution(self):
        self.configure_target('- Repo-name: example\n- Review-options: {"max_rounds": 2}\n')
        previous = self.head
        self.record("original", previous, "--finding-class", "other", result="findings")
        current = self.advance("Fix the original finding")
        self.record("attempt", current, "--delta-from", previous, "--finding-class", "other",
                    "--resolves", "original", result="findings")
        self.assertIn("review-round --cap", self.land(rc=3))

    def test_land_offers_verified_follow_up_amendment(self):
        previous = self.head
        self.record("security", previous, "--finding-class", "security", result="findings")
        current = self.advance("Fix security finding")
        self.record("verified", current, "--delta-from", previous, "--finding-class", "follow-up", result="findings")
        hold = self.land(rc=3)
        self.assertIn("amend with orch.py review-round", hold)
        command = shlex.split(hold.split("amend with ", 1)[1].split("; otherwise ", 1)[0])
        self.cli(*command[1:])
        self.assertEqual(self.review_rows()[-1]["resolves_added"], ["security"])
        self.assertIn("action: land now", self.land())

    def test_nonblocking_delta_resolves_verified_blocking_classes(self):
        previous = self.head
        for kind in ("security", "data-loss", "regression-vs-base"):
            self.record(kind, previous, "--finding-class", kind, result="findings")
        current = self.advance("Fix all three findings")
        self.record("verified", current, "--delta-from", previous, "--finding-class", "follow-up",
                    "--finding-class", "accepted-risk", "--resolves", "security", "--resolves", "data-loss",
                    "--resolves", "regression-vs-base", result="findings")
        self.assertIn("action: land now", self.land())

    def test_full_review_can_amend_a_verified_security_fix(self):
        self.scope()
        self.record("security", self.head, "--finding-class", "security", result="findings")
        self.record("review", self.head, "--finding-class", "accepted-risk", result="findings")
        self.assertIn("--resolves security", self.land(rc=3))
        self.cli("review-round", "--repo-dir", str(self.checkout), "--ref", self.ref,
                 "--run-id", "review", "--resolves", "security")
        self.assertEqual(self.review_rows()[-1]["resolves_added"], ["security"])
        self.assertIn("action: land now", self.land())

    def test_nonblocking_cannot_close_redesign_or_regression(self):
        self.configure_target('- Repo-name: example\n- Review-options: {"stop_on_regression": false}\n')
        for result in ("regression", "design-gap"):
            self.record(result, self.head, "--finding-class", "follow-up", result=result)
            out = self.record("review", self.head, "--finding-class", "follow-up", "--resolves", result,
                              result="findings", rc=1)
            self.assertIn("clean independent review", out)

    def test_resolution_requires_only_nonblocking_findings_even_at_cap(self):
        self.configure_target('- Repo-name: example\n- Review-options: {"max_rounds": 2, '
                               '"stop_on_regression": false, "after_cap_blocking": []}\n')
        previous = self.head
        self.record("original", previous, "--finding-class", "security", result="findings")
        current = self.advance("Attempt a fix")
        for result, kind, reason in (
            ("regression", "follow-up", "blocking findings require"),
            ("design-gap", "accepted-risk", "needs a clean or non-blocking result"),
            ("findings", None, "needs a clean or non-blocking result"),
            ("findings", "security", "remaining findings: security"),
            ("findings", "data-loss", "remaining findings: data-loss"),
            ("findings", "regression-vs-base", "remaining findings: regression-vs-base"),
            ("findings", "false-pass", "remaining findings: false-pass"),
            ("findings", "hang", "remaining findings: hang"),
            ("findings", "other", "blocking findings require"),
        ):
            with self.subTest(result=result, kind=kind):
                classes = ("--finding-class", "follow-up", "--finding-class", kind) if kind else ()
                out = self.record("attempt", current, "--delta-from", previous, *classes, "--resolves", "original",
                                  result=result, rc=1)
                self.assertIn("with orch.py review-round", out)
                self.assertIn(reason, out)
        self.assertEqual(len(self.review_rows()), 1)
        self.assertIn("original", self.land(rc=3))

    def test_nonblocking_resolution_requires_policy_and_range_coverage(self):
        self.advance_policy('- Repo-name: example\n- Review-options: {"block_followups_before_cap": true}\n')
        previous = self.head
        self.record("original", previous, "--finding-class", "security", result="findings")
        current = self.advance("Fix the finding")
        args = ("--finding-class", "follow-up", "--resolves", "original")
        out = self.record("attempt", current, "--delta-from", previous, *args, result="findings", rc=1)
        self.assertIn("record this report with orch.py review-round", out)
        self.assertIn("block_followups_before_cap", out)
        behaviour.fixture_target(self.checkout, self.env, self.base)
        out = self.record("attempt", current, *args, result="findings", rc=1)
        self.assertIn("outside review attempt's range", out)
        self.record("attempt", current, "--delta-from", previous, *args, result="findings")
        self.assertIn("action: land now", self.land())
        self.advance_policy('- Repo-name: example\n- Review-options: {"block_followups_before_cap": true}\n')
        self.assertIn("original", self.land(rc=3))

    def test_landing_uses_review_report_for_a_new_resolution(self):
        self.record("findings", self.head, "--finding-class", "security", result="findings")
        hold = self.land(rc=3)
        self.assertIn("fix the findings and re-review the delta", hold)
        self.assertNotIn("--result clean", hold)
        self.assertIn('--from-report "$REVIEW_REPORT_FILE" --resolves findings', hold)
        command = shlex.split(hold.split("record with ", 1)[1].splitlines()[0])
        head = self.advance("Fix findings")
        report = self.root / "review.txt"
        report.write_text("VERDICT: findings\nFINDINGS: security=1\n", encoding="utf-8")
        values = {"$REVIEW_HEAD": head, "$REVIEW_REPORT_FILE": str(report), "$REVIEW_RUN_ID": "follow-on",
                  "$REVIEW_EVIDENCE": "checks:green", "$REVIEWER": "pool-b:engine-b@high", "$IMPLEMENTER": "engine-a"}
        args = [values.get(arg, arg) for arg in command[1:]]
        rejected = self.cli(*args, rc=1)
        recovery = rejected.split("record this report with ", 1)[1]
        self.assertNotIn("--resolves", recovery)
        self.assertEqual(len(self.review_rows()), 1)
        report.write_text("VERDICT: clean\n", encoding="utf-8")
        self.cli(*args)
        self.assertIn("action: land now", self.land())

    def test_implementer_run_cannot_record_or_amend_a_resolution(self):
        self.configure_target("- Repo-name: example\n")
        previous = self.head
        self.record("findings", previous, "--finding-class", "security", result="findings")
        current = self.advance("Fix findings")
        self.record("worker", current, "--delta-from", previous)
        self.cli("log", "--event", "complete", "--role", "implementer", "--run-id", "worker", "--outcome", "incomplete",
                 "--repo-dir", str(self.checkout), "--ref", self.ref, "--effective", "pool-a:engine-a@high",
                 "--provider", "pool-a", "--model", "engine-a", "--effort", "high", "--complexity", "standard",
                 "--risk", "low")
        self_pass = ("--repo-dir", str(self.checkout), "--ref", self.ref, "--self", "--run-id", "self-pass")
        out = self.cli("review-round", *self_pass, "--resolves", "findings", rc=1)
        self.assertIn("implementer pass self-pass cannot record --resolves", out)
        self.cli("review-round", *self_pass)
        for run in ("worker", "self-pass"):
            with self.subTest(run=run):
                out = self.record(run, current, "--delta-from", previous, "--resolves", "findings", rc=1)
                self.assertIn(f"implementer run {run}", out)
        self.assertIn("findings", self.land(rc=3))
        self.record("independent", current, "--delta-from", previous, "--resolves", "findings")
        self.assertIn("action: land now", self.land())

    def test_landing_ignores_resolution_when_implementer_attribution_arrives_later(self):
        self.check_late_attribution("clean")

    def test_landing_ignores_nonblocking_resolution_after_implementer_attribution(self):
        self.check_late_attribution("findings", "--finding-class", "follow-up")

    def check_late_attribution(self, result, *classes):
        previous = self.head
        self.record("findings", previous, "--finding-class", "security", result="findings")
        current = self.advance("Fix findings")
        self.record("review", current, "--delta-from", previous, "--resolves", "findings", *classes, result=result)
        self.assertIn("action: land now", self.land())
        self.cli("review-round", "--repo-dir", str(self.checkout), "--ref", self.ref, "--self", "--run-id", "review")
        hold = self.land(rc=3)
        self.assertIn("--resolves findings", hold)
        self.assertNotIn("amend with", hold)

    def test_pre_cap_follow_up_full_review_leaves_predecessor_findings_open(self):
        self.configure_target('- Repo-name: example\n- Review-options: {"max_rounds": 5}\n')
        previous = self.head
        self.record("original", previous)
        current = self.advance("Update the index")
        self.record("delta", current, "--delta-from", previous)
        self.record("late-security", previous, "--finding-class", "security", result="findings")
        out = self.record("full-with-follow-up", current, "--finding-class", "follow-up", result="findings")
        self.assertIn("group 1 follow-up finding(s)", out)
        self.assertIn("review findings: late-security", self.land(rc=3))
