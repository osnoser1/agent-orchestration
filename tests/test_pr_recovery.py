import hashlib
import json
import os
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from tools import pr_recovery
from tools.failure_causes import Classification, classify_logs, test_outcomes

STAMP = b"2026-12-14T21:44:27.1234567Z "
SHA = "a" * 40
CHECKOUT = [b"[command]/usr/bin/git log -1 --format=%H", SHA.encode()]
ENV = {"GITHUB_REPOSITORY": "example/project", "GITHUB_SERVER_URL": "https://github.com"}


def log(*lines):
    lines = [b"Current runner version: '2.338.2'", *lines, b"Cleaning up orphan processes"]
    return b"\xef\xbb\xbf" + b"".join(STAMP + line + b"\r\n" for line in lines)


class ClassifierTests(unittest.TestCase):
    def test_table(self):
        timeout = [b"not ok 1 - tooling/recovery.process.test.ts", b"  failureType: 'testTimeoutFailure'"]
        assertion = b"AssertionError: expected {'ready': True}, got {'ready': False}"
        known = {"test": {"read saved cursor"}}
        cases = [
            (log(b"Error: read ECONNRESET", assertion), {}, "infrastructure", None),
            (log(b"fetch failed: ETIMEDOUT"), {}, "infrastructure", None),
            (log(b"fatal: The requested URL returned error: 502"), {}, "infrastructure", None),
            (log(b"HTTP 503 Service Unavailable"), {}, "infrastructure", None),
            (log(b"HTTP/2 504 Gateway Timeout"), {}, "infrastructure", None),
            (log(b"##[error]The runner has received a shutdown signal"), {}, "infrastructure", None),
            (log(b"##[error]Runner lost communication with the server"), {}, "infrastructure", None),
            (log(b"write /tmp/cache: No space left on device"), {}, "infrastructure", None),
            (log(b"container state: OOMKilled"), {}, "infrastructure", None),
            (log(b"##[error]Process completed with exit code 137."), {}, "infrastructure", None),
            (log(b"registry download: connection reset by peer"), {}, "infrastructure", None),
            (log(b"Error: setup-node failed to find Node version", *timeout), {}, "environment", None),
            (log(b"ERR_PNPM_META_FETCH_FAIL GET https://registry.example/types: EAI_AGAIN"), {}, "environment", None),
            (log(b"pnpm install: network error ENOTFOUND"), {}, "environment", None),
            (log(b"ERR_PNPM_META_FETCH_FAIL: ECONNRESET", *timeout), {}, "infrastructure", None),
            (log(*timeout), {}, "intermittent-test", "tooling/recovery.process.test.ts"),
            (log(b"Running process tests (6 files)", "✖ records a lease (5000ms)".encode(),
                 b"  test timed out after 5000ms"), {}, "intermittent-test", "records a lease"),
            (log(b"not ok 1 - ordinary unit test", b"  failureType: 'testTimeoutFailure'"),
             {}, "functional-defect", None),
            (log(b"not ok 1 - read saved cursor", assertion), known, "intermittent-test", "read saved cursor"),
            (log(b"not ok 1 - read saved cursor", assertion), {"another-job": known["test"]},
             "functional-defect", None),
            (log(b"not ok 1 - read saved cursor # TODO blocked"), known, "functional-defect", None),
            (log(assertion), {}, "functional-defect", None),
            (log(b"test received 503 rows"), {}, "functional-defect", None),
            (b"".join(log(b"Error: read ECONNRESET").splitlines(keepends=True)[1:]), {}, "functional-defect", None),
            (log(b"Error: read ECONNRESET").rsplit(STAMP, 1)[0], {}, "functional-defect", None),
            (log(b"Error: read ECONNRESET\xff"), {}, "functional-defect", None),
            (b"", {}, "functional-defect", None),
        ]
        for raw, prior, cause, test_id in cases:
            with self.subTest(log=raw):
                self.assertEqual(classify_logs({"test": raw}, prior), Classification(cause, test_id))

    def test_precedence_across_jobs_and_incomplete_sample(self):
        infrastructure = log(b"Error: socket hang up ECONNRESET")
        environment = log(b"setup-node: error downloading toolchain")
        self.assertEqual(classify_logs({"setup": environment, "test": infrastructure}).cause, "infrastructure")
        self.assertEqual(classify_logs({"setup": b"", "test": infrastructure}).cause, "functional-defect")

    def test_pass_evidence_uses_explicit_records(self):
        raw = log(b"test_write (tests.test_cursor.CursorTest.test_write) ... ok",
                  b"ok 2 - skipped because tool missing # SKIP", "✔ reads lease (32ms)".encode())
        self.assertEqual(test_outcomes(raw).passed,
                         {"test_write (tests.test_cursor.CursorTest.test_write)", "reads lease"})


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.run = {"id": 21, "workflow_id": 8, "head_sha": SHA, "event": "pull_request",
                    "status": "completed", "conclusion": "failure", "run_attempt": 1}
        self.job = {"id": 22, "run_id": 21, "name": "test", "head_sha": SHA,
                    "status": "completed", "conclusion": "failure"}
        root = Path(self.enterContext(TemporaryDirectory()))
        self.summary = root / "summary"
        self.output = root / "output"
        event = root / "event.json"
        event.write_text(json.dumps({"workflow_run": self.run}))
        self.enterContext(patch.dict(os.environ, {
            **ENV, "GITHUB_EVENT_PATH": str(event), "GITHUB_STEP_SUMMARY": str(self.summary),
            "GITHUB_OUTPUT": str(self.output),
        }))
        self.enterContext(patch.object(pr_recovery.sys, "argv", ["pr_recovery"]))
        self.calls = self.enterContext(patch.object(pr_recovery, "gh"))
        self.api = self.enterContext(patch.object(pr_recovery, "api"))
        self.log = self.enterContext(patch.object(pr_recovery, "job_log"))

    def test_process_timeout_emits_issue_key_after_retry(self):
        self.api.side_effect = [self.run, [{"total_count": 1, "jobs": [self.job]}], self.run]
        self.log.return_value = log(b"not ok 1 - lease.process.test.ts", b"  test timed out after 5000ms")
        pr_recovery.main()
        self.calls.assert_called_once()
        key = hashlib.sha256(b"lease.process.test.ts").hexdigest()
        self.assertEqual(self.output.read_text(), f"test_key={key}\ntest_id=lease.process.test.ts\n")

    def test_attempt_2_never_reads_api(self):
        Path(os.environ["GITHUB_EVENT_PATH"]).write_text(
            json.dumps({"workflow_run": dict(self.run, run_attempt=2)}))
        pr_recovery.main()
        self.api.assert_not_called()
        self.calls.assert_not_called()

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

    def test_same_sha_requires_passing_test_and_matching_checkout(self):
        previous = dict(self.run, id=19, conclusion="success")
        old_job = dict(self.job, id=20, run_id=19, conclusion="success")
        for actual_sha, record, expected in [
            (SHA, b"ok 1 - read saved cursor", "intermittent-test"),
            ("b" * 40, b"ok 1 - read saved cursor", "functional-defect"),
            (SHA, b"ok 1 - unrelated test", "functional-defect"),
        ]:
            with self.subTest(actual_sha=actual_sha, record=record):
                self.api.side_effect = [self.run, [{"total_count": 1, "jobs": [self.job]}],
                                        {"workflow_runs": [previous]}, [{"total_count": 1, "jobs": [old_job]}],
                                        self.run]
                self.log.side_effect = [
                    log(*CHECKOUT, b"not ok 1 - read saved cursor"),
                    log(CHECKOUT[0], actual_sha.encode(), record),
                ]
                result = pr_recovery.decide_recovery(self.run)
                self.assertEqual(result.cause, expected)
                if expected == "intermittent-test":
                    self.assertEqual(result.test_id, "read saved cursor")

    def test_flaky_issue_deduplication_uses_exact_open_issue(self):
        existing = {"id": 1237, "number": 7, "title": "Flaky test: read cursor", "state": "open"}
        for rows, path in [([], "/issues"), ([existing], "/issues/7/comments")]:
            with self.subTest(rows=rows):
                self.api.return_value = [rows]
                pr_recovery.report_flake("read cursor", 21)
                self.calls.assert_called_with("api", "--method", "POST", "repos/example/project" + path,
                                              "--input", "-", payload=(
                    {"body": "Observed in [CI run 21](https://github.com/example/project/actions/runs/21)."}
                    | ({} if rows else {"title": existing["title"]})
                ))
