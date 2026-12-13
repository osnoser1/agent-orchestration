"""Local host identity and retry-safe ledger writes."""
import os
import multiprocessing
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tests._orch_test_support import orch


def append_key(path, barrier):
    store = orch._ledger.backend(path)
    barrier.wait(30)
    store.append_decision({'event': 'sample', 'idempotency_key': 'shared'})


def append_cross_stream(path, barrier, telemetry):
    with orch._ledger.ledger_settings(layout='split'):
        store = orch._ledger.backend(path)
        barrier.wait(30)
        row = {'event': 'usage' if telemetry else 'sample', 'idempotency_key': 'shared'}
        if telemetry:
            store.append_usage([({**row, 'run_key': 'run', 'role': 'test'}, False)], 5, '2026-01-01')
        else:
            store.append_decision(row)


class FleetIdentity(unittest.TestCase):
    def test_identity_persists_locally_and_differs_between_state_dirs(self):
        with tempfile.TemporaryDirectory() as root:
            store = orch._ledger.backend(Path(root) / 'ledger')
            with patch.dict(os.environ, {'XDG_STATE_HOME': str(Path(root) / 'one')}, clear=False):
                store.append_decision({'event': 'one'})
                store.append_decision({'event': 'two'})
            with patch.dict(os.environ, {'XDG_STATE_HOME': str(Path(root) / 'two')}, clear=False):
                store.append_decision({'event': 'three'})
            rows = [row for _, row in store.iter_entries()]
            self.assertEqual(rows[0]['host_id'], rows[1]['host_id'])
            self.assertNotEqual(rows[0]['host_id'], rows[2]['host_id'])
            self.assertEqual(len({r['idempotency_key'] for r in rows}), 3)

    def test_retried_explicit_key_does_not_duplicate(self):
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {'XDG_STATE_HOME': root}):
            store = orch._ledger.backend(Path(root) / 'ledger')
            row = {'event': 'sample', 'idempotency_key': 'same'}
            self.assertTrue(store.append_decision(row))
            self.assertFalse(store.append_decision(row))
            self.assertEqual(len(list(store.iter_entries())), 1)

    def test_concurrent_retries_and_legacy_rows(self):
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {'XDG_STATE_HOME': root}):
            path = Path(root) / 'ledger'
            path.write_text('{"event":"legacy"}\n')
            ctx = multiprocessing.get_context('fork')
            barrier = ctx.Barrier(4)
            workers = [ctx.Process(target=append_key, args=(path, barrier)) for _ in range(4)]
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join(30)
                self.assertEqual(worker.exitcode, 0)
            rows = [row for _, row in orch._ledger.backend(path).iter_entries()]
            self.assertEqual(rows[0], {'event': 'legacy'})
            self.assertEqual(len(rows), 2)

    def test_concurrent_keys_across_split_streams(self):
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {'XDG_STATE_HOME': root}):
            path = Path(root) / 'ledger'
            ctx = multiprocessing.get_context('fork')
            barrier = ctx.Barrier(2)
            workers = [ctx.Process(target=append_cross_stream, args=(path, barrier, telemetry))
                       for telemetry in (False, True)]
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join(30)
                self.assertEqual(worker.exitcode, 0)
            self.assertEqual(len(list(orch._ledger.backend(path).iter_entries())), 1)

    def test_override_and_all_writer_rows(self):
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {'AO_HOST_ID': 'host-override'}):
            store = orch._ledger.backend(Path(root) / 'ledger')
            store.append_decision({'event': 'one'}, companion={'event': 'two'})
            store.append_usage([({'event': 'usage', 'run_key': 'run', 'role': 'test'}, False)], 2, '2026-01-01')
            rows = [row for _, row in store.iter_entries()]
            self.assertEqual({row['host_id'] for row in rows}, {'host-override'})
            self.assertEqual(len({row['idempotency_key'] for row in rows}), 3)

    def test_usage_retries_deduplicate_by_identity(self):
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {'XDG_STATE_HOME': root}):
            store = orch._ledger.backend(Path(root) / 'ledger')
            first = {'event': 'usage', 'run_key': 'one', 'role': 'test', 'idempotency_key': 'usage-key'}
            second = {**first, 'run_key': 'two'}
            self.assertEqual(store.append_usage([(first, False)], 5, '2026-01-01')[0], 1)
            self.assertEqual(store.append_usage([(second, False)], 5, '2026-01-01')[0], 0)
            self.assertEqual(len(list(store.iter_entries())), 1)
            self.assertFalse(store.append_decision({'event': 'decision', 'idempotency_key': 'usage-key'}))
            self.assertTrue(store.append_decision({'event': 'decision', 'idempotency_key': 'decision-key'}))
            third = {**first, 'run_key': 'three', 'idempotency_key': 'decision-key'}
            self.assertEqual(store.append_usage(iter([(third, False)]), 5, '2026-01-01')[0], 0)
