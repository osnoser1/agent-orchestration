import os
from pathlib import Path
import tempfile
import unittest

from tools.behaviour import fixture_checkout, fixture_env, fixture_target

from tests._isolation import isolate_module, run_cli
from tests._orch_test_support import ORCH

setUpModule = isolate_module


class DuplicateProviderCli(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.assets = self.home / '.config/agent-orchestration/assets.yaml'
        self.assets.parent.mkdir(parents=True)
        self.env = dict(os.environ, HOME=str(self.home), XDG_CONFIG_HOME=str(self.home / '.config'),
                        AGENT_ORCHESTRATION_ASSETS=str(self.assets))

    def run_command(self, *args):
        return run_cli(ORCH, *args, env=self.env, cwd=self.home, capture_output=True, text=True)

    def test_provider_readers_reject_duplicates_and_recover_after_merge(self):
        checkout = self.home / "checkout"
        checkout.mkdir()
        git_env = fixture_env(self.home)
        base, _ = fixture_checkout(checkout, git_env)
        fixture_target(checkout, git_env, base)
        commands = (
            ('probe',), ('probe', '--fresh'),
            ('followups',), ('history', '--usage'), ('usage', '--from', 'manual'),
            ('land-check', '--ref', 'PR-37', '--risk', 'low', '--repo', str(checkout)),
            ('log', '--event', 'select', '--provider', 'claude', '--model', 'model',
             '--effort', 'high', '--complexity', 'standard', '--risk', 'low'),
        )
        self.assets.write_text('providers:\n  - id: claude\n  - id: Claude\n')
        for args in commands:
            with self.subTest(command=args, state='duplicate'):
                result = self.run_command(*args)
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("duplicate canonical provider ID 'Claude' in assets.yaml; merge entries, keep the most restrictive state, and retry", result.stdout)
        self.assertFalse((self.assets.parent / 'ledger.jsonl').exists())
        result = self.run_command('check')
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn('duplicate canonical provider ID', result.stdout)
        self.assets.write_text('providers:\n  - id: claude\n')
        for args in (*commands, ('check',)):
            with self.subTest(command=args, state='merged'):
                result = self.run_command(*args)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_followup_edits_reject_duplicates_without_writes(self):
        original = 'providers:\n  - id: claude\n  - id: Claude\nfollowups:\n  - kind: resume\n    ref: item\n    needs: any\n'
        self.assets.write_text(original)
        for args in (('--done', 'item'), ('--stale',), ('--expire',), ('--restore', 'item')):
            with self.subTest(args=args):
                result = self.run_command('followups', *args)
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn("duplicate canonical provider ID 'Claude' in assets.yaml; merge entries, keep the most restrictive state, and retry", result.stdout)
                self.assertEqual(self.assets.read_text(), original)
                self.assertFalse((self.assets.parent / 'followups-archive.jsonl').exists())
                self.assertFalse((self.assets.parent / 'ledger.jsonl').exists())

    def test_followup_edit_reports_invalid_archive(self):
        self.assets.write_text('providers:\n  - id: claude\n')
        (self.assets.parent / 'followups-archive.jsonl').write_text('invalid JSON\n')
        result = self.run_command('followups', '--restore', 'item')
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn('fix invalid YAML', result.stdout)
