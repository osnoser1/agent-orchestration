"""Malformed provider fields fail closed only for model selection."""

from pathlib import Path
import tempfile
import unittest

from tests._isolation import isolate_module, run_cli
from tests._orch_test_support import smoke_each_command

setUpModule = isolate_module
ORCH = Path(__file__).resolve().parents[1] / 'skills/agent-orchestration/scripts/orch.py'
SHAPES = ('groups: 5', 'groups: [5]', 'groups: {a: 1}',
          'groups: [{name: g, models: 5}]', 'groups: [{name: g, models: [5]}]',
          'policy: []', 'policy: {a: 1}', 'policy: null')
MODEL = 'gpt-6.2-sol'


class MalformedReadersTests(unittest.TestCase):
    cli_runner = staticmethod(run_cli)

    def cli(self, root, assets, *args):
        return self.cli_runner(ORCH, *args, '--assets', str(assets), cwd=root, capture_output=True, text=True)

    def test_model_choosers_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            assets = root / 'assets.yaml'
            for shape in SHAPES:
                assets.write_text(f'providers:\n  - id: example\n    {shape}\n')
                with self.subTest(shape=shape, command='check'):
                    checked = self.cli(root, assets, 'check')
                    self.assertEqual(checked.returncode, 1, checked.stdout + checked.stderr)
                    self.assertNotIn('Traceback', checked.stdout + checked.stderr)
                for role in ('implementer', 'reviewer'):
                    with self.subTest(shape=shape, role=role):
                        args = ['select', '--available', f'example:{MODEL}', '--role', role,
                                '--complexity', 'standard', '--risk', 'low']
                        if role == 'reviewer':
                            args += ['--implementer', 'other:claude-opus-5-5']
                        result = self.cli(root, assets, *args)
                        out = result.stdout + result.stderr
                        self.assertEqual(result.returncode, 3, out)
                        self.assertNotIn('action: dispatch', out)
                        self.assertNotIn('Traceback', out)
                        self.assertIn('unreadable groups' if shape.startswith('groups:') else 'unreadable policy', out)
                        self.assertIn('check --assets', out)
                        self.assertTrue(any('unreadable ' in line and 'example' in line for line in out.splitlines()), out)
                with self.subTest(shape=shape, command='dispatch-check'):
                    result = self.cli(root, assets, 'dispatch-check', '--ref', 'item',
                                      '--expected', f'example:{MODEL}@high', '--provider', 'example',
                                      '--model', MODEL, '--effort', 'high', '--service-tier', 'default')
                    out = result.stdout + result.stderr
                    self.assertEqual(result.returncode, 3, out)
                    self.assertIn('provider_policy', out)
                    self.assertNotIn('Traceback', out)

    def test_select_healthy_provider_with_malformed_offer(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            assets = root / 'assets.yaml'
            for shape in SHAPES:
                groups = '    groups: [{name: g, models: [gpt-6.2-sol]}]\n' if shape.startswith('policy:') else ''
                assets.write_text(f'providers:\n  - id: example\n    {shape}\n{groups}  - id: healthy\n')
                for role in ('implementer', 'reviewer'):
                    with self.subTest(shape=shape, role=role):
                        args = ['select', '--full', '--available', f'example:{MODEL},healthy:{MODEL}',
                                '--role', role, '--complexity', 'standard', '--risk', 'low']
                        if role == 'reviewer':
                            args += ['--implementer', 'claude-opus-5-5']
                        result = self.cli(root, assets, *args)
                        out = result.stdout + result.stderr
                        self.assertEqual(result.returncode, 0, out)
                        self.assertIn('action: dispatch ' + ('reviewer ' if role == 'reviewer' else '')
                                      + 'healthy/' + MODEL, out)
                        self.assertIn('unreadable groups' if shape.startswith('groups:') else 'unreadable policy', out)
                        self.assertIn('check --assets', out)
                        self.assertTrue(any('unreadable ' in line and 'example' in line for line in out.splitlines()), out)

    def test_launch_and_defer_exclude_malformed_provider(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            assets = root / 'assets.yaml'
            (root / 'brief.md').write_text('GOAL: ship it.\n')
            launch = root / 'task.launch.yaml'
            launch.write_text('version: 1\nrole: orchestrator\ntitle: t\nrepo: o/r\nbrief: brief.md\n'
                              'rubric: {size: 2, uncertainty: 1, deps: 2, consequences: 1, verification: 1, coordination: 2}\n'
                              'ladder: auto\nworkspace: {strategy: worktree, base: origin/main, children: shared}\n')
            for shape in ('groups: 5', 'policy: []'):
                assets.write_text(f'providers:\n  - id: example\n    {shape}\n  - id: healthy\n    effort_key: reasoningEffort\n')
                available = f'example:{MODEL},healthy:{MODEL}'
                commands = (('launch', str(launch), '--available', available, '--no-probe'),
                            ('defer', '--ref', 'PR-1', '--available', available,
                             '--complexity', 'standard', '--risk', 'low'))
                for command in commands:
                    with self.subTest(shape=shape, command=command[0]):
                        result = self.cli(root, assets, *command)
                        out = result.stdout + result.stderr
                        self.assertEqual(result.returncode, 0 if command[0] == 'launch' else 5, out)
                        if command[0] == 'launch':
                            self.assertIn(f'requested: healthy:{MODEL}@', out)
                            self.assertNotIn(f'requested: example:{MODEL}@', out)
                        else:
                            self.assertIn('action: dispatch healthy/' + MODEL, out)
                            self.assertNotIn('action: dispatch example/', out)

    def test_other_readers_match_valid_provider_exit(self):
        self.cli_runner = smoke_each_command()
        commands = (('usage', '--from', 'manual', '--run-id', 'turn', '--role', 'orchestrator'),
                    ('land-check', '--ref', 'PR-42', '--risk', 'low'),
                    ('retro-check', '--repo', 'demo-app'), ('status', 'example', 'ok'),
                    ('board',), ('policy', '--check'))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            assets = root / 'assets.yaml'
            for command in commands:
                for shape in SHAPES:
                    with self.subTest(command=command, shape=shape):
                        args = (*command, '--ledger', str(root / 'ledger.jsonl')) if command[0] == 'usage' else command
                        prefix = 'preferences: {ledger: {usage_enabled: true}}\nproviders:\n  - id: example\n    '
                        assets.write_text(prefix + 'groups: []\n    policy: normal\n')
                        (root / 'ledger.jsonl').unlink(missing_ok=True)
                        baseline = self.cli(root, assets, *args)
                        (root / 'ledger.jsonl').unlink(missing_ok=True)
                        assets.write_text(prefix + shape + '\n')
                        result = self.cli(root, assets, *args)
                        out = result.stdout + result.stderr
                        self.assertNotIn('Traceback', out)
                        self.assertEqual(result.returncode, baseline.returncode,
                                         f'baseline: {baseline.stdout}{baseline.stderr}\nactual: {out}')
