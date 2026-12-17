"""Offline advisory evidence boundaries and event folding."""
import sys
import io
import os
from unittest.mock import patch
import tempfile
from contextlib import redirect_stdout
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'skills/agent-orchestration/scripts'))
import orch_runtime_evidence as evidence


class RuntimeEvidenceTests(unittest.TestCase):
    def event(self, kind, ident, **values):
        return dict(kind=kind, id=ident, version='1', target='linux-x64', evidence='fixture', **values)

    def test_boundaries_and_missing_data(self):
        now = datetime(2026, 1, 31, tzinfo=timezone.utc)
        rows = [self.event('compiler-gap', 'a', since='2026-01-01T00:00:00+00:00'),
                self.event('compiler-gap', 'b', since='2025-12-31T23:59:59+00:00'),
                self.event('native-build', 'c', seconds=30),
                self.event('native-build', 'd', seconds=30.001),
                self.event('compiler-gap', 'e')]
        self.assertEqual([r['id'] for r in evidence.signals(rows, now)], ['b', 'd'])

    def test_consecutive_events_deduplicate_and_reset(self):
        rows = [self.event('upgrade-failed', '1'), self.event('upgrade-failed', '1'),
                self.event('upgrade-success', '2'), self.event('upgrade-failed', '3')]
        self.assertEqual(evidence.signals(rows, datetime.now(timezone.utc)), [])
        rows += [self.event('upgrade-failed', '4')]
        self.assertEqual([r['id'] for r in evidence.signals(rows, datetime.now(timezone.utc))], ['4'])
        self.assertEqual(evidence.signals(rows + [self.event('upgrade-success', 'reset')], datetime.now(timezone.utc)), [])
        misses = [self.event('slice-missed', '5'), self.event('slice-missed', '5')]
        self.assertEqual(evidence.signals(misses, datetime.now(timezone.utc)), [])
        self.assertEqual([r['id'] for r in evidence.signals(misses + [self.event('slice-missed', '6')], datetime.now(timezone.utc))], ['6'])

    def test_outage_fake_clock_and_independent_need(self):
        rows = [self.event('primary-outage', '1', since='2026-01-01T00:00:00+00:00'),
                self.event('npm-need', '2'), self.event('target-missing', '3')]
        self.assertEqual([r['id'] for r in evidence.signals(rows, datetime(2026, 1, 2, tzinfo=timezone.utc))], ['2', '3'])
        self.assertEqual([r['id'] for r in evidence.signals(rows, datetime(2026, 1, 2, 0, 0, 1, tzinfo=timezone.utc))], ['1', '2', '3'])

    def test_command_records_once_and_reports(self):
        import orch_core
        with tempfile.TemporaryDirectory() as directory:
            ledger = str(Path(directory) / 'ledger.jsonl')
            args = ['runtime-evidence', '--kind', 'npm-need', '--event-id', 'one',
                    '--version', '1', '--target', 'linux', '--evidence', 'ticket', '--ledger', ledger]
            for _ in range(2):
                with redirect_stdout(io.StringIO()) as out:
                    self.assertEqual(orch_core.main(args), 0)
                self.assertIn('advisory: npm-need | 1 | linux | ticket', out.getvalue())
            self.assertEqual(len(Path(ledger).read_text().splitlines()), 1)

    def test_usage_history_points_to_recorded_signal(self):
        import orch_core
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {'HOME': directory}):
            assets = str(Path(directory) / 'assets.yaml')
            args = ['runtime-evidence', '--kind', 'npm-need', '--event-id', 'one',
                    '--version', '1', '--target', 'linux', '--evidence', 'ticket', '--assets', assets]
            with redirect_stdout(io.StringIO()):
                self.assertEqual(orch_core.main(args), 0)
            with redirect_stdout(io.StringIO()) as out:
                self.assertEqual(orch_core.main(['history', '--usage', '--assets', assets]), 0)
            self.assertIn('advisory: npm-need | 1 | linux', out.getvalue())
            self.assertIn('runtime evidence needs review; run orch.py runtime-evidence --ledger', out.getvalue())
