import json
from pathlib import Path
import tempfile
from datetime import datetime, timezone
import unittest

from tests._isolation import isolate_module, run_cli
from tests._orch_test_support import orch

setUpModule = isolate_module
ROOT = Path(__file__).resolve().parents[1]
ORCH = ROOT / 'skills/agent-orchestration/scripts/orch.py'


class EffortReviewTests(unittest.TestCase):
    def test_tier_needs_check_instance_efforts(self):
        catalog = {'models': [{'id': 'm1', 'family': 'family-a', 'rating': 'rated', 'cost': 'normal',
                               'scores': {'low': 25, 'medium': 35, 'high': 45, 'xhigh': 80}}]}
        assets = {'providers': [{'id': 'pool-a', 'efforts': ['low', 'medium', 'high']}, {'id': 'pool-b'}]}
        now = datetime(2026, 11, 20, tzinfo=timezone.utc)
        for need in ('T3', 'provider:pool-a/T3', '!other/T3'):
            with self.subTest(need=need):
                found = orch.find_usable_in_available(catalog=catalog, assets=assets, now=now, need=need,
                                                       available=['pool-a:m1'])
                self.assertEqual(found, [])
        self.assertEqual(orch.find_usable_in_available(catalog=catalog, assets=assets, now=now, need='T3',
                                                       available=['pool-a:m1', 'pool-b:m1']), ['pool-b'])
        grouped = {'providers': [{'id': 'pool-a', 'efforts': ['low', 'medium', 'high'],
                                  'groups': [{'name': 'g', 'models': ['m1']}]}]}
        self.assertEqual(orch.find_usable_in_assets(catalog, grouped, now, 'provider:pool-a/g/T3'), [])
        grouped['providers'][0]['status'] = 'exhausted'
        self.assertEqual(orch._earliest_need_reset(catalog, grouped, now, 'T3', ['pool-a:m1']), (False, None))

    def test_rebalance_keeps_current_offered_effort(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            assets = root / 'assets.yaml'
            catalog = root / 'catalog.yaml'
            snapshot = root / 'threads.json'
            assets.write_text('providers: [{id: pool-a, efforts: [low, medium, high]}, {id: pool-b}]\n')
            catalog.write_text('models: [{id: m1, family: family-a, rating: rated, cost: normal, scores: {low: 25, medium: 35, high: 45, xhigh: 80}}]\n')
            snapshot.write_text(json.dumps({'repo': 'example', 'threads': [{'id': 'worker', 'ref': 'item', 'role': 'implementer', 'state': 'idle', 'current': 'pool-a:m1@low'}]}))
            result = run_cli(ORCH, 'rebalance', str(snapshot), '--available', 'pool-a:m1,pool-b:m1', '--assets', str(assets), '--catalog', str(catalog), '--now', '2026-11-20T21:00:00Z', cwd=root, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn('no better instance', result.stdout)
            self.assertNotIn('suggest:', result.stdout)

    def test_rebalance_cannot_move_to_unoffered_fixed_effort(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            assets = root / 'assets.yaml'
            catalog = root / 'catalog.yaml'
            snapshot = root / 'threads.json'
            assets.write_text('providers: [{id: pool-a, efforts: [medium, high]}, {id: pool-b}]\n')
            catalog.write_text('models: [{id: m1, family: family-a, rating: rated, cost: normal, scores: {low: 25, medium: 35, high: 45, xhigh: 80}}]\n')
            snapshot.write_text(json.dumps({'repo': 'example', 'threads': [{'id': 'worker', 'ref': 'item', 'role': 'implementer', 'state': 'idle', 'current': 'pool-b:m1@low'}]}))
            result = run_cli(ORCH, 'rebalance', str(snapshot), '--available', 'pool-a:m1,pool-b:m1', '--assets', str(assets), '--catalog', str(catalog), '--now', '2026-11-20T21:00:00Z', cwd=root, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn('no better instance', result.stdout)
