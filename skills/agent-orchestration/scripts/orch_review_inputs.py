"""Validation and diagnostics for reviewed commits and evidence."""

import os
import re


def review_head(core, value):
    head = (value or "").lower()
    if not core.COMMIT_SHA.fullmatch(head):
        rejected = repr(value) if value is not None else "missing"
        raise ValueError(f"--head {rejected}: pass --head with the full reviewed commit SHA and rerun review-round")
    return head


def _review_evidence_diagnostic(core, value):
    url = value.lstrip()
    if re.match(r"(?:[a-zA-Z][a-zA-Z0-9+.-]*:)?//", url):
        address = url.split("//", 1)[1]
        authority = re.split(r"[/?#]", address, maxsplit=1)[0]
        forbidden = [name for present, name in (
            ("@" in authority, "credentials"), ("?" in address.split("#", 1)[0], "a query"),
            ("#" in address, "a fragment"),
        ) if present]
        reason = "URL contains " + ", ".join(forbidden) if forbidden else "expected a well-formed HTTP(S) URL"
        # Keep URL components out of both the diagnosis and the suggested label.
        return " URL", reason, "review-evidence"
    if re.search(r"[@?#=/\\]", value):
        # URL- or path-shaped values may still carry secrets (missing scheme, one slash); never echo them.
        return " value", "looks like a malformed URL or path; pass a well-formed HTTP(S) URL or a result label", \
            "review-evidence"
    reason = "expected an HTTP(S) URL or a result label starting with a letter or digit and using only ASCII letters, digits, . _ : -"
    return f" {value!r}", reason, core.norm(value) or "review-evidence"


def review_evidence(core, evidence, report):
    pointers = list(dict.fromkeys(evidence))
    if not pointers and not report:
        raise ValueError("pass --evidence with a result label or URL, or link the review report")
    for index, value in enumerate(evidence, 1):
        if not core._review_pointer(value):
            position = f" #{index}" if len(evidence) > 1 else ""
            display, reason, slug = _review_evidence_diagnostic(core, value)
            raise ValueError(f"--evidence{position}{display}: {reason}; replace with --evidence {slug} "
                             "and rerun review-round")
    return pointers


def verify_rebase(core, repo_dir, old, current, rebased_head, review_row, command_args):
    if review_row is None:
        rebased_head = rebased_prefix(core, repo_dir, old, current)
    range_diff_pair(core, repo_dir, old, (current[0], rebased_head or current[1]),
                    review_row=review_row, command_args=command_args)


def require_full_review(core, repo_dir, row, command_args, reason):
    if row is None:
        raise ValueError(reason)
    command = core._review_fix_command(command_args, repo_dir, row["repo"], row["ref"], row["base"], row["head"])
    message = f"{reason} with a full review: {command}"
    raise ValueError(core._sibling_module("orch_review_plan").Advice(message, command))


def range_diff_pair(core, repo_dir, old, current, *, review_row=None, command_args=None, inferred_base=False):
    for base, head in (old, current):
        rc, _ = core._git(repo_dir, "--no-replace-objects", "merge-base", "--is-ancestor", base, head)
        if rc:
            raise ValueError("use ranges whose bases are ancestors of their heads for range-diff review")
    rc, _ = core._git(repo_dir, "--no-replace-objects", "merge-base", old[0], current[0])
    if rc:
        raise ValueError("use ranges with shared base history for range-diff review")
    merge_sets = []
    for bounds in (old, current):
        rc, merges = core._git(repo_dir, "--no-replace-objects", "rev-list", "--merges", "..".join(bounds))
        if rc:
            raise ValueError("restore access to both Git ranges for range-diff review")
        merge_sets.append(set(merges.splitlines()))
    dropped = merge_sets[0] != merge_sets[1]
    if dropped and (inferred_base or not core._sibling_module("orch_review_range_evidence").dropped_base_merge(
            core, repo_dir, old[0], *merge_sets)):
        require_full_review(core, repo_dir, review_row, command_args, "review unpaired merge commits")
    try:
        rc, summary = core._git(repo_dir, "--no-replace-objects", "range-diff", "--no-color", "--no-notes",
                           "--no-ext-diff", "--no-textconv", "--no-patch", "--abbrev=12",
                           "..".join(old), "..".join(current))
    except UnicodeError as exc:
        raise ValueError("range-diff summary is unreadable") from exc
    if rc:
        raise ValueError("restore access to both Git ranges for range-diff review")
    if not re.search(r"(?m)^ *[0-9]+: +[0-9a-f]+ [=!] +[0-9]+: +[0-9a-f]+(?: |$)", summary):
        raise ValueError("git range-diff pairs no commits between the two ranges")
    if dropped and re.search(r"(?m)^ *[0-9]+: +[0-9a-f]+ < +-:", summary):
        require_full_review(core, repo_dir, review_row, command_args, "review other dropped commits")
    if re.search(r"(?m)^ *-: +-+ > +[0-9]+:", summary):
        reason = "git range-diff omits the content of unmatched new commits"
        if review_row is None:
            raise ValueError(reason)
        if not review_row.get("delta_from") and (prefix := rebased_prefix(core, repo_dir, old, current)):
            author = {"model": review_row["implementer"]} if review_row.get("implementer") else None
            advice = rebase_review_action(core, command_args, repo_dir, review_row["repo"], review_row["ref"],
                                          old, current, author, None, prefix=prefix)
            raise ValueError(core._sibling_module("orch_review_plan").Advice(
                f"{reason}; {advice}", *advice.steps))
        command = core._review_fix_command(command_args, repo_dir, review_row["repo"], review_row["ref"],
                                           review_row["base"], review_row["head"])
        message = f"{reason}; review the full range and record with {command}"
        raise ValueError(core._sibling_module("orch_review_plan").Advice(message, command))


def validate_rebase_source(core, command_args, repo_dir, row):
    old = row.get("old_base"), row.get("old_head")
    current = row.get("base"), row.get("head")
    delta = row.get("delta_from")
    if not all(current) or not all(core._review_commit(repo_dir, sha) for sha in old):
        return
    rc, corrected = core._git(repo_dir, "--no-replace-objects", "merge-base", *old)
    corrected = corrected.strip()
    if corrected == old[0]:
        return
    reason = f"{old[0]} is not an ancestor of {old[1]}"
    if rc == 0 and corrected not in (old[1], current[0]):
        try:
            range_diff_pair(core, repo_dir, (corrected, old[1]), (current[0], delta or current[1]), inferred_base=True)
        except ValueError:
            pass
        else:
            author = {"model": row["implementer"]} if row.get("implementer") else None
            command = core._rebase_review_command(command_args, repo_dir, row["repo"], row["ref"],
                                                   (corrected, old[1]), *current, author, delta=delta)
            raise ValueError(core._sibling_module("orch_review_plan").Advice(f"{reason}; rerun with {command}", command))
    command = core._review_fix_command(command_args, repo_dir, row["repo"], row["ref"], *current)
    raise ValueError(core._sibling_module("orch_review_plan").Advice(f"{reason}; review the full range and record with {command}", command))


def rebased_prefix(core, repo_dir, old, current):
    """Suggest a split only when the original patch matches a linear prefix."""
    args = ("--no-replace-objects", "rev-list", "--first-parent")
    rc, count = core._git(repo_dir, *args, "--count", "..".join(old))
    if rc or not count.strip().isdigit() or int(count) == 0:
        return None
    rc, commits = core._git(repo_dir, *args, "--reverse", "..".join(current))
    commits = commits.splitlines()
    if rc or len(commits) <= int(count):
        return None
    prefix = commits[int(count) - 1]
    patch = core._review_patch_id(repo_dir, *old)
    if (patch and patch == core._review_patch_id(repo_dir, current[0], prefix)
            and core._review_deltas._linear_delta(core, repo_dir, prefix, current[1])):
        return prefix
    return None


def rebase_review_action(core, a, repo_dir, repo, ref, old, current, author, command, *, prefix=None):
    old_range = "..".join(old)
    if prefix or (prefix := rebased_prefix(core, repo_dir, old, current)):
        base, head = current
        command = core._rebase_review_command(a, repo_dir, repo, ref, old, base, head, author, delta=prefix)
        message = (f"review the rebase with git range-diff {old_range} {base}..{prefix} and "
                   f"the fix with git diff {prefix} {head}; record with {command}")
        correspondence = core.shlex.join(("git", "-C", repo_dir, "range-diff", old_range, f"{base}..{prefix}"))
        fix = core.shlex.join(("git", "-C", repo_dir, "diff", prefix, head))
        return core._sibling_module("orch_review_plan").Advice(message, correspondence, fix, command)
    current_range = "..".join(current)
    message = f"re-review the changed patch with git range-diff {old_range} {current_range}; record with {command}"
    correspondence = core.shlex.join(("git", "-C", repo_dir, "range-diff", old_range, current_range))
    return core._sibling_module("orch_review_plan").Advice(message, correspondence, command)


def _review_base_retry(core, a, root, base, head, *, delta=None):
    ref = core._opt_str(a, "ref") or "ITEM"
    repo = core._opt_str(a, "repo")
    if not core._opt_bool(a, "text_only"):
        return core._review_fix_command(a, root, repo, ref, base, head, delta=delta)
    args = ("--repo-dir", root, "--ref", ref, "--text-only", "--head", head, "--delta-from", delta)
    if repo:
        args += ("--repo", repo)
    if base:
        args += ("--base", base)
    command = core._orch_command(a, "review-round", *args, preserve=("assets", "catalog", "ledger"))
    return command if base else command + ' --base "$REVIEW_BASE"'


def _unverified_review_base(core, a, root, base, head, resolved, tip):
    landing = core._landing_preflight
    target_base = landing.resolve_review_base(core, root, head, target_tip=tip).base
    if not resolved:
        reason = f"no unique merge-base for {base}..{head}"
    elif not tip:
        reason = f"cannot verify --base {base} against a unique fetched target tip (merge-base {resolved})"
    else:
        reason = f"--base {base} is outside the fetched target history at {tip} (merge-base {resolved})"
    if not resolved or not tip:
        rc, shallow = core._git(root, "--no-replace-objects", "rev-parse", "--is-shallow-repository")
        flag = "--unshallow" if rc == 0 and shallow.strip() == "true" else "--all"
        fetch = core.shlex.join(("git", "-C", root, "fetch", flag))
        reason += f"; run {fetch}"
    if not target_base:
        reason += '; set REVIEW_BASE to the verified target merge-base'
    delta = core._review_commit(root, core._opt_str(a, "delta_from")) or base
    if core._opt_bool(a, "text_only"):
        return f"{reason}; run {_review_base_retry(core, a, root, target_base, head, delta=delta)}"
    full = _review_base_retry(core, a, root, target_base, head)
    interdiff = _review_base_retry(core, a, root, target_base, head, delta=delta)
    return (f"{reason}; after reviewing the full target range run {full}; "
            f"if the review covered only {delta}..{head} and the prior review is recorded, run {interdiff}")


def review_merge_base(core, a, root, base, head, *, required=True):
    result = core._landing_preflight.resolve_review_base(
        core, root, head, supplied=base, target_tip=getattr(a, "_target_tip", None), discover_ref=core._opt_str(a, "ref") or "",
    )
    if result.base:
        return result.base
    if required:
        raise ValueError(_unverified_review_base(core, a, root, base, head, result.merge_base, result.target_tip))
    return base


def print_review_base(base, resolved):
    if resolved != base:
        print(f"review base: {base} -> {resolved} (merge-base)")


def resolve_dispatch_base(core, a):
    if not (a.base and a.head):
        return
    root = core._opt_str(a, "repo_dir") or core._default_repo_dir()
    base, head = (core._review_commit(root, revision) for revision in (a.base, a.head))
    if base and head:
        resolved = review_merge_base(core, a, root, base, head, required=False)
        print_review_base(base, resolved)
        a.base = resolved


def reviewed_range(core, a, repo_dir, result, counts):
    review_head(core, a.head)
    if not core.COMMIT_SHA.fullmatch(a.base.lower()):
        raise ValueError(f"--base {a.base!r}: pass --base with the full reviewed base SHA and rerun review-round")
    base, head = (core._review_commit(repo_dir, revision) for revision in (a.base, a.head))
    if base and not head:
        candidate = core._sibling_module("orch_review_candidate").capture(core, a, repo_dir, base, result, counts)
        if candidate:
            return candidate
    for flag, value, commit in (("base", a.base, base), ("head", a.head, head)):
        if not commit:
            raise ValueError(f"--{flag} {value!r}: commit unavailable; point --repo-dir at a checkout containing "
                             f"{value!r} and rerun review-round")
    resolved = review_merge_base(core, a, repo_dir, base, head)
    print_review_base(base, resolved)
    base = resolved
    delta = core._review_commit(repo_dir, a.delta_from) if a.delta_from else None
    if a.delta_from and (not delta or delta == head or not core.COMMIT_SHA.fullmatch(a.delta_from.lower())):
        raise ValueError("pass a distinct reviewed commit SHA with --delta-from")
    pointers = review_evidence(core, a.evidence, a.report)
    dirty = a.dirty
    if not dirty and core._review_commit(repo_dir, "HEAD") == head:
        rc, status = core._git(repo_dir, "status", "--porcelain=v1", "--untracked-files=no")
        if rc != 0:
            raise ValueError("use a readable review checkout so its dirty-tree status can be recorded")
        dirty = bool(status.strip())
    return {"base": base, "head": head, "dirty": dirty,
            "evidence": pointers, **({"delta_from": delta} if delta else {})}


def _forge_base(core, a, root, ref, head, remotes):
    """Read the target tip from --forge-state as landing does when it names this item and head."""
    path = core._opt_str(a, "forge_state")
    if not path:
        return None
    try:
        state = core._read_json(os.path.expanduser(path))
    except (OSError, ValueError, RecursionError):
        state = None
    if head and isinstance(state, dict) and state.get("target") == ref and state.get("head") == head:
        tip = core._review_commit(root, state.get("base"))
        if not tip:
            fetch = core.shlex.join(("git", "-C", root, "fetch", remotes[0] if len(remotes) == 1 else "--all"))
            raise ValueError(f"cannot resolve forge base; run {fetch} and refresh --forge-state {core.shlex.quote(path)}")
        return tip
    if core._opt_bool(a, "cap") or core._opt_str(a, "cmd") == "select":
        raise ValueError(f"refresh --forge-state {core.shlex.quote(path)} for the reviewed --ref and --head")
    return None


def _base_branches(core, root, remotes, base, head):
    """Fetched branch tips that contain the base but not the head, such as a stacked PR's parent."""
    tips = {}
    for remote in remotes:
        rc, out = core._git(root, "--no-replace-objects", "for-each-ref", "--contains", base, "--no-contains", head,
                            "--format=%(objectname) %(refname)", f"refs/remotes/{remote}/")
        for tip, _, name in (line.partition(" ") for line in (out.splitlines() if rc == 0 else ())):
            if name != f"refs/remotes/{remote}/HEAD":
                tips.setdefault(tip, remote)
    return tips


def _policy_target(core, a, root):
    """Resolve the actual target for a ranged review, selection or cap decision."""
    ref = core._review_checkout_ref(root, core._opt_str(a, "ref") or "")
    head = core._review_commit(root, core._opt_str(a, "head") or "HEAD")
    base = core._opt_str(a, "base")
    commit = core._review_commit(root, base) if base else None
    rc, names = core._git(root, "remote")
    configured = names.splitlines() if not rc else []
    tip = _forge_base(core, a, root, ref, head, configured)
    if base and not commit:
        raise ValueError(f"cannot resolve base {base}; pass the full fetched commit SHA with --base")
    if tip:
        if commit and not resolve_on_target(core, root, commit, tip):
            raise ValueError("pass the verified forge merge-base with --base and refresh --forge-state")
        return tip, None
    remotes, tips = core._landing_preflight._fetched_default_tips(core, root, core.ForgeItem.parse(ref))
    default = next(iter(tips.items())) if len(tips) == 1 else None
    if commit and head and not (default and resolve_on_target(core, root, commit, default[0])):
        stacked = _base_branches(core, root, remotes, commit, head)
        if commit in stacked or len(stacked) == 1:
            return (commit, stacked[commit]) if commit in stacked else next(iter(stacked.items()))
        if configured:
            default = None
    if default:
        return default
    if not tips and not configured:
        return None, None
    git = core.shlex.join(("git", "-C", root))
    remote = core.shlex.quote((remotes or configured)[0])
    raise ValueError(f"cannot verify target policy; run {git} fetch {remote} and {git} remote set-head {remote} --auto")


def resolve_on_target(core, root, commit, tip):
    return core._landing_preflight.resolve_review_base(core, root, None, supplied=commit, target_tip=tip).on_target


def target_policy(core, a, root, *, tip=None, landing=False):
    """Keep the policy revision distinct from the merge base used for the diff."""
    remote = None
    if tip is None:
        if landing:
            tip, remote = core._landing_preflight._local_landing_range(
                core, a, root, optional=core._opt_str(a, "base") is not None)
        else:
            tip, remote = _policy_target(core, a, root)
    if not tip:
        return None, None, None
    loaded = core._load_repo_policy(root, check_fs=False, decode_errors="strict", base_tip=tip)
    if "Review-options" in loaded["invalid_fields"] and core._opt_bool(a, "text_only"):
        raise ValueError(f"repair Review-options value {loaded['fields'].get('Review-options')!r} in {loaded['source_rel']}")
    invalid = [key for key in core.REVIEW_GATE_FIELDS if key in loaded["invalid_fields"]]
    if invalid:
        raise ValueError(f"repair {', '.join(invalid)} in repo policy")
    if loaded["errors"]:
        raise ValueError("repair live base policy: " + core._shown(loaded["errors"][0], 180))
    return tip, remote, loaded


def review_policy(core, a, root):
    """Target policy for a ranged decision; a checkout without any remote keeps its own policy."""
    if not hasattr(a, "_target_policy"):
        tip, _, loaded = target_policy(core, a, root)
        if not tip and core._opt_bool(a, "cap"):
            return None
        a._target_tip = tip
        a._target_policy = loaded["parsed"] if loaded else core._project_options(
            root, strict_review=core._opt_bool(a, "text_only"))
    return a._target_policy


def round_policy(core, a, root, aliases):
    """Policy for a review round; a cap decided outside the named repository's checkout holds.

    An ordinary round recorded there keeps skill defaults as before, and land-check enforces the target cap.
    """
    policy = review_policy(core, a, root) if a.base or a.cap else core._project_options(root, strict_review=a.text_only)
    if policy is not None and (a.repo_dir or not a.repo or
                               core._log_repo(a, aliases, root) == core._log_repo(None, aliases, root, policy=policy)):
        return policy
    if a.cap or a.close_and_redesign:
        flags = (*(("--cap",) if a.cap else ()), *(("--close-and-redesign",) if a.close_and_redesign else ()))
        command = core._orch_command(a, "review-round", *flags, "--ref", a.ref, *(("--repo-name", a.repo) if a.repo else ()),
                                     preserve=("base", "head", "assets", "catalog", "ledger", "forge_state"))
        name = a.repo or "the target repository"
        raise ValueError(f'run {command} --repo-dir "$REPO_DIR" with a checkout of {name} as $REPO_DIR, '
                         "so its review policy decides the cap")
    return policy if a.base else {}


def promote(core, a, root, policy, base, head):
    if not base or not head or not getattr(a, "_target_tip", None) or core._opt_str(a, "risk") == "high":
        return
    if core._landing_check._landing_high_risk(core, a, root, policy, reviewed=(base, head)):
        a.risk = "high"
        print("risk promoted to high by target High risk rules")


def classified_range(core, a, root, policy, result, counts):
    row = core._review_range(a, root, result, counts)
    promote(core, a, root, policy, row.get("base"), row.get("head"))
    if core._opt_str(a, "risk"):
        row["risk"] = a.risk
    return row
