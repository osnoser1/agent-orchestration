"""Explicit escalation must not switch to an unreadable provider."""

from pathlib import Path
import tempfile
import unittest

from tests._isolation import isolate_module, run_cli
from tests.test_malformed_provider_readers import MODEL, ORCH, SHAPES

setUpModule = isolate_module


class MalformedEscalateTests(unittest.TestCase):
    def test_explicit_launch_ladder_skips_unreadable_provider(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            assets = root / 'assets.yaml'
            assets.write_text('providers:\n  - id: example\n    policy: []\n'
                              '  - id: healthy\n    effort_key: reasoningEffort\n')
            (root / 'brief.md').write_text('GOAL: ship it.\n')
            spec = root / 'task.launch.yaml'
            spec.write_text('version: 1\nrole: orchestrator\ntitle: t\nrepo: o/r\nbrief: brief.md\n'
                            'rubric: {size: 2, uncertainty: 1, deps: 2, consequences: 1, verification: 1, coordination: 2}\n'
                            f'ladder: [example:{MODEL}@high, healthy:{MODEL}@high]\n'
                            'workspace: {strategy: worktree, base: origin/main, children: shared}\n')
            result = run_cli(ORCH, 'launch', str(spec), '--available', f'example:{MODEL},healthy:{MODEL}',
                             '--no-probe', '--assets', str(assets), cwd=root, capture_output=True, text=True)
            out = result.stdout + result.stderr
            self.assertEqual(result.returncode, 0, out)
            self.assertIn(f'requested: healthy:{MODEL}@', out)
            self.assertNotIn(f'requested: example:{MODEL}@', out)

    def test_approved_target_rejects_unreadable_provider(self):
        shapes = (*SHAPES, 'policy: 5')
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            assets = root / 'assets.yaml'
            ledger = root / 'ledger.jsonl'
            for shape in shapes:
                for healthy in (False, True):
                    with self.subTest(shape=shape, healthy=healthy):
                        assets.write_text(f'providers:\n  - id: example\n    {shape}\n'
                                          + ('  - id: healthy\n' if healthy else ''))
                        available = f'example:{MODEL}' + (f',healthy:{MODEL}' if healthy else '')
                        result = run_cli(ORCH, 'escalate', '--role', 'implementer', '--ref', 'PR-1',
                                         '--current', f'example:{MODEL}@medium', '--cause', 'rework',
                                         '--available', available, '--approved', '--to', f'example:{MODEL}@high',
                                         '--complexity', 'standard', '--risk', 'low', '--dry-run',
                                         '--ledger', str(ledger), '--assets', str(assets), cwd=root,
                                         capture_output=True, text=True)
                        out = result.stdout + result.stderr
                        self.assertEqual(result.returncode, 1, out)
                        self.assertIn('action:', out)
                        self.assertIn('unreadable', out)
                        self.assertIn('check --assets', out)
                        self.assertNotIn('switch the implementer', out)
                        self.assertFalse(ledger.exists(), out)
