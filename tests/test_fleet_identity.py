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


def append_distinct_key(path, barrier, index, telemetry):
    store = orch._ledger.backend(path)
    revision = iter(range(100))
    with orch._ledger.ledger_settings(layout='split', optimistic_attempts=1), \
         patch.object(store, 'revision', side_effect=lambda *args, **kwargs: next(revision)):
        barrier.wait(30)
        row = {'event': 'usage' if telemetry else 'sample', 'idempotency_key': f'key-{index}'}
        if telemetry:
            store.append_usage([({**row, 'run_key': f'run-{index}', 'role': 'test'}, False)], 100, '2026-01-01')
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

    def test_broken_host_identity_never_blocks_writes(self):
        import contextlib
        import io

        for case in ('unreadable', 'unwritable', 'empty', 'directory', 'invalid'):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as root:
                state = Path(root) / 'state'
                identity = state / 'agent-orchestration' / 'host-id'
                identity.parent.mkdir(parents=True)
                if case == 'empty':
                    identity.write_text('  ')
                elif case == 'directory':
                    identity.mkdir()
                elif case == 'invalid':
                    identity.write_bytes(b'\xff\xfe')
                elif case == 'unreadable':
                    identity.write_text('old')
                store = orch._ledger.backend(Path(root) / 'ledger')
                original_open = open

                def failing_open(path, *args, case=case, identity=identity, original_open=original_open, **kwargs):
                    if case == 'unreadable' and str(path) == str(identity):
                        raise PermissionError('unreadable')
                    return original_open(path, *args, **kwargs)

                stderr = io.StringIO()
                with patch.dict(os.environ, {'XDG_STATE_HOME': str(state)}, clear=False), \
                     patch('builtins.open', side_effect=failing_open), \
                     patch('tempfile.mkstemp', side_effect=PermissionError('unwritable') if case == 'unwritable' else tempfile.mkstemp), \
                     contextlib.redirect_stderr(stderr):
                    store.append_decision({'event': 'one', 'host_id': 'copied'})
                    store.append_decision({'event': 'two'})
                rows = [row for _, row in store.iter_entries()]
                self.assertEqual(len(rows), 2)
                self.assertTrue(all('host_id' not in row for row in rows))
                warning = stderr.getvalue().splitlines()
                self.assertEqual(len(warning), 1)
                self.assertIn('warning:', warning[0])
                self.assertIn(str(identity), warning[0])
                self.assertIn('restore access', warning[0])
                self.assertRegex(warning[0], r'export AO_HOST_ID=[0-9a-f]{32}$')

    def test_duplicate_key_emits_warning(self):
        import contextlib
        import io
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {'XDG_STATE_HOME': root}):
            store = orch._ledger.backend(Path(root) / 'ledger')
            row = {'event': 'one', 'idempotency_key': 'same'}
            store.append_decision(row)
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                self.assertFalse(store.append_decision({**row, 'event': 'copied'}))
            self.assertIn('warning:', stderr.getvalue())
            self.assertIn('idempotency_key', stderr.getvalue())

    def test_distinct_keyed_writers_serialize_after_conflicts(self):
        for telemetry in (False, True):
            with self.subTest(telemetry=telemetry), tempfile.TemporaryDirectory() as root, \
                 patch.dict(os.environ, {'XDG_STATE_HOME': root}):
                path = Path(root) / 'ledger'
                ctx = multiprocessing.get_context('fork')
                barrier = ctx.Barrier(8)
                workers = [ctx.Process(target=append_distinct_key, args=(path, barrier, i, telemetry))
                           for i in range(8)]
                for worker in workers:
                    worker.start()
                for worker in workers:
                    worker.join(30)
                    self.assertEqual(worker.exitcode, 0)
                rows = [row for _, row in orch._ledger.backend(path).iter_entries(strict=True)]
                self.assertEqual({row['idempotency_key'] for row in rows}, {f'key-{i}' for i in range(8)})
                self.assertEqual(len(rows), 8)
