"""Report head-scoped CI evidence from the existing forge read."""

from hashlib import sha256
import json
from pathlib import Path
import shlex
import unittest

from tests._isolation import isolate_module
from tests._landing_adapter_fixture import LandingAdapterFixture

setUpModule = isolate_module


class LandingAdapterCI(LandingAdapterFixture, unittest.TestCase):
    def ci(self, *, draft=True, **fields):
        self.set_forge(draft=draft, checks=[
            {"name": "Lint", "status": "passed"},
            {"name": "Unit", "status": "failed", "required": True},
            {"name": "Build", "status": "failed", "required": True},
            {"name": "Preview", "status": "failed", "required": False},
            {"name": "iOS", "status": "skipped"},
            {"name": "Android", "status": "pending"},
        ], **fields)

    def record_ci(self, run, **kwargs):
        return self.record(run, self.head, "--forge-state", str(self.forge), **kwargs)

    def review_row(self, run):
        return next(row for row in map(json.loads, reversed(self.ledger.read_text().splitlines()))
                    if row.get("event") == "review-round" and row.get("run_id") == run)

    def final_action(self, out):
        lines = out.splitlines()
        actions = [line for line in lines if line.startswith("action:")]
        self.assertEqual(actions, lines[-1:])
        return actions[0]

    def test_clean_reports_checks_and_names_each_required_failure_in_action(self):
        self.ci()
        out = self.record_ci("ci")
        self.assertIn(f"CI at {self.head}:", out)
        self.assertIn("passed: Lint; failed: Build, Preview, Unit; skipped: iOS", out)
        self.assertNotIn("Android", out)
        self.assertIn(f"advisory: clean review at {self.head} has failed checks:", out)
        action = self.final_action(out)
        self.assertIn(f"rerun Build, Unit on {self.head}", action)
        self.assertIn("orch.py review-round", action)
        self.assertIn(f"--delta-from {self.head}", action)
        self.assertIn('--run-id "$REVIEW_RUN_ID"', action)
        self.assertIn(f"--forge-state {shlex.quote(str(self.forge))}", action)
        self.assertFalse(self.calls.exists())
        self.assertIs(self.review_row("ci")["red_ci"], True)

    def test_red_ci_on_last_round_routes_to_cap_disposition(self):
        self.advance("First fix")
        self.review("ordinary-one", "pool-b", "engine-b")
        (self.root / "pools.yaml").write_text("preferences: {review: {on_cap: ask}}\n")
        self.advance("Second fix")
        self.ci(head=self.head)
        action = self.final_action(self.record_ci("capped-ci"))
        self.assertTrue(action.startswith(f"action: rerun Build, Unit on {self.head}"), action)
        self.assertIn("review-round --cap", action)
        self.assertIn("report it to the user", action)
        self.assertNotIn("--close-and-redesign", action)
        self.assertNotIn("--delta-from", action)

    def test_cap_close_respects_ask_before_a_decision(self):
        (self.root / "pools.yaml").write_text("preferences: {review: {on_cap: ask, max_rounds: 1}}\n")
        out = self.cli("review-round", "--cap", "--close-and-redesign", "--ref", self.ref,
                       "--repo-dir", str(self.checkout))
        self.assertIn("action: report it to the user", out)
        self.assertNotIn("close or park the PR", out)

    def test_printed_command_records_the_fixed_head_with_the_new_reviewer_run(self):
        self.ci()
        out = self.record_ci("red-review")
        command = out.split("record the new review with ", 1)[1].strip()
        report = self.root / "fixed-review.md"
        report.write_text("VERDICT: clean\n")
        fixed = self.advance("Fix red CI")
        self.set_forge(head=fixed, checks=[{"name": "Build", "status": "passed", "required": True}])
        values = {
            "$REVIEW_HEAD": fixed,
            "$REVIEW_RUN_ID": "fixed-review",
            "$REVIEW_REPORT_FILE": str(report),
            "$REVIEW_EVIDENCE": "Build:passed",
            "$REVIEWER": "pool-b:engine-b@high",
            "$IMPLEMENTER": "engine-a",
        }
        args = [values.get(value, value) for value in shlex.split(command)[1:]]
        result = self.cli(*args)
        self.assertIn(f"CI at {fixed}: passed: Build", result)
        self.assertTrue(result.endswith("action: review complete\n"))
        self.assertIs(self.review_row("fixed-review")["red_ci"], False)

    def test_incomplete_checks_leave_red_ci_unknown(self):
        (self.root / "pools.yaml").write_text("preferences: {review: {max_rounds: 8}}\n")
        pending = {"name": "Build", "status": "pending"}
        passed = {"name": "Lint", "status": "passed"}
        unknown = {"name": "Build", "status": "new-conclusion"}
        for index, checks in enumerate(([], [pending], [passed, pending], [passed, unknown])):
            with self.subTest(checks=checks):
                self.set_forge(checks=checks)
                run_id = f"incomplete-{index}"
                self.record_ci(run_id)
                self.assertNotIn("red_ci", self.review_row(run_id))

    def test_replay_preserves_recorded_ci_and_rejects_a_conflicting_result(self):
        self.set_forge(checks=[])
        self.record_ci("replay")
        self.set_forge(checks=[{"name": "Build", "status": "failed"}])
        self.record_ci("replay")
        self.assertIs(self.review_row("replay")["red_ci"], True)
        saved = self.ledger.read_bytes()
        self.record_ci("replay")
        self.record("replay", self.head)
        self.assertEqual(self.ledger.read_bytes(), saved)

        self.set_forge(checks=[{"name": "Build", "status": "passed"}])
        out = self.record_ci("replay", rc=1)
        self.assertIn("pass a new reviewer turn ID", self.final_action(out))
        self.assertEqual(self.ledger.read_bytes(), saved)

    def test_disabled_warning_keeps_check_summary(self):
        self.ci()
        assets = Path(self.env["AGENT_ORCHESTRATION_ASSETS"])
        assets.write_text("preferences: {review: {warn_red_ci_on_clean: false}}\n")
        out = self.record_ci("disabled")
        self.assertIn("failed: Build, Preview, Unit", out)
        self.assertNotIn("advisory: clean review", out)
        self.assertTrue(out.endswith("action: review complete\n"))
        assets.write_text("preferences: {review: {warn_red_ci_on_clean: typo}}\n")
        self.assertIn("preferences.review.warn_red_ci_on_clean", self.cli("check", rc=1))

    def test_explicit_invalid_snapshot_warns_and_names_the_fix(self):
        (self.root / "pools.yaml").write_text("preferences: {review: {max_rounds: 8}}\n")
        states = [
            (None, f"unreadable file {str(self.forge)!r}"),
            ("{", f"invalid JSON in {str(self.forge)!r}"),
            ({"head": self.base}, f"head {self.base!r} does not match"),
            ({"target": "another#7"}, "target 'another#7' does not match"),
            ({"checks": {"wrong": True}}, "checks value {'wrong': True} is not a list"),
            ({}, "checks value None is not a list"),
        ]
        for i, (state, warning) in enumerate(states):
            with self.subTest(state=state):
                if state is None:
                    self.forge.unlink()
                elif isinstance(state, str):
                    self.forge.write_text(state)
                else:
                    self.set_forge(**state)
                out = self.record_ci(f"bad-{i}")
                self.assertNotIn("red_ci", self.review_row(f"bad-{i}"))
                self.assertNotIn("CI at ", out)
                self.assertIn(f"advisory: --forge-state ignored ({warning}", out)
                self.assertIn(f"pass --forge-state {shlex.quote(str(self.forge))}", self.final_action(out))

    def test_failed_checks_with_unknown_required_status_and_forge_aliases(self):
        self.set_forge(checks=[
            {"name": "Upper", "status": "FAILED"},
            {"name": "String", "status": "failure", "required": "true"},
            {"name": "Error", "status": "error", "required": True},
            {"name": "Cancelled", "status": "cancelled", "required": True},
            {"name": "Timeout", "status": "timed_out", "required": True},
            {"name": "Lint", "status": "success"},
            {"name": "iOS", "status": "neutral"},
            {"name": "Unknown", "status": "NEW_CONCLUSION"},
        ])
        out = self.record_ci("aliases")
        self.assertIn("passed: Lint; failed: Cancelled, Error, String, Timeout, Upper; skipped: iOS", out)
        self.assertIn("String (required status unknown)", out)
        self.assertIn("Upper (required status unknown)", out)
        self.assertIn("advisory: CI check 'String' has invalid required value 'true'", out)
        action = self.final_action(out)
        self.assertIn("set required to a JSON boolean", action)
        self.assertIn("advisory: CI check 'Unknown' has unknown status 'NEW_CONCLUSION'", out)
        self.assertIn("map CI check 'Unknown' to passed, failed, skipped, or pending", action)
        self.assertIn("rerun Cancelled, Error", action)

    def test_landing_gate_fingerprint_ignores_ci_metadata_changes(self):
        self.ledger.unlink()
        self.ci()
        self.prepare(rc=3)
        index = self.ledger.with_suffix(".jsonl.gates.json")
        before = json.loads(index.read_text())
        self.assertTrue(all(entry["inputs"] for entry in before.values()))
        self.set_forge(draft=False, checks=[{"name": "Build", "status": "passed"}])
        self.prepare(rc=3)
        self.assertEqual(json.loads(index.read_text()), before)

    def test_landing_reports_only_skipped_on_draft_and_reads_once(self):
        self.ci()
        out = self.prepare()
        self.assertIn(f"CI at {self.head}: skipped: iOS", out)
        self.assertNotIn("failed:", out)
        self.assertEqual(self.operations(), ["read"])
        self.ci(draft=False)
        self.assertNotIn("CI at ", self.prepare())
        self.assertEqual(self.operations(), ["read", "read"])

    def test_landing_shows_only_new_malformed_fields_unless_full(self):
        malformed = {"name": "Build", "status": "new", "required": "yes"}
        self.set_forge(draft=True, checks=[malformed, malformed])
        first = self.prepare()
        decision = self.final_action(first)
        self.assertIn("land", decision)
        self.assertEqual(first.count("has unknown status 'new'"), 1)
        self.assertEqual(first.count("has invalid required value 'yes'"), 1)
        repeated = self.prepare()
        self.assertNotIn("advisory: CI check", repeated)
        self.assertEqual(self.final_action(repeated), decision)
        self.set_forge(draft=True, checks=[{**malformed, "required": "no"}])
        changed = self.prepare()
        self.assertNotIn("has unknown status", changed)
        self.assertIn("has invalid required value 'no'", changed)
        self.assertEqual(self.final_action(changed), decision)
        full = self.prepare("--full")
        self.assertIn("has unknown status 'new'", full)
        self.assertIn("has invalid required value 'no'", full)
        self.assertEqual(self.final_action(full), decision)

        self.rebase()
        self.review("new-head", "pool-b", "engine-b")
        self.set_forge(draft=True, head=self.head, checks=[malformed])
        self.assertIn("has unknown status 'new'", self.prepare())

    def test_unwritable_advisory_cache_preserves_landing_decision(self):
        decision = self.final_action(self.prepare())
        self.ledger.with_suffix(".jsonl.ci-advisories.json.lock").mkdir()
        self.set_forge(draft=True, checks=[{"name": "Build", "status": "new"}])
        out = self.prepare()
        self.assertIn("map CI check 'Build' to passed, failed, skipped, or pending", out)
        self.assertEqual(self.final_action(out), decision)

    def test_advisory_cache_keeps_only_the_newest_fingerprints(self):
        limit = 500
        self.env.pop("AGENT_ORCHESTRATION_CI_ADVISORY_CACHE_LIMIT", None)
        checks = [{"name": f"Check {number}", "status": "new"} for number in range(limit + 10)]
        cache = self.ledger.with_suffix(".jsonl.ci-advisories.json")
        self.set_forge(draft=True, checks=checks[:limit])
        self.prepare()
        self.set_forge(draft=True, checks=checks[limit:])
        self.prepare()
        expected = [
            sha256(json.dumps([self.ref, self.head, f"CI check {check['name']!r} has unknown status 'new'"])
                   .encode()).hexdigest()
            for check in checks[-limit:]
        ]
        self.assertEqual(json.loads(cache.read_text()), expected)

        self.env["AGENT_ORCHESTRATION_CI_ADVISORY_CACHE_LIMIT"] = "5"
        self.prepare()
        self.assertEqual(json.loads(cache.read_text()), expected[-5:])

    def test_redesign_stops_before_repairing_an_invalid_snapshot(self):
        self.forge.write_text("{")
        out = self.record_ci("redesign", result="design-gap")
        self.assertIn("advisory: --forge-state ignored", out)
        action = self.final_action(out)
        self.assertTrue(action.startswith("action: stop-and-redesign"), action)
        self.assertIn(f"pass --forge-state {shlex.quote(str(self.forge))}", action)
