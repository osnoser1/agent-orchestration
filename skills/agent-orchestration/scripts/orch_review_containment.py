"""Find blocking reviews recorded after approval of a wider Git range.

Findings on wider or partially overlapping ranges are intentionally ignored.
"""

from functools import cache


def _first_review(evidence, groups):
    """Follow deltas and verified range transitions back to the original review."""
    # The predecessor groups include patch-equivalent sources, even when
    # no earlier review names the exact old head of a range-diff receipt.
    direct = {n for matching, _, _, _ in groups for n, _ in matching}
    earliest = min(direct)
    needed = set()
    for n, row in reversed(evidence.verified):
        if row.get("dirty") is not False:
            continue
        if n not in direct and (row["base"], row.get("head")) not in needed:
            continue
        earliest = n
        if row.get("delta_from") and not evidence.core._has_range_diff(row):
            needed.add((row["base"], row["delta_from"]))
    return earliest


def _commit_reader(core, repo_dir, full_review):
    @cache
    def commits(base, head):
        rc, output = core._git(repo_dir, "--no-replace-objects", "rev-list", f"{base}..{head}")
        if rc:
            _, shallow = core._git(repo_dir, "--no-replace-objects", "rev-parse", "--is-shallow-repository")
            flag = "--unshallow" if shallow.strip() == "true" else "--all"
            fetch = core.shlex.join(("git", "-C", repo_dir, "fetch", flag))
            command = full_review()
            message = (f"restore Git history for {base}..{head} with {fetch} and retry, "
                       f"or re-review the full landing range and record with {command}")
            raise ValueError(core._sibling_module("orch_review_plan").Advice(message, command))
        return frozenset(output.splitlines())

    return commits


def _pending(core, evidence, destination, target, commits, start):
    direct = {n for n, _ in destination}
    full, fixes = [], []
    for n, row in reversed(evidence.verified):
        if n <= start:
            break
        if row.get("dirty") is not False:
            continue
        examined = row["base"], row["head"]
        is_full = core._review_ranges._last_full_review(core, [(n, row)], evidence.options)
        if (is_full or row.get("resolves")) and evidence.qualifies(n, row, enclosing=target):
            if is_full:
                full.append(examined)
            if row.get("resolves"):
                fixes.append((examined, row["resolves"]))
        if n in direct or core._review_outcome(row, n, evidence.options) in ("clean", "nonblocking"):
            continue
        source = commits(*examined)
        if not source or not source <= commits(*target):
            continue
        if any(source <= commits(*review) <= commits(*target) for review in full):
            continue
        if any(core._runs.key(row.get("run_id")) in runs and commits(*review) <= commits(*target) for review, runs in fixes):
            continue
        yield n, row


def inherited_findings(core, evidence, groups, findings, covers_range, full_review):
    matching, _, _, target = groups[0]
    if target and evidence.findings:
        commits = _commit_reader(core, evidence.repo_dir, full_review)
        # An intermediate full review can clear a rebased finding only if the
        # reviewed chain kept every commit in the finding range unchanged.
        verified = dict(evidence.verified)
        chain = {source for _, _, _, source in groups}
        cutoff = core._review_ranges._last_full_review(core, [
            (n, row) for n, row in matching if (row["base"], row["head"]) == target
            and evidence.qualifies(n, row, enclosing=target)
        ], evidence.options)
        start = max(cutoff, _first_review(evidence, groups))
        for earlier, destination, through, source in groups:
            if earlier:
                for n, row in _pending(core, evidence, destination, source, commits, start):
                    if source != target and n < through:
                        review = verified[through]
                        examined = review["base"], review["head"]
                        # The rebase walk already requires an identified independent
                        # reviewer for an intermediate cutoff. The current head and
                        # the source itself use the eligibility checks above.
                        if (examined in chain and examined not in (target, source)
                                and covers_range((row["base"], row["head"]), examined)):
                            continue
                    findings[n] = dict(row, _landing_target=target)
    return [findings[n] for n in sorted(findings)]


def recovery_commands(core, a, repo_dir, repo, ref, rows, *, fix=False, current=None, verified=()):
    commands = []
    if current:
        sources = core._sibling_module("orch_merge_review")._reviewed_merge_sources(core, repo_dir, current, verified)
        fixes = {row["run_id"] for row in rows if (row["base"], row["head"]) in sources
                 and core._review_rounds._resolution_target(core, row)}
        if fixes:
            commands.append(core._review_fix_command(a, repo_dir, repo, ref, *current, resolves=sorted(fixes)))
            rows = [row for row in rows if core._runs.key(row.get("run_id")) not in fixes]
    affected = {}
    for row in rows:
        base, head = row.get("base"), row.get("head")
        run = row.get("run_id")
        if not base or not run:
            continue
        target = row.get("_landing_target")
        if target and (base != target[0] or head == target[1]):
            return [*commands, core._review_fix_command(a, repo_dir, repo, ref, *target)]
        if fix:
            key = base, None, head
        elif target:
            key = base, target[1], head
        else:
            key = base, head, None
        affected.setdefault(key, set()).add(run)
    commands.extend(core._review_fix_command(a, repo_dir, repo, ref, base, head, delta=delta, resolves=sorted(runs))
                    for (base, head, delta), runs in affected.items())
    return commands
