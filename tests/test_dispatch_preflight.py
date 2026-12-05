import json
from pathlib import Path
import shutil
import tempfile
import unittest

from tests._isolation import isolate_module as setUpModule, run_cli


ROOT = Path(__file__).resolve().parents[1]
ORCH = ROOT / "skills/agent-orchestration/scripts/orch.py"
INPUTS = ROOT / "tests/fixtures/behaviour/inputs"
NOW = "2026-11-20T21:00:00Z"


class DispatchPreflight(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        shutil.copytree(INPUTS, self.root, dirs_exist_ok=True)
        self.discovery = self.root / "dispatch-discovery.json"
        self.receipt = self.root / "preflight.json"
        self.assets = self.root / "dispatch-pools.yaml"
        self.rollout = next((self.root / "dispatch-quota").rglob("*.jsonl"))

    def cli(self, *args, now=NOW, rc=0, harness="t3"):
        result = run_cli(ORCH, "--harness", harness, *map(str, args), "--assets", str(self.assets),
                         "--catalog", str(self.root / "catalog.yaml"), "--now", now,
                         cwd=self.root, capture_output=True, text=True)
        self.assertEqual(result.returncode, rc, result.stdout + result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertTrue(result.stdout.splitlines()[-1].startswith("action:"), result.stdout)
        return result.stdout

    def preflight(self, *args, **kwargs):
        return self.cli("select", "--discovery", self.discovery, "--write-preflight", self.receipt,
                        "--complexity", "hard", "--risk", "medium", *args, **kwargs)

    def before(self, *args, role="implementer", **kwargs):
        return self.cli("dispatch-check", "--before", "--ref", "api", "--dispatch-role", role,
                        "--expected", "@" + str(self.receipt), *args, **kwargs)

    def offers(self, offers, now=NOW):
        self.discovery.write_text(json.dumps({"harness": "t3", "observed_at": now, "offers": offers}))

    def sample(self, used, now=NOW):
        row = json.loads(self.rollout.read_text())
        row["timestamp"] = now
        row["payload"]["rate_limits"]["primary"]["used_percent"] = used
        self.rollout.write_text(json.dumps(row) + "\n")

    def test_launch_replaces_plan_offer_with_fresh_discovery(self):
        (self.root / "brief.md").write_text("Implement the change.\n")
        spec = self.root / "job.launch.yaml"
        spec.write_text("role: implementer\nbrief: brief.md\navailable: [pool-a:engine-a]\n"
                        "rubric: {size: 1, uncertainty: 1, deps: 1, consequences: 1, verification: 1, coordination: 0}\n")
        self.offers(["pool-b:engine-b"])
        self.assets.write_text(self.assets.read_text().replace("family: family-b", "family: family-b\n    effort_key: effort"))
        self.cli("launch", spec, "--discovery", self.discovery)
        path = self.root / "job.payload.json"
        self.assertEqual(json.loads(path.read_text())["modelSelection"]["model"], "engine-b")
        self.receipt = Path(str(path) + ".preflight.json")
        self.assertIn("validated preflight", self.before("--payload", path))
        path.write_text("{}")
        self.assertIn("changed", self.before("--payload", path, rc=1))

    def test_reviewer_refreshes_quota_and_selects_the_viable_offer(self):
        # Both routes are probed offline with a different rollout for pool A.
        shutil.copytree(self.root / "dispatch-quota", self.root / "other-quota")
        self.assets.write_text(self.assets.read_text().replace("family: family-a",
                               "family: family-a\n    probe: {kind: codex, codex_home: other-quota}"))
        self.preflight("--role", "reviewer", "--implementer", "engine-a")
        self.assertIn("pool-b:engine-b@", json.loads(self.receipt.read_text())["requested"])
        self.assertIn("validated preflight", self.before(role="reviewer"))

        later = "2026-11-20T21:01:10Z"
        self.offers(["pool-a:engine-a", "pool-b:engine-b"], later)
        self.sample(100, later)
        self.rollout = next((self.root / "other-quota").rglob("*.jsonl"))
        self.sample(20, later)
        self.preflight("--role", "reviewer", "--implementer", "engine-a", now=later)
        self.assertIn("pool-a:engine-a@", json.loads(self.receipt.read_text())["requested"])

    def test_receipt_rejects_expiry_role_discovery_and_quota_changes(self):
        self.preflight()
        self.assertIn("validated preflight", self.before())
        self.assertIn("role, harness or reference mismatch", self.before(role="reviewer", rc=1))
        self.assertIn("expired", self.before(now="2026-11-20T21:00:55Z", rc=1))
        self.offers(["pool-b:engine-b"])
        self.assertIn("discovery or payload changed", self.before(rc=1))
        self.offers(["pool-a:engine-a", "pool-b:engine-b"])
        self.assets.write_text(self.assets.read_text().replace("status: ok", "status: exhausted", 1))
        self.assertIn("quota or policy changed", self.before(rc=1))

    def test_stale_quota_or_discovery_has_one_recovery_command(self):
        self.sample(50, "2026-11-20T20:58:00Z")
        output = self.preflight(rc=2)
        self.assertIn("quota: unknown", output)
        self.assertIn("run orch.py --harness t3 select", output.splitlines()[-1])
        self.assertFalse(self.receipt.exists())
        self.offers(["pool-b:engine-b"], "2026-11-20T20:58:00Z")
        self.assertIn("refresh harness discovery", self.preflight(rc=2))


    def test_orchestrator_reuses_fresh_quota_without_renewing_its_age(self):
        self.cli("select", "--discovery", self.discovery, "--write-preflight", self.receipt,
                 "--role", "orchestrator", "--coordination", "0")
        first = json.loads(self.receipt.read_text())
        self.assertEqual(first["role"], "orchestrator")
        self.rollout.unlink()
        self.preflight(now="2026-11-20T21:00:10Z")
        self.assertEqual(json.loads(self.receipt.read_text())["expires_at"], first["expires_at"])
        later = "2026-11-20T21:01:05Z"
        self.offers(["pool-b:engine-b"], later)
        self.assertIn("quota: unknown", self.preflight(now=later, rc=2))
