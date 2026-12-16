"""Evidence inherited across reviewed ranges."""

import hashlib
import re
import subprocess


def dropped_base_merge(core, root, base, old_merges, new_merges):
    """Only a single automatic merge of the old base may disappear from range-diff."""
    missing = old_merges - new_merges
    if len(missing) != 1 or new_merges - old_merges:
        return False
    merge = next(iter(missing))
    rc, parents = core._git(root, "--no-replace-objects", "rev-list", "--parents", "-n", "1", merge)
    pair = parents.split()[1:]
    if rc or len(pair) != 2 or pair[1] != base:
        return False
    rc, _ = core._git(root, "--no-replace-objects", "merge-base", "--is-ancestor", pair[0], base)
    if rc != 1:
        return False
    try:
        return core._sibling_module("orch_merge_review")._remerge_empty(core, root, merge)
    except ValueError:
        return False


def _review_patch_id(core, root, base, head, *, files=None):
    if not core._review_commit(root, base) or not core._review_commit(root, head):
        return None
    return patch_pair(root, base, head, files=files) or None


def verbatim_patch_ids(root):
    """Whether this Git has `patch-id --verbatim` (2.39+); asked only after a failed read."""
    try:
        return subprocess.run(["git", "patch-id", "--verbatim"], input=b"", cwd=root, capture_output=True).returncode == 0
    except OSError:
        return False


def patch_pair(root, base, head, *, files=None):
    """Verified endpoints only. An empty tuple means an empty diff, None a failed read."""
    try:
        diff = subprocess.run(
            ["git", "--no-replace-objects", "diff", "--no-ext-diff", "--no-textconv", "--no-color", "--no-renames",
             "--binary", "--full-index", "--src-prefix=a/", "--dst-prefix=b/", "--unified=3",
             "--submodule=short", "--ignore-submodules=none", base, head, "--"],
            cwd=root, capture_output=True, check=True,
        ).stdout
        if not diff:
            return ()
        # Stable patch IDs normally ignore whitespace. Verbatim mode retains it.
        out = subprocess.run(["git", "patch-id", "--verbatim"], input=diff, cwd=root,
                             capture_output=True, check=True).stdout.split()
    except (OSError, subprocess.CalledProcessError):
        return None
    if len(out) != 2:
        return None
    # Git omits some patch detail even in verbatim mode, such as EOF markers.
    # Compare it too, ignoring blob IDs and hunk positions that can change on rebase.
    normalized = re.sub(rb"(?m)^index [0-9a-f]+\.\.[0-9a-f]+(?: [0-7]+)?\n", b"", diff)
    normalized = re.sub(rb"(?m)^@@ -[0-9]+(,[0-9]+)? \+[0-9]+(,[0-9]+)? @@", rb"@@ -0\1 +0\2 @@", normalized)
    if files is not None:
        for section in re.split(rb"(?m)^diff --git ", normalized)[1:]:
            header, _, body = section.partition(b"\n")
            match = re.fullmatch(rb"a/(.+) b/\1", header)
            files[match[1] if match else header] = hashlib.sha256(body).digest()
    return out[0], hashlib.sha256(normalized).digest()

def _rebase_review_command(core, a, repo_dir, repo, ref, old, base, head, author, *, merge=False, delta=None):
    args = ["--repo-dir", repo_dir, "--repo", repo, "--ref", ref,
            "--base", base, "--head", head, "--merge-from" if merge else "--rebase-from", "..".join(old)]
    result = '--result "$REVIEW_RESULT"'
    if delta:
        args.extend(("--delta-from", delta))
        result = '--from-report "$REVIEW_REPORT_FILE"'
    dynamic = f' --run-id "$REVIEW_RUN_ID" --reviewer "$REVIEWER" {result} --evidence "$REVIEW_EVIDENCE"'
    if author:
        args.extend(("--implementer", author["model"]))
    else:
        dynamic = ' --implementer "$IMPLEMENTER"' + dynamic
    return core._orch_command(a, "review-round", *args, preserve=("assets", "catalog", "ledger")) + dynamic

def _invalid_range_diff_findings(core, n, row, errors):
    if n in errors and row.get("result") != "clean":
        run = core._shown(row.get("run_id") or "unrecorded", 100)
        raise ValueError(f"repair the malformed review round {run} with findings; {errors[n]}")

def _identified_review_run(core, row):
    run = row.get("run_id")
    reviewer = row.get("provider"), row.get("model"), row.get("effort")
    return (isinstance(run, str) and core._runs.key(run) and row.get("role") == "reviewer"
            and all(isinstance(value, str) for value in reviewer)
            and core._parse_pme("{}:{}@{}".format(*reviewer)) is not None)

def _last_full_review(core, reviews, options, *, require_identified_run=False):
    return max((n for n, row in reviews
                if not row.get("delta_from") and not core._has_range_diff(row) and core._review_row_shape(row)
                and ((row.get("result") == "clean"
                      and not row.get("_implementer_run")
                      and (not require_identified_run or _identified_review_run(core, row))) or
                     (_identified_review_run(core, row) and not row.get("_implementer_run")
                      and row.get("result") == "findings" and row.get("_cap_round", n) >= options["max_rounds"]
                      and core._review_outcome(row, n, options) == "nonblocking"
                      and set(row["finding_classes"]) == {"follow-up"}))), default=0)

def _inherited_review_findings(core, bound, matching, rebase_errors, matches_range, options, covers_range, *,
                               record_delta=None, merge_prefix=None, repo_dir=None, evidence=None, target=None, full_review=None):
    evidence = evidence or core._review_deltas._DeltaEvidence(core, repo_dir, bound, options, rebase_errors)
    cutoff = _last_full_review(core, matching, options)
    delta_groups = [(matching, matching, cutoff, target)]
    findings = {}
    if any(core._has_range_diff(row) for _, row in bound):
        delta_groups.extend(_rebase_predecessor_groups(
            core, bound, matching, rebase_errors, matches_range, options, cutoff, findings, record_delta, merge_prefix, evidence,
        ))
    findings.update(_inherited_delta_findings(core, bound, delta_groups, rebase_errors, matches_range, options, covers_range,
                                              {n for n, _ in matching}, evidence))
    inherited = core._sibling_module("orch_review_containment").inherited_findings(
        core, evidence, delta_groups, findings, covers_range, full_review,
    )
    if inherited and len(delta_groups) > 1:
        return _unresolved_merge_findings(core, matching, evidence, inherited)
    return inherited


def _unresolved_merge_findings(core, matching, evidence, inherited):
    merge = core._sibling_module("orch_merge_review")
    pending = {row.get("run_id"): (row["base"], row["head"]) for row in inherited}
    resolved = set()
    for n, fix in matching:
        runs = pending.keys() & set(fix.get("resolves", ()))
        if not runs or fix.get("delta_from") or core._has_range_diff(fix):
            continue
        earlier = [row for m, row in evidence.verified if m < n]
        sources = merge._reviewed_merge_sources(core, evidence.repo_dir, (fix["base"], fix["head"]), earlier)
        resolved.update(run for run in runs if pending[run] in sources)
    return [row for row in inherited if core._runs.key(row.get("run_id")) not in resolved]

def _after_final_review(core, reviews, target):
    final = max((n for n, row in reviews if row.get("cap_decision") == "land"
                 and (row["base"], row["head"]) == target and not row.get("_implementer_run")
                 and _identified_review_run(core, row)), default=0)
    return [(n, row) for n, row in reviews if n >= final]

def _rebase_predecessor_groups(core, bound, matching, rebase_errors, matches_range, options, cutoff, findings,
                               record_delta, merge_prefix, evidence):
    cutoffs = dict.fromkeys((n for n, _ in matching), cutoff)
    delta_resolutions = {}
    # Edges only point to earlier rows. Visit each row after collecting coverage from later rows.
    for n, row in reversed(bound):
        if n not in cutoffs:
            continue
        cutoff = cutoffs[n]
        if row.get("scope") in ("range-diff", "merge-resolution"):
            source = row["old_base"], row["old_head"]
            prefix_heads = merge_prefix(row) if merge_prefix else set()
            source_reviews = []
            for m, prior in bound:
                examined = prior["base"], prior.get("head")
                if examined[1] in prefix_heads or matches_range(examined, source):
                    _invalid_range_diff_findings(core, m, prior, rebase_errors)
                    if m not in rebase_errors and prior.get("dirty") is False:
                        source_reviews.append((m, prior))
            source_reviews = _after_final_review(core, source_reviews, source)
            unresolved = core._review_deltas._landing_delta_reviews(core, bound, source_reviews, options, rebase_errors, record_delta=record_delta, evidence=evidence)
            fixes = delta_resolutions.get(n, set()) if row["scope"] == "merge-resolution" else set()
            findings.update((m, prior) for m, prior in unresolved
                            if core._runs.key(prior.get("run_id")) not in fixes
                            and core._review_outcome(prior, m, options) not in ("clean", "nonblocking"))
            # Later source reviews can resolve findings but cannot supply coverage for the rebase.
            earlier_source = [(m, prior) for m, prior in source_reviews if m < n]
            earlier_cutoff = max(cutoff, _last_full_review(core, earlier_source, options, require_identified_run=True))
            for m, _ in earlier_source:
                cutoffs[m] = max(cutoffs.get(m, 0), earlier_cutoff)
                if fixes:
                    delta_resolutions.setdefault(m, set()).update(fixes)
            yield earlier_source, source_reviews, max(cutoff, _last_full_review(core, source_reviews, options)), source
        elif delta := row.get("delta_from"):
            fixes = delta_resolutions.get(n, set())
            if row.get("resolves") and core._review_outcome(row, n, options) in ("clean", "nonblocking"):
                required, _ = core._review_deltas._delta_review_requirements(core, bound, n, row, options, rebase_errors, evidence=evidence)
                if required.issubset(row["resolves"]):
                    fixes = fixes.union(row["resolves"])
            # Same-base deltas can also rely on coverage inherited through a rebase.
            for m, prior in bound:
                if (m < n and m not in rebase_errors and prior.get("dirty") is False
                        and (prior["base"], prior.get("head")) == (row["base"], delta)):
                    cutoffs[m] = max(cutoffs.get(m, 0), cutoff)
                    delta_resolutions.setdefault(m, set()).update(fixes)

def _delta_predecessors(core, bound, matching, by_range, options, rebase_errors, cutoff, evidence):
    pending = [(n, row, True, False) for n, row in matching]
    seen, predecessors, intermediate, resolved = set(), {}, {}, set()
    while pending:
        n, row, established, later_delta = pending.pop()
        if (n, established, later_delta) in seen:
            continue
        seen.add((n, established, later_delta))
        delta = row.get("delta_from")
        if not delta or delta == row.get("head") or not core._review_row_shape(row):
            continue
        source = row["base"], delta
        earlier = [(m, prior) for m, prior in by_range.get(source, ()) if m < n]
        if not earlier:
            continue
        # A round with findings can expose predecessors even when it leaves work for a later delta.
        has_findings = row.get("result") in ("findings", "regression", "design-gap")
        if established or not has_findings:
            required, nested_fixes = core._review_deltas._delta_review_requirements(
                core, bound, n, row, options, rebase_errors, evidence=evidence, historical=True,
            )
            if required.difference(row.get("resolves", ())):
                if not has_findings and n < cutoff and not later_delta:
                    continue
                established = False
            if established:
                resolved.update(nested_fixes)
        predecessors[source] = predecessors.get(source, False) or established
        for examined in evidence.intermediate_ranges(*source, row["head"], verified=True):
            intermediate[examined] = intermediate.get(examined, False) or established
        pending.extend((m, prior, established, later_delta or n > cutoff) for m, prior in earlier)
    return predecessors, intermediate, resolved

def _inherited_delta_findings(core, bound, groups, rebase_errors, matches_range, options, covers_range,
                              current_reviews, evidence):
    by_range = {}
    for n, row in bound:
        if n not in rebase_errors and row.get("dirty") is False:
            by_range.setdefault((row["base"], row.get("head")), []).append((n, row))

    rows_by_number = dict(bound)
    related, established_related, coverage, resolved = {}, {}, [], set()
    for matching, destination, cutoff, _ in groups:
        predecessors, intermediate, nested_fixes = _delta_predecessors(core, bound, matching, by_range, options, rebase_errors, cutoff, evidence)
        if not predecessors:
            continue
        resolved.update(nested_fixes)
        has_established_coverage = any(predecessors.values())
        for n, row in destination:
            if (row.get("resolves") and core._review_row_shape(row)
                    and core._review_outcome(row, n, options) in ("clean", "nonblocking")):
                related[n] = row
                if has_established_coverage:
                    established_related[n] = row
        coverage.extend((source, cutoff, established, False) for source, established in predecessors.items())
        coverage.extend((source, cutoff, established, True) for source, established in intermediate.items())

    for n, row in bound:
        if n in rebase_errors or row.get("dirty") is not False:
            continue
        examined = row["base"], row.get("head")
        outcome = core._review_outcome(row, n, options)
        ready = outcome in ("clean", "nonblocking")
        if ready and not row.get("resolves"):
            continue
        # A full review supersedes earlier findings. Only blocking findings carry forward.
        for source, cutoff, established, skipped in coverage:
            matches = (examined == source and not ready) if skipped else matches_range(examined, source)
            if not matches:
                continue
            reviewed = rows_by_number.get(cutoff, {})
            regression = "regression-vs-base" in (row.get("finding_classes") or {})
            covered = (n <= cutoff and not ready and (not regression or reviewed.get("result") == "clean")
                       and (cutoff in current_reviews
                            or covers_range(source, (reviewed.get("base"), reviewed.get("head")))))
            if ready or not covered:
                related[n] = row
                if established:
                    established_related[n] = row
                    break
    # Evidence reached only through rounds with unresolved findings cannot clear established holds.
    unresolved = dict(core._unresolved_reviews(sorted(established_related.items())))
    unresolved.update(core._unresolved_reviews(sorted(related.items())))
    return [(n, row) for n, row in sorted(unresolved.items())
            if core._runs.key(row.get("run_id")) not in resolved and core._review_outcome(row, n, options) not in ("clean", "nonblocking")]

def _review_fix_command(core, a, repo_dir, repo, ref, base=None, head=None, *, delta=None, rebase=None,
                        resolves=(), amend=None):
    args = ["--repo-dir", repo_dir, *(("--repo", repo) if repo else ()), "--ref", ref]
    if amend:
        args.extend(("--run-id", amend))
    else:
        if base:
            args.extend(("--base", base))
        if head:
            args.extend(("--head", head))
        if delta:
            args.extend(("--delta-from", delta))
        if rebase:
            args.extend(("--rebase-from", "..".join(rebase)))
    command = core._orch_command(a, "review-round", *args, preserve=("assets", "catalog", "ledger"))
    if not amend:
        if not base:
            command += ' --base "$REVIEW_BASE"'
        if not head:
            command += ' --head "$REVIEW_HEAD"'
        command += ' --from-report "$REVIEW_REPORT_FILE"'
    for run in resolves:
        command += " --resolves " + core.shlex.quote(run)
    if not amend:
        command += ' --run-id "$REVIEW_RUN_ID" --evidence "$REVIEW_EVIDENCE" --reviewer "$REVIEWER" --implementer "$IMPLEMENTER"'
    return command

def _text_only_delta(core, repo_dir, paths, examined, target):
    if not paths or examined[0] != target[0] or not all((*examined, *target)):
        return False
    prior, current = examined[1], target[1]
    return (prior != current
            and core._git(repo_dir, "--no-replace-objects", "merge-base", "--is-ancestor", prior, current)[0] == 0
            and not core._review_deltas._non_text_delta(core, repo_dir, prior, current, paths))

def _report_text_only_ranges(core, text_ranges, base, head):
    for line in core._capped([f"review evidence: text-only delta {old_base}..{old_head} -> {base}..{head}"
                              for old_base, old_head in sorted(text_ranges)]):
        print(line)

def _review_decisions(core, reviews, options):
    ready, blocked = [], []
    blocks_landing = core._sibling_module("orch_review_policy").blocks_landing
    for n, row in reviews:
        if blocks_landing(core, row, n, options):
            blocked.append(row)
        elif not row.get("_implementer_run"):
            ready.append((n, row))
    return ready, blocked
