"""The optional store receives existing artifacts without changing local command results."""

import json
import os
from pathlib import Path
import sys
import unittest

from tests._isolation import isolate_module, run_in_process
from tests._orch_test_support import ORCH, orch
from tests.test_land_receipts import ReceiptFixture

setUpModule = isolate_module
NOW = "2026-11-20T21:00:00Z"
PLAN = b"""# Plan

## Current state

| ID | Item | State | Needs owner | PR / issue |
|---|---|---|---|---|
| work | Work | pending | no | |
"""


class EvidenceSink(ReceiptFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.assets = Path(self.env["AGENT_ORCHESTRATION_ASSETS"])
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.captured = self.root / "captured.json"
        self.report = self.root / "review report.md"
        self.report.write_bytes(b"VERDICT: clean\r\n")
        self.plan = self.root / "plan.md"
        self.plan.write_bytes(PLAN)
        self.store = self.bin / "swarmready"
        self.store.write_text(f"#!{sys.executable}\n" + """
import json, os, pathlib, sys, time
args = sys.argv[1:]
artifact = pathlib.Path(args[args.index("put") + 1])
record = [args, sys.stdin.read(), artifact.read_bytes().hex()]
pathlib.Path(os.environ["EVIDENCE_CAPTURE"]).write_text(json.dumps(record))
print("store stdout")
print("store stderr", file=sys.stderr)
if os.environ["EVIDENCE_MODE"] == "timeout":
    time.sleep(5)
sys.exit(os.environ["EVIDENCE_MODE"] == "failure")
""", encoding="utf-8")
        self.store.chmod(0o755)

    def invoke(self, *args, mode="absent", config=None):
        if config is not None:
            self.assets.write_text(json.dumps({"preferences": {"evidence": config}}), encoding="utf-8")
        env = dict(self.env, EVIDENCE_CAPTURE=str(self.captured), EVIDENCE_MODE=mode)
        if mode != "absent":
            env["PATH"] = str(self.bin) + os.pathsep + env["PATH"]
        catalog = ("--catalog", str(self.catalog)) if args[0] in ("review-round", "check") else ()
        return run_in_process(orch, ORCH, *args, *catalog, "--now", NOW, cwd=self.checkout, env=env)

    def test_all_artifacts_use_file_contract(self):
        config = {"enabled": True, "command": "swarmready 'evidence adapter'", "producer": "test-producer",
                  "repo": "forge.example/team/project", "timeout_seconds": 2}
        commands = (
            (("review-round", "--ref", self.ref, *self.range, "--run-id", "r1", "--implementer", "engine-b",
              "--reviewer", "pool-a:engine-a@high", "--evidence", "checks:green", "--from-report", str(self.report)),
             self.report),
            (("plan", "close", str(self.plan), "--note", "Done"), self.plan),
            (("retro-check", "--repo", "example"), None),
        )
        for argv, artifact in commands:
            with self.subTest(command=argv[0]):
                result = self.invoke(*argv, mode="success", config=config)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(result.stderr, "")
                self.assertTrue(self.captured.exists(), "store did not receive the artifact")
                args, stdin, payload = json.loads(self.captured.read_text(encoding="utf-8"))
                self.captured.unlink()
                supplied = Path(args[2])
                self.assertEqual(args[:2], ["evidence adapter", "put"])
                self.assertEqual(args[args.index("--base") + 1], str(supplied.parent))
                self.assertEqual(args[args.index("--producer") + 1], config["producer"])
                self.assertEqual(args[args.index("--repo") + 1], config["repo"])
                self.assertEqual(stdin, "")
                self.assertEqual(bytes.fromhex(payload), artifact.read_bytes() if artifact else result.stdout.encode("utf-8"))
                if artifact is None:
                    self.assertFalse(supplied.exists())

    def test_plan_close_isolation_with_store_dispositions(self):
        command = ("plan", "close", str(self.plan), "--note", "Done")
        reference = self.invoke(*command, mode="success")
        self.assertEqual(reference.returncode, 0, reference.stderr)
        local = self.plan.read_bytes()
        for mode, enabled, diagnostic, called in (
            ("success", "auto", "", True),
            ("absent", "auto", "not found", False),
            ("success", False, "disabled", False),
            ("failure", "auto", "exit 1", True),
            ("timeout", "auto", "timed out", True),
        ):
            with self.subTest(mode=mode, enabled=enabled):
                self.plan.write_bytes(PLAN)
                self.captured.unlink(missing_ok=True)
                settings = {"enabled": enabled}
                if mode == "timeout":
                    settings["timeout_seconds"] = 0.25
                result = self.invoke(*command, mode=mode, config=settings)
                self.assertEqual((result.returncode, result.stdout, self.plan.read_bytes()),
                                 (reference.returncode, reference.stdout, local))
                self.assertEqual(self.captured.exists(), called)
                if diagnostic:
                    self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
                    self.assertTrue(result.stderr.startswith("evidence: "), result.stderr)
                    self.assertIn(diagnostic, result.stderr)
                else:
                    self.assertEqual(result.stderr, "")
                    args, _, _ = json.loads(self.captured.read_text(encoding="utf-8"))
                    self.assertEqual(args[:2], ["evidence", "put"])
                    self.assertEqual(args[args.index("--producer") + 1], "agent-orchestration")
                    self.assertNotIn("--repo", args)

    def test_check_validates_sink_keys_and_preserves_legacy_priorities(self):
        result = self.invoke("check", config={"enabled": "yes", "command": "'", "producer": "", "repo": "https://x/y",
                                             "timeout_seconds": 0})
        self.assertEqual(result.returncode, 1, result.stdout)
        for setting in ("enabled", "command", "producer", "repo", "timeout_seconds"):
            self.assertIn(f"preferences.evidence.{setting}", result.stdout)
        for config in ("red-green", ["red-green"], {"tests": "red-green", "enabled": False}):
            with self.subTest(config=config):
                result = self.invoke("check", config=config)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
