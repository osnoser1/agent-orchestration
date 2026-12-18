"""Golden snapshot parsing and decision diffs."""

import glob
import os
import re
from .repo_common import REPO_ROOT, capped, load_repo_tool, sh


# ---------- golden-diff ----------
GOLDEN_DIR = "tests/fixtures/golden"


def golden_cases(text):
    """{`=== <argv>` header: body}, as tests/test_golden.py `parse` splits a snapshot file."""
    cases, head = {}, None
    for line in (text or "").splitlines(keepends=True):
        if line.startswith("=== "):
            head = line.rstrip("\n")
            cases[head] = ""
        elif head is not None:
            cases[head] += line
    return cases


def golden_decision(body):
    """(rc, decision): the `rc:` value and the last `action:` line without its ` (…)` asides."""
    rc = re.search(r"^rc: (-?\d+)", body, re.M)
    acts = re.findall(r"^action: (.*)$", body, re.M)
    return (rc.group(1) if rc else "?"), (re.sub(r"\s*\([^()]*\)", "", acts[-1]).strip() if acts else "(none)")


def action_parts(action):
    """Keep quoted arguments intact and retain the original spelling for diffs."""
    start = 0
    for token in re.finditer(r"""'(?:[^']*)'|"(?:\\.|[^"\\])*"|\\.|; ?""", action):
        if token[0].startswith(";"):
            yield action[start:token.start()]
            start = token.end()
    yield action[start:]


def decision_change(old, new):
    """`old -> new`; `;`-segments both share at either end print once, around a bracketed `[old -> new]` middle."""
    a, b = list(action_parts(old)), list(action_parts(new))
    p = 0
    while p < min(len(a), len(b)) and a[p] == b[p]:
        p += 1
    q = 0
    while q < min(len(a), len(b)) - p and a[-1 - q] == b[-1 - q]:
        q += 1
    mid = "%s -> %s" % ("; ".join(a[p:len(a) - q]) or "(none)", "; ".join(b[p:len(b) - q]) or "(none)")
    return "; ".join(a[:p] + ["[%s]" % mid if p or q else mid] + (a[len(a) - q:] if q else []))


def golden_snapshots(root, base, run=sh):
    """({group: text} at the working tree, {group: text} at `base`, error or None)."""
    new = {}
    for path in sorted(glob.glob(os.path.join(root, GOLDEN_DIR, "*.txt"))):
        with open(path, encoding="utf-8") as fh:
            new[os.path.basename(path)[:-4]] = fh.read()
    rc, listing = run(["git", "ls-tree", "--name-only", base, GOLDEN_DIR + "/"], root)
    if rc != 0:
        return new, {}, "cannot read %s at %s: %s" % (GOLDEN_DIR, base, listing.strip() or "git failed")
    old = {}
    for rel in listing.split("\n"):
        if rel.endswith(".txt"):
            rc, text = run(["git", "show", "%s:%s" % (base, rel)], root)
            if rc != 0:
                return new, old, "git show %s:%s failed: %s" % (base, rel, text.strip())
            old[rel.rsplit("/", 1)[-1][:-4]] = text
    return new, old, None


def golden_diff_lines(new, old, full=False):
    """(lines, cases touched, groups touched): per group a count line, then its decision changes, most frequent first."""
    lines, total, groups = [], 0, 0
    for group in sorted(set(new) | set(old)):
        a, b = golden_cases(old.get(group)), golden_cases(new.get(group))
        changed = [h for h in b if h in a and a[h] != b[h]]
        added, removed = [h for h in b if h not in a], [h for h in a if h not in b]
        if not (changed or added or removed):
            continue
        groups += 1
        total += len(changed) + len(added) + len(removed)
        lines.append("%s: %d changed case(s), %d added, %d removed" % (group, len(changed), len(added), len(removed)))
        counts, same = {}, 0
        for h in changed:
            (rc0, d0), (rc1, d1) = golden_decision(a[h]), golden_decision(b[h])
            same += (rc0, d0) == (rc1, d1)
            for key in ([decision_change(d0, d1)] if d0 != d1 else []) + (["rc %s -> rc %s" % (rc0, rc1)] if rc0 != rc1 else []):
                counts[key] = counts.get(key, 0) + 1
        ranked = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
        lines += capped([golden_line(group, k, n, full) for k, n in ranked], full)
        if same:
            lines.append("%s: same rc and action, other output changed: %d" % (group, same))
    return lines, total, groups


def golden_line(group, key, n, full, limit=350):
    """`<group>: <decision change>: <n>`, shortened in the middle when compact so it stays within the output contract."""
    line = "%s: %s: %d" % (group, key, n)
    if full or len(line) <= limit:
        return line
    room = limit - len("%s: : %d" % (group, n)) - 1
    return "%s: %s…%s: %d" % (group, key[: room // 2], key[len(key) - (room - room // 2):], n)


def cmd_golden_diff(root, base, run=sh, out=print, full=False):
    new, old, err = golden_snapshots(root, base, run)
    if err:
        out("error: golden-diff: " + err)
        load_repo_tool("repo_retry").emit_golden_diff_retry(out, root, REPO_ROOT, full)
        return 1
    lines, total, groups = golden_diff_lines(new, old, full)
    for line in lines:
        out(line)
    out("ok: %d case(s) changed across %d group(s)" % (total, groups) if total else "ok: no golden changes")
    return 0
