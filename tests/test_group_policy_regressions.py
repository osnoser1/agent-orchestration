import os
import tempfile
import unittest
from datetime import datetime, timezone

from tests._orch_test_support import CATALOG_PATH, _Args, _run, _write, orch
from tests._isolation import isolate_module

setUpModule = isolate_module


class GroupPolicyRegressions(unittest.TestCase):
    def test_split_inherits_avoid(self):
        old = [{'name': 'Google', 'models': ['a', 'b'], 'policy': 'avoid'}]
        sample = {'groups': [{'name': 'First', 'models': ['a'], 'used_percent': 1, 'window': '5h'},
                             {'name': 'Second', 'models': ['b'], 'used_percent': 1, 'window': '5h'}]}
        _, groups = orch._probe_module._match_sample_groups(orch, old, sample, threshold=80, exhausted_threshold=100, manual_reset=False, now=datetime.now(timezone.utc))
        self.assertEqual([g.get('policy') for g in groups], ['avoid', 'avoid'])

    def test_provider_avoid_wins_and_prevents_probe(self):
        pool = {'id': 'codex', 'policy': 'avoid', 'groups': [{'name': 'g', 'models': ['m'], 'policy': 'spend-first'}]}
        self.assertEqual(orch.model_policy(pool, 'm'), 'avoid')
        self.assertIsNone(orch._infer_probe(pool))
        pool['probe'] = {'kind': 'codex'}
        self.assertIsNone(orch._infer_probe(pool))

    def test_duplicate_model_avoid_wins(self):
        pool = {'groups': [{'name': 'one', 'models': ['m'], 'policy': 'normal'}, {'name': 'two', 'models': ['m'], 'policy': 'avoid'}]}
        self.assertEqual(orch.model_policy(pool, 'm'), 'avoid')
        self.assertTrue(any('m' in note and 'polic' in note for note in orch._harness_config().configuration_issues({'providers': [{'id': 'codex', **pool}]})[1]))

    def test_codex_home_rejected_with_fix(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'assets.yaml')
            _write(path, 'providers:\n  - id: codex\n    probe: {kind: codex, home: /tmp/account}\n')
            rc, out = _run(orch.check, _Args(assets=path, catalog=CATALOG_PATH, now='2026-11-20T21:00:00Z', lockfile=''))
            self.assertNotEqual(rc, 0, out)
            self.assertIn('codex_home', out.split('action:')[-1])
