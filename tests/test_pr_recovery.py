import hashlib
import io
import json
import os
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from tools import pr_recovery
from tools.failure_causes import Classification, classify_logs

STAMP = b"2026-12-14T21:44:27.1234567Z "
SHA = "a" * 40
TEST = {"name": "Run pnpm test", "conclusion": "failure"}
ENV = {"GITHUB_REPOSITORY": "example/project", "GITHUB_SERVER_URL": "https://github.com"}


def log(*lines):
    lines = [b"Current runner version: '2.338.2'", *lines, b"Cleaning up orphan processes"]
    return b"\xef\xbb\xbf" + b"".join(STAMP + line + b"\r\n" for line in lines)


def sample(command, *lines):
    return log(b"##[group]Run " + command, b"##[endgroup]", *lines), [
        {"name": "Run " + command.decode(), "conclusion": "failure"},
    ]


class ClassifierTests(unittest.TestCase):
    def test_table(self):
        setup = b"bash ../scripts/worktree-setup.sh"
        retry = b"Offline install failed. Retrying with --prefer-offline."
        fetch = b"Error: ERR_PNPM_META_FETCH_FAIL GET https://registry.example/types: EAI_AGAIN"
        cases = [
            (sample(b"git fetch", b"fatal: The requested URL returned error: 502"), "infrastructure"),
            (sample(b"curl -f url", b"curl: (28) ETIMEDOUT"), "infrastructure"),
            (sample(b"pnpm lint", b"##[error]The runner has received a shutdown signal"), "infrastructure"),
            (sample(b"pnpm lint", b"##[error]Process completed with exit code 137."), "infrastructure"),
            (sample(b"actions/setup-node@sha", b"##[error]Unable to find Node version"), "environment"),
            (sample(setup, fetch, retry, fetch), "environment"),
            (sample(setup, fetch, retry, b"ERR_PNPM_OUTDATED_LOCKFILE"), "functional-defect"),
            (sample(setup, fetch), "functional-defect"),
            (sample(b"npm ci", b"npm ERR! code ECONNRESET"), "infrastructure"),
            (sample(b"npm ci", b"npm ERR! code ECONNRESET", b"npm ERR! code EINVAL"), "functional-defect"),
            (sample(b"pnpm test", b"not ok 1 - unit", b"  failureType: 'testTimeoutFailure'"), "functional-defect"),
            (sample(b"pnpm test", b"not ok 1 - unit", b"fatal: ETIMEDOUT"), "functional-defect"),
        ]
        for data, cause in cases:
            with self.subTest(sample=data):
                self.assertEqual(classify_logs([data]), Classification(cause))

    def test_test_data_is_not_runner_output(self):
        for marker in (b"fetch failed: ETIMEDOUT 10.0.0.1:443", b"read ECONNRESET", b"HTTP 502 Bad Gateway",
                       b"The runner lost communication with the server",
                       b"Failed to download foo.rpm: connection reset... limit exceeded"):
            for prefix in (b"FAIL: test_table (log=b'", b"AssertionError: ", b"not ok 1 - "):
                with self.subTest(marker=marker, prefix=prefix):
                    self.assertEqual(classify_logs([sample(b"python3 -m unittest", prefix + marker)]).cause,
                                     "functional-defect")

    def test_typescript_fallback_and_real_node_failure_summary(self):
        steps = [{"name": "Run bash ../scripts/worktree-setup.sh", "conclusion": "success"}, TEST]
        lines = [
            b"##[group]Run bash ../scripts/worktree-setup.sh", b"##[endgroup]",
            b"Error: ERR_PNPM_META_FETCH_FAIL", b"Offline install failed. Retrying with --prefer-offline.",
            "✓ Lockfile passes supply-chain policies".encode(),
            b"##[group]Run pnpm test", b"##[error]Process completed with exit code 137.", b"##[endgroup]",
            b"Running process tests (6 files)", "✖ records a lease (5001.2ms)".encode(),
        ]
        self.assertEqual(classify_logs([(log(*lines, b"AssertionError: ECONNRESET"), steps)]).cause,
                         "functional-defect")
        lines.extend(["✖ failing tests:".encode(), b"test at src/cli.process.test.ts:10:3",
                      "✖ records a lease (5001.2ms)".encode(), b"  'test timed out after 5000ms'"])
        self.assertEqual(classify_logs([(log(*lines), steps)]),
                         Classification("intermittent-test", ("src/cli.process.test.ts",)))

    def test_lane_changes_apply_only_to_later_failures(self):
        process = b"Running process tests (6 files)"
        unit = b"Running unit tests (1 file)"
        timeout = b"  test timed out after 5000ms"
        lines = [unit, process, b"not ok 1 - first", timeout, b"Running something else entirely",
                 "✖ second (10ms)".encode(), timeout, unit]
        self.assertEqual(classify_logs([sample(b"pnpm test", *lines)]),
                         Classification("intermittent-test", ("first", "second")))
        self.assertEqual(classify_logs([sample(b"pnpm test", *lines, b"not ok 2 - third", timeout, process)]),
                         Classification("functional-defect"))

    def test_successful_and_post_steps_are_excluded(self):
        steps = [{"name": "Run git fetch", "conclusion": "success"}, TEST,
                 {"name": "Post Run actions/checkout", "conclusion": "success"}]
        raw = log(b"##[group]Run git fetch", b"##[endgroup]", b"fatal: ETIMEDOUT",
                  b"##[group]Run pnpm test", b"##[endgroup]", b"AssertionError: 503 != 200",
                  b"Post job cleanup.", b"##[error]The runner has received a shutdown signal")
        self.assertEqual(classify_logs([(raw, steps)]), Classification("functional-defect"))

    def test_incomplete_or_mixed_samples_fail_closed(self):
        raw, steps = sample(b"git fetch", b"fatal: ETIMEDOUT")
        for bad in (b"", raw[10:], raw[:-12], raw.replace(b"fatal", b"\xfffatal"),
                    raw.replace(b"fatal", b"\0fatal"), raw.replace(b"endgroup", b"missing")):
            self.assertEqual(classify_logs([(bad, steps)]).cause, "functional-defect")
        for other in ((raw, []), (raw, [TEST]), sample(b"pnpm test", b"AssertionError: fail")):
            self.assertEqual(classify_logs([(raw, steps), other]).cause, "functional-defect")


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.run = {"head_repository": {"full_name": ENV["GITHUB_REPOSITORY"]},
                    "head_branch": "fix/a+b", "pull_requests": [{"number": 7}],
                    "id": 21, "workflow_id": 8, "head_sha": SHA, "event": "pull_request",
                    "status": "completed", "conclusion": "failure", "run_attempt": 1}
        self.pull = {"state": "open", "head": {"sha": SHA, "ref": "fix/a+b"}}
        self.latest = {"workflow_runs": [self.run]}
        self.job = {"steps": [TEST], "id": 22, "run_id": 21, "name": "test", "head_sha": SHA,
                    "status": "completed", "conclusion": "failure"}
        root = Path(self.enterContext(TemporaryDirectory()))
        self.summary = root / "summary"
        self.output = root / "output"
        self.enterContext(patch.dict(os.environ, {
            **ENV, "RUN_ID": "21", "GITHUB_STEP_SUMMARY": str(self.summary),
            "GITHUB_OUTPUT": str(self.output),
        }))
        self.enterContext(patch.object(pr_recovery.sys, "argv", ["pr_recovery"]))
        self.calls = self.enterContext(patch.object(pr_recovery, "gh"))
        self.api = self.enterContext(patch.object(pr_recovery, "api"))
        self.log = self.enterContext(patch.object(pr_recovery, "job_log"))

    def test_process_timeout_emits_issue_key_after_retry(self):
        self.api.side_effect = [dict(self.run, status="in_progress"), self.run,
                                [{"total_count": 1, "jobs": [self.job]}], self.run, self.pull, self.latest]
        name = "src/cli.process.test.ts"
        self.log.return_value = sample(b"pnpm test", f"not ok 1 - {name}".encode(),
                                       b"  failureType: 'testTimeoutFailure'")[0]
        with patch.object(pr_recovery.time, "sleep") as sleep:
            pr_recovery.main()
            sleep.assert_called_once()
        self.calls.assert_called_once()
        key = hashlib.sha256(name.encode()).hexdigest()
        self.assertEqual(json.loads(self.output.read_text().removeprefix("reports=")),
                         [{"test_key": key, "test_id": name}])

    def test_superseded_run_only_summarizes(self):
        self.log.return_value = sample(b"pnpm test", b"not ok 1 - src/cli.process.test.ts",
                                       b"  test timed out after 5000ms")[0]
        moved = dict(self.pull, head={"sha": "b" * 40, "ref": "fix/a+b"})
        newer = {"workflow_runs": [dict(self.run, id=23)]}
        for pull, latest in [(moved, self.latest), (self.pull, newer), (self.pull, {"workflow_runs": []})]:
            with self.subTest(pull=pull, latest=latest):
                self.summary.write_text("")
                self.api.side_effect = [self.run, [{"total_count": 1, "jobs": [self.job]}],
                                        self.run, pull, latest]
                pr_recovery.main()
                self.api.assert_any_call("pulls/7")
                if pull == self.pull:
                    self.api.assert_called_with("actions/workflows/8/runs?event=pull_request&branch=fix%2Fa%2Bb&per_page=1")
                self.calls.assert_not_called()
                self.assertFalse(self.output.exists())
                self.assertEqual(len(self.summary.read_text().splitlines()), 1)
                self.assertIn("Skipped rerun", self.summary.read_text())

    def test_rejects_invalid_input_and_ineligible_runs(self):
        for raw in ("0", "1.5", "2/3", "-21", "21\n"):
            with patch.dict(os.environ, {"RUN_ID": raw}):
                pr_recovery.main()
                self.api.assert_not_called()
        for change in ({"event": "merge_group"}, {"run_attempt": 2}, {"head_repository": {"full_name": "fork/x"}},
                       {"head_repository": None}, {"id": 22}, {"conclusion": "success"}):
            self.api.return_value = dict(self.run, **change)
            pr_recovery.main()
        self.calls.assert_not_called()
        self.log.assert_not_called()

    def test_bounded_wait_and_attempt_change(self):
        self.api.return_value = dict(self.run, status="in_progress")
        with patch.object(pr_recovery.time, "monotonic", side_effect=[0, 1, 121]), patch.object(pr_recovery.time, "sleep"):
            pr_recovery.main()
        self.log.assert_not_called()
        self.api.side_effect = [self.run, [{"total_count": 1, "jobs": [self.job]}], dict(self.run, run_attempt=2)]
        self.log.return_value = sample(b"pnpm test", b"not ok 1 - src/cli.process.test.ts",
                                       b"  test timed out after 5000ms")[0]
        pr_recovery.main()
        self.calls.assert_not_called()

    def test_issue_limit_and_inventory(self):
        names = ["src/cli.process.test.ts", "tooling/added-comments.process.test.ts",
                 "tooling/ao-guards.process.test.ts", "tooling/guardrails.process.test.ts",
                 "unknown.process.test.ts", "https://example.com", "@mention", "#123", "<a>"]
        self.api.side_effect = [self.run, [{"total_count": 1, "jobs": [self.job]}], self.run, self.pull, self.latest]
        lines = [line for name in names for line in
                 [f"not ok 1 - {name}".encode(), b"  test timed out after 5000ms"]]
        self.log.return_value = sample(b"pnpm test", b"Running process tests (6 files)", *lines)[0]
        pr_recovery.main()
        rows = json.loads(self.output.read_text().removeprefix("reports="))
        self.assertEqual([row["test_id"] for row in rows], sorted(names[:4])[:3])
        self.assertEqual(self.summary.read_text().count("unsafe or unknown"), 5)
        self.assertIn("three-test limit", self.summary.read_text())

    def test_report_rechecks_inventory(self):
        with patch.object(pr_recovery.sys, "argv", ["pr_recovery", "report"]), patch.dict(
                os.environ, {"TEST_ID": "unknown.process.test.ts"}):
            pr_recovery.main()
        self.calls.assert_not_called()
        self.assertIn("Skipped issue", self.summary.read_text())

    def test_unsafe_ids_are_rejected_even_if_present_in_inventory(self):
        names = ["@person", "#12", "<a>", "https://example.com", "x" * 201, "a\nb"]
        summary = io.StringIO()
        with patch.object(pr_recovery, "inventory", return_value=set(names)):
            self.assertEqual(pr_recovery.reports(names, summary), [])
        self.assertEqual(summary.getvalue().count("Skipped issue"), len(names))

    def test_validation_summary_does_not_mask_underlying_failure(self):
        git = dict(self.job, name="Repository rules", steps=[{"name": "Run git fetch", "conclusion": "failure"}])
        gate = dict(self.job, name="validate", id=23,
                    steps=[{"name": "Require the checks for this event", "conclusion": "failure"}])
        self.api.side_effect = [self.run, [{"total_count": 2, "jobs": [git, gate]}], self.run, self.pull, self.latest]
        self.log.return_value = sample(b"git fetch", b"fatal: ETIMEDOUT")[0]
        pr_recovery.main()
        self.calls.assert_called_once()
        self.log.assert_called_once_with(git)

    def test_bad_samples_only_summarize(self):
        cases = [
            ([{"total_count": 2, "jobs": [self.job]}], b""),
            ([{"total_count": 2, "jobs": [self.job, self.job]}], b""),
            ([{"total_count": 1, "jobs": [dict(self.job, name=" ")]}], b""),
            ([{"total_count": 1, "jobs": [dict(self.job, name=42)]}], b""),
            ([{"total_count": 1, "jobs": [dict(self.job, conclusion="unknown")]}], b""),
            ([{"total_count": 1, "jobs": [self.job]}], b"reset: ECONNRESET"),
            ([{"total_count": 1, "jobs": [self.job]}], subprocess.CalledProcessError(1, "gh")),
        ]
        for listing, raw in cases:
            with self.subTest(listing=listing, raw=raw):
                self.api.side_effect = [self.run, listing]
                self.log.side_effect = raw if isinstance(raw, Exception) else None
                self.log.return_value = raw
                pr_recovery.main()
                self.calls.assert_not_called()
                self.assertEqual(self.summary.read_text().splitlines()[-1],
                                 "CI recovery cause: `functional-defect`.")

    def test_flaky_issue_deduplication_uses_exact_open_issue(self):
        existing = {"id": 1237, "number": 7, "title": "Flaky test: src/cli.process.test.ts", "state": "open"}
        for rows, path in [([], "/issues"), ([existing], "/issues/7/comments")]:
            with self.subTest(rows=rows):
                self.api.return_value = [rows]
                pr_recovery.report_flake("src/cli.process.test.ts", 21, io.StringIO())
                self.calls.assert_called_with("api", "--method", "POST", "repos/example/project" + path,
                                              "--input", "-", payload=(
                    {"body": "Observed in [CI run 21](https://github.com/example/project/actions/runs/21)."}
                    | ({} if rows else {"title": existing["title"]})
                ))
