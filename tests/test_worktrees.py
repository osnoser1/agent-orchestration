"""Safety cases for disposable Git worktree retirement."""
from contextlib import redirect_stdout
import importlib.util
from io import StringIO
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
        stdout = patch('sys.stdout', new_callable=StringIO)
        stdout.start()
        self.addCleanup(stdout.stop)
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

    def test_advice_converges_after_retirement(self):
        self.git(self.wt, 'checkout', '--detach')
        self.age()
        dirty = self.root / 'dirty'
        self.git(self.repo, 'worktree', 'add', '--detach', str(dirty))
        (dirty / 'untracked').write_text('keep this')
        core = fake_core(_preference=lambda assets, key, default: default,
                         def_assets=lambda: str(self.root / 'assets.yaml'))
        policy = {'Worktrees': {'advise_over': 0}}
        with patch.object(self.mod, '_github', side_effect=AssertionError('forge called')):
            self.assertEqual(self.run_retire(None, branch=None, adapter=None, retire=False), 0)
            self.assertIn('orch.py worktrees --retire', self.mod.worktree_advisory(core, self.repo, {}, policy))
            self.assertEqual(self.run_retire(None, branch=None, adapter=None), 0)
            self.assertIsNone(self.mod.worktree_advisory(core, self.repo, {}, policy))
        self.assertTrue(dirty.exists())

    def test_board_reads_summary_without_inspecting_worktrees(self):
        from tests._orch_test_support import orch

        self.git(self.wt, 'checkout', '--detach')
        self.age()
        assets = self.root / 'assets.yaml'
        assets.write_text('preferences: {worktrees: {advise_over: 0}}\n')
        plans = self.root / 'plans'
        plans.mkdir()
        module = orch._sibling_module('orch_worktrees')
        args = ['--repo-dir', str(self.repo), '--assets', str(assets)]
        real_git = module._worktree_git
        with patch.object(module, '_worktree_git', wraps=real_git) as git:
            for state in ('missing', 'fresh', 'stale'):
                with self.subTest(state=state), redirect_stdout(StringIO()) as output:
                    if state == 'fresh':
                        self.assertEqual(orch.main(['worktrees', *args]), 0)
                    git.reset_mock()
                    clock = time.time() + (48 * 3600 if state == 'stale' else 0)
                    with patch.object(module.time, 'time', return_value=clock):
                        self.assertEqual(orch.main(['board', '--plans-dir', str(plans), *args]), 0)
                    self.assertEqual({call.args[1:] for call in git.call_args_list}
                                     - {('rev-parse', '--path-format=absolute', '--git-common-dir')}, set())
                    self.assertEqual('1 worktrees can be retired' in output.getvalue(), state == 'fresh')

    def advisory(self, *, cwd=None, advise_over=0):
        core = fake_core(_preference=lambda assets, key, default: default,
                         def_assets=lambda: str(self.root / 'assets.yaml'))
        with patch.object(Path, 'cwd', return_value=self.repo if cwd is None else cwd):
            return self.mod.worktree_advisory(core, self.repo, {}, {'Worktrees': {'advise_over': advise_over}})

    def test_branch_runs_leave_full_summary_and_board_silent(self):
        from tests._orch_test_support import orch

        self.assertEqual(self.run_retire(None, branch=None, adapter=None, retire=False), 0)
        assets = self.root / 'assets.yaml'
        summary, _ = self.mod._worktree_summary_location(self.repo, assets)
        original = summary.read_bytes()
        for retire in (False, True):
            with self.subTest(retire=retire):
                self.assertEqual(self.run_retire('merged', retire=retire), 0)
                self.assertEqual(summary.read_bytes(), original)
        plans = self.root / 'plans'
        plans.mkdir()
        with redirect_stdout(StringIO()) as output:
            self.assertEqual(orch.main(['board', '--repo-dir', str(self.repo),
                                        '--assets', str(assets), '--plans-dir', str(plans)]), 0)
        self.assertNotIn('worktree eligibility', output.getvalue())

    def test_expired_empty_summary_stays_quiet(self):
        self.assertEqual(self.run_retire(None, branch=None, adapter=None, retire=False), 0)
        expired = time.time() + 48 * 3600
        with patch.object(self.mod.time, 'time', return_value=expired):
            self.assertIsNone(self.advisory())

    def test_missing_and_expired_positive_summaries_suggest_refresh(self):
        self.assertIn('orch.py worktrees', self.advisory())
        self.git(self.wt, 'checkout', '--detach')
        self.age()
        self.assertEqual(self.run_retire(None, branch=None, adapter=None, retire=False), 0)
        expired = time.time() + 48 * 3600
        with patch.object(self.mod.time, 'time', return_value=expired):
            self.assertIn('orch.py worktrees', self.advisory())

    def test_summary_fifo_is_not_read(self):
        summary, _ = self.mod._worktree_summary_location(self.repo, self.root / 'assets.yaml')
        os.mkfifo(summary, 0o600)
        with patch.object(Path, 'open', side_effect=AssertionError('opened summary FIFO')):
            self.assertIsNone(self.advisory())

    def test_failed_removal_remains_in_summary(self):
        self.git(self.wt, 'checkout', '--detach')
        self.age()
        git = self.mod._worktree_git

        def reject_remove(repo, *args):
            if args[:2] == ('worktree', 'remove'):
                raise subprocess.CalledProcessError(1, ['git', *args])
            return git(repo, *args)

        with patch.object(self.mod, '_worktree_git', side_effect=reject_remove):
            self.assertEqual(self.run_retire(None, branch=None, adapter=None), 1)
        self.assertTrue(self.wt.exists())
        self.assertIn('1 worktrees can be retired', self.advisory() or '')

    def test_advisory_excludes_callers_eligible_worktree(self):
        self.git(self.wt, 'checkout', '--detach')
        folder = self.wt / 'subdir'
        folder.mkdir()
        self.age()
        self.assertEqual(self.run_retire(None, branch=None, adapter=None, retire=False), 0)
        self.assertIn('1 worktrees can be retired', self.advisory() or '')
        self.assertIsNone(self.advisory(cwd=folder))

    def test_worktree_refs_require_remote_history(self):
        self.git(self.wt, 'checkout', '--detach')
        (self.wt / 'file').write_text('local commit')
        self.git(self.wt, 'commit', '-am', 'local')
        head = self.git(self.wt, 'rev-parse', 'HEAD')
        self.git(self.wt, 'update-ref', 'refs/worktree/keep', head)
        self.git(self.wt, 'checkout', '--detach', 'origin/main')
        self.age()
        self.assertEqual(self.verdict().reason, 'unpushed')
        self.git(self.repo, 'update-ref', 'refs/remotes/origin/saved', head)
        self.assertIsNone(self.verdict().reason)

    def test_git_operations_in_progress_are_kept(self):
        self.git(self.wt, 'checkout', '--detach')
        gitdir = Path(self.git(self.wt, 'rev-parse', '--absolute-git-dir'))
        head = self.git(self.wt, 'rev-parse', 'HEAD')
        for name in ('rebase-merge', 'rebase-apply', 'MERGE_HEAD', 'CHERRY_PICK_HEAD', 'REVERT_HEAD', 'sequencer',
                     'BISECT_LOG', 'BISECT_START'):
            marker = gitdir / name
            with self.subTest(name=name):
                if name.startswith('rebase-') or name == 'sequencer':
                    marker.mkdir()
                else:
                    marker.write_text(head + '\n')
                try:
                    self.age()
                    self.assertEqual(self.verdict().reason, 'in-progress')
                finally:
                    marker.rmdir() if marker.is_dir() else marker.unlink()

    def test_landing_advice_for_non_utf8_branch_is_printable(self):
        (self.wt / 'file').write_text('merged change')
        self.git(self.wt, 'commit', '-am', 'merged')
        head = self.git(self.wt, 'rev-parse', 'HEAD')
        self.git(self.wt, 'branch', '-m', os.fsdecode(b'feature-\xff'))
        core = fake_core(_default_repo_dir=lambda repo: repo, _assets_at=lambda path: {},
                         _opt_str=lambda args, key: getattr(args, key, None), def_assets=lambda: '',
                         _preference=lambda assets, key, default: default)
        args = SimpleNamespace(repo=str(self.repo), assets=None, adapter='github')
        with patch.object(self.mod, 'checked_policy', return_value={}):
            advice = self.mod.landing_advice(core, args, head)
        self.assertIn(b'orch.py worktrees', advice.encode('utf-8'))
        self.assertNotIn('--branch', advice)

    def test_assets_off_cannot_be_overridden_by_policy(self):
        self.assert_retirement_off(mode='off', policy={'Worktrees': {'retire': 'auto'}})

    def assert_retirement_off(self, **options):
        with redirect_stdout(StringIO()) as output:
            self.assertEqual(self.run_retire('merged', **options), 0)
        self.assertTrue(self.wt.exists())
        self.assertIn('action: retirement disabled', output.getvalue())
        if options.get('mode') == 'off':
            self.assertIn('preferences.worktrees.retire', output.getvalue())
            self.assertNotIn('Worktrees.retire', output.getvalue())
        else:
            self.assertIn('Worktrees.retire', output.getvalue())

    def test_assets_off_disables_retirement(self):
        self.assert_retirement_off(mode='off')

    def test_policy_off_disables_retirement(self):
        self.assert_retirement_off(policy={'Worktrees': {'retire': 'off'}})

    def add_ignored_directory(self):
        (self.repo / '.git/info/exclude').write_text('cache/\n')
        cache = self.wt / 'cache'
        cache.mkdir()
        return cache

    def test_nested_registered_worktree_is_kept_even_with_a_branch_filter(self):
        nested = self.add_ignored_directory() / 'nested'
        self.git(self.repo, 'worktree', 'add', '-b', 'nested', str(nested))
        (nested / 'untracked').write_text('keep this')
        self.age()
        with redirect_stdout(StringIO()) as output:
            self.assertEqual(self.run_retire('merged'), 0)
        self.assertIn('keep child nested', output.getvalue())
        self.assertEqual((nested / 'untracked').read_text(), 'keep this')
        self.assertIn(str(nested), self.git(self.repo, 'worktree', 'list', '--porcelain'))

    def assert_ignored_clone_is_kept(self, *options):
        nested = self.add_ignored_directory() / 'clone'
        self.git(self.repo, 'clone', *options, str(self.repo), str(nested))
        self.age()
        with redirect_stdout(StringIO()) as output:
            self.assertEqual(self.run_retire('merged'), 0)
        self.assertIn('keep child nested', output.getvalue())
        self.assertTrue(nested.exists())

    def test_ignored_clone_is_kept(self):
        self.assert_ignored_clone_is_kept()

    def test_ignored_bare_repository_is_kept(self):
        self.assert_ignored_clone_is_kept('--bare')

    def test_retirement_preserves_kept_missing_registration(self):
        missing = self.root / 'missing'
        self.git(self.repo, 'worktree', 'add', '--detach', str(missing))
        missing.rename(self.root / 'moved')
        self.assertEqual(self.run_retire('merged'), 0)
        self.assertFalse(self.wt.exists())
        self.assertIn(str(missing), self.git(self.repo, 'worktree', 'list', '--porcelain'))

    def test_hidden_index_edits_are_kept(self):
        for flag in ('assume-unchanged', 'skip-worktree'):
            with self.subTest(flag=flag):
                self.git(self.wt, 'update-index', '--' + flag, 'file')
                (self.wt / 'file').write_text('hidden')
                self.age()
                self.assertEqual(self.verdict('merged').reason, 'dirty')
                self.git(self.wt, 'update-index', '--no-' + flag, 'file')
                self.git(self.wt, 'restore', 'file')

    def test_non_utf8_worktree_only_keeps_that_entry(self):
        malformed = self.root / os.fsdecode(b'bad-\xff')
        self.git(self.repo, 'worktree', 'add', '--detach', str(malformed))
        with redirect_stdout(StringIO()) as output:
            self.assertEqual(self.run_retire('merged', branch=None), 0)
        self.assertIn('keep bad-%FF unreadable', output.getvalue())
        self.assertTrue(malformed.exists())
        self.assertFalse(self.wt.exists())

    def test_duplicate_names_are_distinct_with_or_without_branch_filter(self):
        other = self.root / 'other' / self.wt.name
        other.parent.mkdir()
        self.git(self.repo, 'worktree', 'add', '-b', 'other', str(other))
        with redirect_stdout(StringIO()) as output:
            self.assertEqual(self.run_retire(None, branch=None, adapter=None, retire=False), 0)
        names = [line.split()[1] for line in output.getvalue().splitlines() if line.startswith('keep child')]
        self.assertEqual(len(set(names)), 2, output.getvalue())
        with redirect_stdout(StringIO()) as output:
            self.assertEqual(self.run_retire(None, adapter=None, retire=False), 0)
        self.assertIn(output.getvalue().split()[1], names)

    def test_initialized_submodule_is_kept(self):
        self.git(self.wt, '-c', 'protocol.file.allow=always', 'submodule', 'add', str(self.repo), 'module')
        self.git(self.wt, 'commit', '-m', 'add module')
        self.age()
        with redirect_stdout(StringIO()) as output:
            self.assertEqual(self.run_retire('merged'), 0)
        self.assertIn('keep child submodule', output.getvalue())
        self.assertTrue((self.wt / 'module/.git').exists())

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

    def run_retire(self, state, *, branch='child', adapter='github', policy=None, mode='advise', retire=True):
        head = self.git(self.wt, 'rev-parse', 'HEAD')
        def write_summary(path, data, *, mode, transient):
            path.write_text(data)
            path.chmod(mode)

        core = fake_core(_begin=lambda args: None, def_assets=lambda: str(self.root / 'assets.yaml'),
                               _atomic_text=write_summary,
                               _assets_at=lambda path: {}, _project_options=lambda path: {},
                               _opt_str=lambda args, key: getattr(args, key, None),
                               _preference=lambda assets, key, default: mode if key == 'worktrees.retire' else default,
                               _preference_container=lambda assets: assets.get('preferences', {}),
                               _action=lambda message: print("action: " + message))
        args = SimpleNamespace(repo=str(self.repo), branch=branch, adapter=adapter,
                               assets=None, retire=retire)
        with patch.object(self.mod, '_github', return_value={'state': state, 'head': head}), \
             patch.object(self.mod, 'checked_policy', return_value=policy or {}):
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
