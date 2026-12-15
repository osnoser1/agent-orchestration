"""Exercise the Python launch route and its TypeScript compiler together."""

import hashlib
import json
from pathlib import Path
import shutil
import tempfile
import unittest

from tests._isolation import isolate_module, run_cli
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
                         "orch.py review-round --brief --ref EX-21", "One blocking command"):
            self.assertIn(expected, text)
        for absent in ("PUBLISH_MODE:", "WORKER_SELF_REVIEW:", "DOC REVIEW:", "private-test-evidence"):
            self.assertNotIn(absent, text)
        selection, = [row for line in ledger.read_text().splitlines()
                      if (row := json.loads(line)).get("event") == "select-receipt"]
        self.assertEqual(selection["brief_sha"], hashlib.sha256(payload.read_bytes()).hexdigest())
        self.assertEqual(selection["paths"], ["src/**"])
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
                self.run_orch(*args)
                payload = json.loads((self.cwd / "dispatch.payload.json").read_text())
                self.assertEqual(payload["message"], preview.stdout)
                self.assertEqual(payload["modelSelection"]["instanceId"], "codex")
                if harness == "codex":
                    self.assertEqual(payload["argv"][-1], preview.stdout)

    def test_orchestrator_receipt_ref_matches_phase_header(self):
        spec = self.cwd / "dispatch.launch.yaml"
        spec.write_text(spec.read_text().replace("role: implementer", "role: orchestrator"))
        result = self.run_orch("launch", spec.name, "--no-probe", "--print-brief", "--ref", "EX-21",
                               "--assets", "pools.yaml", "--catalog", "catalog.yaml", "--ledger", "phase.jsonl")
        self.assertIn("phase close or handback: run orch.py log --role orchestrator --ref EX-21 --repo example-importer",
                      result.stdout)
        self.assertIn("orch.py dispatch-check --ref=EX-21", result.stderr)
        row = json.loads((self.cwd / "phase.jsonl").read_text())
        self.assertEqual(row["ref"], "EX-21")
        self.assertEqual(row["repo"], "example-importer")
