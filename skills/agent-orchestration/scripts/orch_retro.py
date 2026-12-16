"""Retro eligibility, dispatch and filing reservations."""

import os
import re
from datetime import timedelta
from pathlib import Path, PurePosixPath

RETRO_MIN_ROWS = 3  # minimum new friction rows when the configured severity bypass does not apply
RETRO_DAILY_CAP = 3
RETRO_HOLD_DEDUPE_MINUTES = 60
OWNER_APPROVAL_REF_LIMIT = 256
RETRO_START_TIMEOUT = timedelta(hours=6)

RETRO_BYPASS = {"off": 0, "critical": 1, "high": 2, "medium": 3, "low": 4}
RETRO_CAP_EXEMPT = ("off", "critical", "high")
RETRO_CAP_EXEMPT_DEFAULT = "high"
RETRO_DISPATCH_EVENTS = ("dispatch", "dispatch-exempt", "dispatch-hold")


def _retro_state(core, ledger_path, repo, routes=None, *, entries=None):
    routes = routes or {}
    marker, since, friction = None, None, []
    rows_at_start = 0
    cutoff = (-1, None)
    for pos, e in (core._ledger.backend(ledger_path).iter_entries() if entries is None else entries):
        if e.get("event") == "retro" and e.get("repo") == repo:
            if e.get("phase") == "start":
                marker = {**e, "line": pos + 1}
                rows_at_start = len(friction)
            elif (marker or {}).get("claim") == e.get("claim"):
                since = (marker or {}).get("ts") or e.get("ts") or "?"
                cutoff = (pos, core._ts(e))
                retained = set(e.get("deferred") or [])
                friction = ([r for r in friction[:rows_at_start] if r["line"] in retained] + friction[rows_at_start:]) if marker else []
                marker = None
        elif e.get("event") == "friction" and not e.get("signature"):
            component = e.get("component")
            target = routes.get(component) if isinstance(component, str) else None
            matches = target.casefold() == repo.casefold() if target else e.get("repo") == repo
            if matches:
                friction.append({**e, "line": pos + 1})
    return marker, since, friction, cutoff


def _live_retro_start(core, marker, now):
    started = core._ts(marker) if marker else None
    return started if started and now - started < RETRO_START_TIMEOUT else None


def _retro_options(core, assets, policy):
    project = core._map(policy.get("Retro"))
    valid = core._PROCESS_MAPS["Retro"]
    return {
        "gate_min_resolved": core._process_option(project, "gate_min_resolved", core._preference(assets, "retro.gate_min_resolved"), 3),
        "gate_manual_clear_ratio": core._process_option(project, "gate_manual_clear_ratio",
                                                    core._preference(assets, "retro.gate_manual_clear_ratio"), 0.3, core._RATIO),
        "cap": core._process_option(project, "max_groups_per_day", core._preference(assets, "retro.max_groups_per_day"), RETRO_DAILY_CAP),
        "hold_dedupe_minutes": project.get("hold_dedupe_minutes", RETRO_HOLD_DEDUPE_MINUTES),
        "gap": core._process_option(project, "min_gap_hours", core._preference(assets, "retro.min_gap_hours"), 6, valid["min_gap_hours"]),
        "cap_exempt": core._process_option(project, "cap_exempt_severity", core._preference(assets, "retro.cap_exempt_severity"),
                                           RETRO_CAP_EXEMPT_DEFAULT, valid["cap_exempt_severity"]),
        "urgent": core._process_option(project, "bypass_severity", core._preference(assets, "retro.bypass_severity"), "high", valid["bypass_severity"]),
    }


def _retro_policy(core, a, repo, aliases, *, dispatch=False, check_settings=False):
    explicit = core._opt_str(a, "repo_dir")
    if explicit is not None and not os.path.isdir(os.path.expanduser(explicit)):
        core._action("pass an existing checkout with --repo-dir")
        return None
    root = core._default_repo_dir(explicit)
    if explicit is None and core._log_repo(None, aliases, root) != repo:
        return {}
    policy = core._load_repo_policy(root, check_fs=False)
    if check_settings and core._policy_module.report_retro_cap_config(core, a, root, policy):
        return None
    return _checked_retro_policy(core, a, root, policy, strict=dispatch, check_settings=check_settings)


def _checked_retro_policy(core, a, root, policy, *, strict, check_settings=False):
    invalid = policy["invalid_fields"].intersection(core.RETRO_POLICY_FIELDS)
    if check_settings and "Retro" in policy["invalid_fields"]:
        invalid.add("Retro")
    if "Retro lanes" not in policy["fields"]:
        invalid.discard("Retro land")
    elif "High risk" in policy["invalid_fields"]:
        invalid.add("High risk")
    if "Retro" in invalid or (strict and (invalid or policy.get("read_error"))):
        print(f"error: invalid retro policy in {policy['source_rel']} ({', '.join(sorted(invalid)) or 'unreadable'})")
        command = core._orch_command(a, "policy", "--check", "--repo", root)
        core._action(f"fix the retro policy and run {command}")
        return None
    return {key: val for key, val in policy["parsed"].items() if val is not None}


def _retro_config(core, a, assets, repo, aliases):
    policy = _retro_policy(core, a, repo, aliases)
    return _retro_options(core, assets, policy) if policy is not None else None


def _urgent_rows(core, rows, cfg):
    severities = core.SEVERITIES[:RETRO_BYPASS[cfg["urgent"]]]
    return sum(r.get("severity") in severities for r in rows)


def _retro_due(core, rows, cfg):
    return len(rows) >= RETRO_MIN_ROWS or _urgent_rows(core, rows, cfg) > 0


def _retro_gap_due(core, marker, since, rows, now, cfg):
    started = core._ts({"ts": (marker or {}).get("ts") or since})
    return bool(cfg["gap"] > 0 and started and now - started < timedelta(hours=cfg["gap"])
                and not _urgent_rows(core, rows, cfg))


def _retro_gap(core, marker, since, rows, now, cfg, tail=""):
    started = core._ts({"ts": (marker or {}).get("ts") or since})
    if _retro_gap_due(core, marker, since, rows, now, cfg):
        try:
            until = (started + timedelta(hours=cfg["gap"])).isoformat(timespec="minutes")
        except OverflowError:
            until = "the configured minimum gap elapses"
        core._action(f"hold retro until {until} (minimum gap){tail}")
        return True
    return False


def _retro_running(core, started):
    core._action(f"retro already running (started {started.isoformat(timespec='seconds')})")


def _retro_lock(core, path):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    return core._file_lock(os.path.realpath(path) + ".retro.lock")


def _friction_line_ids(raw):
    return sorted({int(value) for value in raw.split(",")}) if raw and re.fullmatch(r"[0-9]{1,12}(?:,[0-9]{1,12})*", raw) else []


def _closed_issues(core, a):
    return {core._clean_ref(ref) for ref in core._opt_list(a, "closed_issue")}


def _retro_filings(rows):
    return {(row.get("repo"), row["ref"]): row for row in rows
            if row.get("event") == "filing" and isinstance(row.get("repo"), str) and isinstance(row.get("ref"), str)}


def _retro_events(core, path, repo, *, entries=None):
    source = core._ledger.backend(path).iter_entries(strict=True) if entries is None else entries
    return [row for _, row in source if row.get("repo") == repo
            and row.get("event") in (*RETRO_DISPATCH_EVENTS, "filing") and isinstance(row.get("ref"), str)]


def _retro_priority(core, rows):
    priorities = {row.get("severity") for row in rows if isinstance(row.get("severity"), str)}
    return next((severity for severity in core.SEVERITIES if severity in priorities), core.SEVERITIES[-1])


def _retro_dispatch_priority(core, ledger_path, repo, ref, events):
    filings = _retro_filings(events)
    reservations = [row for row in filings.values()
                    if not row.get("released") and ref == (row.get("issue") or row["ref"])]
    priorities = [row for row in reservations if row.get("severity") in core.SEVERITIES]
    linked = [row["rows"] for row in reservations if row.get("severity") not in core.SEVERITIES and row.get("rows")]
    if linked:
        priorities.extend(row for pos, row in core._ledger.backend(ledger_path).iter_entries(strict=True)
                          if row.get("repo") == repo and row.get("event") == "friction"
                          and any(pos + 1 in lines for lines in linked))
    return _retro_priority(core, priorities)


def _retro_cap_exempt(core, cfg, severity):
    return severity in core.SEVERITIES[:RETRO_BYPASS[cfg["cap_exempt"]]]


def _hold_dedupe_window(core, row):
    minutes = row.get("hold_dedupe_minutes")
    valid = core._PROCESS_MAPS["Retro"]["hold_dedupe_minutes"]
    return timedelta(minutes=minutes) if valid(minutes) else timedelta()


def _recent_retro_dispatches(core, events, now, *, include_retained_holds=False):
    for row in events:
        if row["event"] not in RETRO_DISPATCH_EVENTS or not (stamp := core._ts(row)):
            continue
        # Only holds gain time. Extending a backdated dispatch could hide a retry.
        window = timedelta(days=1)
        if include_retained_holds and row["event"] == "dispatch-hold":
            window += _hold_dedupe_window(core, row)
        if stamp <= now and now - stamp < window:
            yield row


def _retro_dispatch_usage(core, events, now):
    recent = {}
    for row in _recent_retro_dispatches(core, events, now):
        if row["event"] == "dispatch":
            ref, stamp = row["ref"], core._ts(row)
            recent[ref] = max(stamp, recent.get(ref, stamp))
    return recent


def _record_retro_hold(core, ledger_path, events, hold, now, minutes):
    prior = next((row for row in reversed(events) if row["ref"] == hold["ref"]
                  and row["event"] in RETRO_DISPATCH_EVENTS), {})
    approval = hold.get("owner_approved")
    if (prior.get("event") == "dispatch-hold" and prior.get("severity") == hold["severity"]
            and (not approval or prior.get("owner_approved") == approval)):
        stamp = core._ts(prior)
        window = min(_hold_dedupe_window(core, prior), timedelta(minutes=minutes))
        if prior.get("ts") == hold["ts"] or (stamp and stamp <= now and now - stamp < window):
            return
    hold = {**hold, "hold_dedupe_minutes": minutes}
    core._append_ledger(ledger_path, hold)
    events.append(hold)


def _retro_held_groups(core, a, events, recent, now):
    closed = _closed_issues(core, a)
    latest = {row["ref"]: row for row in _recent_retro_dispatches(core, events, now, include_retained_holds=True)}
    held = [(_retro_priority(core, [row]), ref) for ref, row in latest.items()
            if row["event"] == "dispatch-hold" and ref not in recent and ref not in closed]
    return ", ".join(core._capped(f"{ref} ({severity})" for severity, ref in sorted(held))) if len(held) > 1 else ""


def _retro_linked_rows(core, events, closed, now):
    filings = _retro_filings(events)
    lines = set()
    for r in filings.values():
        if r.get("released"):
            continue
        when = core._ts(r)
        if (r.get("issue") and r["issue"] not in closed) or (not r.get("issue") and when and now - timedelta(days=1) < when <= now):
            lines.update(r.get("rows") or [])
    return lines


def _retro_cap_until(recent, cap):
    return (sorted(recent.values())[-cap] + timedelta(days=1)).isoformat(timespec="seconds")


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
    command = _retro_dispatch_command(core, a, *paths, *deleted, preserve=("issue_body", "base", "diff_base", *(("now",) if preserve_now else ())))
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


def _retro_lane(core, a, policy, assets):
    paths = a.paths
    root = Path(core._default_repo_dir(a.repo_dir))
    command = _retro_dispatch_command(core, a)
    retry = _retro_dispatch_retry(core, a, needs_owner=False, preserve_now=True).removeprefix("rerun ")
    git_rc, git_root = core._git(root, "rev-parse", "--show-toplevel")
    checkout = git_rc == 0 and Path(git_root.strip()).resolve() == root.resolve()
    diff_paths = []
    if not checkout:
        print("warning: --repo-dir is not a git checkout; check --paths by hand against the intended changes")
        if a.diff_base and paths is None:
            paths = []
    elif a.diff_base:
        rc, diff = core._git(root, "diff", "--name-only", "-z", f"{a.diff_base}...HEAD", "--")
        if rc:
            print("error: cannot read the requested diff")
            core._action(f"fix --diff-base or fetch its history, then rerun {retry}")
            return None
        diff_paths = diff.split("\0")[:-1]
        if paths is None:
            paths = diff_paths
        else:
            missing = sorted(set(diff_paths) - {PurePosixPath(p.replace("\\", "/")).as_posix() for p in paths})
            if missing:
                print("warning: diff paths missing from --paths: " + ", ".join(missing) + "; check --paths by hand")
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
        if not paths and (policy["Retro lanes"].keys() - {"default"} or _retro_risk_paths(core, policy)):
            core._action(f"identify the finding's paths and rerun {command} --paths <path...> (empty for a pathless finding), or rerun {command} --diff-base <ref>")
            return None
    raw_paths = [path.replace("\\", "/") for path in paths]
    paths = [PurePosixPath(path).as_posix() for path in raw_paths]
    if any("*" in path or "?" in path for path in paths):
        print("error: dispatch paths must be literal")
        core._action(f"rerun {command} --paths <literal-repo-relative-path...>, or rerun {command} --diff-base <ref>")
        return None
    if any(path == "." or not path.isprintable() or path.startswith(("/", "~")) or ":" in path
           or ".." in path.split("/") for path in paths):
        print("error: dispatch paths must be repository-relative")
        core._action(f"rerun {command} --paths <repo-relative-path...>, or rerun {command} --diff-base <ref>")
        return None
    if checkout:
        patterns = [core._glob_re(glob.removeprefix("./")) for glob in policy["Retro lanes"] if glob != "default"]
        deleted = {PurePosixPath(p.replace("\\", "/")).as_posix() for p in a.deleted_path}
        for path in paths:
            exists_at_base = a.base and core._git(root, "cat-file", "-e", f"{a.base}:{path}")[0] == 0
            if not ((root / path).exists() or any(pattern.fullmatch(path) for pattern in patterns)
                    or path in deleted or path in diff_paths or exists_at_base):
                core._action(f"fix or remove {path}, then rerun {retry}")
                return None
    directories = {path for path in paths if (root / path).is_dir() and not (root / path).is_symlink()}
    real_directories = {path for path in directories
                        if not any((root / parent).is_symlink() for parent in PurePosixPath(path).parents if parent.parts)}
    declared = {path for raw, path in zip(raw_paths, paths) if raw.endswith(("/", "/."))}
    subtrees = directories | declared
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


def _retro_lane_action(core, a, policy, lane, approval):
    if verify := policy.get("Retro land"):
        verify = ("the forge's required checks on the final head verify landing; "
                  "retro-check --landing-lane prints the route" if verify == "required-checks"
                  else f"run `{verify}` on the final revision before landing")
    else:
        command = core._orch_command(a, "policy", "--check", "--repo", core._default_repo_dir(a.repo_dir))
        verify = f"add Retro land to the repo policy and run {command} before landing"
    if lane == "owner-decision":
        if approval:
            return f"lane {lane}; follow the owner's authorization; {verify}"
        retry = _retro_dispatch_retry(core, a, needs_owner=True)
        return f"lane {lane}; obtain the owner's decision before dispatch; {retry}; if landing is authorized, {verify}"
    review = "; obtain a clean cross-family review" if lane == "reviewed-pr" else ""
    return f"lane {lane}{review}; {verify}"


def _retro_verification(core, a, value, base, head):
    if value == "required-checks":
        args = ["--ref", "<ref>", "--risk", "<risk>", "--base", base, "--head", head]
        if a.repo_dir:
            args += ["--repo", a.repo_dir]
        manual = core._orch_command(a, "land-check", *args)
        adapter = core._orch_command(a, "land-check", *args, "--adapter", "<adapter>", "--target", "<target>", "--operation", "merge")
        item = core._orch_command(a, "item", "<plan>", "<id>", "--state", "<done-state>")
        return (f"land with {adapter}; the forge's required checks are the verifier; "
                f"without an adapter, preflight with {manual}, "
                "then merge through the forge's enforced required checks on that head; "
                f"if tracked in a plan, record the outcome with {item}")
    return f"run `{value}` on this final revision before landing"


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


def _retro_landing(core, a, assets):
    root = core._default_repo_dir(a.repo_dir)
    base = core._review_commit(root, a.base)
    head = core._review_commit(root, a.head)
    if not base or not head or "HEAD" in (a.base, a.head):
        core._action("hold landing; pass fetched commit SHAs with --base and --head")
        return 3
    try:
        loaded = core._load_repo_policy(root, check_fs=False, decode_errors="strict", base_tip=base)
        policy = _checked_retro_policy(core, a, root, loaded, strict=True)
        if policy is None:
            return 3
        if "Retro lanes" not in policy or not policy.get("Retro land"):
            core._action("hold landing; configure Retro lanes and Retro land in the trusted base, then rerun retro-check --landing-lane")
            return 3
        fork = core._landing_preflight._landing_merge_base(core, root, base, head)
        if fork is None:
            raise ValueError("fetch enough history to establish a unique merge base and rerun retro-check --landing-lane")
        paths, subtrees = _retro_landing_paths(core, root, fork, head)
        final = _retro_classify_paths(core, policy, assets, paths, subtrees)
        if subtrees:
            entry_lane = _retro_classify_paths(core, policy, assets, subtrees, set())
            final = max((final, entry_lane), key=core.RETRO_LANES.index)
    except UnicodeDecodeError:
        core._action("hold landing; ask the owner to review the diff with non-UTF-8 paths")
        return 3
    except ValueError as exc:
        print(f"error: cannot verify the final retro lane ({exc})")
        core._action(f"hold landing; {exc}")
        return 3
    lane = max((a.landing_lane, final), key=core.RETRO_LANES.index)
    owner = "obtain the owner's decision on this exact range; " if lane == "owner-decision" else ""
    review = "obtain a clean cross-family review on this exact range; " if lane == "reviewed-pr" else ""
    disposition = "hold landing; " if owner else ""
    core._action(f"{disposition}lane {lane} for {base}..{head}; "
                 f"{owner}{review}{_retro_verification(core, a, policy['Retro land'], base, head)}")
    return 3 if owner else 0


def _retro_dispatch(core, a, repo, ledger_path, now, cfg, events, policy, assets):
    lane = lane_action = None
    approval = (core._opt_str(a, "owner_approved") or "").strip()
    if "Retro lanes" in policy:
        lane = _retro_lane(core, a, policy, assets)
        if lane is None:
            return 1
        lane_action = _retro_lane_action(core, a, policy, lane, approval)
    if approval and lane != "owner-decision":
        core._action("use --owner-approved only for the owner-decision lane")
        return 1
    ref, cap = core._clean_ref(a.dispatch), cfg["cap"]
    name = core._shown(repo)
    prior = next((e for e in reversed(events) if e["event"] in ("dispatch", "dispatch-exempt") and e["ref"] == ref
                  and (not approval or e.get("owner_approved"))
                  and (stamp := core._ts(e)) and now - timedelta(days=1) < stamp <= now), None)
    recent = _retro_dispatch_usage(core, events, now)
    print(f"groups: {len(recent)} retro group(s) counted toward the dispatch cap for {name} in the last 24 h (cap {cap})")
    needs_owner = lane == "owner-decision" and not approval
    verb = "hold" if needs_owner else "dispatch"
    if prior:
        next_step = lane_action or "take it through Steps 2-5 with its lane (references/improvement.md)"
        resume = "hold" if needs_owner else "continue"
        status = "already dispatched outside the daily cap" if prior["event"] == "dispatch-exempt" else "already counted"
        core._action(f"{resume} {ref}: {status} on {prior.get('ts')}; {next_step}")
        return 0
    severity = _retro_dispatch_priority(core, ledger_path, repo, ref, events)
    entry = {"ts": now.isoformat(timespec="seconds"), "event": "dispatch", "repo": repo, "ref": ref}
    if approval:
        entry["owner_approved"] = approval
    if needs_owner:
        entry["needs_owner"] = True
    next_step = f"; {lane_action}" if lane_action else " through Steps 2-5 with its lane (references/improvement.md)"
    exempt = _retro_cap_exempt(core, cfg, severity)
    if needs_owner and (severity == "P0" or exempt):
        core._action(f"hold {ref}{next_step}")
        return 0
    if exempt:
        core._append_ledger(ledger_path, {**entry, "event": "dispatch-exempt", "severity": severity})
        core._action(f"dispatch {ref} ({severity}, exempt from the daily cap){next_step}")
        return 0
    if ref not in recent and len(recent) >= cap:
        hold = {**entry, "event": "dispatch-hold", "severity": severity}
        _record_retro_hold(core, ledger_path, events, hold, now, cfg["hold_dedupe_minutes"])
        held = _retro_held_groups(core, a, events, recent, now)
        tail = f"; cap holds in priority order: {held}" if held else ""
        until = _retro_cap_until(recent, cap)
        retry = _retro_dispatch_retry(core, a, needs_owner=needs_owner)
        lane_note = f" (lane {lane})" if lane else ""
        core._action(f"hold {ref}{lane_note} for the next batch; {retry} after {until}; "
                     f"filing is still allowed with retro-check --file{tail}")
        return 0
    core._append_ledger(ledger_path, entry)
    core._action(f"{verb} {ref} ({len(recent) + (ref not in recent)}/{cap} for {name} in 24 h){next_step}")
    return 0


def _retro_file(core, a, repo, path, now, events, routes):
    marker, _, candidates, _ = _retro_state(core, path, repo, routes)
    if not a.claim or not _live_retro_start(core, marker, now) or marker.get("claim") != a.claim:
        core._action("start a fresh retro and pass its active --claim before filing")
        return 1
    ref = core._clean_ref(a.file)
    prior = next((r for r in reversed(events) if r["event"] == "filing" and r["ref"] == ref), None)
    ts = now.isoformat(timespec="seconds")
    if a.release:
        if not prior or prior.get("issue"):
            core._action("release a reservation only after confirming it has no filed issue")
            return 1
        if not prior.get("released"):
            core._append_ledger(path, {**{k: v for k, v in prior.items() if k != "idempotency_key"}, "ts": ts, "released": True})
        print(f"ok: released reservation for {ref}")
        return 0
    rows = _friction_line_ids(a.rows)
    if prior and (prior.get("released") or (not a.issue and prior.get("claim") != a.claim)
                  or (a.rows is not None and rows != prior.get("rows"))):
        core._action("use a new --file group ID for these friction rows")
        return 1
    if a.issue:
        issue = core._clean_ref(a.issue)
        if not prior or (prior.get("issue") and prior["issue"] != issue):
            core._action("reserve this group first and link its actual issue")
            return 1
        if not prior.get("issue"):
            core._append_ledger(path, {**{k: v for k, v in prior.items() if k != "idempotency_key"}, "issue": issue})
        print(f"ok: linked {ref} to {issue}")
        return 0
    if prior:
        if prior.get("issue"):
            print(f"ok: {ref} is already linked to {prior['issue']}")
        else:
            core._action(f"reconcile the reservation for {ref}; locate any existing issue before filing")
        return 0
    if not rows:
        core._action("pass --rows with the comma-separated ledger line numbers for this group")
        return 1
    occupied = _retro_linked_rows(core, events, _closed_issues(core, a), now)
    occupied.update(row["line"] for row in candidates if row.get("issue"))
    if occupied.intersection(rows):
        core._action("choose unclaimed friction rows (one or more requested rows are already linked or reserved)")
        return 1
    if not set(rows) <= {r["line"] for r in candidates if r["line"] < marker["line"]}:
        core._action("use only friction rows from this claim's cutoff")
        return 1
    if not a.severity:
        suggested = _retro_priority(core, (row for row in candidates if row["line"] in rows))
        closed = [flag for issue in core._opt_list(a, "closed_issue") for flag in ("--closed-issue", issue)]
        command = core._orch_command(a, "retro-check", "--repo", a.repo, "--file", a.file, "--claim", a.claim,
                                     "--rows", a.rows, "--severity", suggested, *closed,
                                     preserve=("repo_dir", "assets", "ledger", "now"))
        core._action(f"hold {ref}; confirm the priority and rerun {command}")
        return 1
    entry = {"event": "filing", "repo": repo, "ref": ref, "ts": ts, "rows": rows, "claim": a.claim, "severity": a.severity}
    core._append_ledger(path, entry)
    core._action(f"file {ref}, then record the issue with --file {ref} --claim <claim> --issue <ref>")
    return 0


def _retro_mode_valid(core, a, *, dispatch, issue):
    if (approval := core._opt_str(a, "owner_approved")) is not None:
        if not dispatch or not dispatch.strip():
            core._action("use --owner-approved with --dispatch ITEM")
            return False
        if approval.strip().casefold() in {"evidence", "evidence-ref"}:
            core._action("replace the --owner-approved placeholder with the owner's approval reference "
                         "(a result label or HTTP(S) URL)")
            return False
        if len(approval) > OWNER_APPROVAL_REF_LIMIT or not approval.isprintable() or not core._review_pointer(approval.strip()):
            core._action("pass --owner-approved with a result label or HTTP(S) URL without credentials, query or fragment "
                         f"(at most {OWNER_APPROVAL_REF_LIMIT} characters)")
            return False
    if issue is not None and not issue.strip():
        core._action("pass an issue reference with --issue")
        return False
    if getattr(a, "severity", None) and (not a.file or issue is not None or a.release):
        core._action("use --severity when reserving a new --file GROUP")
        return False
    if not getattr(a, "landing_lane", None) and (getattr(a, "head", None) is not None or (getattr(a, "base", None) is not None and not dispatch)):
        core._action("use --landing-lane for --head and --dispatch or --landing-lane for --base")
        return False
    upstream = core._opt_str(a, "upstream")
    if upstream is not None:
        if a.paths is not None or issue is not None or a.rows is not None or a.release or not a.claim:
            core._action("use --upstream TRACKING-ISSUE with --target-repo OWNER/REPO and the active --claim")
            return False
    elif core._opt_str(a, "target_repo") is not None or core._opt_str(a, "upstream_issue") is not None:
        core._action("use --target-repo and --upstream-issue with --upstream TRACKING-ISSUE")
        return False
    if not dispatch and (a.diff_base or a.deleted_path):
        core._action("use --dispatch ITEM for --diff-base or --deleted-path")
        return False
    if not (dispatch or upstream) and (getattr(a, "paths", None) is not None or getattr(a, "issue_body", None)):
        core._action("use --dispatch ITEM for --paths or --issue-body")
        return False
    return True


def _retro_route(core, a, repo, path, now, approved, aliases):
    try:
        with _retro_lock(core, path):
            marker, _, _, _ = _retro_state(core, path, repo)
            if not _live_retro_start(core, marker, now) or marker.get("claim") != a.claim:
                core._action("pass the active retro's --claim before routing upstream")
                return 1
            events = _retro_events(core, path, repo)
            return core._sibling_module("orch_retro_upstream").route(core, a, repo, path, now, approved, aliases, events, marker)
    except (OSError, UnicodeError):
        core._action("restore access to the retro ledger and rerun retro-check")
        return 1


def retro_check_cmd(core, a):
    """Check eligibility, or atomically record a filing or dispatch for the repo."""
    core._begin(a)
    issue = core._opt_str(a, "issue")
    dispatch, filing, claim = core._opt_str(a, "dispatch"), core._opt_str(a, "file"), core._opt_str(a, "claim")
    if not _retro_mode_valid(core, a, dispatch=dispatch, issue=issue):
        return 1
    ap = core._opt_str(a, "assets") or core.def_assets()
    ledger_path = core._opt_str(a, "ledger") or core.def_ledger(ap)
    diagnostics = []
    raw_assets = core._read_assets(ap, diagnostics=diagnostics)
    if getattr(a, "landing_lane", None):
        return _retro_landing(core, a, core._asset_view(raw_assets))
    if core._assets_check.report_retro_cap_preferences(
        core, a, ap, raw_assets, diagnostics, active_only=True, validate_values=True,
    ):
        return 1
    assets = core._asset_view(raw_assets)
    aliases = core._repo_aliases(assets)
    repo = core._repo_key(a.repo)
    repo = aliases.get(repo, repo)
    now = core.get_now(core._opt_str(a, "now"))
    policy = _retro_policy(core, a, repo, aliases, dispatch=bool(dispatch), check_settings=True)
    if policy is None:
        return 1
    if (issue or core._opt_str(a, "rows") or a.release) and not filing:
        core._action("use --file GROUP for --rows, --issue, or --release")
        return 1
    upstream = core._sibling_module("orch_retro_upstream")
    approved = upstream.configured_repos(core, assets)
    if core._opt_str(a, "upstream") is not None:
        return _retro_route(core, a, repo, ledger_path, now, approved, aliases)
    routes = upstream.component_routes(core, approved, aliases)
    try:
        if dispatch or filing:
            with _retro_lock(core, ledger_path):
                events = _retro_events(core, ledger_path, repo)
                if dispatch:
                    cfg = _retro_options(core, assets, policy)
                    return _retro_dispatch(core, a, repo, ledger_path, now, cfg, events, policy, assets)
                return _retro_file(core, a, repo, ledger_path, now, events, routes)
    except (OSError, UnicodeError):
        core._action("restore access to the retro ledger and rerun retro-check")
        return 1
    report = core._sibling_module("orch_retro_report")
    cfg = _retro_options(core, assets, policy)
    return report.show(core, a, assets, ap, ledger_path, repo, now, cfg,
                       policy=policy, aliases=aliases, routes=routes, claim=claim)


def retro_advisory(core, a, assets, policy, ledger_path, repo, now, preference):
    """Return a non-blocking advisory using the report's candidate and eligibility rules."""
    if not repo:
        return None
    try:
        project = core._map(policy.get("Retro"))
        defaults = {"advise_on_land": core._preference(assets, "retro.advise_on_land", True),
                    "advise_on_item_done": core._preference(assets, "retro.advise_on_item_done", True)}
        enabled = core._process_option(project, preference, defaults[preference], True, lambda value: isinstance(value, bool))
        if not enabled:
            return None
        cfg = _retro_options(core, assets, policy)
        aliases = core._repo_aliases(assets)
        upstream = core._sibling_module("orch_retro_upstream")
        routes = upstream.component_routes(core, upstream.configured_repos(core, assets), aliases)
        report = core._sibling_module("orch_retro_report")
        entries = list(report._report_entries(core, ledger_path, full=False))
        events = _retro_events(core, ledger_path, repo, entries=entries)
        marker, since, rows, _ = report.candidate_rows(core, a, ledger_path, repo, now, routes, entries, events)
        if _live_retro_start(core, marker, now):
            return None
        if not _retro_due(core, rows, cfg) or _retro_gap_due(core, marker, since, rows, now, cfg):
            return None
        counts = ", ".join(f"{sum(row.get('severity') == level for row in rows)} {level}"
                           for level in core.SEVERITIES if any(row.get('severity') == level for row in rows))
        command = core._orch_command(a, "retro-check", "--repo", repo, preserve=("assets", "ledger"))
        return f"retro due for {core._shown(repo)} ({len(rows)} new friction row(s){', ' + counts if counts else ''}); run {command}"
    except (OSError, UnicodeError, ValueError, TypeError, OverflowError):
        return None
