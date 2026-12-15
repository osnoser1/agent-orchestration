"""Exercise the Python launch route and its TypeScript compiler together."""

import hashlib
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from subprocess import CompletedProcess
from unittest.mock import patch

from tests._isolation import isolate_module, run_cli
from tests._orch_test_support import orch
from tools import behaviour

ROOT = Path(__file__).resolve().parents[1]
ORCH = ROOT / behaviour.SKILL_PATH / "scripts/orch.py"
setUpModule = isolate_module


@unittest.skipUnless((ROOT / "engine/node_modules/.bin/node").is_file(), "pinned engine Node is unavailable")
class LaunchBriefTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.cwd = Path(folder.name)
        self.env = behaviour.fixture_env(self.cwd)
        fixtures = ROOT / behaviour.FIXTURES / "inputs"
        for name in ("pools.yaml", "catalog.yaml"):
            shutil.copyfile(fixtures / name, self.cwd / name)
        pools = self.cwd / "pools.yaml"
        pools.write_text(pools.read_text().replace("id: pool-b", "id: pool-b\n    effort_key: effort"))
        fixture = ROOT / Path(behaviour.HAPPY_PATHS).parent / "happy-path-inputs/brief-dispatch"
        shutil.copytree(fixture, self.cwd, dirs_exist_ok=True)

    def run_orch(self, *args, rc=0):
        result = run_cli(ORCH, *args, cwd=self.cwd, env=self.env, capture_output=True, text=True)
        self.assertEqual(result.returncode, rc, result.stdout + result.stderr)
        return result

    def test_review_history_and_plain_payload_digest(self):
        checkout = self.cwd / "checkout"
        checkout.mkdir()
        base, head = behaviour.fixture_checkout(checkout, self.env)
        spec = self.cwd / "dispatch.launch.yaml"
        spec.write_text(spec.read_text().replace("role: implementer", "role: reviewer\nimplementer: engine-a")
                        .replace("repo: .", "repo: checkout"))
        catalog = self.cwd / "catalog.yaml"
        catalog.write_text(catalog.read_text().replace("scores: {high: 65}", "scores: {high: 30}"))
        ledger = self.cwd / "brief.jsonl"
        prior = {"event": "review-round", "repo": "checkout", "ref": "EX-21", "base": base, "head": head,
                 "dirty": False, "result": "findings", "run_id": "earlier-review", "finding_classes": {"security": 1},
                 "evidence": "private-test-evidence"}
        ledger.write_text(json.dumps(prior) + "\n")
        self.run_orch("launch", spec.name, "--no-probe", "--harness", "fixture-harness", "--ref", "EX-21",
                      "--assets", "pools.yaml", "--catalog", "catalog.yaml", "--ledger", ledger.name,
                      "--paths", "src/**", "--head", head, "--run-id", "compiled-review")
        payload = self.cwd / "dispatch.payload.txt"
        text = payload.read_text()
        for expected in ("REVIEWED HEAD: " + head, "security=1", base + ".." + head,
                         "orch.py review-round --brief --ref EX-21 --repo-dir .", "One blocking command"):
            self.assertIn(expected, text)
        for absent in ("PUBLISH_MODE:", "WORKER_SELF_REVIEW:", "DOC REVIEW:", "private-test-evidence"):
            self.assertNotIn(absent, text)
        selection, = [row for line in ledger.read_text().splitlines()
                      if (row := json.loads(line)).get("event") == "select-receipt"]
        self.assertEqual(selection["brief_sha"], hashlib.sha256(payload.read_bytes()).hexdigest())
        self.assertEqual(selection["paths"], ["src/**"])
        self.assertIs(selection["provisional"], False)
        common = ("--assets", "pools.yaml", "--catalog", "catalog.yaml", "--ledger", ledger.name)
        manual = self.run_orch("select", "--full", "--role", "reviewer", "--implementer", "engine-a",
                               "--available", "pool-b:engine-b", "--risk", "medium", "--complexity", "hard",
                               "--repo", "checkout", "--ref", "EX-22", "--run-id", "manual-review", *common)
        self.assertIn("below tier", manual.stdout)
        observation = json.loads((ROOT / behaviour.FIXTURES / "inputs/dispatch-observation.json").read_text())
        history = []
        for ref, receipt in (("EX-21", "compiled-review"), ("EX-22", "manual-review")):
            observation["runId"] = receipt + "-worker"
            (self.cwd / "observed.json").write_text(json.dumps(observation))
            self.run_orch("dispatch-check", "--harness", "t3", "--ref", ref, "--selection", receipt,
                          "--observed", "observed.json", *common)
            output = self.run_orch("history", "--role", "reviewer", "--ref", ref, *common).stdout
            history.append(next(line.replace(ref, "ITEM") for line in output.splitlines() if line.startswith(ref + ":")))
        self.assertEqual(history[0], history[1])
        self.run_orch("launch", "--check-brief", payload.name, "--brief-role", "reviewer")
        payload.write_text(text.replace("REVIEWED HEAD:", "UNRECOGNIZED HEAD:"))
        error = self.run_orch("launch", "--check-brief", payload.name, "--brief-role", "reviewer", rc=1)
        self.assertIn("error: missing or empty REVIEWED HEAD", error.stdout)
        self.assertIn("action: add these non-empty FIELD:", error.stdout)

    def test_native_payloads_carry_the_same_brief_as_preview(self):
        spec = self.cwd / "dispatch.launch.yaml"
        spec.write_text(spec.read_text().replace("pool-b:engine-b", "codex:gpt-6-2-sol"))
        (self.cwd / "pools.yaml").write_text("providers: [{id: codex, status: ok}]\n")
        for harness in ("t3", "codex"):
            with self.subTest(harness=harness):
                args = ("launch", spec.name, "--no-probe", "--harness", harness, "--assets", "pools.yaml")
                preview = self.run_orch(*args, "--print-brief")
                launched = self.run_orch(*args)
                payload = json.loads((self.cwd / "dispatch.payload.json").read_text())
                self.assertEqual(payload["message"], preview.stdout)
                self.assertEqual(payload["modelSelection"]["instanceId"], "codex")
                if harness == "codex":
                    self.assertEqual(payload["argv"][-1], preview.stdout)
                    self.assertIn("record thread.started.thread_id", launched.stdout)

    def test_orchestrator_receipt_ref_matches_phase_header(self):
        spec = self.cwd / "dispatch.launch.yaml"
        spec.write_text(spec.read_text().replace("role: implementer", "role: orchestrator"))
        result = self.run_orch("launch", spec.name, "--no-probe", "--print-brief", "--ref", "EX-21",
                               "--assets", "pools.yaml", "--catalog", "catalog.yaml", "--ledger", "phase.jsonl")
        self.assertIn("phase close or handback: run orch.py log --role orchestrator --ref EX-21 --repo example-importer",
                      result.stdout)
        self.assertIn("run launch without --print-brief", result.stderr)
        self.assertFalse((self.cwd / "phase.jsonl").exists())
        self.run_orch("launch", spec.name, "--no-probe", "--ref", "EX-21", "--assets", "pools.yaml",
                      "--catalog", "catalog.yaml", "--ledger", "phase.jsonl")
        row = json.loads((self.cwd / "phase.jsonl").read_text())
        self.assertEqual(row["ref"], "EX-21")
        self.assertEqual(row["repo"], "example-importer")

    def test_text_relaunch_removes_only_generated_output(self):
        args = ("launch", "dispatch.launch.yaml", "--no-probe", "--harness", "gemini",
                "--assets", "pools.yaml", "--catalog", "catalog.yaml")
        self.run_orch(*args)
        payload = self.cwd / "dispatch.payload.txt"
        self.assertTrue(payload.is_file())
        error = self.run_orch(*args, "--ref", "invalid\tref", rc=1)
        self.assertIn("removed stale payload", error.stdout)
        self.assertFalse(payload.exists())
        payload.write_text("Manual notes.")
        self.run_orch(*args, "--paths", "../outside/**", rc=1)
        self.assertEqual(payload.read_text(), "Manual notes.")

    def test_preview_harness_errors_and_receipts(self):
        path = self.cwd / "dispatch.launch.yaml"
        spec = path.read_text()
        path.write_text(spec.replace("harness: t3\n", ""))
        args = ("launch", path.name, "--print-brief", "--no-probe", "--assets", "pools.yaml",
                "--catalog", "catalog.yaml", "--ledger", "preview.jsonl")
        missing = self.run_orch(*args, rc=1)
        self.assertIn("pass --harness NAME", missing.stderr)
        self.assertEqual(missing.stdout, "")
        invalid = self.run_orch(*args, "--out", "brief.txt", rc=1)
        self.assertIn("use --print-brief without --out", invalid.stderr)
        self.assertEqual(invalid.stdout, "")
        path.write_text(spec.replace("harness: t3", "harness: gemini"))
        preview = self.run_orch(*args)
        self.assertIn("One blocking command", preview.stdout)
        self.assertFalse((self.cwd / "preview.jsonl").exists())

    def test_skill_install_has_a_manual_route_without_the_engine(self):
        skill = self.cwd / "installed" / "skill"
        shutil.copytree(ORCH.parents[1], skill)
        installed = skill / "scripts/orch.py"
        for args in (("launch", "dispatch.launch.yaml", "--no-probe", "--assets", "pools.yaml",
                      "--catalog", "catalog.yaml"), ("launch", "--check-brief", "inputs.md")):
            result = run_cli(installed, *args, cwd=self.cwd, env=self.env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertIn("action: use a hand-written brief", result.stdout)
            self.assertNotIn(str(self.cwd), result.stdout)

    def test_review_warning_and_manual_text_log(self):
        checkout = self.cwd / "checkout"
        checkout.mkdir()
        _, head = behaviour.fixture_checkout(checkout, self.env)
        behaviour.fixture_git(checkout, self.env, "remote", "add", "origin", "https://github.com/example/importer.git")
        gh = self.cwd / "gh"
        forge_head = "b" * 40
        gh.write_text("#!/bin/sh\nprintf '%s\\n' '" + json.dumps({"headRefOid": forge_head, "statusCheckRollup": []}) + "'\n")
        gh.chmod(0o700)
        self.env["PATH"] = str(self.cwd) + ":" + self.env["PATH"]
        spec = self.cwd / "dispatch.launch.yaml"
        spec.write_text(spec.read_text().replace("role: implementer", "role: reviewer\nimplementer: engine-a")
                        .replace("repo: .", "repo: checkout").replace("pool-b:engine-b", "pool-a:engine-z"))
        args = ("launch", spec.name, "--no-probe", "--harness", "gemini", "--assets", "pools.yaml",
                "--catalog", "catalog.yaml", "--head", head, "--ref", "github.com/example/importer#1")
        preview = self.run_orch(*args, "--print-brief", "--parent", "thread-123")
        self.assertIn("warning: reviewed head differs from the forge PR head", preview.stderr)
        self.assertIn("use a fresh review context", preview.stderr)
        self.assertIn("COORDINATOR: thread-123", preview.stdout)
        self.assertIn("REVIEW VERIFICATION: orch.py review-round --brief", preview.stdout)
        spec.write_text(spec.read_text().replace("brief_inputs:", "brief:"))
        manual = self.run_orch(*args)
        self.assertIn("log: orch.py log", manual.stdout)
        self.assertIn("action: send the text payload", manual.stdout)


class EngineReplyTests(unittest.TestCase):
    def test_malformed_engine_replies_name_a_fix_and_preserve_stderr(self):
        bridge = orch._sibling_module("orch_brief_bridge")
        for output in ("[]", "{}", '{"missing": "GOAL"}'):
            with (self.subTest(output=output),
                  patch.object(bridge.subprocess, "run", return_value=CompletedProcess(
                      ["node"], 0, stdout=output, stderr="engine diagnostic")),
                  patch.object(bridge.sys, "stderr") as stderr):
                with self.assertRaisesRegex(ValueError, "restore the matching brief engine and rerun launch"):
                    bridge._engine(["node"], {"mode": "check"})
                stderr.write.assert_any_call("engine diagnostic")
