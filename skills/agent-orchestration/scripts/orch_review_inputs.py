"""Validation and diagnostics for reviewed commits and evidence."""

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


def review_merge_base(core, root, base, head):
    resolved = core._landing_preflight._landing_merge_base(core, root, base, head)
    if not resolved:
        fetch = core.shlex.join(("git", "-C", root, "fetch", "--all"))
        raise ValueError(f"no unique merge-base for {base}..{head}; run {fetch}, then retry with a base "
                         "on the reviewed target history that has a unique merge-base with --head")
    return resolved


def resolve_dispatch_base(core, a):
    if not core._opt_bool(a, "final_review") or not (a.base and a.head):
        return
    root = core._opt_str(a, "repo_dir") or core._default_repo_dir()
    base, head = (core._review_commit(root, revision) for revision in (a.base, a.head))
    if base and head:
        resolved = review_merge_base(core, root, base, head)
        if resolved != base:
            print(f"review base: {base} -> {resolved} (merge-base)")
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
    resolved = review_merge_base(core, repo_dir, base, head)
    if resolved != base:
        print(f"review base: {base} -> {resolved} (merge-base)")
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
