"""Exercise review-round closure and land-check on committed ranges."""

import json
import shlex
from pathlib import Path
import unittest
from unittest import mock

from tests._isolation import isolate_module
from tests._orch_test_support import orch
from tests.test_land_receipts import ReceiptFixture

setUpModule = isolate_module


class ReviewRoundClosure(ReceiptFixture, unittest.TestCase):
    def test_text_only_delta_accepts_fragments_and_rejects_code(self):
        self.policy.write_text('- Repo-name: example\n'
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
        self.policy.write_text('- Repo-name: example\n'
                               '- Review-options: {"changelog_fragment_dir": "changes", "text_only_paths": []}\n')
        self.assertIn("action: changes/note.md", self.cli(*args, text_head, rc=1))
        self.assertIn("re-review the delta", self.land(risk="low", rc=3))
        self.policy.write_text('- Repo-name: example\n'
                               '- Review-options: {"text_only_paths": ["changes/"]}\n')
        code_head = self.advance("Change application code")
        out = self.cli(*args, code_head, rc=1)
        self.assertIn("action: index.txt", out)
        self.assertIn(f"--base {self.base} --head {code_head} --delta-from {prior}", out)
        self.assertIn('--from-report "$REVIEW_REPORT_FILE"', out)

    def test_brief_resolves_reviewer_suite_preference(self):
        args = ("review-round", "--repo-dir", str(self.checkout), "--ref", self.ref, "--brief")
        out = self.cli(*args)
        self.assertIn(f"review head: {self.head}", out)
        self.assertIn("passed CI checks: []", out)
        self.assertIn("reviewer_runs_ci_suites: false", out)
        Path(self.env["AGENT_ORCHESTRATION_ASSETS"]).write_text(
            "preferences: {review: {reviewer_runs_ci_suites: true}}\n")
        self.assertIn("reviewer_runs_ci_suites: true", self.cli(*args))
        self.policy.write_text('- Repo-name: example\n- Review-options: {"reviewer_runs_ci_suites": false}\n')
        self.assertIn("reviewer_runs_ci_suites: false", self.cli(*args))

    def test_github_checks_use_only_success_from_the_review_head(self):
        data = {"headRefOid": self.head, "statusCheckRollup": [
            {"name": "Unit tests", "conclusion": "SUCCESS"},
            {"context": "Build", "state": "SUCCESS"},
            {"name": "Integration tests", "conclusion": "SKIPPED"},
            {"context": "Lint", "state": "FAILURE"},
        ]}
        item = orch.ForgeItem("github.com/example/project", "42")
        with mock.patch.object(orch._review_rounds.subprocess, "run") as gh:
            gh.return_value.stdout = json.dumps(data)
            self.assertEqual(orch._review_rounds._passed_github_checks(item, self.head), ["Build", "Unit tests"])
            self.assertEqual(orch._review_rounds._passed_github_checks(item, self.base), [])

    def test_round_one_follow_ups_allow_landing(self):
        self.scope()
        out = self.record("follow-ups", self.head, "--finding-class", "follow-up", result="findings")
        self.assertIn("round: 1/3", out)
        self.assertIn("file 1 follow-up issue(s)", out)
        command = shlex.split(out.split("then run ")[-1])
        self.assertEqual(command[:2], ["orch.py", "land-check"])
        self.assertIn("action: land now", self.cli(*("low" if arg == "$REVIEW_RISK" else arg for arg in command[1:])))

    def test_mixed_findings_still_hold(self):
        self.record("mixed", self.head, "--finding-class", "follow-up", "--finding-class", "security",
                    result="findings")
        self.assertIn("review findings: mixed", self.land(risk="low", rc=3))

    def test_policy_can_keep_the_pre_cap_hold(self):
        assets = Path(self.env["AGENT_ORCHESTRATION_ASSETS"])
        self.policy.write_text("- Repo-name: example\n")
        self.record("follow-ups", self.head, "--finding-class", "follow-up", result="findings")
        assets.write_text("preferences: {review: {block_followups_before_cap: true}}\n")
        self.assertIn("review findings: follow-ups", self.land(risk="low", rc=3))
        self.policy.write_text('- Repo-name: example\n- Review-options: {"block_followups_before_cap": false}\n')
        self.assertIn("action: land now", self.land(risk="low"))
        assets.unlink()
        self.policy.write_text('- Repo-name: example\n- Review-options: {"block_followups_before_cap": true}\n')
        self.assertIn("review findings: follow-ups", self.land(risk="low", rc=3))

    def review_rows(self):
        return [row for line in self.ledger.read_text().splitlines()
                if (row := json.loads(line)).get("event") == "review-round"]

    def test_clean_delta_amends_explicit_resolves_with_same_run_id(self):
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
        self.assertIn("round: 3/3", out)
        amendment = self.review_rows()[-1]
        self.assertEqual(amendment["resolves"], ["second-findings", "first-findings"])
        self.assertEqual(amendment["resolves_added"], ["first-findings"])
        self.assertEqual(amendment["resolves_amended_at"], "2026-11-21T21:00:00+00:00")
        self.assertEqual({k: v for k, v in amendment.items() if k not in (
            "resolves_added", "resolves_amended_at", "resolves",
        )}, {k: v for k, v in original.items() if k != "resolves"})
        self.assertEqual(self.review_rows()[-2], original)
        recorded = self.ledger.read_bytes()
        self.cli(*command[1:])
        self.assertEqual(self.ledger.read_bytes(), recorded)
        self.assertIn("action: land now", self.land())

    def test_nonblocking_can_amend_a_classified_follow_up(self):
        self.policy.write_text('- Repo-name: example\n'
                               '- Review-options: {"max_rounds": 2, "block_followups_before_cap": true}\n')
        previous = self.head
        self.record("follow-up", previous, "--finding-class", "follow-up", result="findings")
        current = self.advance("Address the follow-up")
        self.record("review", current, "--delta-from", previous, "--finding-class", "accepted-risk", result="findings")
        self.assertIn("--resolves follow-up", self.land(rc=3))
        out = self.record("review", current, "--delta-from", previous, "--finding-class", "accepted-risk",
                          "--resolves", "follow-up", result="findings")
        self.assertIn("resolved findings: follow-up", out)
        self.assertEqual(self.review_rows()[-1]["resolves_added"], ["follow-up"])
        self.assertIn("action: land now", self.land())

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

    def test_nonblocking_cannot_close_unclassified_findings_later_classified_as_regression(self):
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
        self.assertIn("--resolves unclassified", self.land(rc=3))
        self.record("unclassified", previous, "--finding-class", "regression-vs-base", result="findings")
        out = self.record("follow-up", current, "--resolves", "unclassified", result="findings", rc=1)
        self.assertIn("regression-vs-base", out)
        self.assertIn("--resolves unclassified", self.land(rc=3))
        self.record("verified", current, "--delta-from", previous, "--resolves", "unclassified")
        self.assertIn("action: land now", self.land())

    def test_nonblocking_cannot_close_blocking_results_or_classes(self):
        self.policy.write_text('- Repo-name: example\n'
                               '- Review-options: {"stop_on_regression": false, "after_cap_blocking": []}\n')
        previous = self.head
        for number, (result, kind) in enumerate((
            ("regression", "follow-up"), ("design-gap", "follow-up"), ("findings", "regression-vs-base"),
            ("findings", "security"), ("findings", "data-loss"),
        )):
            self.record(f"target-{number}", previous, "--finding-class", kind, result=result)
        current = self.advance("Fix blocking findings")
        for number in range(5):
            run = f"target-{number}"
            with self.subTest(run=run):
                out = self.record(f"follow-up-{number}", current, "--delta-from", previous, "--finding-class",
                                  "follow-up", "--resolves", run, result="findings", rc=1)
                self.assertIn(f"--resolves {run}", out)
                self.assertIn("clean independent review", out)
        self.assertEqual(len(self.review_rows()), 5)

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
        self.policy.write_text("- Repo-name: example\n")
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
        previous = self.head
        self.record("findings", previous, "--finding-class", "security", result="findings")
        current = self.advance("Fix findings")
        self.record("review", current, "--delta-from", previous, "--resolves", "findings")
        self.assertIn("action: land now", self.land())
        self.cli("review-round", "--repo-dir", str(self.checkout), "--ref", self.ref, "--self", "--run-id", "review")
        hold = self.land(rc=3)
        self.assertIn("--resolves findings", hold)
        self.assertNotIn("amend with", hold)

    def test_pre_cap_follow_up_full_review_leaves_predecessor_findings_open(self):
        self.policy.write_text('- Repo-name: example\n- Review-options: {"max_rounds": 5}\n')
        previous = self.head
        self.record("original", previous)
        current = self.advance("Update the index")
        self.record("delta", current, "--delta-from", previous)
        self.record("late-security", previous, "--finding-class", "security", result="findings")
        out = self.record("full-with-follow-up", current, "--finding-class", "follow-up", result="findings")
        self.assertIn("file 1 follow-up issue(s)", out)
        self.assertIn("review findings: late-security", self.land(rc=3))
