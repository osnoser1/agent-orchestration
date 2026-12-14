"""CI timing log refresh validates coverage before replacing weights."""
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from tools import ci_weights

CI_REFRESH = 'python3 -I tools/performance.py --record-weights-from-ci <run-id of a green full validate run for this commit>'


class CITimings(unittest.TestCase):
    def test_log_parses_each_shard_and_rejects_duplicates(self):
        from tools import performance

        self.assertEqual(ci_weights.parse_log('unit 1 suite-weights-json: {"a":1}\nunit 2 suite-weights-json: {"b":2}\n'),
                         {'a': 1, 'b': 2})
        with self.assertRaisesRegex(ValueError, 'duplicate'):
            ci_weights.parse_log('suite-weights-json: {"a":1}\nsuite-weights-json: {"a":2}')
        with tempfile.TemporaryDirectory() as tmp:
            weights = Path(tmp) / 'tools/suite-weights.json'
            weights.parent.mkdir()
            weights.write_text('{"slow": 2, "threshold": 2, "large": 10}', encoding='utf-8')
            result = {'cpu': 50, 'metric': 'suite CPU', 'count': 3, 'test_cpu': 50, 'fixtures': [],
                      'slow_wall': [], 'slow_cpu': [], 'timings': {'slow': 12.01, 'threshold': 12, 'large': 30.01}}
            lines = []
            self.assertEqual(performance.report_suite(tmp, 90, lines.append, lambda _: result), 0)
            warnings = [line for line in lines if line.startswith('warning:')]
            self.assertEqual(len(warnings), 2)
            self.assertTrue(any('slow' in line for line in warnings))
            self.assertTrue(any('large' in line for line in warnings))
            self.assertTrue(all(CI_REFRESH in line and 'after a full validate run' in line for line in warnings))
            weights.write_text('[]', encoding='utf-8')
            self.assertEqual(performance.report_suite(tmp, 90, lambda _: None, lambda _: result), 0)
            weights.unlink()
            self.assertEqual(performance.report_suite(tmp, 90, lambda _: None, lambda _: result), 0)

    def test_refresh_is_atomic_when_run_has_missing_or_extra_tests(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'suite-weights.json'
            path.write_text('{"old": 1}\n', encoding='utf-8')
            metadata = subprocess.CompletedProcess([], 0, '{"attempt": 2}', '')
            first = subprocess.CompletedProcess([], 0, 'suite-weights-json: {"a": 1}', '')
            second = subprocess.CompletedProcess([], 0, 'suite-weights-json: {"a": 2}', '')
            with patch.object(ci_weights.subprocess, 'run', side_effect=[metadata, first, second] * 2):
                with self.assertRaisesRegex(ValueError, 'do not match discovery'):
                    ci_weights.refresh('123', path, lambda: ['a', 'b'])
                self.assertEqual(json.loads(path.read_text(encoding='utf-8')), {'old': 1})
                self.assertEqual(ci_weights.refresh('123', path, lambda: ['a']), 1)
                self.assertEqual(json.loads(path.read_text(encoding='utf-8')), {'a': 2})
            with patch.object(ci_weights.subprocess, 'run', side_effect=[metadata, first, second]):
                with self.assertRaisesRegex(ValueError, 'must both contain tests'):
                    ci_weights.refresh('123', path, lambda: [])
                self.assertEqual(json.loads(path.read_text(encoding='utf-8')), {'a': 2})

class WeightAdvisory(unittest.TestCase):
    def test_changed_tests_warn_without_blocking_and_name_refresh(self):
        from tools import repo_checks
        from tools.repo_common import Report

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'tools').mkdir()
            (root / 'tools/performance.py').touch()
            (root / 'tools/suite-weights.json').write_text('{"old": 1}', encoding='utf-8')
            def git(args, _cwd):
                if args[1] == 'merge-base':
                    return 0, 'base'
                raise AssertionError(args)
            report = Report()
            with patch.object(repo_checks.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, '["old", "new"]')):
                repo_checks.check_test_weights(root, report, 'main', git)
            self.assertFalse(report.errors)
            self.assertIn(CI_REFRESH, '\n'.join(report.render()))
            self.assertIn('after a full validate run', '\n'.join(report.render()))
        for case in (self._check_merge_base_failure, self._check_discovery_timeout, self._check_unweighted_cpu_floor):
            with self.subTest(case=case.__name__):
                case()

    def _check_merge_base_failure(self):
        from tools import repo_checks
        from tools.repo_common import Report

        report = Report()
        repo_checks.check_test_weights('.', report, 'main', lambda *_: (1, 'git failed'))
        self.assertFalse(report.errors)
        self.assertTrue(any(line.startswith('warning:') for line in report.render()))
        self.assertIn('git fetch origin', '\n'.join(report.render()))

    def _check_discovery_timeout(self):
        from tools import repo_checks
        from tools.repo_common import Report

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'tools').mkdir()
            (root / 'tools/performance.py').touch()
            (root / 'tools/suite-weights.json').write_text('{}', encoding='utf-8')
            report = Report()
            with patch.object(repo_checks.subprocess, 'run', side_effect=subprocess.TimeoutExpired('discovery', 30)):
                repo_checks.check_test_weights(root, report, 'main', lambda *_: (0, 'base'))
            self.assertFalse(report.errors)
            self.assertTrue(any(line.startswith('warning:') for line in report.render()))
            self.assertIn(CI_REFRESH, '\n'.join(report.render()))

    def _check_unweighted_cpu_floor(self):
        from tools import performance

        with tempfile.TemporaryDirectory() as tmp:
            weights = Path(tmp) / 'tools/suite-weights.json'
            weights.parent.mkdir()
            weights.write_text('{}', encoding='utf-8')
            result = {'cpu': 21, 'metric': 'suite CPU', 'count': 3, 'test_cpu': 21, 'fixtures': [],
                      'slow_wall': [], 'slow_cpu': [], 'timings': {'below': 9.99, 'floor': 10, 'above': 10.01}}
            lines = []
            self.assertEqual(performance.report_suite(tmp, 90, lines.append, lambda _: result), 0)
            warnings = [line for line in lines if line.startswith('warning:')]
            self.assertEqual(len(warnings), 1)
            self.assertIn('above', warnings[0])
            self.assertIn(CI_REFRESH, warnings[0])
            self.assertIn('after a full validate run', warnings[0])
