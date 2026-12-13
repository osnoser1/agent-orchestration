"""CI timing log refresh validates coverage before replacing weights."""
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from tools import ci_weights


class CITimings(unittest.TestCase):
    def test_log_parses_each_shard_and_rejects_duplicates(self):
        self.assertEqual(ci_weights.parse_log('unit 1 suite-weights-json: {"a":1}\nunit 2 suite-weights-json: {"b":2}\n'),
                         {'a': 1, 'b': 2})
        with self.assertRaisesRegex(ValueError, 'duplicate'):
            ci_weights.parse_log('suite-weights-json: {"a":1}\nsuite-weights-json: {"a":2}')

    def test_refresh_is_atomic_when_run_has_missing_or_extra_tests(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'suite-weights.json'
            path.write_text('{"old": 1}\n', encoding='utf-8')
            log = subprocess.CompletedProcess([], 0, 'suite-weights-json: {"a": 1}', '')
            with patch.object(ci_weights.subprocess, 'run', return_value=log):
                with self.assertRaisesRegex(ValueError, 'do not match discovery'):
                    ci_weights.refresh('123', path, lambda: ['a', 'b'])
                self.assertEqual(json.loads(path.read_text(encoding='utf-8')), {'old': 1})
                self.assertEqual(ci_weights.refresh('123', path, lambda: ['a']), 1)
                self.assertEqual(json.loads(path.read_text(encoding='utf-8')), {'a': 1})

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
                if args[1] == 'diff':
                    return 0, 'tests/test_new.py\0'
                return 0, ''
            report = Report()
            with patch.object(repo_checks.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, '["old", "new"]')):
                repo_checks.check_test_weights(root, report, 'main', git)
            self.assertFalse(report.errors)
            self.assertIn('python3 -I tools/performance.py --record-weights', '\n'.join(report.render()))
