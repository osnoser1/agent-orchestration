"""Find blocking reviews recorded after approval of a wider Git range.

Findings on wider or partially overlapping ranges are intentionally ignored.
"""

from functools import cache


def _first_review(evidence, matching):
    """Follow same-base deltas back to the review they relied on."""
    earliest = matching[0][0]
    direct = {n for n, _ in matching}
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


def _commit_reader(core, repo_dir):
    @cache
    def commits(base, head):
        rc, output = core._git(repo_dir, "--no-replace-objects", "rev-list", f"{base}..{head}")
        if rc:
            _, shallow = core._git(repo_dir, "--no-replace-objects", "rev-parse", "--is-shallow-repository")
            flag = "--unshallow" if shallow.strip() == "true" else "--all"
            fetch = core.shlex.join(("git", "-C", repo_dir, "fetch", flag))
            raise ValueError(f"restore Git history for {base}..{head} with {fetch} and retry")
        return frozenset(output.splitlines())

    return commits


def _pending(core, evidence, matching, destination, target, commits, cutoff):
    start = max(cutoff, _first_review(evidence, matching))
    direct = {n for n, _ in destination}
    full, fixes = [], []
    for n, row in reversed(evidence.verified):
        if n <= start:
            break
        if row.get("dirty") is not False:
            continue
        examined = row["base"], row["head"]
        if core._review_ranges._last_full_review(core, [(n, row)], evidence.options):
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
        if any(row.get("run_id") in runs and commits(*review) <= commits(*target) for review, runs in fixes):
            continue
        yield n, row


def inherited_findings(core, evidence, groups, findings, covers_range):
    matching, _, _, target = groups[0]
    if target:
        commits = _commit_reader(core, evidence.repo_dir)
        # An intermediate full review can clear a rebased finding only if the
        # reviewed chain kept every commit in the finding range unchanged.
        verified = dict(evidence.verified)
        chain = {source for _, _, _, source in groups}
        cutoff = core._review_ranges._last_full_review(core, [
            (n, row) for n, row in matching if (row["base"], row["head"]) == target
        ], evidence.options)
        for earlier, destination, through, source in groups:
            if earlier:
                for n, row in _pending(core, evidence, earlier, destination, source, commits, cutoff):
                    if source != target and n < through:
                        review = verified[through]
                        examined = review["base"], review["head"]
                        if examined in chain and covers_range((row["base"], row["head"]), examined):
                            continue
                    findings[n] = dict(row, _landing_target=target)
    return [findings[n] for n in sorted(findings)]


def recovery_commands(core, a, repo_dir, repo, ref, rows, *, fix=False):
    affected = {}
    for row in rows:
        base, head = row.get("base"), row.get("head")
        run = row.get("run_id")
        if not base or not run:
            continue
        target = row.get("_landing_target")
        if target and (base != target[0] or head == target[1]):
            return [core._review_fix_command(a, repo_dir, repo, ref, *target)]
        if fix:
            key = base, None, head
        elif target:
            key = base, target[1], head
        else:
            key = base, head, None
        affected.setdefault(key, set()).add(run)
    return [core._review_fix_command(a, repo_dir, repo, ref, base, head, delta=delta, resolves=sorted(runs))
            for (base, head, delta), runs in affected.items()]
