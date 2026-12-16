"""Inspect and retire linked worktrees only when all safety evidence is present."""

from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import shlex
import stat
import subprocess
import time
from typing import NamedTuple
from urllib.parse import quote_from_bytes


_SUMMARY_TTL_SECONDS = 3600
_SUMMARY_MAX_BYTES = 64 * 1024
_REFRESH_SUMMARY = 'refresh worktree eligibility from the repository checkout with orch.py worktrees'
_OPERATION_MARKERS = frozenset(('rebase-merge', 'rebase-apply', 'MERGE_HEAD', 'CHERRY_PICK_HEAD',
                                'REVERT_HEAD', 'sequencer', 'BISECT_LOG', 'BISECT_START'))


class Verdict(NamedTuple):
    path: Path
    branch: str | None
    reason: str | None
    identifier: str


def _worktree_git(repo, *args):
    timeout = None if args[:2] == ('worktree', 'remove') else 2
    return subprocess.run(['git', '-C', str(repo), *args], check=True, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, encoding='utf-8', errors='surrogateescape', timeout=timeout,
                          env={**os.environ, 'GIT_OPTIONAL_LOCKS': '0'}).stdout.strip()


def _index_reason(path):
    entries = _worktree_git(path, 'ls-files', '-v', '--stage', '-z').split('\0')
    if any(entry[2:9] == '160000 ' for entry in entries):
        return 'submodule'
    if any(entry and (entry[0].islower() or entry[0] == 'S') for entry in entries):
        return 'dirty'
    return None


def _checkout_gitdir(path):
    gitfile = path / '.git'
    mode = gitfile.lstat().st_mode
    if not stat.S_ISREG(mode) or not mode & 0o444:
        raise OSError('invalid worktree git entry')
    return Path(_worktree_git(path, 'rev-parse', '--absolute-git-dir'))


def _tree_reason(path, gitdir, hours):
    gitfile = path / '.git'
    cutoff = time.time() - hours * 3600
    if max(gitfile.stat().st_mtime, (gitdir / 'HEAD').stat().st_mtime,
           (gitdir / 'index').stat().st_mtime) > cutoff:
        return 'recent'

    def failed(error):
        raise error

    recent = False
    deadline = time.monotonic() + 1
    try:
        for root, dirs, files in os.walk(path, followlinks=False, onerror=failed):
            if time.monotonic() > deadline:
                return 'nested'
            if root == str(path):
                files.remove('.git')
            elif '.git' in dirs or '.git' in files or ('HEAD' in files and 'objects' in dirs
                                                       and ('refs' in dirs or 'config' in files)):
                return 'nested'
            if not recent:
                recent = any((Path(root) / name).lstat().st_mtime > cutoff for name in dirs + files)
    except (OSError, ValueError):
        return 'nested'
    return 'recent' if recent else None


def _worktree_records(repo):
    output = _worktree_git(repo, 'worktree', 'list', '--porcelain', '-z')
    for record in output.split('\0\0'):
        fields = record.split('\0')
        if fields[0].startswith('worktree '):
            path = Path(fields[0][9:])
            branch = next((field[18:] for field in fields if field.startswith('branch refs/heads/')), None)
            yield path, branch, fields


def _registered_parents(records):
    parents = set()
    for path, _, _ in records:
        parents.update(path.parents)
        try:
            parents.update(path.resolve().parents)
        except (OSError, RuntimeError):
            continue
    return parents


def _keep_reason(path, branch, fields, *, main, cwd, parents, hours, pr_state):
    if main or any(field == 'locked' or field.startswith(('locked ', 'prunable')) for field in fields):
        return 'protected'
    try:
        path.as_posix().encode('utf-8')
        if branch is not None:
            branch.encode('utf-8')
        resolved = path.resolve(strict=True)
        if resolved == cwd or resolved in cwd.parents:
            return 'protected'
        if resolved in parents or path in parents:
            return 'nested'
        gitdir = _checkout_gitdir(path)
        if any(entry.name in _OPERATION_MARKERS for entry in gitdir.iterdir()):
            return 'in-progress'
        if reason := _index_reason(path):
            return reason
        if _worktree_git(path, 'status', '--porcelain', '--untracked-files=normal'):
            return 'dirty'
        if reason := _tree_reason(path, gitdir, hours):
            return reason
        if _worktree_git(path, 'rev-list', '--max-count=1', '--single-worktree', '--glob=refs/worktree/*', '--not', '--remotes'):
            return 'unpushed'
        head = _worktree_git(path, 'rev-parse', 'HEAD')
        reachable = bool(_worktree_git(path, 'branch', '-r', '--contains', head))
    except (OSError, RuntimeError, subprocess.SubprocessError, ValueError):
        return 'unreadable'
    if branch is None:
        return None if reachable else 'unpushed'
    evidence = pr_state(branch) if pr_state else None
    if isinstance(evidence, dict):
        if evidence.get('state') == 'open':
            return 'open-pr'
        if evidence.get('state') in ('merged', 'closed'):
            return None if evidence.get('head') == head else 'unpushed'
    return 'unknown-pr' if reachable or evidence is not None else 'unpushed'


def inspect_worktrees(repo, *, min_idle_hours=24, pr_state=None, branch_filter=None, path_filter=None):
    records = list(_worktree_records(repo))
    parents = _registered_parents(records)
    names = Counter(path.name for path, _, _ in records)
    cwd = Path.cwd().resolve()
    results = []
    for index, (path, branch, fields) in enumerate(records):
        if (branch_filter is not None and branch != branch_filter
                or path_filter is not None and path != path_filter):
            continue
        identifier = quote_from_bytes(os.fsencode(path.name), safe='-._~')
        if names[path.name] > 1:
            identifier += '~' + hashlib.sha256(os.fsencode(path)).hexdigest()[:12]
        reason = _keep_reason(path, branch, fields, main=index == 0, cwd=cwd, parents=parents,
                              hours=min_idle_hours, pr_state=pr_state)
        results.append(Verdict(path, branch, reason, identifier))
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
    effective = {key: override.get(key, value) for key, value in local.items()}
    if local['retire'] == 'off':
        effective['retire'] = 'off'
    return effective


def _worktree_summary_location(repo, assets_path):
    common_dir = _worktree_git(repo or '.', 'rev-parse', '--path-format=absolute', '--git-common-dir')
    identity = hashlib.sha256(os.fsencode(Path(common_dir).resolve())).hexdigest()
    return Path(assets_path).expanduser().resolve().parent / f'.worktrees-{identity}.json', identity


def _worktree_path_key(path):
    return hashlib.sha256(os.fsencode(path)).hexdigest()[:16]


def _save_worktree_summary(core, repo, assets_path, hours, remaining):
    try:
        path, identity = _worktree_summary_location(repo, assets_path)
        eligible = sorted(_worktree_path_key(checkout.resolve()) for checkout in remaining)
        data = {'repo': identity, 'at': time.time(), 'min_idle_hours': hours,
                'count': len(eligible), 'eligible': eligible}
        payload = json.dumps(data, separators=(',', ':')) + '\n'
        if len(payload) <= _SUMMARY_MAX_BYTES:
            path.parent.mkdir(parents=True, exist_ok=True)
            core._atomic_text(path, payload, mode=0o600, transient=True)
    except (OSError, RuntimeError, subprocess.SubprocessError, ValueError):
        pass


def _safe_summary_file(info):
    return (stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size <= _SUMMARY_MAX_BYTES
            and info.st_uid == os.getuid() and not info.st_mode & 0o077)


def _read_worktree_summary(path):
    if not _safe_summary_file(path.lstat()):
        return None
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as cache:
        if not _safe_summary_file(os.fstat(cache.fileno())):
            return None
        payload = cache.read(_SUMMARY_MAX_BYTES + 1)
        return json.loads(payload) if len(payload) <= _SUMMARY_MAX_BYTES else None


def _summary_advice(data, identity, cfg):
    if not isinstance(data, dict) or data.get('repo') != identity:
        return None
    count = data.get('count')
    if type(count) is not int or count <= 0:
        return None
    eligible = data.get('eligible')
    if not isinstance(eligible, list) or len(eligible) != count:
        return _REFRESH_SUMMARY
    eligible = set(eligible)
    cwd = Path.cwd().resolve()
    if any(_worktree_path_key(folder) in eligible for folder in (cwd, *cwd.parents)):
        count -= 1
    if count == 0:
        return None
    if data['min_idle_hours'] != cfg['min_idle_hours'] or not 0 <= time.time() - data['at'] < _SUMMARY_TTL_SECONDS:
        return _REFRESH_SUMMARY
    if count > cfg['advise_over']:
        return f'{count} worktrees can be retired; from the repository checkout run orch.py worktrees --retire'
    return None


def worktree_advisory(core, repo, assets, policy, assets_path=None):
    try:
        cfg = options(core, assets, policy)
        if cfg['retire'] == 'off':
            return None
        path, identity = _worktree_summary_location(repo, assets_path or core.def_assets())
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    try:
        return _summary_advice(_read_worktree_summary(path), identity, cfg)
    except FileNotFoundError:
        return _REFRESH_SUMMARY if repo else None
    except (OSError, KeyError, RuntimeError, TypeError, ValueError):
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
    assets_path = core._opt_str(a, 'assets') or core.def_assets()
    assets = core._assets_at(assets_path)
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
    if a.retire and cfg['retire'] == 'off':
        setting = ('preferences.worktrees.retire' if core._preference(assets, 'worktrees.retire', 'advise') == 'off'
                   else 'the Worktrees.retire override')
        core._action(f'retirement disabled; set {setting} to advise to enable it')
        return 0
    try:
        adapter = (lambda branch: _github(repo, branch)) if a.adapter == 'github' else None
        entries = inspect_worktrees(repo, min_idle_hours=cfg['min_idle_hours'], pr_state=adapter, branch_filter=a.branch)
        remaining = {item.path for item in entries if item.branch is None and item.reason is None}
        failed = False
        for item in entries:
            name = item.identifier
            if item.reason:
                print(f'keep {name} {item.reason}')
            elif not a.retire:
                print(f'retire {name}')
            else:
                current = inspect_worktrees(repo, min_idle_hours=cfg['min_idle_hours'], pr_state=adapter, branch_filter=item.branch, path_filter=item.path)
                checked = next((entry for entry in current if entry.path == item.path), None)
                if checked is None or checked.reason is not None or checked.branch != item.branch:
                    reason = (checked.reason if checked else None) or 'unreadable'
                    print(f'keep {name} {reason}')
                    continue
                try:
                    _worktree_git(repo, 'worktree', 'remove', str(item.path))
                    remaining.discard(item.path)
                    print(f'retire {name}')
                except subprocess.SubprocessError:
                    print(f'keep {name} remove-failed')
                    failed = True
        if a.branch is None:
            _save_worktree_summary(core, repo, assets_path, cfg['min_idle_hours'], remaining)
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
        branch.encode('utf-8')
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
        return f'; retired {removed} worktree(s); from another checkout of the repository run {command} to retry kept worktrees'
    except (OSError, subprocess.SubprocessError, ValueError, TypeError):
        return '; inspect worktrees with orch.py worktrees'
