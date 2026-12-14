from pathlib import Path
import tempfile
from datetime import datetime, timezone
import unittest

from tests._isolation import isolate_module, run_cli
from tests._orch_test_support import orch
import orch_escalation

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
        self.catalog.write_text('models:\n  - id: engine-a\n    family: family-a\n    rating: rated\n    cost: normal\n    scores: {low: 25, medium: 35, high: 45, xhigh: 80}\n  - id: other-model\n    family: other\n    rating: rated\n    cost: normal\n    scores: {high: 65}\n')

    def cli(self, *args):
        return run_cli(ORCH, *args, '--assets', str(self.assets), '--catalog', str(self.catalog),
                       '--now', '2026-11-20T21:00:00Z', cwd=self.root, capture_output=True, text=True)

    def test_reviewer_and_implementer_restrict_effort(self):
        self.assets.write_text('providers: [{id: pool-a, policy: spend-first, efforts: [LOW, Medium, high]}, {id: pool-b}]\n')
        for role in ('implementer', 'reviewer'):
            with self.subTest(role=role):
                result = self.cli('select', '--role', role, *(['--implementer', 'engine-a'] if role == 'reviewer' else []), '--complexity', 'hard', '--risk', 'medium', '--available', 'pool-a:engine-a,pool-b:other-model')
                self.assertIn('pool-b/other-model @ high', result.stdout)
                self.assertNotIn('pool-a/engine-a @ xhigh', result.stdout)

    def test_default_and_skip(self):
        self.assets.write_text('providers: [{id: pool-a}]\n')
        result = self.cli('select', '--role', 'reviewer', '--implementer', 'other-model', '--complexity', 'frontier', '--risk', 'high', '--available', 'pool-a:engine-a')
        self.assertIn('action: dispatch', result.stdout)
        self.assets.write_text('providers: [{id: pool-a, efforts: [low]}]\n')
        result = self.cli('select', '--role', 'reviewer', '--implementer', 'other-model', '--complexity', 'frontier', '--risk', 'high', '--available', 'pool-a:engine-a')
        self.assertNotIn('action: dispatch', result.stdout)

    def test_full_list_preserves_below_tier_proceed(self):
        self.catalog.write_text(self.catalog.read_text().replace('scores: {high: 65}', 'scores: {high: 45}'))
        base = ('preferences: {below_tier: proceed}\nproviders:\n'
                '  - id: pool-a\n'
                '  - id: pool-b\n    status: exhausted\n    exhausted_until: 2026-11-21T21:00:00Z\n')
        args = ('select', '--complexity', 'frontier', '--risk', 'medium', '--available', 'pool-a:other-model,pool-b:engine-a', '--full')
        self.assets.write_text(base)
        original = self.cli(*args)
        self.assets.write_text(base.replace('  - id: pool-a\n', '  - id: pool-a\n    efforts: [none, low, medium, high, xhigh, max, ultra]\n'))
        declared = self.cli(*args)
        self.assertEqual(original.returncode, declared.returncode)
        self.assertEqual(original.stdout, declared.stdout)
        self.assertIn('below_tier=proceed', original.stdout)

    def test_effort_hint_for_absent_and_existing_settings(self):
        args = ('dispatch-check', '--ref', 'item', '--provider', 'pool-a', '--model', 'engine-a', '--service-tier', 'default')
        for declaration in ('', ', efforts: [low, medium, high, xhigh]'):
            self.assets.write_text('providers: [{id: pool-a' + declaration + '}]\n')
            result = self.cli(*args, '--expected', 'pool-a:engine-a@xhigh', '--effort', 'high')
            self.assertIn('efforts: [low, medium, high]', result.stdout)
            self.assertIn('adjust the list to what the harness accepts', result.stdout)
            self.assertNotIn('redispatch', result.stdout)
            reverse = self.cli(*args, '--expected', 'pool-a:engine-a@high', '--effort', 'xhigh')
            self.assertIn('redispatch', reverse.stdout)
            self.assertNotIn('adjust the list', reverse.stdout)

    def test_reviewer_implementer_baseline_respects_instance(self):
        self.catalog.write_text(self.catalog.read_text().replace('high: 45', 'high: 65'))
        self.assets.write_text('providers: [{id: pool-a, efforts: [low, medium]}, {id: pool-b}]\n')
        result = self.cli('select', '--role', 'reviewer', '--implementer', 'pool-a:other-model', '--complexity', 'hard', '--risk', 'medium', '--available', 'pool-b:engine-a')
        self.assertIn('pool-b/engine-a @ high', result.stdout)
        self.assertNotIn('@ xhigh', result.stdout)

    def test_emergency_escalation_respects_offered_efforts(self):
        catalog = {'models': [{'id': 'engine-a', 'family': 'family-a', 'cost': 'normal',
                               'rating': 'rated', 'scores': {'high': 50, 'max': 90}}]}
        now = datetime(2026, 11, 20, tzinfo=timezone.utc)
        available = ['pool-a:engine-a']
        with_max = {'providers': [{'id': 'pool-a', 'efforts': ['HIGH', 'MAX']}]}
        without_max = {'providers': [{'id': 'pool-a', 'efforts': ['high']}]}
        current = ('pool-a', 'engine-a', 'high')
        model = catalog["models"][0]
        self.assertEqual(orch_escalation._emergency_higher(orch, catalog, with_max, now, current, model, 50, available),
                         ('pool-a:engine-a@max', 'engine-a@max'))
        self.assertIsNone(orch_escalation._emergency_higher(orch, catalog, without_max, now, current, model, 50, available))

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
        self.assertIn("['bad']", result.stdout)
        self.assertIn('set efforts to a non-empty list', result.stdout)
        self.assets.write_text('providers: [{id: pool-a, efforts: [HIGH, high]}]\n')
        self.assertIn('set efforts to a non-empty list', self.cli('check').stdout)
