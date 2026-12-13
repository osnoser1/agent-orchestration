"""Classify committed path changes for land-check."""

import re


_AUTO_ACTIVATING = (
    ".github/workflows/", ".gitlab-ci.yml",
    ".githooks/", ".hooks/", ".husky/", "hooks/", ".pre-commit-config.yaml",
    "release/", "scripts/release/", "scripts/release.*", "scripts/release-*", "**/repo_release.py",
    "**/land-check.*", "**/review-round.*", "**/orch_landing*.py", "**/orch_review*.py",
    "**/merge-queue-review.*", "**/retro-land-policy.*", "**/retro-strong-review.*",
    "bin/manifest.json",
)

_DOC_OR_TEST_DIRS = frozenset({
    "doc", "docs", "documentation", "test", "tests", "__tests__", "spec", "specs", "fixtures", "__fixtures__",
})
_DOC_OR_TEST_FILE = re.compile(
    r"(?:readme|changelog|contributing)(?:\..*)?$|\.(?:md|mdx|markdown|rst|adoc|asciidoc)$"
    r"|^(?:test_|test-)|(?:_test|_spec|\.test|\.spec)(?:\.|$)"
)


_AUTO_ACTIVATING_ROOTED = tuple(glob for glob in _AUTO_ACTIVATING if not glob.startswith("**/"))


def _auto_activating_path(core, path, gitlink, patterns):
    parts = path.lower().split("/")
    if _DOC_OR_TEST_DIRS.intersection(parts if gitlink else parts[:-1]) or _DOC_OR_TEST_FILE.search(parts[-1]):
        return False
    return any(pattern.fullmatch(path) for pattern in patterns) or (
        gitlink and core._landing_check._gitlink_is_high_risk(core, path, _AUTO_ACTIVATING_ROOTED, ())
    )


def _landing_high_risk(core, a, root, policy):
    if a.risk == "high":
        return True
    rules = policy.get("High risk", [])
    globs = [rule["value"] for rule in rules if rule["kind"] == "glob"]
    sources = {rule["value"] for rule in rules if rule["kind"] == "source"}
    auto_activating = any(rule == {"kind": "class", "value": "auto-activating"} for rule in rules)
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
    auto_patterns = [core._glob_re(glob) for glob in _AUTO_ACTIVATING] if auto_activating else ()
    for metadata, path in zip(parts[::2], parts[1::2]):
        if path in sources or any(pattern.fullmatch(path) for pattern in patterns):
            return True
        gitlink = "160000" in metadata.removeprefix(":").split()[:2]
        if gitlink and core._landing_check._gitlink_is_high_risk(core, path, globs, sources):
            return True
        if auto_patterns and _auto_activating_path(core, path, gitlink, auto_patterns):
            return True
    return False
