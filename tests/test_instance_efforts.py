from pathlib import Path
import tempfile
import unittest

from tests._isolation import isolate_module, run_cli

setUpModule = isolate_module
ROOT = Path(__file__).resolve().parents[1]
ORCH = ROOT / 'skills/agent-orchestration/scripts/orch.py'


class InstanceEffortsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.assets = self.root / 'assets.yaml'
        self.catalog = self.root / 'catalog.yaml'
        self.catalog.write_text('models:\n  - id: engine-a\n    family: family-a\n    rating: rated\n    cost: normal\n    scores: {low: 40, medium: 50, high: 65, xhigh: 80}\n  - id: other-model\n    family: other\n    rating: rated\n    cost: normal\n    scores: {high: 60}\n')

    def cli(self, *args):
        return run_cli(ORCH, *args, '--assets', str(self.assets), '--catalog', str(self.catalog),
                       '--now', '2026-11-20T21:00:00Z', cwd=self.root, capture_output=True, text=True)

    def test_reviewer_and_implementer_restrict_effort(self):
        self.assets.write_text('providers: [{id: pool-a, efforts: [low, medium, high]}]\n')
        for role in ('implementer', 'reviewer'):
            result = self.cli('select', '--role', role, *(['--implementer', 'other-model'] if role == 'reviewer' else []), '--complexity', 'hard', '--risk', 'medium', '--available', 'pool-a:engine-a')
            self.assertNotIn('@ xhigh', result.stdout)
            self.assertIn('action: dispatch', result.stdout)

    def test_default_and_skip(self):
        self.assets.write_text('providers: [{id: pool-a}]\n')
        result = self.cli('select', '--role', 'reviewer', '--implementer', 'other-model', '--complexity', 'frontier', '--risk', 'high', '--available', 'pool-a:engine-a')
        self.assertIn('action: dispatch', result.stdout)
        self.assets.write_text('providers: [{id: pool-a, efforts: [low]}]\n')
        result = self.cli('select', '--role', 'reviewer', '--implementer', 'other-model', '--complexity', 'frontier', '--risk', 'high', '--available', 'pool-a:engine-a')
        self.assertNotIn('action: dispatch', result.stdout)

    def test_orchestrator_ladder_excludes_unoffered_rungs(self):
        self.assets.write_text("preferences: {orchestrator: {ladder: [pool-a:engine-a@high, pool-a:engine-a@medium]}}\nproviders: [{id: pool-a, efforts: [low, medium]}]\n")
        result = self.cli("select", "--role", "orchestrator", "--coordination", "0", "--available", "pool-a:engine-a", "--full")
        self.assertNotIn("pool-a/engine-a @ high", result.stdout)
        self.assertIn("medium", result.stdout)

    def test_mismatch_names_edit_and_validation(self):
        self.assets.write_text('providers: [{id: pool-a, efforts: [low, medium, high]}]\n')
        result = self.cli('dispatch-check', '--ref', 'item', '--expected', 'pool-a:engine-a@xhigh', '--provider', 'pool-a', '--model', 'engine-a', '--effort', 'high', '--service-tier', 'default')
        self.assertEqual(result.returncode, 3, result.stdout)
        self.assertIn('providers[pool-a].efforts', result.stdout)
        self.assertNotIn('redispatch', result.stdout)
        self.assets.write_text('providers: [{id: pool-a, efforts: [bad]}]\n')
        result = self.cli('check')
        self.assertIn('set efforts to a non-empty list', result.stdout)
