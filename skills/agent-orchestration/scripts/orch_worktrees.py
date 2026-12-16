"""Inspect and retire linked worktrees only when all safety evidence is present."""

import json
import os
from pathlib import Path
import shlex
import stat
import subprocess
import time
from typing import NamedTuple
from urllib.parse import quote


class Verdict(NamedTuple):
    path: Path
    branch: str | None
    reason: str | None


def _worktree_git(repo, *args):
    timeout = None if args[:2] in (('worktree', 'remove'), ('worktree', 'prune')) else 2
    return subprocess.run(['git', '-C', str(repo), *args], check=True, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, text=True, timeout=timeout,
                          env={**os.environ, 'GIT_OPTIONAL_LOCKS': '0'}).stdout.strip()


def _idle(path, hours):
    gitfile = path / '.git'
    mode = gitfile.lstat().st_mode
    if not stat.S_ISREG(mode) or not mode & 0o444:
        raise OSError('unreadable git file')
    gitdir = Path(_worktree_git(path, 'rev-parse', '--absolute-git-dir'))
    newest = max(gitfile.stat().st_mtime, (gitdir / 'HEAD').stat().st_mtime,
                 (gitdir / 'index').stat().st_mtime)

    def failed(error):
        raise error

    deadline = time.monotonic() + 1
    cutoff = time.time() - hours * 3600
    for root, dirs, files in os.walk(path, followlinks=False, onerror=failed):
        if time.monotonic() > deadline:
            raise OSError('inspection budget exceeded')
        dirs[:] = [name for name in dirs if name != '.git']
        for name in dirs + files:
            newest = max(newest, (Path(root) / name).lstat().st_mtime)
            if newest > cutoff:
                return False
    return time.time() - newest >= hours * 3600


def inspect_worktrees(repo, *, min_idle_hours=24, pr_state=None, branch_filter=None, detached_only=False, deadline=None, path_filter=None):
    output = _worktree_git(repo, 'worktree', 'list', '--porcelain', '-z')
    records = []
    for record in output.split('\0\0'):
        fields = record.split('\0')
        if not fields or not fields[0].startswith('worktree '):
            continue
        path = Path(fields[0][9:])
        branch = next((x[18:] for x in fields if x.startswith('branch refs/heads/')), None)
        records.append((path, branch, fields))
    cwd = Path.cwd().resolve()
    results = []
    for index, (path, branch, fields) in enumerate(records):
        if deadline is not None and time.monotonic() > deadline:
            break
        if (branch_filter is not None and branch != branch_filter or detached_only and branch is not None
                or path_filter is not None and path != path_filter):
            continue
        reason = None
        try:
            resolved = path.resolve(strict=True)
            if (index == 0 or resolved == cwd or resolved in cwd.parents
                    or any(x == 'locked' or x.startswith(('locked ', 'prunable')) for x in fields)):
                reason = 'protected'
            elif _worktree_git(path, 'status', '--porcelain', '--untracked-files=normal'):
                reason = 'dirty'
            elif not _idle(path, min_idle_hours):
                reason = 'recent'
            else:
                head = _worktree_git(path, 'rev-parse', 'HEAD')
                reachable = bool(_worktree_git(path, 'branch', '-r', '--contains', head))
                evidence = pr_state(branch) if branch and pr_state else None
                if branch and isinstance(evidence, dict) and evidence.get('state') == 'open':
                    reason = 'open-pr'
                elif branch and isinstance(evidence, dict) and evidence.get('state') in ('merged', 'closed'):
                    if evidence.get('head') != head:
                        reason = 'unpushed'
                elif branch and pr_state is not None:
                    reason = 'unpushed' if not reachable and evidence is None else 'unknown-pr'
                elif not reachable:
                    reason = 'unpushed'
                elif branch:
                    reason = 'unknown-pr'
        except (OSError, subprocess.SubprocessError, ValueError):
            reason = 'unknown-pr'
        results.append(Verdict(path, branch, reason))
    return results


def _github(repo, branch):
    try:
        command = ['gh', 'pr', 'list', '--state', 'all', '--head', branch, '--limit', '100',
                   '--json', 'state,headRefOid,headRefName,headRepository,headRepositoryOwner']
        prs = json.loads(subprocess.run(command, cwd=repo, capture_output=True, text=True,
                                        check=True, timeout=15).stdout)
        owner = json.loads(subprocess.run(['gh', 'repo', 'view', '--json', 'nameWithOwner'], cwd=repo,
                                          capture_output=True, text=True, check=True, timeout=15).stdout)['nameWithOwner']
        if not isinstance(prs, list) or len(prs) >= 100:
            return {}
        matches = [p for p in prs if p.get('headRefName') == branch
                   and ((p.get('headRepositoryOwner') or {}).get('login', '') + '/'
                        + (p.get('headRepository') or {}).get('name', '')).lower() == owner.lower()]
        if any(p.get('state') == 'OPEN' for p in matches):
            return {'state': 'open'}
        if len(matches) == 1 and matches[0].get('state') in ('MERGED', 'CLOSED'):
            return {'state': matches[0]['state'].lower(), 'head': matches[0].get('headRefOid')}
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        pass
    return {}


def options(core, assets, policy):
    defaults = {'retire': 'advise', 'min_idle_hours': 24, 'advise_over': 20}
    if core._invalid_preference_namespaces(assets, ('worktrees',)):
        raise ValueError('invalid worktree preferences')
    unknown, _, _ = core._sibling_module('orch_assets')._preference_namespace_keys(assets, 'worktrees')
    if unknown:
        raise ValueError('invalid worktree preferences')
    override = policy.get('Worktrees', {})
    if not isinstance(override, dict):
        override = {}
    local = {'retire': core._preference(assets, 'worktrees.retire', defaults['retire']),
             'min_idle_hours': core._preference(assets, 'worktrees.min_idle_hours', defaults['min_idle_hours']),
             'advise_over': core._preference(assets, 'worktrees.advise_over', defaults['advise_over'])}
    for key, value in local.items():
        if key == 'retire' and value not in ('advise', 'auto', 'off'):
            raise ValueError('invalid worktree preferences')
        if key != 'retire' and (type(value) is not int or value < 0 or value > 2**31 - 1):
            raise ValueError('invalid worktree preferences')
    return {key: override.get(key, value) for key, value in local.items()}


def worktree_advisory(core, repo, assets, policy):
    try:
        cfg = options(core, assets, policy)
        if cfg['retire'] == 'off':
            return None
        raw = _worktree_git(repo or '.', 'worktree', 'list', '--porcelain', '-z')
        records = raw.split('\0\0')
        cwd = Path.cwd().resolve()
        potential = 0
        for record in records[1:]:
            fields = record.split('\0')
            if not fields[0].startswith('worktree ') or 'detached' not in fields:
                continue
            path = Path(fields[0][9:]).resolve()
            if (path == cwd or path in cwd.parents
                    or any(field == 'locked' or field.startswith(('locked ', 'prunable')) for field in fields)):
                continue
            potential += 1
        if potential > cfg['advise_over']:
            return 'worktrees may be retirable; from the repository checkout run orch.py worktrees --retire'
    except (OSError, subprocess.SubprocessError, TypeError, ValueError):
        pass
    return None


def checked_policy(core, repo):
    policy_module = core._sibling_module('orch_policy')
    _, loaded = policy_module._selected_repo_policy(core, core._default_repo_dir(repo), check_fs=False)
    if loaded.get('read_error') or 'Worktrees' in loaded.get('invalid_fields', set()):
        raise ValueError('invalid worktree policy')
    return core._project_options(repo)


def worktrees_cmd(core, a):
    core._begin(a)
    repo = a.repo or '.'
    assets = core._assets_at(core._opt_str(a, 'assets') or core.def_assets())
    try:
        policy = checked_policy(core, repo)
        cfg = options(core, assets, policy)
    except ValueError:
        core._action("fix preferences.worktrees using orch.py check or Worktrees using orch.py policy --check, then rerun")
        return 1
    if (cfg['retire'] not in ('advise', 'auto', 'off') or not isinstance(cfg['min_idle_hours'], int)
            or isinstance(cfg['min_idle_hours'], bool) or cfg['min_idle_hours'] < 0):
        core._action('fix preferences.worktrees or Worktrees policy and rerun')
        return 1
    try:
        adapter = (lambda branch: _github(repo, branch)) if a.adapter == 'github' else None
        entries = inspect_worktrees(repo, min_idle_hours=cfg['min_idle_hours'], pr_state=adapter, branch_filter=a.branch)
        failed = False
        removed = False
        for item in entries:
            if a.branch and item.branch != a.branch:
                continue
            name = quote(item.path.name, safe='-._~')
            if item.reason:
                print(f'keep {name} {item.reason}')
            elif not a.retire:
                print(f'retire {name}')
            else:
                current = inspect_worktrees(repo, min_idle_hours=cfg['min_idle_hours'], pr_state=adapter, branch_filter=item.branch, path_filter=item.path)
                checked = next((entry for entry in current if entry.path == item.path), None)
                if checked is None or checked.reason is not None or checked.branch != item.branch:
                    print(f'keep {name} unknown-pr')
                    continue
                try:
                    _worktree_git(repo, 'worktree', 'remove', str(item.path))
                    print(f'retire {name}')
                    removed = True
                except subprocess.SubprocessError:
                    print(f'keep {name} remove-failed')
                    failed = True
        if removed:
            _worktree_git(repo, 'worktree', 'prune')
        core._action('inspect worktrees and retry failed removals' if failed else 'ok')
        return int(failed)
    except (OSError, subprocess.SubprocessError, ValueError):
        core._action('restore access to the repository and rerun worktrees')
        return 1


def landing_advice(core, a, head):
    """Resolve a unique local head branch and advise, or safely retire in auto mode."""
    try:
        repo = core._default_repo_dir(a.repo or '.')
        assets = core._assets_at(core._opt_str(a, 'assets') or core.def_assets())
        cfg = options(core, assets, checked_policy(core, repo))
        if cfg['retire'] == 'off':
            return ''
        branches = _worktree_git(repo, 'for-each-ref', '--format=%(refname:short)', '--points-at', head,
                       'refs/heads/').splitlines()
        if len(branches) != 1:
            return ''
        branch = branches[0]
        records = _worktree_git(repo, 'worktree', 'list', '--porcelain', '-z').split('\0\0')
        if not any(('branch refs/heads/' + branch) in record.split('\0') for record in records[1:]):
            return ''
        command = shlex.join(['orch.py', 'worktrees', '--retire', '--branch', branch]
                             + (['--adapter', 'github'] if a.adapter == 'github' else []))
        if cfg['retire'] != 'auto' or a.adapter != 'github':
            return '; from another checkout of the repository run ' + command
        eligible = inspect_worktrees(repo, min_idle_hours=cfg['min_idle_hours'],
                                     pr_state=lambda name: _github(repo, name), branch_filter=branch)
        removed = 0
        for item in eligible:
            if item.reason is not None:
                continue
            checked = inspect_worktrees(repo, min_idle_hours=cfg['min_idle_hours'],
                                        pr_state=lambda name: _github(repo, name), branch_filter=branch)
            if any(entry.path == item.path and entry.reason is None for entry in checked):
                _worktree_git(repo, 'worktree', 'remove', str(item.path))
                removed += 1
        if removed:
            _worktree_git(repo, 'worktree', 'prune')
        return f'; retired {removed} worktree(s); from another checkout of the repository run {command} to retry kept worktrees'
    except (OSError, subprocess.SubprocessError, ValueError, TypeError):
        return '; inspect worktrees with orch.py worktrees'
