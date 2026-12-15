"""Exercise the Python receipt bridge against the prepared engine."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from tests._isolation import isolate_module, run_cli
from tools.behaviour import workflow_available

ROOT = Path(__file__).resolve().parents[1]
ORCH = ROOT / "skills/agent-orchestration/scripts/orch.py"
setUpModule = isolate_module


@unittest.skipUnless(workflow_available(ROOT, {"requires_pinned_engine": True}), "pinned engine required")
class ReceiptCLI(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.env = {**os.environ, "HOME": temp.name, "PATH": temp.name + os.pathsep + os.environ["PATH"]}
        self.report = self.root / "report"
        self.ledger = self.root / "ledger.jsonl"
        self.change_git("init", "-q")
        self.change_git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                        "commit", "--allow-empty", "-qm", "fixture")

    def change_git(self, *args):
        return subprocess.run(["git", *args], env=self.env, cwd=self.root, check=True,
                              capture_output=True, text=True).stdout.strip()

    def handback(self, text, ref="task", *flags):
        self.report.write_text(text)
        return run_cli(ORCH, "handback", "--ref", ref, "--report", str(self.report),
                       "--repo", "team/project", "--ledger", str(self.ledger), *flags, cwd=self.root,
                       env=self.env, capture_output=True, text=True, timeout=30)

    @staticmethod
    def receipt(url=None, head="1" * 40, status="DONE"):
        return {"STATUS": status, "PR": url, "HEAD": head, "CHECKS": "", "OBSTACLES": [],
                "VERIFICATION": [], "SUMMARY": ""}

    def block(self, url=None, head="1" * 40, status="DONE"):
        return f"STATUS: {status}\n```orch-receipt\n" + json.dumps(self.receipt(url, head, status)) + "\n```\n"

    def test_large_receipts_verify_and_oversized_reports_hold(self):
        for size, wrapped in ((60_000, False), (1_000_000, False), (10_000_000, False), (250_000, True)):
            with self.subTest(size=size, wrapped=wrapped):
                text = "STATUS: DONE\n" + "x" * size + "\n" + self.block().partition("\n")[2]
                result = self.handback(json.dumps({"result": text}) if wrapped else text)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertEqual(json.loads(result.stdout.splitlines()[0])["check"], "head-mismatch")
                self.assertIn("action: pass the worker checkout with --repo-dir", result.stdout)
        result = self.handback("x" * (16 * 1024 * 1024 + 1))
        self.assertEqual(result.returncode, 1)
        self.assertIn("no larger than 16 MiB", result.stdout)

    def test_pr_binding_and_forge_state(self):
        gh = self.root / "gh"
        gh.write_text("#!/bin/sh\ntest \"$3\" = 943 || exit 1\nprintf '%s\\n' \"$FIXTURE_PR\"\n")
        gh.chmod(0o700)
        url = "https://github.com/team/project/pull/"
        self.env["FIXTURE_PR"] = json.dumps({"headRefOid": "1" * 40, "state": "OPEN"})
        self.ledger.write_text(json.dumps({"event": "select", "ref": "task", "repo": "project",
                                           "pr_url": url + "943"}) + "\n")
        for ref in ("PR-943", "team/project#943", "github.com/team/project#943", url + "943", "task"):
            with self.subTest(ref=ref):
                result = self.handback(self.block(url + "937"), ref)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertEqual(json.loads(result.stdout.splitlines()[0])["check"], "wrong-pr")
                result = self.handback(self.block(url + "943"), ref)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("verify self-reported CHECKS", result.stdout)
        self.env["FIXTURE_PR"] = json.dumps({"headRefOid": "1" * 40, "state": "MERGED"})
        result = self.handback(self.block(url + "943"), url + "943")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(json.loads(result.stdout.splitlines()[0])["check"], "closed-pr")

    def test_stale_sidecar_does_not_hold_correct_inline_receipt(self):
        sidecar = self.root / ".git/orch-receipt.json"
        sidecar.write_text(json.dumps(self.receipt(head=self.change_git("rev-parse", "HEAD"))))
        self.change_git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                        "commit", "--allow-empty", "-qm", "next item")
        report = self.block(head=self.change_git("rev-parse", "HEAD"))
        out = self.handback(report, "next-item", "--repo-dir", str(self.root))
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertEqual(json.loads(out.stdout.splitlines()[0])["check"], "checkout")
        explicit = self.handback(report, "next-item", "--receipt", str(sidecar))
        self.assertEqual(explicit.returncode, 1)
        self.assertEqual(json.loads(explicit.stdout.splitlines()[0])["check"], "invalid")

    def test_stale_sidecar_does_not_hold_legacy_blocked_report(self):
        sidecar = self.root / ".git/orch-receipt.json"
        sidecar.write_text(json.dumps(self.receipt(head=self.change_git("rev-parse", "HEAD"))))
        out = self.handback("STATUS: BLOCKED\nNeeds a decision.\n")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn("receipt action:", out.stdout)
        self.assertIn("--outcome incomplete", out.stdout)
        self.assertFalse(self.ledger.exists())

    def test_stale_sidecar_does_not_verify_another_item(self):
        sidecar = self.root / ".git/orch-receipt.json"
        sidecar.write_text(json.dumps(self.receipt(head=self.change_git("rev-parse", "HEAD"))))
        out = self.handback("STATUS: DONE\n", "other-item")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn("receipt action:", out.stdout)
        self.assertIn("action: review the result for other-item", out.stdout)
        self.assertFalse(self.ledger.exists())

    def test_design_block_without_pr_routes_for_bound_pr_ref(self):
        url = "https://github.com/team/project/pull/943"
        assets = self.root / "assets.yaml"
        assets.write_text("preferences: {handback: {auto_classify: false}}\n")
        out = self.handback(self.block(head=None, status="BLOCKED"), url,
                            "--design-block", "--run-id", "blocked",
                            "--effective", "codex:gpt-6-2-sol@medium", "--assets", str(assets))
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertEqual(json.loads(out.stdout.splitlines()[0])["check"], "no-head")
        self.assertIn("--outcome blocked-design", out.stdout)

    def test_item_bound_to_pr_can_report_without_pr_delivery(self):
        url = "https://github.com/team/project/pull/943"
        self.ledger.write_text(json.dumps({"event": "select", "ref": "task", "repo": "project",
                                           "pr_url": url}) + "\n")
        for status, head, check in (
            ("BLOCKED", None, "no-head"),
            ("ESCALATE", None, "no-head"),
            ("INCOMPLETE", self.change_git("rev-parse", "HEAD"), "checkout"),
            ("DONE", None, "wrong-pr"),
        ):
            with self.subTest(status=status):
                out = self.handback(self.block(head=head, status=status))
                expected = 1 if status == "DONE" else 0
                self.assertEqual(out.returncode, expected, out.stdout + out.stderr)
                self.assertEqual(json.loads(out.stdout.splitlines()[0])["check"], check)
                if status == "ESCALATE":
                    self.assertIn("route the escalation using the receipt summary", out.stdout)

    def test_engine_failure_holds_instead_of_falling_back(self):
        broken = self.root / "broken.jsonl"
        archive = broken.with_suffix(".jsonl.receipts")
        archive.mkdir()
        archive.chmod(0o755)
        out = self.handback(self.block(), "task", "--ledger", str(broken))
        self.assertEqual(out.returncode, 1)
        self.assertIn("action: restore the receipt engine", out.stdout)
        self.assertNotIn("engine unavailable", out.stdout)
