"""Immutable Git observations. Content equivalence grants no review or landing permission."""

from typing import NamedTuple


class Span(NamedTuple):
    supplied: str | None
    base: str | None
    head: str | None
    tree: str | None
    error: str = ""


class Comparison(NamedTuple):
    same_base: bool
    same_head: bool
    same_tree: bool
    same_patch: bool | None
    replay: bool | None = None
    missing: str = ""
    paired: bool | None = None


def classify_change(facts):
    if facts.missing:
        return "unknown"
    if facts.same_base:
        if facts.same_head or (facts.same_tree and facts.same_patch):
            return "identical"
        if facts.same_tree and facts.same_patch is None:
            return "unknown"
        return "patch-changed"
    if facts.replay is None:
        return "unknown"
    return "base-update-preserving-patch" if facts.replay else "patch-changed"


def commit_tree(core, root, value):
    if not value or (value != "HEAD" and not core.COMMIT_SHA.fullmatch(value.lower())):
        return None, None
    rc, out = core._git(root, "--no-replace-objects", "rev-parse", "--revs-only", "--end-of-options",
                        value + "^{commit}", value + "^{tree}")
    ids = out.split()
    if not rc and len(ids) == 2 and all(core.COMMIT_SHA.fullmatch(oid) for oid in ids) and value.lower() in ("head", ids[0]):
        return tuple(ids)
    return None, None


def common_base(core, root, left, right):
    if not left or not right:
        return None, "missing endpoint"
    try:
        rc, out = core._git(root, "--no-replace-objects", "merge-base", "--all", left, right)
    except Exception as exc:
        return None, f"unreadable merge base ({type(exc).__name__})"
    if not rc and core.COMMIT_SHA.fullmatch(out.strip()):
        return out.strip(), ""
    return None, "multiple merge bases" if not rc and len(out.splitlines()) > 1 else "unavailable merge base"


def _previous(core, root, prior, current):
    raw, head = prior.get("base"), prior.get("head")
    if not all(isinstance(value, str) and core.COMMIT_SHA.fullmatch(value) for value in (raw, head)):
        return Span(None, None, None, None, "missing previous range")
    if head == current.head:
        tree = current.tree
        if raw in (current.supplied, current.base):
            return current
    else:
        head, tree = commit_tree(core, root, head)
    if not tree:
        return Span(raw, None, head, None, f"missing previous commit or tree {prior['head']}")
    base, error = common_base(core, root, raw, head)
    return Span(raw, base, head, tree, f"{error} for {raw}..{head}" if error else "")


def _index_replay(root, old, new):
    """Replay with an explicit ancestor on Git without the required merge-tree options."""
    import os
    import subprocess
    import tempfile

    with tempfile.TemporaryDirectory() as directory:
        # merge-recursive can also write AUTO_MERGE. Isolate its refs as well as the index.
        objects = subprocess.check_output(["git", "rev-parse", "--git-path", "objects"], cwd=root, timeout=60)
        env = dict(os.environ, GIT_INDEX_FILE=os.path.join(directory, ".git", "index"), GIT_WORK_TREE=directory,
                   GIT_DIR=os.path.join(directory, ".git"), GIT_OBJECT_DIRECTORY=os.path.join(
                       os.path.abspath(root), os.fsdecode(objects.rstrip(b"\n"))))
        env.pop("GIT_COMMON_DIR", None)

        def git(*args):
            return subprocess.run(["git", "--no-replace-objects", *args], cwd=directory, env=env,
                                  capture_output=True, timeout=60)

        fmt = ("--object-format=sha256",) if len(old.base) == 64 else ()
        if git("init", "--quiet", "--template=", *fmt).returncode:
            return None
        if git("read-tree", "-i", "-m", "--aggressive", old.base, new.base, old.head).returncode:
            return None
        pending = git("ls-files", "--unmerged")
        if pending.returncode:
            return None
        if pending.stdout:
            # A file touched by both sides may still merge cleanly. Keep all writes in the temporary worktree.
            if git("read-tree", "--reset", "-u", new.base).returncode:
                return None
            merge = git("merge-recursive", old.base, "--", new.base, old.head)
            if merge.returncode:
                return False if merge.returncode == 1 and git("ls-files", "--unmerged").stdout else None
        result = git("write-tree")
        return None if result.returncode else result.stdout.strip() == new.tree.encode("ascii")


def _replay(core, root, old, new):
    rc, _ = core._git(root, "--no-replace-objects", "merge-base", "--is-ancestor", old.base, new.base)
    if rc:
        return False if rc == 1 else None
    implicit, _ = common_base(core, root, new.base, old.head)
    options = () if implicit == old.base else ("--merge-base=" + old.base,)
    rc, out = core._git(root, "--no-replace-objects", "merge-tree", "--write-tree", *options, new.base, old.head)
    if rc == 129:
        return _index_replay(root, old, new)
    if rc == 1 and out and core.COMMIT_SHA.fullmatch(out.splitlines()[0]):
        return False
    if rc or not core.COMMIT_SHA.fullmatch(out.strip()):
        return None
    return out.strip() == new.tree


def compare_versions(core, root, prior, current, patch):
    """Gather only on recording. An unreadable predecessor cannot invalidate a current report."""
    same_patch = prior["patch_id"] == patch if prior.get("patch_id") and patch else None
    try:
        old = _previous(core, root, prior, current)
        facts = Comparison(old.base == current.base, old.head == current.head, old.tree == current.tree,
                           same_patch, missing=old.error or current.error)
        if facts.missing or facts.same_base:
            return facts
        replay = _replay(core, root, old, current)
        return facts._replace(replay=replay, missing="cannot replay " + old.head if replay is None else "")
    except Exception as exc:
        return Comparison(False, False, False, same_patch, missing=f"unreadable prior range ({type(exc).__name__})")
