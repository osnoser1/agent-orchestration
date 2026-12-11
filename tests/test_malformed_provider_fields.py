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
                    'unrecognized failure')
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

    def test_failure_preserves_non_retry_actions(self):
        import json
        cases = (
            ('flaky-db', ('--known', 'flaky-db=>stop and ask the owner; do not rerun'),
             ('action: stop and ask the owner; do not rerun', '--outcome <ok|failed>')),
            ('context length exceeded', (), ('confirm the old child stopped', 'a narrower scope')),
            ("You've hit your weekly limit", (), ('orch.py exhaust', '--outcome quota')),
            ('503 Service Unavailable', (), ('rerun the failed job or command once', '--outcome <ok|failed>')),
            ('tool error: boom', (), ('failing model removed from --available', '--outcome failed')),
            ('Rate limit reached on tokens per min (TPM): Requested 300. Please try again in 3s.', (),
             ('confirm the old child stopped', 'after 3s')),
            ('Rate limit reached on tokens per min (TPM): Please try again in 4s.', (),
             ('confirm the old child stopped', 'after 4s')),
        )
        for message, flags, expected in cases:
            with self.subTest(message=message), tempfile.TemporaryDirectory() as tmp:
                assets = Path(tmp) / 'assets.yaml'
                assets.write_text('providers:\n  - id: example\n    policy: []\n    tpm_limit: 100\n')
                ledger = Path(tmp) / 'ledger.jsonl'
                if message == 'tool error: boom':
                    ledger.write_text(json.dumps({'event': 'complete', 'ref': 'item', 'outcome': 'failed',
                                                  'failure_class': 'tool'}) + '\n')
                if '4s.' in message:
                    ledger.write_text(json.dumps({'event': 'complete', 'ref': 'item', 'repo': Path(tmp).name,
                                                  'role': 'implementer', 'outcome': 'failed',
                                                  'failure_class': 'rate-limit'}) + '\n')
                result = run_cli(ORCH, 'failure', message, '--provider', 'example', '--ref', 'item',
                                 '--role', 'implementer', '--assets', str(assets), '--ledger', str(ledger),
                                 *flags, cwd=tmp, capture_output=True, text=True)
                output = result.stdout + result.stderr
                self.assertEqual(result.returncode, 0, output)
                for text in (*expected, 'example', 'check --assets'):
                    self.assertIn(text, output)

    def test_failure_refusal_switch_preserves_exclusions_and_original_select(self):
        import json
        with tempfile.TemporaryDirectory() as tmp:
            assets = Path(tmp) / 'assets.yaml'
            assets.write_text('providers:\n  - id: codex\n    policy: []\n')
            ledger = Path(tmp) / 'ledger.jsonl'
            ledger.write_text(json.dumps({'event': 'friction', 'category': 'refusal', 'repo': Path(tmp).name,
                                          'ref': 'item', 'role': 'implementer', 'provider': 'other',
                                          'provider_given': True, 'family': 'openai'}) + '\n')
            result = run_cli(ORCH, 'failure', 'stop_reason=content_filter', '--provider', 'codex',
                             '--ref', 'item', '--role', 'implementer', '--assets', str(assets),
                             '--ledger', str(ledger), '--long-running', '--full',
                             '--select', '--available codex:gpt-6.2-sol --complexity standard --risk low',
                             cwd=tmp, capture_output=True, text=True)
            output = result.stdout + result.stderr
            self.assertEqual(result.returncode, 0, output)
            for text in ('--exclude-provider codex', '--exclude-provider other', '--available codex:gpt-6.2-sol',
                         'fresh child with a short brief', 'codex', 'check --assets'):
                self.assertIn(text, output)
            self.assertNotIn('retry on the same provider', output)

    def test_failure_refusal_unreadable_provider_respects_family_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            assets = Path(tmp) / 'assets.yaml'
            assets.write_text('preferences: {refusal: {max_families: 1}}\nproviders:\n  - id: codex\n    policy: []\n')
            ledger = Path(tmp) / 'ledger.jsonl'
            result = run_cli(ORCH, 'failure', 'stop_reason=content_filter', '--provider', 'codex',
                             '--ref', 'item', '--role', 'implementer', '--assets', str(assets),
                             '--ledger', str(ledger), '--full', cwd=tmp, capture_output=True, text=True)
            output = result.stdout + result.stderr
            self.assertEqual(result.returncode, 0, output)
            self.assertIn('families refused: 1/1', output)
            self.assertIn('stop this task', output)
            self.assertNotIn('--exclude-provider', output)
            self.assertIn('check --assets', output)

    def test_failure_redirects_unreadable_group_policy(self):
        for policy in ('[]', '{a: 1}'):
            with self.subTest(policy=policy), tempfile.TemporaryDirectory() as tmp:
                assets = Path(tmp) / 'assets.yaml'
                assets.write_text(f'providers:\n  - id: example\n    groups: [{{name: g, models: [gpt-6.2-sol], policy: {policy}}}]\n')
                result = run_cli(ORCH, 'failure', 'tool error: boom', '--provider', 'example',
                                 '--model', 'gpt-6.2-sol', '--ref', 'item', '--role', 'implementer',
                                 '--assets', str(assets), cwd=tmp, capture_output=True, text=True)
                output = result.stdout + result.stderr
                self.assertEqual(result.returncode, 0, output)
                for text in ('example', 'check --assets', 'select'):
                    self.assertIn(text, output)
                self.assertNotIn('retry once on the same model', output)
