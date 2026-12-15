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
        subprocess.run(["git", *args], env=self.env, cwd=self.root, check=True, capture_output=True)

    def handback(self, text, ref="task", *flags):
        self.report.write_text(text)
        return run_cli(ORCH, "handback", "--ref", ref, "--report", str(self.report),
                       "--repo", "team/project", "--ledger", str(self.ledger), *flags, cwd=self.root,
                       env=self.env, capture_output=True, text=True, timeout=30)

    @staticmethod
    def receipt(url=None, head="1" * 40):
        return {"STATUS": "DONE", "PR": url, "HEAD": head, "CHECKS": "", "OBSTACLES": [],
                "VERIFICATION": [], "SUMMARY": ""}

    def block(self, url=None, head="1" * 40):
        return "STATUS: DONE\n```orch-receipt\n" + json.dumps(self.receipt(url, head)) + "\n```\n"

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

    def test_implicit_sidecar_and_engine_failure(self):
        sidecar = self.root / ".git/orch-receipt.json"
        sidecar.write_text(json.dumps(self.receipt()))
        out = self.handback("STATUS: DONE\n")
        self.assertEqual(json.loads(out.stdout.splitlines()[0])["check"], "head-mismatch")
        sidecar.unlink()
        broken = self.root / "broken.jsonl"
        archive = broken.with_suffix(".jsonl.receipts")
        archive.mkdir()
        archive.chmod(0o755)
        out = self.handback(self.block(), "task", "--ledger", str(broken))
        self.assertEqual(out.returncode, 1)
        self.assertIn("action: restore the receipt engine", out.stdout)
        self.assertNotIn("engine unavailable", out.stdout)
