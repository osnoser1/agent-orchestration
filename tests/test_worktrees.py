"""Safety cases for disposable Git worktree retirement."""
import importlib.util
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / 'skills/agent-orchestration/scripts/orch_worktrees.py'


def load_module():
    spec = importlib.util.spec_from_file_location('orch_worktrees', SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def fake_core(**kwargs):
    kwargs['_invalid_preference_namespaces'] = lambda *args: []
    kwargs['_sibling_module'] = lambda name: SimpleNamespace(
        _preference_namespace_keys=lambda *args: (set(), set(), {}))
    return SimpleNamespace(**kwargs)


class WorktreeSafetyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.repo = self.root / 'main'
        self.repo.mkdir()
        self.git(self.repo, 'init', '-b', 'main')
        self.git(self.repo, 'config', 'user.email', 'test@example.invalid')
        self.git(self.repo, 'config', 'user.name', 'Test')
        (self.repo / 'file').write_text('base\n')
        self.git(self.repo, 'add', 'file')
        self.git(self.repo, 'commit', '-m', 'base')
        self.git(self.repo, 'update-ref', 'refs/remotes/origin/main', 'HEAD')
        self.wt = self.root / 'child'
        self.git(self.repo, 'worktree', 'add', '-b', 'child', str(self.wt))
        self.age()
        self.mod = load_module()

    def tearDown(self):
        self.tmp.cleanup()

    def git(self, cwd, *args):
        return subprocess.run(['git', '-C', str(cwd), *args], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True).stdout.strip()

    def age(self):
        old = time.time() - 48 * 3600
        gitdir = Path(self.git(self.wt, 'rev-parse', '--absolute-git-dir'))
        for root in (self.wt, gitdir):
            for path in [root, *root.rglob('*')]:
                if not path.is_symlink():
                    os.utime(path, (old, old))

    def verdict(self, state=None):
        head = self.git(self.wt, 'rev-parse', 'HEAD') if state else None
        evidence = {'state': state, 'head': head} if state else None
        entries = self.mod.inspect_worktrees(self.repo, min_idle_hours=24, pr_state=lambda branch: evidence)
        return next(entry for entry in entries if entry.path == self.wt)

    def test_board_advice_uses_local_metadata_only(self):
        core = fake_core(_preference=lambda assets, key, default: default,
                               _preference_container=lambda assets: assets.get('preferences', {}))
        records = ['worktree /main\0branch refs/heads/main']
        records.extend(f'worktree /candidate-{n}\0detached' for n in range(21))
        with patch.object(self.mod, '_worktree_git', return_value='\0\0'.join(records)) as git_call:
            advice = self.mod.worktree_advisory(core, self.repo, {}, {})
        self.assertIn('orch.py worktrees --retire', advice)
        self.assertEqual(git_call.call_count, 1)
        with patch.object(self.mod, '_worktree_git') as git_call:
            self.assertIsNone(self.mod.worktree_advisory(core, self.repo, {}, {'Worktrees': {'retire': 'off'}}))
        git_call.assert_not_called()

    def test_policy_overrides_preferences(self):
        preferences = {'worktrees': {'min_idle_hours': 48}, 'worktrees.min_idle_hours': 48}
        core = fake_core(_preference=lambda assets, key, default: preferences.get(key, default),
                               _preference_container=lambda assets: assets.get('preferences', {}))
        self.assertEqual(self.mod.options(core, {'preferences': {'worktrees': {'min_idle_hours': 48}}}, {'Worktrees': {'min_idle_hours': 72}})['min_idle_hours'], 72)

    def test_dirty(self):
        (self.wt / 'file').write_text('changed')
        self.assertEqual(self.verdict().reason, 'dirty')

    def test_untracked(self):
        (self.wt / 'new').write_text('new')
        self.assertEqual(self.verdict().reason, 'dirty')

    def test_unpushed(self):
        (self.wt / 'file').write_text('commit')
        self.git(self.wt, 'commit', '-am', 'local')
        self.age()
        self.assertEqual(self.verdict().reason, 'unpushed')

    def test_open_pr(self):
        self.assertEqual(self.verdict('open').reason, 'open-pr')

    def test_recent(self):
        os.utime(self.wt / 'file', None)
        self.assertEqual(self.verdict('merged').reason, 'recent')

    def test_detached_unreachable(self):
        (self.wt / 'file').write_text('commit')
        self.git(self.wt, 'commit', '-am', 'local')
        self.git(self.wt, 'checkout', '--detach')
        self.age()
        self.assertEqual(self.verdict().reason, 'unpushed')

    def test_unreadable_git_file(self):
        (self.wt / '.git').chmod(0)
        self.assertIsNotNone(self.verdict().reason)

    def test_unknown_pr_is_kept(self):
        entries = self.mod.inspect_worktrees(self.repo, min_idle_hours=24, pr_state=lambda branch: {})
        self.assertEqual(next(entry for entry in entries if entry.path == self.wt).reason, 'unknown-pr')

    def test_squash_merged(self):
        (self.wt / 'file').write_text('commit')
        self.git(self.wt, 'commit', '-am', 'local')
        self.age()
        self.assertIsNone(self.verdict('merged').reason)

        self.assertEqual(self.run_retire('merged'), 0)
        self.assertFalse(self.wt.exists())

    def test_closed_pr_does_not_cover_later_local_commit(self):
        previous = self.git(self.wt, 'rev-parse', 'HEAD')
        (self.wt / 'file').write_text('later')
        self.git(self.wt, 'commit', '-am', 'later')
        self.age()
        evidence = {'state': 'closed', 'head': previous}
        entries = self.mod.inspect_worktrees(self.repo, min_idle_hours=24, pr_state=lambda branch: evidence)
        child = next(entry for entry in entries if entry.path == self.wt)
        self.assertIsNotNone(child.reason)

    def test_current_checkout_is_protected(self):
        with patch.object(self.mod.Path, 'cwd', return_value=self.wt):
            self.assertEqual(self.verdict('merged').reason, 'protected')

    def test_main_checkout_is_protected(self):
        entries = self.mod.inspect_worktrees(self.repo, min_idle_hours=24, pr_state=lambda branch: None)
        self.assertIsNotNone(next(entry for entry in entries if entry.path == self.repo).reason)

    def run_retire(self, state, *, branch='child', adapter='github'):
        head = self.git(self.wt, 'rev-parse', 'HEAD')
        core = fake_core(_begin=lambda args: None, def_assets=lambda: '',
                               _assets_at=lambda path: {}, _project_options=lambda path: {},
                               _opt_str=lambda args, key: getattr(args, key, None),
                               _preference=lambda assets, key, default: default,
                               _preference_container=lambda assets: assets.get('preferences', {}),
                               _action=lambda message: None)
        args = SimpleNamespace(repo=str(self.repo), branch=branch, adapter=adapter,
                               assets=None, retire=True)
        with patch.object(self.mod, '_github', return_value={'state': state, 'head': head}), \
             patch.object(self.mod, 'checked_policy', return_value={}):
            return self.mod.worktrees_cmd(core, args)

    def test_auto_landing_retires_verified_merged_checkout(self):
        (self.wt / 'file').write_text('merged change')
        self.git(self.wt, 'commit', '-am', 'merged')
        head = self.git(self.wt, 'rev-parse', 'HEAD')
        self.age()
        core = fake_core(_default_repo_dir=lambda repo: repo, _assets_at=lambda path: {},
                         _opt_str=lambda args, key: getattr(args, key, None), def_assets=lambda: '',
                         _preference=lambda assets, key, default: 'auto' if key == 'worktrees.retire' else default)
        args = SimpleNamespace(repo=str(self.repo), assets=None, adapter='github')
        with patch.object(self.mod, 'checked_policy', return_value={}), \
             patch.object(self.mod, '_github', return_value={'state': 'merged', 'head': head}):
            advice = self.mod.landing_advice(core, args, head)
        self.assertIn('retired 1 worktree', advice)
        self.assertFalse(self.wt.exists())
        self.assertTrue(self.repo.exists())

    def test_remove_clean_merged_worktree(self):
        self.assertEqual(self.run_retire('merged'), 0)
        self.assertFalse(self.wt.exists())
        self.assertTrue(self.repo.exists())

    def test_retire_no_eligible_is_noop(self):
        (self.wt / 'file').write_text('dirty')
        self.assertEqual(self.run_retire('merged'), 0)
        self.assertTrue(self.wt.exists())

    def test_detached_reachable(self):
        self.git(self.wt, 'checkout', '--detach')
        self.age()
        self.assertIsNone(self.verdict().reason)
        self.assertEqual(self.run_retire(None, branch=None, adapter=None), 0)
        self.assertFalse(self.wt.exists())

    def test_ignored_only(self):
        (self.repo / '.git/info/exclude').write_text('cache\n')
        (self.wt / 'cache').write_text('ignored')
        self.age()
        self.assertIsNone(self.verdict('merged').reason)
        self.assertEqual(self.run_retire('merged'), 0)
        self.assertFalse(self.wt.exists())
