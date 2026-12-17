"""The optional store receives existing artifacts without changing local command results."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import unittest

from tests._isolation import isolate_module, run_cli, run_in_process, run_orch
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
mode = os.environ["EVIDENCE_MODE"]
if mode == "mismatch":
    print(json.dumps({"ok": False, "error": {"code": "EVIDENCE_IDEMPOTENCY_MISMATCH"}}))
    sys.exit(1)
print("store stdout")
print("store stderr EVIDENCE_IDEMPOTENCY_MISMATCH", file=sys.stderr)
if mode == "timeout":
    time.sleep(5)
sys.exit(mode == "failure")
""", encoding="utf-8")
        self.store.chmod(0o755)

    def write_preferences(self, preferences):
        self.assets.write_text(json.dumps({"preferences": preferences}), encoding="utf-8")

    def invoke(self, *args, mode="absent", config=None, real=False, merged=False, actor=None):
        if config is not None:
            self.write_preferences({"evidence_store": config})
        env = dict(self.env, EVIDENCE_CAPTURE=str(self.captured), EVIDENCE_MODE=mode, PATH=str(self.tools))
        if mode != "absent":
            env["PATH"] = str(self.bin) + os.pathsep + env["PATH"]
        if actor is not None:
            env["T3CODE_THREAD_ID"] = actor
        catalog = ("--catalog", str(self.catalog)) if args[0] == "review-round" else ()
        arguments = (*args, *catalog, "--now", NOW)
        if not real:
            return run_in_process(orch, ORCH, *arguments, cwd=self.checkout, env=env)
        return run_cli(ORCH, *arguments, cwd=self.checkout, env=env,
                       text=True, input="orchestrator stdin must stay private\n", stdout=subprocess.PIPE,
                       stderr=subprocess.STDOUT if merged else subprocess.PIPE)

    def check(self, preferences):
        self.write_preferences(preferences)
        return run_orch(orch, ORCH, ("check", "--catalog", str(self.catalog), "--now", NOW), self.checkout, self.env)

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

    def test_artifact_contract_and_decision_order(self):
        config = {"enabled": True, "command": "swarmready 'evidence adapter'", "producer": "test-producer",
                  "repo": "forge.example/team/project", "timeout_seconds": 2}
        self.mark_retro_due()
        commands = (
            (self.review_report(), self.report, "success"),
            (("plan", "close", str(self.plan), "--note", "Done"), self.plan, "success"),
            (("retro-check", "--repo", "example"), None, "failure"),
        )
        for argv, artifact, mode in commands:
            with self.subTest(command=argv[0]):
                result = self.invoke(*argv, mode=mode, config=config, real=True, merged=True)
                self.assertEqual(result.returncode, 0, result.stdout)
                lines = result.stdout.splitlines(keepends=True)
                notice = "evidence: store command failed (exit 1)\n" if mode == "failure" else "evidence: stored\n"
                self.assertEqual(lines.count(notice), 1, result.stdout)
                self.assertRegex(lines[-1], r"^action: ")
                self.assertNotIn("store stdout", result.stdout)
                self.assertNotIn("store stderr", result.stdout)
                args, payload = self.capture()
                supplied = Path(args[2])
                self.assertEqual(args[:2], ["evidence adapter", "put"])
                self.assertEqual(args[args.index("--base") + 1], str(supplied.parent))
                self.assertEqual(args[args.index("--producer") + 1], config["producer"])
                self.assertEqual(args[args.index("--repo") + 1], config["repo"])
                if artifact:
                    self.assertEqual(payload, artifact.read_bytes())
                else:
                    self.assertTrue(lines[0].startswith("friction: "), result.stdout)
                    lines.remove(notice)
                    self.assertEqual(payload, "".join(lines).encode("utf-8"))
                self.assertFalse(supplied.exists())

    def test_plan_close_isolation_with_store_dispositions(self):
        command = ("plan", "close", str(self.plan), "--note", "Done")
        reference = self.invoke(*command, real=True)
        self.assertEqual((reference.returncode, reference.stderr), (0, ""))
        local = self.plan.read_bytes()
        for index, (mode, enabled, diagnostic, called) in enumerate((
            ("success", "auto", "stored", True),
            ("absent", "auto", "", False),
            ("absent", True, "not found", False),
            ("success", False, "", False),
            ("failure", "auto", "exit 1", True),
            ("timeout", "auto", "timed out", True),
            ("success", True, "", False),
        )):
            with self.subTest(mode=mode, enabled=enabled):
                plan = self.plan.with_name(f"plan-{index}.md")
                plan.write_bytes(PLAN)
                settings = {"enabled": enabled}
                if mode == "timeout":
                    settings["timeout_seconds"] = 0.35
                if mode == "success" and enabled is True:
                    settings["enable"] = True
                result = self.invoke("plan", "close", str(plan), "--note", "Done", mode=mode, config=settings)
                self.assertEqual((result.returncode, result.stdout, plan.read_bytes()),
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

    def test_skips_advisory_and_duplicate_review_and_keys_retro_by_content(self):
        retro = ("retro-check", "--repo", "example")
        advisory = self.invoke(*retro, mode="success", config={"enabled": True})
        self.assertEqual(advisory.stderr, "")
        self.assertFalse(self.captured.exists())
        self.mark_retro_due()
        first = self.invoke(*retro, mode="success", actor="actor-first")
        self.assertEqual((first.returncode, first.stderr), (0, "evidence: stored\n"))
        first_args, first_payload = self.capture()
        repeated = self.invoke(*retro, mode="mismatch", actor="actor-second")
        self.assertEqual((repeated.returncode, repeated.stdout, repeated.stderr), (0, first.stdout, ""))
        self.assertFalse(self.captured.exists())

        self.git("commit", "--allow-empty", "-qm", "Advance HEAD")
        advanced = self.invoke(*retro, mode="success", actor="actor-second")
        self.assertEqual((advanced.returncode, advanced.stdout, advanced.stderr), (0, first.stdout, "evidence: stored\n"))
        advanced_args, advanced_payload = self.capture()
        self.assertEqual(first_payload, advanced_payload)
        self.assertNotEqual(first_args[first_args.index("--idempotency-key") + 1],
                            advanced_args[advanced_args.index("--idempotency-key") + 1])

        self.mark_retro_due()
        changed = self.invoke(*retro, mode="success", actor="actor-second")
        self.assertEqual((changed.returncode, changed.stderr), (0, "evidence: stored\n"))
        changed_args, changed_payload = self.capture()
        self.assertNotEqual(first_payload, changed_payload)
        self.assertNotEqual(advanced_args[advanced_args.index("--idempotency-key") + 1],
                            changed_args[changed_args.index("--idempotency-key") + 1])

        failed = self.invoke(*self.review_report(), mode="failure")
        self.assertEqual((failed.returncode, failed.stderr), (0, "evidence: store command failed (exit 1)\n"))
        self.capture()
        prior = self.ledger.read_bytes()
        repeated_review = self.invoke(*self.review_report(), mode="success")
        self.assertEqual((repeated_review.returncode, repeated_review.stderr), (0, ""))
        self.assertEqual(self.ledger.read_bytes(), prior)
        self.assertFalse(self.captured.exists())

    def test_mismatch_recovers_missing_local_receipt(self):
        self.mark_retro_due()
        retro = ("retro-check", "--repo", "example")
        failed = self.invoke(*retro, mode="failure", config={"enabled": True})
        self.assertEqual(failed.stderr, "evidence: store command failed (exit 1)\n")
        args, _ = self.capture()
        staging = Path(args[2]).parent
        staging.mkdir(mode=0o700)
        (staging / "stale").write_text("interrupted put", encoding="utf-8")
        recovered = self.invoke(*retro, mode="mismatch")
        self.assertEqual((recovered.returncode, recovered.stderr), (0, "evidence: already stored\n"))
        self.capture()
        subsequent = self.invoke(*retro, mode="failure")
        self.assertEqual((subsequent.returncode, subsequent.stdout, subsequent.stderr), (0, recovered.stdout, ""))
        self.assertFalse(self.captured.exists())

    def test_mismatch_without_verified_head_is_a_failure(self):
        plan = self.root / "outside.md"
        command = ("plan", "close", str(plan), "--repo", str(self.root), "--note", "Done")
        for _ in range(2):
            plan.write_bytes(PLAN)
            result = self.invoke(*command, mode="mismatch", config={"repo": "forge.example/team/project"})
            self.assertEqual((result.returncode, result.stderr), (0, "evidence: store command failed (exit 1)\n"))
            self.capture()

    def test_idempotency_key_distinguishes_identity_and_worktree(self):
        module = orch._sibling_module("orch_evidence_sink")
        settings = {"repo": "forge.example/team/project", "producer": "test-producer"}
        digest = "ab" * 32
        args = (settings, self.checkout, "example", ("plan-close", "first.md"), digest)
        first = module._idempotency_key(*args)
        self.assertNotEqual(first, module._idempotency_key(*args[:3], ("plan-close", "second.md"), digest))
        self.assertNotEqual(first, module._idempotency_key(settings, self.root, *args[2:]))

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
        rc, output = self.check({"evidence_store": {"enabled": "yes", "command": "'", "producer": "",
                                                    "repo": "https://x/y", "timeout_seconds": 0, "enable": False}})
        self.assertEqual(rc, 1, output)
        for setting in ("enabled", "command", "producer", "repo", "timeout_seconds", "enable"):
            self.assertRegex(output, rf"preferences\.evidence_store\.{setting}:")
        for legacy, sink in (("red-green", None), (["red-green"], {"enabled": False}),
                             ({"enabled": "red-green", "tests": "always"}, {"enabled": False})):
            with self.subTest(legacy=legacy):
                rc, output = self.check({"evidence": legacy, "evidence_store": sink})
                self.assertEqual(rc, 0, output)
