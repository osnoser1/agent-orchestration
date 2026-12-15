"""Recovery template, vendored runtime, and offline workflow contract."""

from pathlib import Path
import shutil
import subprocess
import unittest

ROOT = Path(__file__).resolve().parent.parent
RUNTIME = ROOT / ".github/swarmready/ci-recovery"


class CIRecoveryTests(unittest.TestCase):
    def test_offline_retry_and_freshness_contract(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("Node.js is required for the upstream CI recovery contract")
        result = subprocess.run([node, str(RUNTIME / "contract.test.mjs")], capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_runtime_matches_the_pinned_installed_package(self):
        package = ROOT / "engine/node_modules/@swarm-ax/swarmready/dist/ci-recovery"
        if not package.is_dir():
            self.skipTest("engine dependencies are not installed")
        for name in ("classifier.js", "github.js"):
            with self.subTest(name=name):
                self.assertEqual((RUNTIME / name).read_bytes(), (package / name).read_bytes())
        self.assertEqual((RUNTIME / "LICENSE").read_bytes(), (package.parent.parent / "LICENSE").read_bytes())

    def test_workflow_scopes_recovery_to_the_existing_pr_policy(self):
        workflow = (ROOT / ".github/workflows/ci-recovery.yml").read_text()
        self.assertIn("vars.AO_PR_RECOVERY != 'off'", workflow)
        self.assertIn("github.event.workflow_run.event == 'pull_request'", workflow)
        self.assertIn("github.event.workflow_run.run_attempt == 1", workflow)
        self.assertIn("github.event.workflow_run.head_repository.full_name == github.repository", workflow)
        self.assertIn("pull-requests: read", workflow)
        self.assertNotIn("issues: write", workflow)
        for name in ("actionlint", "concurrency", "maintenance", "native-engine", "typescript", "validate"):
            self.assertIn(f".github/workflows/{name}.yml", workflow)


if __name__ == "__main__":
    unittest.main()
