"""CLI priority guidance stays consistent for defaults and configured definitions."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / 'skills/agent-orchestration/scripts/orch.py'


class SeverityScaleTest(unittest.TestCase):
    def test_default_scale_is_visible_in_command_and_help(self):
        with tempfile.TemporaryDirectory() as home:
            env = {**os.environ, 'HOME': home}
            def run(*args):
                return subprocess.run(['python3', str(SCRIPT), *args], env=env, text=True, capture_output=True)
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
                return subprocess.run(['python3', str(SCRIPT), *args, '--assets', str(assets)], env=env, text=True, capture_output=True)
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
