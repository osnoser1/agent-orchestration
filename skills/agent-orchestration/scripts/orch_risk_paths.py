"""High risk path rules, shared by review-time promotion, landing and retro classification.

No command owns these rules. select and review-round treat a diff they cannot classify as high
risk; land-check holds on it.
"""

import re

AUTO_GLOBS = (
    ".github/workflows/**", ".gitea/workflows/**", ".forgejo/workflows/**", ".gitlab-ci.yml",
    ".circleci/config.yml", "azure-pipelines.yml", "bitbucket-pipelines.yml", ".buildkite/**",
    ".travis.yml", "Jenkinsfile", ".claude/settings*.json", ".claude/hooks/**", ".codex/**", ".pi/**",
    ".cursor/hooks.json", ".gemini/settings.json", ".husky/**", ".githooks/**", ".pre-commit-config.yaml",
    "lefthook*.yml", "lefthook*.yaml", ".lefthook*.yml", ".lefthook*.yaml",
)


class UnclassifiedDiff(ValueError):
    """Git cannot list the committed diff's paths, so High risk rules cannot classify it."""


class UndecodablePath(UnclassifiedDiff):
    """A changed path is not valid UTF-8."""


def auto_path(path):
    if re.search(r"(?:^|/)(?:docs?|tests?|__tests__|fixtures)(?:/|$)|\.(?:md|rst|txt)$", path, re.I):
        return False
    if path.startswith((".codex/", ".pi/")) and "/hooks/" not in path:
        return not re.search(r"(?:^|/)(?:test_|[^/]+[.-](?:spec|test)\.)", path, re.I)
    return True


def risk_path_matcher(core, policy):
    """Compile explicit rules and opt-in classes once for review, landing or retro classification."""
    rules = policy.get("High risk", [])
    globs = [rule["value"].removeprefix("./") for rule in rules if rule["kind"] == "glob"]
    sources = {rule["value"].removeprefix("./") for rule in rules if rule["kind"] == "source"}
    auto = AUTO_GLOBS if core._sibling_module("orch_review_policy").auto_activating(policy) else ()
    if not (globs or sources or auto):
        return None
    patterns = [core._glob_re(glob) for glob in globs]
    automatic = [core._glob_re(glob) for glob in auto]

    def matches(path, subtree=False):
        if path in sources or any(pattern.fullmatch(path) for pattern in patterns):
            return True
        active = automatic and auto_path(path)
        if active and any(pattern.fullmatch(path) for pattern in automatic):
            return True
        return subtree and gitlink_is_high_risk(core, path, [*globs, *auto] if active else globs, sources)

    return matches


def diff_matches(core, root, matches, base, head):
    """Return whether a path changed from base to head matches; raise UnclassifiedDiff when Git cannot list them."""
    try:
        rc, changed = core._git(root, "--no-replace-objects", "diff", "--raw", "--no-renames",
                                "--no-ext-diff", "--no-textconv", "--ignore-submodules=none", "-z", base, head, "--")
    except UnicodeDecodeError:
        raise UndecodablePath("a changed path is not valid UTF-8") from None
    if rc:
        raise UnclassifiedDiff("git cannot read the committed diff")
    parts = changed.split("\0")[:-1]
    if len(parts) % 2:
        raise UnclassifiedDiff("git returned an incomplete diff")
    return any(matches(path, "160000" in metadata.removeprefix(":").split()[:2])
               for metadata, path in zip(parts[::2], parts[1::2]))


def gitlink_is_high_risk(core, path, globs, sources):
    # A gitlink records a whole subtree. Match when the glob can reach the subtree or any ancestor of a match.
    if any(source.startswith(path + "/") for source in sources):
        return True
    for glob in globs:
        if core._glob_re(glob).fullmatch(path + "/"):
            return True
        parts = glob.split("/")
        if any(core._glob_re("/".join(parts[:index]), subtree=False).fullmatch(path)
               for index in range(1, len(parts))):
            return True
        prefix, cross_dirs, _ = glob.partition("**")
        if cross_dirs and core._glob_re(prefix + "**").fullmatch(path + "/"):
            return True
    return False
