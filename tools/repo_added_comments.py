"""Advisory comparison of Python comment tokens against a Git merge base."""

from collections import Counter
import io
import json
from pathlib import Path
import re
import tokenize

from .repo_versions import git_output

FRAGMENTS = 'tools/added-comments'
DIRECTIVE = re.compile(
    r'^(?:#!|#\s*(?:noqa\b|type\s*:|pyright\s*:|mypy\s*:|ruff\s*:|'
    r'pylint\s*:|flake8\s*:|pragma\s*:|coverage\s*:|nosec\b|run-identity-exempt\s*:|'
    r'SPDX-License-Identifier\s*:|copyright\b|license\b|coding\s*[:=]))', re.I)


def comments(source):
    tokens = list(tokenize.generate_tokens(io.StringIO(source).readline))
    header = []
    for token in tokens:
        if token.type == tokenize.COMMENT:
            header.append(token)
        elif token.type not in (tokenize.NL, tokenize.NEWLINE, tokenize.ENCODING):
            break
    groups = []
    for token in header:
        if not groups or token.start[0] != groups[-1][-1].end[0] + 1:
            groups.append([])
        groups[-1].append(token)
    marker = re.compile(r"^#\s*(?:copyright\b|SPDX-License-Identifier\s*:|licen[cs]e\b)", re.I)
    header_ids = {token.start for group in groups if any(marker.match(item.string) for item in group)
                  for token in group}
    return [' '.join(token.string.split()) for token in tokens
            if token.type == tokenize.COMMENT and token.start not in header_ids
            and not DIRECTIVE.match(token.string)]


def added_comments(base, head):
    old = Counter(comments(base))
    result = []
    for comment in comments(head):
        if old[comment]:
            old[comment] -= 1
        else:
            result.append(comment)
    return result


def authorized(root, path):
    fragment = Path(root, FRAGMENTS, path + '.json')
    try:
        value = json.loads(fragment.read_text(encoding='utf-8'))
        return (isinstance(value, dict) and value.get('path') == path
                and isinstance(value.get('request'), str) and bool(value['request'].strip()))
    except (OSError, ValueError):
        return False


def check_added_comments(root, report, base, run):
    errors = (OSError, UnicodeError, ValueError, tokenize.TokenError, IndentationError, SyntaxError)
    try:
        merge_base = git_output(root, run, 'merge-base', base, 'HEAD').strip()
        rows = iter(git_output(root, run, 'diff', '--name-status', '--find-renames', '-z', merge_base).split('\0'))
        changed, previous = [], {}
        for status in rows:
            if not status:
                continue
            path = next(rows)
            if status.startswith(('R', 'C')):
                old_path, path = path, next(rows)
                previous[path] = old_path
            changed.append(path)
        changed += git_output(root, run, 'ls-files', '--others', '--exclude-standard', '-z').split('\0')
    except errors as exc:
        report.note(f'added-comments: comparison failed ({exc}); fetch {base}, then rerun '
                    f'python3 tools/repo.py check --base {base}', compact=True)
        return
    for path in sorted(set(changed)):
        target = Path(root, path)
        if not path.endswith('.py') or not target.is_file() or authorized(root, path):
            continue
        try:
            added = _added_in_file(root, run, merge_base, previous.get(path, path), path, target)
        except errors as exc:
            report.note(f'added-comments: {path}: comparison failed ({exc}); fix the file, then rerun '
                        f'python3 tools/repo.py check --base {base}', compact=True)
            continue
        if added:
            report.note(f'added-comments: {path}: {len(added)} new comment(s); remove them or add '
                        f'{FRAGMENTS}/{path}.json with path and request, then rerun '
                        'python3 tools/repo.py check --base ' + base, compact=True)


def _added_in_file(root, run, merge_base, old_path, path, target):
    rc, old = run(['git', 'show', f'{merge_base}:{old_path}'], root)
    if rc:
        rc_tree, tree = run(['git', 'ls-tree', '-z', merge_base, '--', old_path], root)
        if rc_tree or tree:
            raise ValueError(f'cannot read base file {path}')
        old = ''
    with tokenize.open(target) as stream:
        head = stream.read()
    return added_comments(old, head)
