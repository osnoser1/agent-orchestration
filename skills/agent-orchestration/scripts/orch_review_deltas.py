"""Git ranges and finding requirements for review deltas."""


def _review_delta_history(earlier_rows, base, predecessor):
    """Walk explicit review edges in ledger order without borrowing later evidence."""
    ranges = {(base, predecessor)}
    history = []
    for row in reversed(earlier_rows):
        examined = row.get("base"), row.get("head")
        if examined not in ranges or row.get("dirty") is not False:
            continue
        history.append(row)
        if delta := row.get("delta_from"):
            ranges.add((examined[0], delta))
        if row.get("scope") == "merge-resolution" and row.get("result") == "clean":
            ranges.add((row.get("old_base"), row.get("old_head")))
    return ranges, history


def _delta_commits(core, repo_dir, start, end):
    if not repo_dir or start == end or not all(
        isinstance(sha, str) and core.COMMIT_SHA.fullmatch(sha) for sha in (start, end)
    ):
        return set()
    rc, commits = core._git(repo_dir, "--no-replace-objects", "rev-list", "--ancestry-path", f"{start}..{end}")
    if rc:
        fetch = core.shlex.join(("git", "-C", repo_dir, "fetch", "--all"))
        raise ValueError(f"restore the Git history for delta {start}..{end} with {fetch} and retry")
    return set(commits.splitlines())


def _intermediate_delta_ranges(core, repo_dir, rows, base, start, end):
    candidates = {row.get("head") for row in rows if row.get("base") == base and row.get("dirty") is False
                  and row.get("head") not in (start, end) and row.get("result") in core.REVIEW_RESULTS[1:]}
    if not candidates:
        return set()
    return {(base, sha) for sha in candidates.intersection(_delta_commits(core, repo_dir, start, end))}


def _contained_delta_resolutions(core, repo_dir, earlier, options, base, start, end):
    fixes = [(n, row) for n, row in earlier
             if row.get("base") == base and row.get("delta_from") and row.get("resolves")
             and not row.get("_implementer_run")
             and core._review_rounds._resolution_source_ready(core, row, n, options)]
    if not fixes:
        return set()
    commits = _delta_commits(core, repo_dir, start, end)
    intermediate = commits - {end}
    if not intermediate:
        return set()
    findings = {row["run_id"]: (n, row["head"]) for n, row in earlier
                if row.get("base") == base and row.get("head") in intermediate
                and core._review_rounds._resolution_target(core, row)}
    resolved = set()
    for n, fix in fixes:
        first, last = fix["delta_from"], fix["head"]
        if (first != start and first not in intermediate) or last not in commits:
            continue
        targets = {run: findings[run][1] for run in fix["resolves"]
                   if run in findings and findings[run][0] < n}
        if not targets:
            continue
        reviewed = _delta_commits(core, repo_dir, first, last)
        if last in reviewed:
            resolved.update(run for run, head in targets.items() if head == first or head in reviewed)
    return resolved


def _delta_coverage(core, repo_dir, rows, earlier, base, start, end):
    ranges, history = _review_delta_history(earlier, base, start)
    ranges.update(_intermediate_delta_ranges(core, repo_dir, rows, base, start, end))
    for row in history:
        if delta := row.get("delta_from"):
            ranges.update(_intermediate_delta_ranges(core, repo_dir, rows, row["base"], delta, row["head"]))
    return ranges, history


def _delta_review_requirements(core, rows, n, row, options, rebase_errors, *, repo_dir=None, historical=False):
    """Return outstanding findings and resolutions borrowed from contained deltas."""
    base, delta = row["base"], row["delta_from"]
    earlier = [(i, prior) for i, prior in rows if (n is None or i < n) and i not in rebase_errors]
    candidates = earlier if historical else rows
    ranges, history = _delta_coverage(core, repo_dir, [prior for _, prior in candidates],
                                      [prior for _, prior in earlier], base, delta, row["head"])
    if not historical:
        for i, prior in rows:
            if (prior.get("base"), prior.get("head")) in ranges:
                core._review_ranges._invalid_range_diff_findings(core, i, prior, rebase_errors)
    history_ids = {id(prior) for prior in history}
    resolved = {run for i, prior in earlier if id(prior) in history_ids and prior.get("resolves")
                and core._review_outcome(prior, i, options) in ("clean", "nonblocking") for run in prior["resolves"]}
    nested = _contained_delta_resolutions(core, repo_dir, earlier, options, base, delta, row["head"])
    for i, prior in earlier:
        if id(prior) in history_ids and (start := prior.get("delta_from")):
            nested.update(_contained_delta_resolutions(core, repo_dir, [(m, r) for m, r in earlier if m < i],
                                                       options, prior["base"], start, prior["head"]))
    resolved.update(nested)
    required = {prior["run_id"] for i, prior in rows
                if (not historical or i < n) and (prior.get("base"), prior.get("head")) in ranges
                and prior.get("dirty") is False and prior.get("run_id")
                and core._review_outcome(prior, i, options) not in ("clean", "nonblocking")
                and prior["run_id"] not in resolved}
    return required, nested


def _pending_delta_findings(core, repo_dir, rows, source, options, rebase_errors, *, end=None):
    base, head = source
    delta = {"base": base, "head": end or head, "delta_from": head}
    required, _ = _delta_review_requirements(core, rows, None, delta, options, rebase_errors, repo_dir=repo_dir)
    return sorted(required)


def _linear_delta(core, repo_dir, start, end):
    rc, parents = core._git(repo_dir, "--no-replace-objects", "rev-list", "--first-parent", "--parents",
                            f"{start}..{end}")
    commits = [line.split() for line in parents.splitlines()]
    return (rc == 0 and bool(commits) and commits[-1][-1] == start
            and all(len(commit) == 2 for commit in commits))


def _has_delta_predecessor(rows, n, row, errors):
    return any(m < n and m not in errors and prior.get("base") == row["base"]
               and prior.get("head") == row["delta_from"] and prior.get("dirty") is False
               for m, prior in rows)


def _landing_delta_reviews(core, rows, matching, options, rebase_errors, *, record_delta=None, repo_dir=None):
    eligible, pending = [], None
    for n, row in matching:
        delta = row.get("delta_from")
        if not delta or core._review_outcome(row, n, options) not in ("clean", "nonblocking"):
            eligible.append((n, row))
            continue
        if not _has_delta_predecessor(rows, n, row, rebase_errors):
            pending = n, row, None
            continue
        # Include findings from concurrent reviews recorded after this delta.
        required, _ = _delta_review_requirements(core, rows, n, row, options, rebase_errors, repo_dir=repo_dir)
        if required.difference(row.get("resolves", ())):
            pending = n, row, required
        else:
            eligible.append((n, row))
    if not eligible and pending:
        n_pending, row, runs = pending
        if record_delta is not None:
            raise ValueError(record_delta(n_pending, row, None if runs is None else sorted(runs)))
        if runs is None:
            raise ValueError(f"restore the review of {row['delta_from']} or record a full review of "
                             f"{row['base']}..{row['head']}")
        flags = " ".join(f"--resolves {core.shlex.quote(run)}" for run in sorted(runs))
        raise ValueError(f"re-review from --delta-from {row['delta_from']} and record a clean round with {flags}")
    return core._unresolved_reviews(eligible)
