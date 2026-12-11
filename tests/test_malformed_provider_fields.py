from pathlib import Path
import tempfile
import unittest

from tests._isolation import isolate_module, run_cli

setUpModule = isolate_module
ORCH = Path(__file__).resolve().parents[1] / 'skills/agent-orchestration/scripts/orch.py'


class MalformedProviderFieldsTests(unittest.TestCase):
    def assert_invalid(self, field, diagnostic):
        with tempfile.TemporaryDirectory() as tmp:
            assets = Path(tmp) / 'assets.yaml'
            assets.write_text(f'providers:\n  - id: example\n    {field}\n')
            result = run_cli(ORCH, 'check', '--assets', str(assets), cwd=tmp, capture_output=True, text=True)
            output = result.stdout + result.stderr
            self.assertEqual(result.returncode, 1, output)
            self.assertIn(diagnostic, output)
            self.assertIn('action:', output)
            self.assertNotIn('Traceback', output)
            for command in (('probe', '--provider', 'example'),
                            ('select', '--available', 'example:gpt-6.2-sol', '--role', 'implementer',
                             '--complexity', 'standard', '--risk', 'low'),
                            ('dispatch-check', '--ref', 'item', '--expected', 'example:gpt-6.2-sol@high')):
                with self.subTest(command=command):
                    other = run_cli(ORCH, *command, '--assets', str(assets), cwd=tmp,
                                    capture_output=True, text=True)
                    self.assertNotIn('Traceback', other.stdout + other.stderr)

    def test_groups_integer(self):
        self.assert_invalid('groups: 5', 'groups must be a list')

    def test_group_models_integer(self):
        self.assert_invalid('groups: [{name: example, models: 5}]', 'models must be a list')

    def test_policy_list(self):
        self.assert_invalid('policy: []', '.policy:')

    def test_policy_map(self):
        self.assert_invalid('policy: {a: 1}', '.policy:')

    def test_group_models_with_non_string_entries_block_select(self):
        with tempfile.TemporaryDirectory() as tmp:
            assets = Path(tmp) / 'assets.yaml'
            assets.write_text('providers:\n  - id: example\n'
                              '    groups: [{name: g, models: [{id: gpt-6.2-sol}], policy: avoid}]\n')
            result = run_cli(ORCH, 'select', '--available', 'example:gpt-6.2-sol', '--role', 'implementer',
                             '--complexity', 'standard', '--risk', 'low', '--assets', str(assets),
                             cwd=tmp, capture_output=True, text=True)
            output = result.stdout + result.stderr
            self.assertNotEqual(result.returncode, 0, output)
            self.assertNotIn('dispatch example/', output)
            self.assertIn('action:', output)
            check = run_cli(ORCH, 'check', '--assets', str(assets), cwd=tmp, capture_output=True, text=True)
            self.assertEqual(check.returncode, 1, check.stdout + check.stderr)
            self.assertIn('models must contain only strings', check.stdout)
            self.assertNotIn('Traceback', output)

    def test_unreadable_groups_or_models_block_select(self):
        for groups in ('5', '[{name: g, models: 5}]', '{a: 1}', '[5]', '[null]',
                       '[[{name: g, models: [gpt-6.2-sol], policy: avoid}]]'):
            with self.subTest(groups=groups), tempfile.TemporaryDirectory() as tmp:
                assets = Path(tmp) / 'assets.yaml'
                assets.write_text(f'providers:\n  - id: example\n    groups: {groups}\n')
                result = run_cli(ORCH, 'select', '--available', 'example:gpt-6.2-sol', '--role', 'implementer',
                                 '--complexity', 'standard', '--risk', 'low', '--assets', str(assets),
                                 cwd=tmp, capture_output=True, text=True)
                output = result.stdout + result.stderr
                self.assertNotEqual(result.returncode, 0, output)
                self.assertNotIn('dispatch example/', output)
                self.assertNotIn('Traceback', output)
