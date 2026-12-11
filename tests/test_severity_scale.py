"""CLI priority guidance stays consistent for defaults and configured definitions."""
import os
from pathlib import Path
import tempfile
import unittest

from tests._isolation import isolate_module, run_cli

setUpModule = isolate_module

SCRIPT = Path(__file__).resolve().parents[1] / 'skills/agent-orchestration/scripts/orch.py'


class SeverityScaleTest(unittest.TestCase):
    def test_default_scale_is_visible_in_command_and_help(self):
        with tempfile.TemporaryDirectory() as home:
            env = {**os.environ, 'HOME': home}
            def run(*args):
                return run_cli(SCRIPT, *args, env=env, text=True, capture_output=True)
            scale = run('severity')
            self.assertEqual(scale.returncode, 0, scale.stderr)
            self.assertEqual(scale.stdout.splitlines(), [
                'P0: Damage now or imminent: data loss, secret leak, production broken, a gate that routinely lands unreviewed code',
                'P1: A serious fault in everyday work or a clearly broken gate, no damage yet',
                'P2: A real fault that can let something wrong through, or costs significant time, in specific conditions',
                'P3: A rare or low-impact case: a confusing message, a missing test',
                'P4: Cosmetic or cleanup',
            ])
            for command in ('log', 'failure', 'retro-check'):
                with self.subTest(command=command):
                    help_text = run(command, '--full', '--help').stdout
                    for line in scale.stdout.splitlines():
                        self.assertIn(line, help_text)

    def test_override_and_invalid_configuration(self):
        with tempfile.TemporaryDirectory() as home:
            env = {**os.environ, 'HOME': home}
            assets = Path(home) / 'assets.yaml'
            assets.write_text('preferences:\n  severity_scale:\n' + ''.join(f'    P{i}: Custom level {i}\n' for i in range(5)))
            def run(*args):
                return run_cli(SCRIPT, *args, '--assets', str(assets), env=env, text=True, capture_output=True)
            expected = [f'P{i}: Custom level {i}' for i in range(5)]
            for args in [('severity',), ('log', '--full', '--help'), ('failure', '--full', '--help'), ('retro-check', '--full', '--help'),
                         ('retro-check', '--severity', 'bad')]:
                with self.subTest(args=args):
                    result = run(*args)
                    output = result.stdout + result.stderr
                    for line in expected:
                        self.assertIn(line, output)
            result = run('log', '--event', 'friction', '--ref', 'item', '--note', 'test', '--severity', 'bad', '--ledger', str(Path(home) / 'ledger'))
            for line in expected:
                self.assertIn(line, result.stdout)
            assets.write_text('preferences:\n  severity_scale:\n    P0: incomplete\n')
            self.assertIn('P4: Cosmetic or cleanup', run('severity').stdout)
            self.assertIn('preferences.severity_scale', run('check').stdout)

    def test_invalid_assets_do_not_break_help_or_usage_errors(self):
        with tempfile.TemporaryDirectory() as directory:
            assets = Path(directory) / 'assets.yaml'
            for text in ('- bad\n', 'providers:\n  - id: duplicate\n  - id: duplicate\n'):
                assets.write_text(text)
                for explicit in (True, False):
                    env = {**os.environ, 'AGENT_ORCHESTRATION_ASSETS': str(assets)}
                    flags = ('--assets', str(assets)) if explicit else ()
                    for command in ('log', 'failure', 'retro-check'):
                        with self.subTest(text=text, explicit=explicit, command=command):
                            result = run_cli(SCRIPT, command, '--full', '--help', *flags, env=env, text=True, capture_output=True)
                            self.assertEqual(result.returncode, 0, result.stderr)
                            self.assertIn('P4: Cosmetic or cleanup', result.stdout)
                    result = run_cli(SCRIPT, 'retro-check', '--severity', 'bad', *flags, env=env, text=True, capture_output=True)
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertIn('P4: Cosmetic or cleanup', result.stderr)

    def test_overlay_validation_and_active_guidance(self):
        with tempfile.TemporaryDirectory() as directory:
            assets = Path(directory) / 'assets.yaml'
            env = {**os.environ, 'AGENT_ORCHESTRATION_HARNESS': 'demo'}
            def run(*args):
                return run_cli(SCRIPT, *args, '--assets', str(assets), env=env, text=True, capture_output=True)
            for value in ('{P0: partial}', 'invalid', '{P0: a, P1: b, P2: c, P3: d, P4: e, P9: f}'):
                assets.write_text('harnesses:\n  demo:\n    preferences:\n      severity_scale: ' + value + '\n')
                result = run('check')
                self.assertIn('harnesses.demo.preferences.severity_scale', result.stdout, result.stdout)
            base = 'preferences:\n  severity_scale:\n' + ''.join(f'    P{i}: Base {i}\n' for i in range(5))
            assets.write_text(base + 'harnesses:\n  demo:\n    preferences:\n      severity_scale: {P0: partial}\n')
            self.assertIn('P4: Cosmetic or cleanup', run('severity').stdout)
            self.assertIn('harnesses.demo.preferences.severity_scale', run('check').stdout)
            assets.write_text('harnesses:\n  demo:\n    preferences:\n      severity_scale:\n' + ''.join(f'        P{i}: Overlay {i}\n' for i in range(5)))
            for args in (('severity',), ('log', '--full', '--help'), ('failure', '--full', '--help'),
                         ('retro-check', '--full', '--help'), ('retro-check', '--severity', 'bad')):
                with self.subTest(args=args):
                    result = run(*args)
                    self.assertIn('P4: Overlay 4', result.stdout + result.stderr)
            result = run('log', '--event', 'friction', '--ref', 'item', '--note', 'test', '--severity', 'P4', '--ledger', str(Path(directory) / 'ledger'))
            self.assertIn('P4: Overlay 4', result.stdout)
            self.assertIn('accepted values: P0 through P3', result.stdout)
            self.assertIn('--severity P3', result.stdout)
            explicit_env = {**env, 'AGENT_ORCHESTRATION_HARNESS': 'other'}
            explicit = run_cli(SCRIPT, '--harness', 'demo', 'retro-check', '--full', '--help', '--assets', str(assets),
                               env=explicit_env, text=True, capture_output=True)
            self.assertIn('P4: Overlay 4', explicit.stdout)
