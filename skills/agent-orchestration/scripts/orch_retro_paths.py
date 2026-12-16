"""Path parsing and classification for retro dispatch and landing."""

import os
import re
import shlex
from pathlib import Path, PurePosixPath


def _retro_uncomment(line, in_comment):
    if not in_comment and "<!--" not in line:
        return line, False
    tokens = list(re.finditer(r"`+|<!--|-->", line))
    closing_ticks = {}
    for token in reversed(tokens):
        if token[0].startswith("`"):
            closing_ticks.setdefault(len(token[0]), []).append(token.start())
    parts, start, code_end = [], 0, -1
    for token in tokens:
        position = token.start()
        if token[0].startswith("`"):
            closes = closing_ticks[len(token[0])]
            closes.pop()
            if not in_comment and position > code_end and closes:
                code_end = closes[-1]
        elif in_comment and token[0] == "-->":
            in_comment, start = False, token.end()
        elif not in_comment and position > code_end and token[0] == "<!--":
            parts.append(line[start:position])
            in_comment = True
    if not in_comment:
        parts.append(line[start:])
    content = "".join(parts)
    if in_comment and (content.strip() or len(content.expandtabs(4)) > 3):
        raise ValueError("multiline comment after inline content")
    return content, in_comment


def _retro_issue_path(value):
    if value.startswith("`"):
        path, closing, suffix = value[1:].partition("`")
        explanation = suffix.lstrip(" ")
        if path and closing and (not suffix or (
                suffix.startswith(" ") and explanation[:2] in ("— ", "– ", "- ") and "`" not in explanation)):
            return path
        raise ValueError("ambiguous code span in Files")
    wrapped = any(value.startswith(left) and value.endswith(right)
                  for left, right in (("_", "_"), ('"', '"'), ("'", "'"), ("(", ")")))
    if not wrapped and re.fullmatch(r"[^\s`*\[\]<>|]+", value):
        return value
    raise ValueError("ambiguous path in Files")


def _retro_issue_paths(issue_body):
    level = fence = None
    seen_files = in_comment = False
    paths = []
    body = Path(issue_body).read_text(encoding="utf-8-sig")
    for line in body.splitlines():
        if fence:
            closing = re.fullmatch(r" {0,3}(`{3,}|~{3,})[ \t]*", line)
            if closing and closing[1][0] == fence[0] and len(closing[1]) >= len(fence):
                fence = None
            continue
        if not in_comment and (opening := re.match(r" {0,3}(`{3,})(?!`)[^`]*$| {0,3}(~{3,})", line)):
            if level is not None:
                raise ValueError("code fence in Files")
            fence = opening[1] or opening[2]
            continue
        line, in_comment = _retro_uncomment(line, in_comment)
        heading = re.match(r" {0,3}(#{1,6})[ \t]+", line)
        if heading:
            depth = len(heading[1])
            title = line[heading.end():].rstrip().rstrip("#").rstrip()
            if title.casefold() == "files":
                if seen_files:
                    raise ValueError("multiple Files sections")
                seen_files, level = True, depth
                continue
            if level is not None and depth <= level:
                level = None
        if level is None or not line.strip():
            continue
        item = re.fullmatch(r" {0,3}(?:[-*+]|\d+[.)])[ \t]+(.+)", line)
        if not item:
            raise ValueError("ambiguous path in Files")
        path = _retro_issue_path(item[1].strip())
        if "," in path or ";" in path or path.endswith("."):
            raise ValueError("punctuated path in Files")
        paths.append(path)
    if in_comment:
        raise ValueError("unclosed comment in issue body")
    return paths


def _retro_dispatch_command(core, a, *args, preserve=()):
    return core._orch_command(a, "retro-check", "--repo", a.repo, "--dispatch", a.dispatch, *args,
                              preserve=("repo_dir", "assets", "ledger", *preserve, "owner_approved"))


def _retro_dispatch_retry(core, a, *, needs_owner, preserve_now=False):
    paths = ("--paths", *a.paths) if a.paths is not None else ()
    deleted = tuple(part for path in a.deleted_path for part in ("--deleted-path", path))
    added = tuple(part for path in a.new_path for part in ("--new-path", path))
    closed = tuple(part for issue in core._opt_list(a, "closed_issue") for part in ("--closed-issue", issue))
    full = ("--full",) if preserve_now and a.full else ()
    command = _retro_dispatch_command(core, a, *paths, *deleted, *added, *closed, *full,
                                      preserve=("issue_body", "base", "diff_base", "plans_dir", "claim",
                                                "idempotency_key", *(("now",) if preserve_now else ())))
    return (f"only after the owner authorizes dispatch, rerun {command} --owner-approved <evidence>"
            if needs_owner else f"rerun {command}")


def _retro_risk_paths(core, policy):
    return core._sibling_module("orch_risk_paths").risk_path_matcher(core, policy)


def _retro_classify_paths(core, policy, assets, paths, subtrees):
    rules = policy["Retro lanes"]
    default = rules.get("default")
    if default is None:
        default = core._preference(assets, "retro.default_lane", core.RETRO_DEFAULT_LANE)
        if "retro" in core._invalid_preference_namespaces(assets):
            default = None
    if default not in core.RETRO_LANES:
        raise ValueError("invalid preferences.retro.default_lane in assets")

    rank = core.RETRO_LANES.index
    globs_by_lane = [(glob.removeprefix("./"), lane) for glob, lane in rules.items() if glob != "default"]
    patterns = [(glob, core._glob_re(glob), lane) for glob, lane in globs_by_lane]
    subtree_patterns = [pattern for glob, pattern, _ in patterns
                        if glob.endswith(("/", "**")) or not re.search(r"[*?[]", glob)]
    risk = _retro_risk_paths(core, policy)
    overlaps = core._sibling_module("orch_risk_paths").gitlink_is_high_risk
    lanes = []
    for path in paths:
        matches = [lane for _, pattern, lane in patterns if pattern.fullmatch(path)]
        high_risk = risk and risk(path, path in subtrees)
        if path in subtrees:
            matches.extend(lane for glob, _, lane in patterns if overlaps(core, path, (glob,), ()))
            if not any(pattern.fullmatch(path + "/") for pattern in subtree_patterns):
                matches.append(default)
        lane = max(matches, key=rank, default=default)
        lanes.append(max((lane, "reviewed-pr"), key=rank) if high_risk else lane)
    return max(lanes, key=rank, default=default)


def _retro_index_entries(core, root, directories):
    if not directories:
        return set()
    try:
        rc, tracked = core._git(root, "--literal-pathspecs", "ls-files", "--stage", "-z", "--", *sorted(directories))
    except UnicodeDecodeError:
        return directories
    return directories if rc else directories & {row.partition("\t")[2] for row in tracked.split("\0")}


def _retro_diff_paths(core, root, ref):
    rc, base = core._git(root, "--no-replace-objects", "rev-parse", "--verify", "--end-of-options", ref + "^{commit}")
    base = base.strip()
    fork = core._landing_preflight._landing_merge_base(core, root, base, "HEAD") if not rc else None
    if not fork:
        raise ValueError("cannot resolve the diff base")
    return _retro_landing_paths(core, root, fork, "HEAD")


def _retro_worktree_paths(core, root):
    rc, status = core._git(root, "--no-optional-locks", "-c", "status.renames=false", "status", "--porcelain=v1",
                           "-z", "--untracked-files=all", "--ignore-submodules=none")
    if rc:
        raise ValueError("cannot read working-tree status")
    return [entry[3:] for entry in status.split("\0") if entry]


def _retro_existing_paths(core, a, root, paths, diff_paths, worktree_paths, retry):
    declared = {PurePosixPath(p.replace("\\", "/")).as_posix() for p in [*a.deleted_path, *a.new_path]}
    for path in paths:
        exists_at_base = a.base and core._git(root, "cat-file", "-e", f"{a.base}:{path}")[0] == 0
        if not (os.path.lexists(root / path) or path in declared or path in diff_paths
                or path in worktree_paths or exists_at_base):
            quoted = shlex.quote(path)
            core._action(f"fix or remove {quoted}, then rerun {retry}; for new add --new-path {quoted}; "
                         f"for deleted add --deleted-path {quoted} or --base <ref>; "
                         "for committed changes use --diff-base <ref>")
            return False
    return True


def _retro_lane(core, a, policy, assets):
    paths = a.paths
    root = Path(core._default_repo_dir(a.repo_dir))
    command = _retro_dispatch_command(core, a)
    retry = _retro_dispatch_retry(core, a, needs_owner=False, preserve_now=True).removeprefix("rerun ")
    git_rc, git_root = core._git(root, "rev-parse", "--show-toplevel")
    checkout = git_rc == 0 and Path(git_root.strip()).resolve() == root.resolve()
    diff_paths, diff_subtrees, worktree_paths = [], set(), []
    if a.diff_base and a.issue_body:
        print("warning: --issue-body is ignored when --diff-base is given; check the finding's paths by hand")
    if not checkout:
        print("warning: --repo-dir is not a git checkout; check --paths by hand against the intended changes")
        if a.diff_base and paths is None:
            core._action(f"identify paths and rerun {command} --paths <path...>")
            return None
    elif a.diff_base:
        try:
            diff_paths, diff_subtrees = _retro_diff_paths(core, root, a.diff_base)
            worktree_paths = _retro_worktree_paths(core, root)
        except (ValueError, UnicodeError):
            core._action(f"fix --diff-base, fetch its history and restore working-tree access, then rerun {retry}")
            return None
        if worktree_paths:
            print("warning: uncommitted paths: " + ", ".join(worktree_paths) + "; check and include them")
        if not diff_paths:
            core._action(f"commit the change or remove --diff-base and rerun {command} --paths <path...>")
            return None
        if paths is None:
            paths = diff_paths
        else:
            missing = sorted(set(diff_paths) - {PurePosixPath(p.replace("\\", "/")).as_posix() for p in paths})
            if missing:
                print("warning: diff paths missing from --paths: " + ", ".join(missing) + "; check --paths by hand")
            paths = [*paths, *diff_paths]
        paths = [*paths, *worktree_paths]
    if paths is None:
        try:
            paths = _retro_issue_paths(a.issue_body) if a.issue_body else []
        except (OSError, UnicodeError):
            print("error: cannot read the Markdown issue body")
            retry = _retro_dispatch_command(core, a, preserve=("issue_body",))
            core._action(f"restore the Markdown file and rerun {retry}")
            return None
        except ValueError:
            print("error: ambiguous Files section in the Markdown issue body")
            core._action(f"identify the finding's paths and rerun {command} --paths <path...>, or rerun {command} --diff-base <ref>")
            return None
        if not paths and not (a.new_path or a.deleted_path) and (policy["Retro lanes"].keys() - {"default"} or _retro_risk_paths(core, policy)):
            core._action(f"identify the finding's paths and rerun {command} --paths <path...> (empty for a pathless finding), or rerun {command} --diff-base <ref>")
            return None
    raw_paths = [path.replace("\\", "/") for path in [*paths, *a.new_path, *a.deleted_path]]
    paths = list(dict.fromkeys(PurePosixPath(path).as_posix() for path in raw_paths))
    if any("*" in path or "?" in path for path in paths):
        print("error: dispatch paths must be literal")
        core._action(f"rerun {command} --paths <literal-repo-relative-path...>, or rerun {command} --diff-base <ref>")
        return None
    if any(path == "." or not path.isprintable() or path.startswith(("/", "~")) or ":" in path
           or ".." in path.split("/") for path in paths):
        print("error: dispatch paths must be repository-relative")
        core._action(f"rerun {command} --paths <repo-relative-path...>, or rerun {command} --diff-base <ref>")
        return None
    if checkout and not _retro_existing_paths(core, a, root, paths, diff_paths, worktree_paths, retry):
        return None
    directories = {path for path in paths if (root / path).is_dir() and not (root / path).is_symlink()}
    real_directories = {path for path in directories
                        if not any((root / parent).is_symlink() for parent in PurePosixPath(path).parents if parent.parts)}
    declared = {PurePosixPath(raw).as_posix() for raw in raw_paths if raw.endswith(("/", "/."))}
    subtrees = directories | declared | diff_subtrees
    entries = (subtrees - real_directories) | _retro_index_entries(core, root, real_directories)
    try:
        lane = _retro_classify_paths(core, policy, assets, paths, subtrees)
        if entries:
            entry_lane = _retro_classify_paths(core, policy, assets, entries, set())
            lane = max((lane, entry_lane), key=core.RETRO_LANES.index)
        return lane
    except ValueError as exc:
        print(f"error: {exc}")
        command = core._orch_command(a, "check", preserve=("assets",))
        core._action(f"fix preferences.retro.default_lane and run {command}")
        return None


def _retro_landing_paths(core, root, fork, head):
    rc, output = core._git(root, "--no-replace-objects", "diff", "--raw", "--no-renames",
                           "--no-ext-diff", "--no-textconv", "--ignore-submodules=none", "-z", fork, head, "--")
    parts = output.split("\0")[:-1]
    if rc or len(parts) % 2:
        raise ValueError("restore access to the committed diff and rerun retro-check --landing-lane")
    paths = parts[1::2]
    if any(not path.isprintable() for path in paths):
        raise ValueError("ask the owner to review the diff with non-printable paths")
    subtrees = {path for metadata, path in zip(parts[::2], paths)
                if "160000" in metadata.removeprefix(":").split()[:2]}
    return paths, subtrees


