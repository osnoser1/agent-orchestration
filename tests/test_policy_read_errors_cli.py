from pathlib import Path
import subprocess
import tempfile
import unittest

from tests._isolation import isolate_module, run_cli
from tests._orch_test_support import ORCH

setUpModule = isolate_module


class PolicyReadErrorsCLI(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        subprocess.run(['git', 'init', '-q', str(self.root)], check=True)
        self.sub = self.root / 'sub'
        self.sub.mkdir()
        self.assets = self.root / 'assets.yaml'
        self.assets.write_text('providers: [{id: codex, status: ok}]\n')
        (self.root / 'AGENTS.md').write_text('## Orchestration\n- Repo-name: example\n')
        (self.root / 'brief.md').write_text('Implement the change.\n')
        (self.root / 'task.yaml').write_text(
            'role: implementer\nrepo: sub\nbrief: brief.md\n'
            'rubric: {size: 0, uncertainty: 0, deps: 0, consequences: 0, verification: 0, coordination: 0}\n'
            'available: [codex:gpt-6-2-sol]\n')

    def cli(self, *args, cwd=None):
        return run_cli(ORCH, *map(str, args), cwd=cwd or self.root, capture_output=True, text=True)

    def test_selected_unreadable_policy_holds_project_readers(self):
        policy = self.sub / 'AGENTS.md'
        commands = [
            ('launch', self.root / 'task.yaml', '--no-probe', '--assets', self.assets),
            ('tick', '--repo-dir', self.sub, '--assets', self.assets),
            ('board', '--repo-dir', self.sub, '--assets', self.assets),
            ('failure', 'tool error', '--ref', 'ITEM-1', '--repo-dir', self.sub, '--assets', self.assets, '--dry-run'),
            ('review-round', '--repo-dir', self.sub, '--repo', 'example', '--ref', 'ITEM-1', '--run-id', 'pass-1', '--self', '--assets', self.assets),
        ]
        payload = self.root / 'task.payload.json'
        for kind in ('mode', 'symlink', 'directory'):
            if kind == 'mode':
                policy.write_text('## Orchestration\n- Worker-self-review: full\n')
                policy.chmod(0)
            elif kind == 'symlink':
                policy.symlink_to('missing')
            else:
                policy.mkdir()
            for args in commands:
                with self.subTest(kind=kind, command=args[0]):
                    if args[0] == 'launch':
                        payload.write_text('{"modelSelection": {}, "clientRequestId": "previous"}')
                    result = self.cli(*args)
                    if args[0] == 'launch':
                        self.assertFalse(payload.exists())
                    self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertIn(f'policy --check --repo-dir {self.sub}', result.stdout)
                    self.assertIn('hold', result.stdout)
            if kind == 'directory':
                policy.rmdir()
            else:
                policy.unlink()

    def test_select_holds_unreadable_root_policy(self):
        policy = self.root / 'AGENTS.md'
        policy.unlink()
        policy.symlink_to('missing')
        result = self.cli('select', '--complexity', 'standard', '--risk', 'low', '--available', 'codex:gpt-6-2-sol', '--assets', self.assets)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn(f'policy --check --repo-dir {self.root}', result.stdout)

    def test_unreadable_policy_keeps_gate_telemetry(self):
        import json
        import os
        policy = self.root / 'AGENTS.md'
        policy.chmod(0)
        self.addCleanup(policy.chmod, 0o644)
        result = self.cli('land-check', '--repo-dir', self.root, '--ref', 'ITEM-1', '--risk', 'low')
        self.assertIn('determine the target tip', result.stdout)
        self.assertNotIn('gate telemetry could not be recorded', result.stdout + result.stderr)
        ledger = Path(os.environ['HOME']) / '.config/agent-orchestration/ledger.jsonl'
        rows = [json.loads(line) for line in ledger.read_text().splitlines()]
        self.assertIn(('land-check', 'target-tip-unknown'), [(r.get('gate'), r.get('reason')) for r in rows])

    def test_land_check_identity_ignores_unreadable_checkout_policy(self):
        git = ['git', '-C', str(self.root), '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid',
               '-c', 'commit.gpgsign=false']
        policy = self.root / 'AGENTS.md'
        policy.write_text('## Orchestration\n')
        subprocess.run([*git, 'add', 'AGENTS.md'], check=True)
        subprocess.run([*git, 'commit', '-qm', 'init'], check=True)
        subprocess.run([*git, 'update-ref', 'refs/remotes/origin/main', 'HEAD'], check=True)
        subprocess.run([*git, 'symbolic-ref', 'refs/remotes/origin/HEAD', 'refs/remotes/origin/main'], check=True)
        subprocess.run([*git, 'remote', 'add', 'origin', '.'], check=True)
        subprocess.run([*git, 'commit', '--allow-empty', '-qm', 'head'], check=True)
        policy.chmod(0)
        self.addCleanup(policy.chmod, 0o644)
        # The base-tip policy decides landing; an unreadable worktree copy only loses the Repo-name hint.
        result = self.cli('land-check', '--repo-dir', self.root, '--ref', 'ITEM-1', '--risk', 'high')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('action: land now', result.stdout)

    def test_latin1_agents_without_section_and_missing_policy_do_not_hold(self):
        (self.root / 'AGENTS.md').write_bytes(b'# Caf\xe9\n')
        for sub_policy in (False, True):
            if sub_policy:
                (self.sub / 'AGENTS.md').write_bytes(b'# Caf\xe9\n')
            result = self.cli('select', '--complexity', 'standard', '--risk', 'low', '--available', 'codex:gpt-6-2-sol', '--assets', self.assets, cwd=self.sub)
            self.assertNotIn('policy --check', result.stdout)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_failure_uses_subdirectory_known_failures(self):
        (self.root / 'AGENTS.md').write_text('## Orchestration\n- Repo-name: example\n- Known failures: /special failure/ => rerun\n')
        (self.sub / 'AGENTS.md').write_text('## Orchestration\n- Repo-name: example\n- Known failures: /special failure/ => `inspect logs`\n')
        result = self.cli('failure', 'special failure', '--ref', 'ITEM-1', '--repo-dir', self.sub, '--assets', self.assets, '--dry-run', '--full', '--role', 'implementer')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('inspect logs', result.stdout)

    def test_review_round_uses_subdirectory_review_options(self):
        (self.root / 'AGENTS.md').write_text('## Orchestration\n- Repo-name: example\n- Review-options: {"max_self_passes": 2}\n')
        (self.sub / 'AGENTS.md').write_text('## Orchestration\n- Repo-name: example\n- Review-options: {"max_self_passes": 0}\n')
        result = self.cli('review-round', '--repo-dir', self.sub, '--repo', 'example', '--ref', 'ITEM-1', '--run-id', 'pass-1', '--self', '--assets', self.assets)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('self-review: 0/0', result.stdout)
        self.assertIn('stop self-review', result.stdout)


if __name__ == '__main__':
    unittest.main()
