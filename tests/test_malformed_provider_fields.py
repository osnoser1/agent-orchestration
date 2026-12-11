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

    def test_failure_redirects_unreadable_provider_to_select(self):
        cases = ('policy: []', 'policy: {a: 1}', 'groups: 5', 'groups: [{name: g, models: 5}]',
                 'groups: [{name: g, models: [5]}]')
        messages = ('InputValidationError: field is invalid', 'Rate limit reached on tokens per min (TPM)',
                    'stop_reason: refusal')
        for field in cases:
            for message in messages:
                with self.subTest(field=field, message=message), tempfile.TemporaryDirectory() as tmp:
                    assets = Path(tmp) / 'assets.yaml'
                    assets.write_text(f'providers:\n  - id: example\n    {field}\n')
                    result = run_cli(ORCH, 'failure', message, '--provider', 'example', '--model', 'gpt-6.2-sol',
                                     '--ref', 'item', '--role', 'implementer', '--assets', str(assets),
                                     cwd=tmp, capture_output=True, text=True)
                    output = result.stdout + result.stderr
                    self.assertEqual(result.returncode, 0, output)
                    self.assertIn('example', output)
                    self.assertIn('check --assets', output)
                    self.assertIn('select', output)
                    self.assertNotIn('retry on the same provider', output)
                    self.assertNotIn('retry once', output)

    def test_failure_readable_provider_keeps_same_model_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            assets = Path(tmp) / 'assets.yaml'
            assets.write_text('providers:\n  - id: example\n    policy: normal\n    groups: [{name: g, models: [gpt-6.2-sol]}]\n')
            result = run_cli(ORCH, 'failure', 'InputValidationError: field is invalid', '--provider', 'example',
                             '--model', 'gpt-6.2-sol', '--ref', 'item', '--role', 'implementer',
                             '--assets', str(assets), cwd=tmp, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn('action: retry once on the same model', result.stdout)
