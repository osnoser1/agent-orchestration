"""Classify committed path changes for land-check."""

import re


AUTO_ACTIVATING_CLASS = "auto-activating"
_WORKFLOWS = ".github/workflows/"
_AUTO_ACTIVATING_ROOTED = (
    _WORKFLOWS, ".gitlab-ci.yml",
    ".githooks/", ".hooks/", ".husky/", "hooks/", ".pre-commit-config.yaml",
    "release/", "scripts/release/", "scripts/release.*", "scripts/release-*",
    "bin/manifest.json",
)
_AUTO_ACTIVATING_UNROOTED = (
    "**/repo_release.py", "**/land-check.*", "**/review-round.*",
    "**/orch_landing*.py", "**/orch_review*.py",
    "**/merge-queue-review.*", "**/retro-land-policy.*", "**/retro-strong-review.*",
)
_DOC_OR_TEST_DIRS = frozenset({
    "doc", "docs", "documentation", "test", "tests", "__tests__", "spec", "specs", "fixtures", "__fixtures__",
})
_DOC_EXT = re.compile(r"\.(?:md|mdx|markdown|rst|adoc|asciidoc)$")
_DOC_OR_TEST_FILE = re.compile(
    r"^(?:readme|changelog|contributing)(?:\..*)?$|^(?:test_|test-)|(?:_test|_spec|\.test|\.spec)(?:\.|$)"
)


def _auto_activating_path(core, path, gitlink, rooted, unrooted):
    if path.startswith(_WORKFLOWS):
        return True
    if gitlink:
        return core._landing_check._gitlink_is_high_risk(core, path, _AUTO_ACTIVATING_ROOTED, ())
    *dirs, filename = path.lower().split("/")
    if _DOC_EXT.search(filename):
        return False
    if any(pattern.fullmatch(path) for pattern in rooted):
        return True
    return (not _DOC_OR_TEST_DIRS.intersection(dirs) and not _DOC_OR_TEST_FILE.search(filename)
            and any(pattern.fullmatch(path) for pattern in unrooted))


def _landing_high_risk(core, a, root, policy):
    if a.risk == "high":
        return True
    rules = policy.get("High risk", [])
    globs = [rule["value"] for rule in rules if rule["kind"] == "glob"]
    sources = {rule["value"] for rule in rules if rule["kind"] == "source"}
    auto_activating = any(rule == {"kind": "class", "value": AUTO_ACTIVATING_CLASS} for rule in rules)
    if not (globs or sources or auto_activating):
        return False
    base = core._review_commit(root, core._opt_str(a, "base"))
    head = core._review_commit(root, core._opt_str(a, "head") or "HEAD")
    if not base or not head:
        message = "pass the current --base and --head to classify changed paths"
        if auto_activating:
            command = core._land_check_command(a, "--base", base or "BASE_SHA", "--head", head or "HEAD_SHA",
                                               omit=("base", "head"))
            message += f": {command}"
        raise ValueError(message)
    try:
        rc, changed = core._git(root, "--no-replace-objects", "diff", "--raw", "--no-renames",
                           "--no-ext-diff", "--no-textconv", "--ignore-submodules=none", "-z", base, head, "--")
    except UnicodeDecodeError:
        raise ValueError("review the committed diff with a path that is not valid UTF-8") from None
    if rc:
        raise ValueError("restore access to the committed diff and rerun land-check")
    patterns = [core._glob_re(glob) for glob in globs]
    parts = changed.split("\0")[:-1]
    if len(parts) % 2:
        raise ValueError("restore access to the committed diff and rerun land-check")
    if auto_activating:
        rooted = [core._glob_re(glob) for glob in _AUTO_ACTIVATING_ROOTED]
        unrooted = [core._glob_re(glob) for glob in _AUTO_ACTIVATING_UNROOTED]
    for metadata, path in zip(parts[::2], parts[1::2]):
        if path in sources or any(pattern.fullmatch(path) for pattern in patterns):
            return True
        gitlink = "160000" in metadata.removeprefix(":").split()[:2]
        if gitlink and core._landing_check._gitlink_is_high_risk(core, path, globs, sources):
            return True
        if auto_activating and _auto_activating_path(core, path, gitlink, rooted, unrooted):
            return True
    return False
