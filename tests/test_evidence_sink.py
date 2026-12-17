"""The optional store receives existing artifacts without changing local command results."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import unittest

from tests._isolation import isolate_module, run_cli
from tests._orch_test_support import ORCH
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
        self.tools = self.root / "tools"
        self.tools.mkdir()
        (self.tools / "git").symlink_to(shutil.which("git"))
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

    def invoke(self, *args, mode="absent", config=None, preferences=None, merged=False):
        if config is not None:
            preferences = {"evidence_store": config}
        if preferences is not None:
            self.assets.write_text(json.dumps({"preferences": preferences}), encoding="utf-8")
        env = dict(self.env, EVIDENCE_CAPTURE=str(self.captured), EVIDENCE_MODE=mode, PATH=str(self.tools))
        if mode != "absent":
            env["PATH"] = str(self.bin) + os.pathsep + env["PATH"]
        catalog = ("--catalog", str(self.catalog)) if args[0] in ("review-round", "check") else ()
        return run_cli(ORCH, *args, *catalog, "--now", NOW, cwd=self.checkout, env=env,
                       text=True, input="orchestrator stdin must stay private\n", stdout=subprocess.PIPE,
                       stderr=subprocess.STDOUT if merged else subprocess.PIPE)

    def review_report(self):
        return ("review-round", "--ref", self.ref, *self.range, "--run-id", "r1", "--implementer", "engine-b",
                "--reviewer", "pool-a:engine-a@high", "--evidence", "checks:green", "--from-report", str(self.report))

    def mark_retro_due(self, repo="example"):
        with self.ledger.open("a", encoding="utf-8") as stream:
            json.dump({"event": "friction", "repo": repo, "ref": "retro-item", "ts": NOW,
                       "category": "tool-economy", "severity": "P1"}, stream)
            stream.write("\n")

    def capture(self):
        args, stdin, payload = json.loads(self.captured.read_text(encoding="utf-8"))
        self.captured.unlink()
        self.assertEqual(stdin, "")
        self.assertRegex(args[args.index("--idempotency-key") + 1], r"^[a-f0-9]{64}$")
        return args, bytes.fromhex(payload)

    def test_all_artifacts_use_file_contract(self):
        config = {"enabled": True, "command": "swarmready 'evidence adapter'", "producer": "test-producer",
                  "repo": "forge.example/team/project", "timeout_seconds": 2}
        self.mark_retro_due()
        commands = (
            (self.review_report(), self.report),
            (("plan", "close", str(self.plan), "--note", "Done"), self.plan),
            (("retro-check", "--repo", "example"), None),
        )
        for argv, artifact in commands:
            with self.subTest(command=argv[0]):
                result = self.invoke(*argv, mode="success", config=config)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertNotIn("store stdout", result.stdout)
                self.assertEqual(result.stderr, "evidence: stored\n")
                args, payload = self.capture()
                supplied = Path(args[2])
                self.assertEqual(args[:2], ["evidence adapter", "put"])
                self.assertEqual(args[args.index("--base") + 1], str(supplied.parent))
                self.assertEqual(args[args.index("--producer") + 1], config["producer"])
                self.assertEqual(args[args.index("--repo") + 1], config["repo"])
                self.assertEqual(payload, artifact.read_bytes() if artifact else result.stdout.encode("utf-8"))
                if artifact is None:
                    self.assertFalse(supplied.exists())

    def test_plan_close_isolation_with_store_dispositions(self):
        command = ("plan", "close", str(self.plan), "--note", "Done")
        reference = self.invoke(*command)
        self.assertEqual((reference.returncode, reference.stderr), (0, ""))
        local = self.plan.read_bytes()
        for mode, enabled, diagnostic, called in (
            ("success", "auto", "stored", True),
            ("absent", "auto", "", False),
            ("absent", True, "not found", False),
            ("success", False, "", False),
            ("failure", "auto", "exit 1", True),
            ("timeout", "auto", "timed out", True),
        ):
            with self.subTest(mode=mode, enabled=enabled):
                self.plan.write_bytes(PLAN)
                settings = {"enabled": enabled, "timeout_seconds": 0.5} if mode == "timeout" else {"enabled": enabled}
                result = self.invoke(*command, mode=mode, config=settings)
                self.assertEqual((result.returncode, result.stdout, self.plan.read_bytes()),
                                 (reference.returncode, reference.stdout, local))
                self.assertEqual(self.captured.exists(), called)
                if called:
                    args, _ = self.capture()
                    self.assertEqual(args[:2], ["evidence", "put"])
                    self.assertEqual(args[args.index("--producer") + 1], "agent-orchestration")
                if diagnostic:
                    self.assertRegex(result.stderr, rf"\Aevidence: [^\n]*{diagnostic}[^\n]*\n\Z")
                else:
                    self.assertEqual(result.stderr, "")

    def test_merged_output_keeps_the_decision_last(self):
        config = {"enabled": True, "repo": "forge.example/team/project"}
        self.mark_retro_due()
        for command, mode in ((("plan", "close", str(self.plan), "--note", "Done"), "success"),
                              (self.review_report(), "success"),
                              (("retro-check", "--repo", "example"), "failure")):
            with self.subTest(command=command[0]):
                result = self.invoke(*command, mode=mode, config=config, merged=True)
                self.assertEqual(result.returncode, 0, result.stdout)
                lines = result.stdout.splitlines()
                notice = "evidence: store command failed (exit 1)" if mode == "failure" else "evidence: stored"
                self.assertEqual(lines.count(notice), 1, result.stdout)
                self.assertRegex(lines[-1], r"^(action|ok|error): ")
                if command[0] == "retro-check":
                    self.assertTrue(lines[0].startswith("friction: "), result.stdout)
                self.assertNotIn("store stdout", result.stdout)
                self.capture()

    def test_skips_advisory_and_duplicate_review_and_keys_retro_by_content(self):
        config = {"enabled": True, "repo": "forge.example/team/project"}
        retro = ("retro-check", "--repo", "example")
        advisory = self.invoke(*retro, mode="success", config=config)
        self.assertEqual(advisory.stderr, "")
        self.assertFalse(self.captured.exists())
        self.mark_retro_due()
        captures = []
        for new_content in (False, False, True):
            if new_content:
                self.mark_retro_due()
            self.assertEqual(self.invoke(*retro, mode="success").returncode, 0)
            args, _ = self.capture()
            captures.append((args[2], args[args.index("--idempotency-key") + 1]))
        self.assertEqual(captures[0], captures[1])
        self.assertNotEqual(captures[1][1], captures[2][1])
        self.assertEqual(self.invoke(*self.review_report(), mode="success").returncode, 0)
        self.capture()
        prior = self.ledger.read_bytes()
        repeated = self.invoke(*self.review_report(), mode="success")
        self.assertEqual(repeated.returncode, 0, repeated.stdout)
        self.assertEqual(repeated.stderr, "")
        self.assertEqual(self.ledger.read_bytes(), prior)
        self.assertFalse(self.captured.exists())

    def test_unresolved_repo_and_rejected_retro_claim(self):
        repo = "foreign-alias"
        self.mark_retro_due(repo)
        command = ("retro-check", "--repo", repo)
        auto = self.invoke(*command, mode="success", config={"enabled": "auto"})
        forced = self.invoke(*command, mode="success", config={"enabled": True})
        self.assertEqual((auto.returncode, forced.returncode), (0, 0))
        self.assertEqual(auto.stdout, forced.stdout)
        self.assertEqual(auto.stderr, "")
        self.assertEqual(forced.stderr, "evidence: repository unresolved; set preferences.evidence_store.repo\n")
        rejected = self.invoke(*command, "--claim", "missing", mode="success")
        self.assertEqual((rejected.returncode, rejected.stderr), (1, ""))
        self.assertFalse(self.captured.exists())

    def test_check_validates_sink_keys_and_preserves_legacy_priorities(self):
        result = self.invoke("check", config={"enabled": "yes", "command": "'", "producer": "", "repo": "https://x/y",
                                             "timeout_seconds": 0, "enable": False})
        self.assertEqual(result.returncode, 1, result.stdout)
        for setting in ("enabled", "command", "producer", "repo", "timeout_seconds", "enable"):
            self.assertRegex(result.stdout, rf"preferences\.evidence_store\.{setting}:")
        for legacy in ("red-green", ["red-green"], {"enabled": "red-green", "tests": "always"}):
            with self.subTest(legacy=legacy):
                result = self.invoke("check", preferences={"evidence": legacy, "evidence_store": {"enabled": False}})
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
