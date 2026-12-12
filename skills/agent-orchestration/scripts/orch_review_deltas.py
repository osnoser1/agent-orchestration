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


def _intermediate_delta_ranges(core, repo_dir, rows, base, start, end):
    if not repo_dir or start == end or not all(
        isinstance(sha, str) and core.COMMIT_SHA.fullmatch(sha) for sha in (start, end)
    ):
        return set()
    candidates = {row.get("head") for row in rows if row.get("base") == base and row.get("dirty") is False
                  and row.get("head") not in (start, end) and row.get("result") in core.REVIEW_RESULTS[1:]}
    if not candidates:
        return set()
    rc, commits = core._git(repo_dir, "--no-replace-objects", "rev-list", "--ancestry-path", f"{start}..{end}")
    if rc:
        raise ValueError(f"restore the Git history for delta {start}..{end} and retry")
    return {(base, sha) for sha in candidates.intersection(commits.splitlines())}


def _delta_coverage(core, repo_dir, rows, earlier, base, start, end):
    ranges, history = _review_delta_history(earlier, base, start)
    ranges.update(_intermediate_delta_ranges(core, repo_dir, rows, base, start, end))
    for row in history:
        if delta := row.get("delta_from"):
            ranges.update(_intermediate_delta_ranges(core, repo_dir, rows, row["base"], delta, row["head"]))
    return ranges, history


def _delta_review_requirements(core, rows, n, row, options, rebase_errors, *, repo_dir=None, historical=False):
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
    return {prior["run_id"] for i, prior in rows
            if (not historical or i < n) and (prior.get("base"), prior.get("head")) in ranges
            and prior.get("dirty") is False and prior.get("run_id")
            and core._review_outcome(prior, i, options) not in ("clean", "nonblocking")
            and prior["run_id"] not in resolved}


def _pending_delta_findings(core, repo_dir, rows, source, options, rebase_errors, *, end=None):
    base, head = source
    delta = {"base": base, "head": end or head, "delta_from": head}
    required = _delta_review_requirements(core, rows, None, delta, options, rebase_errors, repo_dir=repo_dir)
    return sorted(required)
