"""Harness run IDs are decoded once at the boundary and match older receipts."""

import unittest

from tests._orch_test_support import orch


class RunIdDecodingTests(unittest.TestCase):
    def test_canonical_forms(self):
        for raw in ('run:child:one', 'run%3Achild%3Aone', 'run%253Achild%253Aone'):
            with self.subTest(raw=raw):
                self.assertEqual(orch._canonical_run_id(raw), 'run:child:one')

    def test_invalid_and_long_values(self):
        for raw, reason in (('run%20bad', 'invalid character'), ('a' * 201, 'over 200 characters'),
                            ('run%252525253Abad', 'invalid character')):
            with self.subTest(raw=raw), self.assertRaises(ValueError) as error:
                orch._canonical_run_id(raw)
            self.assertIn(reason, str(error.exception))
            self.assertIn(orch.RUN_ID.pattern, str(error.exception))
            self.assertLess(len(str(error.exception)), 200)

    def test_legacy_review_rows_share_identity(self):
        module = orch._sibling_module('orch_review_rounds')
        rows = {}
        module.remember_round(orch, rows, 'item', 1, {'run_id': 'run%253A1'})
        module.remember_round(orch, rows, 'item', 2, {'run_id': 'run:1'})
        self.assertEqual(len(rows), 1)
        self.assertEqual(next(iter(rows.values()))['run_id'], 'run:1')

    def test_t3_child_run_id(self):
        harness = orch._harness_config()
        result = harness.dispatch_observation('t3', {'childRunId': 'run%253Achild'}, lambda _: None,
                                              lambda _: None)
        self.assertEqual(result['run'], 'run%253Achild')

    def test_legacy_runs_in_advisories_and_handbacks(self):
        advisory = orch._sibling_module('orch_protocol_advisories')
        handback = orch._sibling_module('orch_handback')
        self.assertEqual(advisory._canonical_runs(orch, {'worker_run': 'run%253A1', 'ref': 'PR-1'}),
                         {'worker_run': 'run:1', 'ref': 'PR-1'})
        self.assertEqual(handback._run_id(orch, 'run%3A1'), 'run:1')


if __name__ == '__main__':
    unittest.main()
