"""Exercise rate-limit classification, retries, and validation."""

import os
import shlex
import tempfile
import unittest
from pathlib import Path

from tests._isolation import isolate_module, run_orch
from tests._orch_test_support import ORCH, orch

setUpModule = isolate_module

NOW = "2026-11-20T21:00:00Z"
TPM = "Rate limit reached on tokens per min (TPM): Limit 1000000, Used 833790, Requested 230230. Please try again in 3.842s."


class RateLimitFailure(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.assets = self.root / "assets.yaml"
        self.assets.write_text("{}\n", encoding="utf-8")

    def command(self, command, *flags, cwd=None):
        argv = [command, *flags, "--assets", str(self.assets), "--now", NOW]
        return run_orch(orch, ORCH, argv, cwd or self.root, dict(os.environ))

    def failure(self, message=TPM, *, ref="next", role="implementer"):
        return self.command("failure", message, "--ref", ref, "--provider", "pool-a", "--role", role, "--full")

    def log_failure(self, output, cwd=None):
        hint = next(line.removeprefix("log: ") for line in output.splitlines() if line.startswith("log: "))
        rc, output = self.command("log", *shlex.split(hint), cwd=cwd)
        self.assertEqual(rc, 0, output)

    def test_rate_limit_retries_once_then_resumes_in_fresh_context(self):
        rc, output = self.failure()
        self.assertEqual(rc, 0, output)
        self.assertIn("class: rate-limit", output)
        self.assertIn("retry once after 3.842s", output)
        self.assertNotIn("exhaust", output)
        self.assertIn("--failure-class rate-limit --ref next --role implementer", output)
        self.assertIn("rerun orch.py select and log its new selection", output)
        self.log_failure(output)
        _, output = self.failure()
        self.assertIn("fresh context with a progress summary", output)
        self.assertIn("rerun orch.py select and log its new selection", output)
        self.log_failure(output)
        _, output = self.failure()
        self.assertIn("retries: 2/2", output)
        self.assertIn("stop retrying next", output)
        _, output = self.failure(role="reviewer")
        self.assertIn("--role reviewer", output)
        self.assertIn("retry once after 3.842s", output)
        _, output = self.failure(ref="other")
        self.assertIn("retry once after 3.842s", output)
        rc, output = self.command("log", "--event", "complete", "--outcome", "ok",
                                  "--ref", "next", "--role", "implementer", "--repo", self.root.name)
        self.assertEqual(rc, 0, output)
        _, output = self.failure()
        self.assertIn("retry once after 3.842s", output)

    def test_rate_limit_stops_when_the_log_runs_in_another_checkout(self):
        app = self.root / "app"
        coord = self.root / "coord"
        for checkout in (app, coord):
            checkout.mkdir()
            (checkout / "AGENTS.md").write_text(
                f"## Orchestration\n- Repo-name: {checkout.name}\n", encoding="utf-8"
            )
        self.assets.write_text("preferences:\n  ledger:\n    repo_aliases: {app: canonical-app}\n", encoding="utf-8")
        recovery = ("retry once after", "fresh context with a progress summary", "stop retrying next")
        for failure_cwd, repo_flags in ((coord, ["--repo", str(app)]), (app, []), (coord, [])):
            with self.subTest(cwd=failure_cwd.name, explicit=bool(repo_flags)):
                (self.root / "ledger.jsonl").unlink(missing_ok=True)
                log_cwd = app if failure_cwd == coord and not repo_flags else coord
                expected_repo = "canonical-app" if repo_flags or failure_cwd == app else "coord"
                flags = ["--ref", "next", "--role", "reviewer", "--full"]
                for retries, action in enumerate(recovery):
                    rc, output = self.command("failure", TPM, *flags, *repo_flags, cwd=failure_cwd)
                    self.assertEqual(rc, 0, output)
                    self.assertIn(f"log: --event complete --outcome failed --failure-class rate-limit --ref next "
                                  f"--role reviewer --repo {expected_repo}", output)
                    self.assertIn(f"retries: {retries}/2", output)
                    self.assertIn(action, output)
                    if retries < 2:
                        self.log_failure(output, cwd=log_cwd)

    def test_request_larger_than_configured_tpm_skips_same_context_retry(self):
        self.assets.write_text("providers:\n  - id: pool-a\n    tpm_limit: 200000\n", encoding="utf-8")
        _, output = self.failure()
        self.assertIn("fresh context with a progress summary", output)
        _, output = self.failure("Too many requests: 40 requests per minute")
        self.assertIn("retry once after 60s", output)
        _, output = self.failure("429 Too Many Requests")
        self.assertIn("class: quota", output)

    def test_unrelated_abbreviations_preserve_failure_class(self):
        cases = {
            "Failed to download foo.rpm: connection reset... limit exceeded": "infra",
            "prompt is too long: context length exceeded... (30000 TPM)": "context-cap",
            "InputValidationError: field `rpm` exceeded maximum": "tool",
            "You've hit your weekly limit · resets Dec 10. RPM unaffected": "quota",
            "error: rpm transaction failed: time limit exceeded": "unknown",
            "401 unauthorized: TPM rate limit": "quota",
            "429: rate limit while downloading foo.rpm": "quota",
            "line 429: rpm: command not found": "unknown",
            "line 429: tpm: command not found": "unknown",
            "HTTP 429: RPM exceeded": "rate-limit",
            "error code 429: TPM exceeded": "rate-limit",
        }
        for message, cls in cases.items():
            with self.subTest(message=message):
                rc, output = self.failure(message)
                self.assertEqual(rc, 0, output)
                self.assertIn(f"class: {cls}\n", output)

    def test_zero_tpm_limit_is_rejected(self):
        self.assets.write_text("providers:\n  - id: pool-a\n    tpm_limit: 0\n", encoding="utf-8")
        rc, output = self.command("check")
        self.assertNotEqual(rc, 0, output)
        self.assertIn("tpm_limit", output)
