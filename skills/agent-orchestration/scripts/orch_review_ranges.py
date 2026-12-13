"""Reviewed commit ranges and evidence carried across changes."""

import functools
import hashlib
import re
import subprocess


def _review_range(core, a, repo_dir):
    if a.merge_from is not None and (a.rebase_from is not None or a.delta_from is not None):
        raise ValueError("use --merge-from without --rebase-from or --delta-from")
    if a.base is None:
        if a.rebase_from is not None or a.merge_from is not None or a.delta_from or a.evidence or a.dirty:
            raise ValueError("pass --base SHA and --head SHA for range evidence")
        return {}
    core._sibling_module("orch_review_inputs").review_head(core, a.head)
    if not core.COMMIT_SHA.fullmatch(a.base.lower()):
        raise ValueError(f"--base {a.base!r}: pass --base with the full reviewed base SHA and rerun review-round")
    base, head = (core._review_commit(repo_dir, revision) for revision in (a.base, a.head))
    for flag, value, commit in (("base", a.base, base), ("head", a.head, head)):
        if not commit:
            raise ValueError(f"--{flag} {value!r}: commit unavailable; point --repo-dir at a checkout containing "
                             f"{value!r} and rerun review-round")
    delta = core._review_commit(repo_dir, a.delta_from) if a.delta_from else None
    if a.delta_from and (not delta or delta == head or not core.COMMIT_SHA.fullmatch(a.delta_from.lower())):
        raise ValueError("pass a distinct reviewed commit SHA with --delta-from")
    pointers = core._sibling_module("orch_review_inputs").review_evidence(core, a.evidence, a.report)
    dirty = a.dirty
    if not dirty and core._review_commit(repo_dir, "HEAD") == head:
        rc, status = core._git(repo_dir, "status", "--porcelain=v1", "--untracked-files=no")
        if rc != 0:
            raise ValueError("use a readable review checkout so its dirty-tree status can be recorded")
        dirty = bool(status.strip())
    return {"base": base, "head": head, "dirty": dirty,
            "evidence": pointers, **({"delta_from": delta} if delta else {})}


def _review_patch_id(core, root, base, head):
    if not core._review_commit(root, base) or not core._review_commit(root, head):
        return None
    try:
        diff = subprocess.run(
            ["git", "--no-replace-objects", "diff", "--no-ext-diff", "--no-textconv", "--no-color", "--no-renames",
             "--binary", "--full-index", "--src-prefix=a/", "--dst-prefix=b/", "--unified=3",
             "--submodule=short", "--ignore-submodules=none", base, head, "--"],
            cwd=root, capture_output=True, check=True,
        ).stdout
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
    return out[0], hashlib.sha256(normalized).digest()


class _RangeDiffScopeNeeded(ValueError):
    def __init__(self, base, head):
        self.base = base
        self.head = head


def _range_diff_author(core, author_for, catalog, base, head):
    author = author_for(base, head)
    family = core._receipt_family(catalog, author)
    if not family or author.get("role") not in ("implementer", "orchestrator"):
        raise _RangeDiffScopeNeeded(base, head)
    return author, family


def _range_diff_catalog(core, path, assets_path):
    try:
        return core.load_catalog_with_local(path, assets_path)
    except (OSError, UnicodeError) as exc:
        raise ValueError("pass a readable --catalog for range-diff evidence") from exc


def _merge_source_reviews(core, repo_dir, old, earlier, old_reviews, prefix_heads, options, command_args, qualify_fix):
    old_patch = _review_patch_id(core, repo_dir, *old)
    for n, prior in earlier:
        examined = prior.get("base"), prior.get("head")
        if not examined[0] or prior.get("dirty") is not False or examined == old:
            continue
        # Findings and their resolutions on equivalent patches also affect the old range.
        if prior.get("result") == "clean" and not prior.get("resolves"):
            continue
        if examined[1] in prefix_heads or (old_patch and _review_patch_id(core, repo_dir, *examined) == old_patch):
            old_reviews.append((n, prior))
    if any(not core._review_row_shape(prior) or not isinstance(prior.get("run_id"), str)
           for _, prior in old_reviews):
        raise ValueError("repair the malformed review evidence on the previously reviewed range")
    source = old_reviews[0][1]
    record_delta = functools.partial(_delta_review_action, core, command_args, repo_dir, source["repo"],
                                     source["ref"], earlier)
    evidence = core._review_deltas._DeltaEvidence(core, repo_dir, earlier, options, {}, qualify_fix)
    return core._review_deltas._landing_delta_reviews(core, earlier, old_reviews, options, {},
                                                      record_delta=record_delta, evidence=evidence)


def _missing_source_review(core, command_args, repo_dir, old, options, *, merge=False):
    command = core._orch_command(command_args, "review-round", "--repo-dir", repo_dir,
                                 "--ref", core._opt_str(command_args, "ref") or "ITEM",
                                 "--base", old[0], "--head", old[1],
                                 preserve=("assets", "catalog", "ledger"))
    command += ' --implementer "$IMPLEMENTER" --run-id "$REVIEW_RUN_ID" --reviewer "$REVIEWER" --from-report "$REVIEW_REPORT_FILE" --evidence "$REVIEW_EVIDENCE"'
    accepted = "cross-family" if options.get("cross_family_high_risk") else "independent"
    accepted = accepted if merge else f"clean {accepted}"
    return ValueError(f"record a {accepted} review of {old[0]}..{old[1]} before using "
                     f"{'--merge-from' if merge else '--rebase-from'}: {command}")


def _range_diff_prerequisites(core, old, current, earlier, repo_dir, catalog, author_for, options, *, merge=False,
                              allow_same_family=None, implementer_runs=(), command_args=None, review_row=None, rebased_head=None):
    merge_review = core._sibling_module("orch_merge_review")
    chaining_merge = merge and options.get("chain_automatic_merges")
    if (old[0] == old[1] or current[0] == current[1] or old[1] == current[1]
            or (old[0] == current[0] and not chaining_merge)):
        raise ValueError("use two distinct, nonempty committed ranges for range-diff review")
    prefix_heads = set()
    if chaining_merge:
        prefix_heads = merge_review._verify_review_merge_chain(core, repo_dir, old, current, command_args, review_row)
    elif missing := [sha for sha in (*old, *current) if not core._review_commit(repo_dir, sha)]:
        message = "pass --repo-dir with all four range-diff commits"
        if options.get("chain_automatic_merges"):
            fetch = core.shlex.join(("git", "-C", repo_dir, "fetch", "--all"))
            message += f"; restore {', '.join(missing)} with {fetch}"
        raise ValueError(message)
    old_reviews = [(n, prior) for n, prior in earlier
                   if (prior.get("base"), prior.get("head")) == old and prior.get("dirty") is False]
    qualify_fix = core._review_deltas._contained_fix_qualifier(core, lambda: catalog, author_for, allow_same_family,
                                                              implementer_runs)
    chain = {}
    ready = []
    if not merge and earlier:
        source = earlier[-1][1]
        reviews, _, _ = _review_target(
            core, command_args, repo_dir, earlier, options, *old, rebase_errors={}, repo=source["repo"],
            ref=source["ref"], qualify_fix=qualify_fix, historical=True, chain=chain,
        )
        # Late findings inherited from older ranges still hold landing on the new head.
        accepted, blocked = _review_decisions(core, reviews, options)
        ready = [row for _, row in accepted]
        if blocked:
            raise ValueError(f"resolve all findings on {old[0]}..{old[1]} before using --rebase-from")
    if not old_reviews and not ready:
        raise _missing_source_review(core, command_args, repo_dir, old, options, merge=merge)
    flag = "--merge-from" if merge else "--rebase-from"
    reviewed = (chain["review_base"], chain["review_head"]) if "review_run" in chain else old
    old_author, old_family = _range_diff_author(core, author_for, catalog, *reviewed)
    if merge:
        unresolved = _merge_source_reviews(core, repo_dir, old, earlier, old_reviews, prefix_heads, options,
                                           command_args, qualify_fix)
        ready = [row for _, row in unresolved if (row["base"], row["head"]) == old]
    qualifying = [prior for prior in ready if prior.get("run_id") not in implementer_runs]
    same_family = allow_same_family is None or allow_same_family(old_family)
    if not core._qualifying_review([prior for _, prior in earlier], qualifying, catalog, old_author, old_family,
                                   same_family_range=reviewed if same_family else None, verified_transitions=True):
        accepted = "independent" if same_family else f"cross-family outside {old_family}"
        accepted = accepted if merge else f"clean {accepted}"
        args = ["--repo-dir", repo_dir, "--ref", (old_reviews or earlier)[0][1].get("ref", "ITEM"),
                "--base", old[0], "--head", old[1], "--implementer", old_author["model"]]
        command = core._orch_command(command_args, "review-round", *args, preserve=("assets", "catalog", "ledger"))
        command += ' --run-id "$REVIEW_RUN_ID" --reviewer "$REVIEWER" --from-report "$REVIEW_REPORT_FILE" --evidence "$REVIEW_EVIDENCE"'
        raise ValueError(f"record a {accepted} review of {old[0]}..{old[1]} before using {flag}: {command}")
    author = _range_diff_author(core, author_for, catalog, *current)
    if merge:
        if not chaining_merge and not merge_review._merge_update(core, repo_dir, old, current):
            raise ValueError("use --merge-from only when HEAD merges the reviewed head and current base")
    else:
        inputs = core._sibling_module("orch_review_inputs")
        if review_row is None:
            rebased_head = inputs.rebased_prefix(core, repo_dir, old, current)
        inputs.range_diff_pair(core, repo_dir, old, (current[0], rebased_head or current[1]),
                               review_row=review_row, command_args=command_args)
    return author


def _range_diff_retry(core, row, repo_dir, command_args=None):
    author = {"model": row["implementer"]} if row.get("implementer") else None
    return _rebase_review_command(
        core, command_args, repo_dir, row["repo"], row["ref"], (row["old_base"], row["old_head"]),
        row["base"], row["head"], author, merge=row.get("scope") == "merge-resolution",
        delta=row.get("delta_from"),
    )


def _check_range_diff(core, row, earlier, repo_dir, catalog, author_for, options, *,
                      allow_same_family=None, implementer_runs=(), retry_command=None, command_args=None):
    if row.get("resolves") and not row.get("delta_from"):
        raise ValueError("use --resolves with a full review or same-base delta that verifies the fixes")
    old = row.get("old_base"), row.get("old_head")
    current = row.get("base"), row.get("head")
    delta = row.get("delta_from")
    if row.get("scope") == "range-diff":
        core._sibling_module("orch_review_inputs").validate_rebase_source(core, command_args, repo_dir, row)
    if not core._review_row_shape(row) or row.get("dirty") is not False:
        raise ValueError("record range-diff evidence on distinct committed ranges from a clean tree")
    if row.get("result") not in core.REVIEW_RESULTS or row.get("role") != "reviewer":
        raise ValueError("record the range-diff with the independent reviewer's result")
    if delta and (delta == current[0] or not core._review_deltas._linear_delta(core, repo_dir, delta, current[1])):
        command = _review_fix_command(core, command_args, repo_dir, row["repo"], row["ref"], *current)
        message = f"pass a rebased head followed by a linear delta with --delta-from, or review the full range and record with {command}"
        raise ValueError(core._sibling_module("orch_review_plan").Advice(message, command))
    models = catalog()
    try:
        author, family = _range_diff_prerequisites(
            core, old, current, earlier, repo_dir, models, author_for, options,
            merge=row.get("scope") == "merge-resolution", allow_same_family=allow_same_family,
            implementer_runs=implementer_runs, command_args=command_args, review_row=row, rebased_head=delta,
        )
    except _RangeDiffScopeNeeded as exc:
        scope = core._sibling_module("orch_scope")._committed_scope_command(core, command_args, repo_dir, row["ref"], exc.base, exc.head)
        retry = retry_command or _range_diff_retry(core, row, repo_dir, command_args)
        raise ValueError(f"record scope for {exc.base}..{exc.head} with {scope}; then record with {retry}") from exc
    if row.get("implementer") != author["model"] or row.get("author_family") != family:
        raise ValueError(f"pass --implementer {author['model']} from the rebased range's scope receipt")
    same_family = allow_same_family is None or allow_same_family(family)
    retry = retry_command or _range_diff_retry(core, row, repo_dir, command_args)
    if row.get("run_id") in implementer_runs:
        raise ValueError(f"review run {row['run_id']} is an implementer run; use a distinct reviewer run: "
                         f"{retry}")
    if not core._qualifying_review([row], [row], models, author, family,
                                   same_family_range=current if same_family else None, verified_transitions=True):
        accepted = "an independent reviewer" if same_family else f"a cross-family reviewer outside {family}"
        raise ValueError(f"range-diff {current[0]}..{current[1]} requires {accepted}; record with "
                         f"{retry}")


def _check_review_range_keys(core, row):
    for key in ("base", "head", "delta_from"):
        value = row.get(key)
        if value is not None and not isinstance(value, str):
            run = core._shown(row.get("run_id") or "unrecorded", 100)
            raise ValueError(f"repair the malformed review round {run}; {key} must be a commit SHA")


def _checked_range_diffs(core, rows, repo_dir, catalog, author_for, options, *,
                         allow_same_family=None, implementer_runs=(), retry_for_row=None, command_args=None):
    verified, errors = [], {}
    rejected_ranges, verified_ranges, linear_coverage = set(), set(), set()
    for n, row in enumerate(rows, 1):
        _check_review_range_keys(core, row)
        examined = row.get("base"), row.get("head")
        try:
            if core._has_range_diff(row):
                _check_range_diff(core, row, verified, repo_dir, catalog, author_for, options,
                                  allow_same_family=allow_same_family, implementer_runs=implementer_runs,
                                  retry_command=retry_for_row(row) if retry_for_row else None, command_args=command_args)
                if row["scope"] == "merge-resolution" or row.get("delta_from"):
                    linear_coverage.add(examined)
            elif (delta := row.get("delta_from")):
                predecessor = examined[0], delta
                if predecessor in rejected_ranges and predecessor not in verified_ranges:
                    full = _review_fix_command(core, command_args, repo_dir, row["repo"], row["ref"], *examined)
                    raise ValueError("repair the range-diff evidence used by this delta "
                                     f"or review the full range and record with {full}")
                if predecessor in linear_coverage:
                    if not core._review_deltas._linear_delta(core, repo_dir, delta, row["head"]):
                        full = _review_fix_command(core, command_args, repo_dir, row["repo"], row["ref"], *examined)
                        raise ValueError(f"cannot verify {delta}..{row['head']} as a linear delta from its reviewed predecessor; "
                                         f"review the full range and record with {full}")
                    if row.get("dirty") is False:
                        linear_coverage.add(examined)
        except ValueError as exc:
            errors[n] = exc.args[0] if exc.args and isinstance(exc.args[0], str) else str(exc)
            if row.get("dirty") is False and all(isinstance(sha, str) for sha in examined):
                rejected_ranges.add(examined)
            continue
        verified.append((n, row))
        if row.get("dirty") is False:
            verified_ranges.add(examined)
    return verified, errors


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
    return (isinstance(run, str) and core.RUN_ID.fullmatch(run) and row.get("role") == "reviewer"
            and all(isinstance(value, str) for value in reviewer)
            and core._parse_pme("{}:{}@{}".format(*reviewer)) is not None)


def _last_full_review(core, reviews, options, *, require_identified_run=False):
    return max((n for n, row in reviews
                if not row.get("delta_from") and not core._has_range_diff(row) and core._review_row_shape(row)
                and ((row.get("result") == "clean"
                      and not row.get("_implementer_run")
                      and (not require_identified_run or _identified_review_run(core, row))) or
                     (_identified_review_run(core, row) and not row.get("_implementer_run")
                      and row.get("result") == "findings" and n >= options["max_rounds"]
                      and core._review_outcome(row, n, options) == "nonblocking"
                      and set(row["finding_classes"]) == {"follow-up"}))), default=0)


def _inherited_review_findings(core, bound, matching, rebase_errors, matches_range, options, covers_range, *,
                               record_delta=None, merge_prefix=None, repo_dir=None, evidence=None):
    evidence = evidence or core._review_deltas._DeltaEvidence(core, repo_dir, bound, options, rebase_errors)
    cutoff = _last_full_review(core, matching, options)
    delta_groups = [(matching, matching, cutoff)]
    findings = {}
    if any(core._has_range_diff(row) for _, row in bound):
        delta_groups.extend(_rebase_predecessor_groups(
            core, bound, matching, rebase_errors, matches_range, options, cutoff, findings, record_delta, merge_prefix, evidence,
        ))
    findings.update(_inherited_delta_findings(core, bound, delta_groups, rebase_errors, matches_range, options, covers_range,
                                              {n for n, _ in matching}, evidence))
    return [findings[n] for n in sorted(findings)]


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
                            if prior.get("run_id") not in fixes
                            and core._review_outcome(prior, m, options) not in ("clean", "nonblocking"))
            # Later source reviews can resolve findings but cannot supply coverage for the rebase.
            earlier_source = [(m, prior) for m, prior in source_reviews if m < n]
            earlier_cutoff = max(cutoff, _last_full_review(core, earlier_source, options, require_identified_run=True))
            for m, _ in earlier_source:
                cutoffs[m] = max(cutoffs.get(m, 0), earlier_cutoff)
                if fixes:
                    delta_resolutions.setdefault(m, set()).update(fixes)
            yield earlier_source, source_reviews, max(cutoff, _last_full_review(core, source_reviews, options))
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
    for matching, destination, cutoff in groups:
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
            if row.get("run_id") not in resolved and core._review_outcome(row, n, options) not in ("clean", "nonblocking")]


def _review_fix_command(core, a, repo_dir, repo, ref, base=None, head=None, *, delta=None, rebase=None,
                        resolves=(), amend=None):
    args = ["--repo-dir", repo_dir, "--repo", repo, "--ref", ref]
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


def _landing_review(core, a, repo_dir, rows, options, *, allow_empty=False, local_tip=None, local_remote=None,
                    rebase_errors, repo, fixed_repo, ref, rebase_author, chain=None, qualify_fix=None):
    for row in rows:
        _check_review_range_keys(core, row)
    base_arg = core._opt_str(a, "base")
    head_arg = core._opt_str(a, "head")
    if base_arg is None and not any(row.get("base") for row in rows):
        if len(rows) in rebase_errors:
            raise ValueError(rebase_errors[len(rows)])
        return [(len(rows), rows[-1])] if rows else [], (head_arg or "").lower(), []
    base = core._review_commit(repo_dir, base_arg) if base_arg != "HEAD" else None
    head = core._review_commit(repo_dir, head_arg or "HEAD")
    if not base or not head:
        hint = core._local_default_branch_hint(repo_dir) if base_arg is None and head else None
        if options.get("chain_automatic_merges") and base_arg and (missing := [sha for sha, commit in (
                (base_arg, base), (head_arg or "HEAD", head)) if not commit]):
            rc, shallow = core._git(repo_dir, "--no-replace-objects", "rev-parse", "--is-shallow-repository")
            flag = "--unshallow" if rc == 0 and shallow.strip() == "true" else "--all"
            fetch = core.shlex.join(("git", "-C", repo_dir, "fetch", flag))
            raise ValueError(f"cannot verify {', '.join(missing)} in {repo_dir}; run {fetch} "
                             "and pass the current merge-base SHA with --base")
        raise ValueError(hint or "pass the current merge-base SHA with --base and a checkout containing the head")
    if allow_empty and not rows:
        return [], head, []
    return _review_target(
        core, a, repo_dir, list(enumerate(rows, 1)), options, base, head, rebase_errors=rebase_errors,
        repo=repo, ref=ref, fixed_repo=fixed_repo, local_tip=local_tip, local_remote=local_remote,
        rebase_author=rebase_author, chain=chain, qualify_fix=qualify_fix,
    )


def _review_decisions(core, reviews, options):
    ready, blocked = [], []
    for n, row in reviews:
        if core._review_outcome(row, n, options) in ("clean", "nonblocking"):
            if not row.get("_implementer_run"):
                ready.append((n, row))
        else:
            blocked.append(row)
    return ready, blocked


def _review_target(core, a, repo_dir, numbered, options, base, head, *, rebase_errors, repo, ref,
                   qualify_fix, fixed_repo=False, local_tip=None, local_remote=None, rebase_author=None,
                   chain=None, historical=False):
    """Evaluate a committed range, preserving ledger round numbers across rejected receipts."""
    merge_review = core._sibling_module("orch_merge_review")
    bound = [(n, row) for n, row in numbered if row.get("base")]
    if chain is not None:
        chain.clear()
    merge_ranges = ()
    merge_chain_enabled = options.get("chain_automatic_merges")
    if merge_chain_enabled:
        merge_ranges, carried = merge_review._landing_merge_chain(
            core, a, repo_dir, repo, ref, (base, head), bound, rebase_errors, rebase_author, options,
            historical=historical,
        )
        if chain is not None and carried:
            chain.update(base=base, **carried)
    patch_ids = {}

    def patch_id(examined):
        if examined not in patch_ids:
            patch_ids[examined] = _review_patch_id(core, repo_dir, *examined)
        return patch_ids[examined]

    text_only_delta = functools.lru_cache(maxsize=None)(functools.partial(
        _text_only_delta, core, repo_dir, options.get("text_only_paths"),
    ))

    def matches_range(examined, target):
        if merge_ranges and target == (base, head):
            return examined in merge_ranges
        return (examined == target or text_only_delta(examined, target) or
                (all(isinstance(sha, str) for sha in examined) and
                 (((target_patch := patch_id(target)) and patch_id(examined) == target_patch) or
                  merge_review._automatic_merge(core, repo_dir, examined, target))))

    @functools.lru_cache(maxsize=None)
    def covers_range(source, reviewed):
        # Every commit in the finding range must appear unchanged in the full review.
        if not all(isinstance(value, str) for value in (*source, *reviewed)):
            return False
        rc, merges = core._git(repo_dir, "--no-replace-objects", "rev-list", "--merges", "..".join(source))
        if rc or merges.strip():
            return False
        rc, commits = core._git(repo_dir, "--no-replace-objects", "rev-list", "--no-merges", "..".join(source))
        if rc or not commits.strip():
            return False
        rc, summary = core._git(repo_dir, "--no-replace-objects", "range-diff", "--no-color", "--no-notes",
                                "--no-ext-diff", "--no-textconv", "--no-patch", "--abbrev=12",
                                "..".join(source), "..".join(reviewed))
        paired = re.findall(r"(?m)^ *[0-9]+: +[0-9a-f]+ = +[0-9]+: +[0-9a-f]+(?: |$)", summary)
        return rc == 0 and len(paired) == len(commits.splitlines())

    matching, exact, equivalent_ranges, text_ranges, last_range, invalid_match = _matching_review_ranges(
        core, bound, (base, head), rebase_errors, matches_range, text_only_delta, merge_ranges, options,
    )

    def merge_prefix(row):
        if row.get("scope") != "merge-resolution":
            return set()
        route, _, _ = merge_review._merge_chain(core, repo_dir, (row["old_base"], row["old_head"]), (row["base"], row["head"]))
        return {sha for _, sha in route[:-1]}

    if historical:
        # A previous range must stand on its own. Never suggest another rebase recursively.
        if not matching:
            return [], head, []
        if any(not core._review_row_shape(row) or not isinstance(row.get("run_id"), str) for _, row in matching):
            raise ValueError("repair the malformed review evidence on the previously reviewed range")
        equivalent_ranges = set()
    else:
        _report_text_only_ranges(core, text_ranges, base, head)
    return _landing_matched_review(
        core, a, repo_dir, numbered, options, local_tip, local_remote, rebase_errors, repo, fixed_repo, ref, rebase_author,
        bound, base, head, matches_range, covers_range, matching, exact, equivalent_ranges, last_range, invalid_match,
        merge_prefix if merge_chain_enabled else None, qualify_fix,
    )


def _matching_review_ranges(core, bound, target, rebase_errors, matches_range, text_only_delta, merge_ranges, options):
    merge_heads = {sha for _, sha in merge_ranges}
    matching, exact, equivalent_ranges = [], [], set()
    text_ranges = set()
    last_range = invalid_match = None
    for n, row in bound:
        examined = row["base"], row.get("head")
        if n in rebase_errors:
            if examined[1] in merge_heads or matches_range(examined, target):
                _invalid_range_diff_findings(core, n, row, rebase_errors)
                invalid_match = rebase_errors[n], row
            continue
        if examined == target:
            exact.append(row)
        if row.get("dirty") is not False:
            continue
        last_range = examined
        if merge_ranges:
            blocking = core._review_outcome(row, n, options) not in ("clean", "nonblocking")
            if examined != merge_ranges[0] and not (blocking and examined[1] in merge_heads):
                continue
        elif examined != target:
            if not matches_range(examined, target):
                continue
            ranges = text_ranges if text_only_delta(examined, target) else equivalent_ranges
            ranges.add(examined)
        matching.append((n, row))
    return matching, exact, equivalent_ranges, text_ranges, last_range, invalid_match


def _delta_review_action(core, a, repo_dir, repo, ref, bound, n, row, runs):
    delta = row["delta_from"]
    if runs is None:
        command = _review_fix_command(core, a, repo_dir, repo, ref, row["base"], row["head"])
        return core._sibling_module("orch_review_plan").Advice(f"restore the review of {delta} or review the full range and record with {command}", command)
    rebase = (row["old_base"], row["old_head"]) if row.get("scope") == "range-diff" else None
    command = _review_fix_command(core, a, repo_dir, repo, ref, row["base"], row["head"],
                                  delta=delta, rebase=rebase, resolves=runs)
    action = f"re-review {delta}..{row['head']} for {', '.join(runs)} and record with {command}"
    missing = sorted(set(runs).difference(row.get("resolves", ())))
    if row.get("result") == "clean" and row.get("run_id") and not row.get("_implementer_run"):
        earlier = {prior.get("run_id") for m, prior in bound if m < n}
        if set(missing).issubset(earlier):
            amend = _review_fix_command(core, a, repo_dir, repo, ref, resolves=missing, amend=row["run_id"])
            return core._sibling_module("orch_review_plan").Advice(f"if review {row['run_id']} verified {', '.join(missing)}, amend with {amend}; otherwise {action}", command)
    return core._sibling_module("orch_review_plan").Advice(action, command)


def _landing_matched_review(
    core, a, repo_dir, numbered, options, local_tip, local_remote, rebase_errors, repo, fixed_repo, ref, rebase_author,
    bound, base, head, matches_range, covers_range, matching, exact, equivalent_ranges, last_range, invalid_match,
    merge_prefix, qualify_fix,
):
    merge_review = core._sibling_module("orch_merge_review")
    if local_tip and not exact:
        newer_base = last_range[0] if last_range else None
        if newer_base and newer_base != local_tip and core._review_commit(repo_dir, newer_base):
            rc, _ = core._git(repo_dir, "--no-replace-objects", "merge-base", "--is-ancestor", local_tip, newer_base)
            if rc == 0:
                raise ValueError(f"run git fetch {core.shlex.quote(local_remote)}; the recorded review base is newer than the fetched tip")
    if exact and exact[-1].get("dirty") is not False:
        raise ValueError(core._sibling_module("orch_review_plan").full_advice(core, a, repo_dir, repo, ref, base, head, f"review the committed range {base}..{head}; current evidence is from a dirty tree"))
    if matching:
        matching = _after_final_review(core, matching, (base, head))
        if any(not row.get("base") and (n not in rebase_errors or row.get("result") != "clean")
               for n, row in numbered if n > matching[-1][0]):
            raise ValueError("record range evidence for the latest unbound review before landing")
        for line in core._capped([f"review evidence: {'automatic merge' if merge_review._automatic_merge(core, repo_dir, (old_base, old_head), (base, head)) else 'equivalent patch'} {old_base}..{old_head}"
                             for old_base, old_head in sorted(equivalent_ranges)]):
            print(line)
        record_delta = functools.partial(_delta_review_action, core, a, repo_dir, repo, ref, bound)
        evidence = core._review_deltas._DeltaEvidence(core, repo_dir, bound, options, rebase_errors, qualify_fix)
        inherited = _inherited_review_findings(core, bound, matching, rebase_errors, matches_range, options,
                                               covers_range, record_delta=record_delta, merge_prefix=merge_prefix, evidence=evidence)
        return core._review_deltas._landing_delta_reviews(core, bound, matching, options, rebase_errors, record_delta=record_delta, evidence=evidence), head, inherited
    if invalid_match:
        error, row = invalid_match
        if "orch.py" in error:
            raise ValueError(error)
        if core._has_range_diff(row) and all(isinstance(row.get(key), str)
                                             for key in ("old_base", "old_head", "implementer")):
            command = _rebase_review_command(core, a, repo_dir, repo, ref, (row["old_base"], row["old_head"]),
                                              base, head, {"model": row["implementer"]},
                                              merge=row.get("scope") == "merge-resolution", delta=row.get("delta_from"))
            raise ValueError(core._sibling_module("orch_review_plan").Advice(f"{error}; record with {command}", command))
        raise ValueError(f"re-review the full range {base}..{head}; {error}")
    if not bound:
        if fixed_repo:
            message = (f"record a full review of {base}..{head} for ledger repository {repo}; "
                       f"if already recorded under another name, ask the owner to decide whether to map that name to {repo} in preferences.ledger.repo_aliases")
            raise ValueError(core._sibling_module("orch_review_plan").full_advice(core, a, repo_dir, repo, ref, base, head, message))
        raise ValueError(core._sibling_module("orch_review_plan").full_advice(core, a, repo_dir, repo, ref, base, head, f"record a full review of {base}..{head}"))
    return _landing_stale_review(core, a, repo_dir, numbered, options, rebase_errors, repo, ref, rebase_author,
                                 bound, base, head, last_range)


def _landing_stale_review(core, a, repo_dir, numbered, options, rebase_errors, repo, ref, rebase_author,
                          bound, base, head, last_range):
    merge_review = core._sibling_module("orch_merge_review")
    same_base = [row for n, row in reversed(bound) if n not in rebase_errors and row["base"] == base
                 and row.get("dirty") is False and core._review_commit(repo_dir, row.get("head"))]
    # Prefer the current branch's evidence. An amended head can still be reviewed against the previous tree.
    prior = next((row for row in same_base
                  if core._git(repo_dir, "--no-replace-objects", "merge-base", "--is-ancestor", row["head"], head)[0] == 0),
                 same_base[0] if same_base else None)
    if prior:
        print(f"review evidence: stale {base}..{prior['head']}")
        resolves = core._review_deltas._pending_delta_findings(
            core, repo_dir, bound, (base, prior["head"]), options, rebase_errors, end=head,
        )
        command = _review_fix_command(core, a, repo_dir, repo, ref, base, head, delta=prior["head"], resolves=resolves)
        paths = options.get("text_only_paths")
        bad = core._review_deltas._non_text_delta(core, repo_dir, prior["head"], head, paths) if paths else []
        details = f"{', '.join(map(repr, bad))} outside the text-only allowance; " if bad else ""
        raise ValueError(core._sibling_module("orch_review_plan").Advice(f"{details}re-review the delta {prior['head']}..{head} and record with {command}", command))
    if last_range and last_range[0] != base:
        rc, _ = core._git(repo_dir, "--no-replace-objects", "merge-base", "--is-ancestor", last_range[1], head)
        print(f"review evidence: stale {last_range[0]}..{last_range[1]}")
        if rc == 1:
            print(f"review evidence: {last_range[1]} is not an ancestor of {head}")
        earlier = [(n, row) for n, row in numbered if n not in rebase_errors]
        merge = merge_review._merge_update(core, repo_dir, last_range, (base, head))
        if not options.get("chain_automatic_merges") and not merge:
            try:
                source, merge_range = merge_review._merge_review_endpoints(core, repo_dir, last_range, (base, head))
            except ValueError:
                pass
            else:
                if source == last_range and merge_review._merge_update(core, repo_dir, source, merge_range):
                    runs = core._review_deltas._pending_delta_findings(core, repo_dir, earlier, source, options, {})
                    raise ValueError(merge_review._merge_chain_review_action(
                        core, a, repo_dir, repo, ref, source, merge_range, (base, head), earlier, rebase_author,
                        resolves=runs,
                    ))
        try:
            author = rebase_author(last_range, (base, head), earlier, merge=merge)
        except _RangeDiffScopeNeeded as exc:
            scope = core._sibling_module("orch_scope")._committed_scope_command(core, a, repo_dir, ref, exc.base, exc.head)
            full = _review_fix_command(core, a, repo_dir, repo, ref, base, head)
            kind = "previously reviewed range" if (exc.base, exc.head) == last_range else "new range"
            message = (f"re-review the full range {base}..{head} with {full}, "
                       f"or record scope for the {kind} with {scope} and rerun land-check")
            raise ValueError(core._sibling_module("orch_review_plan").Advice(message, scope, replan=True)) from exc
        except ValueError as exc:
            full = _review_fix_command(core, a, repo_dir, repo, ref, base, head)
            raise ValueError(core._sibling_module("orch_review_plan").Advice(f"re-review the full range {base}..{head} with {full}; range-diff unavailable: {exc}", full)) from exc
        command = _rebase_review_command(core, a, repo_dir, repo, ref, last_range, base, head, author, merge=merge)
        if merge:
            rc, version = core._git(repo_dir, "--version")
            parsed = re.match(r"git version (\d+)\.(\d+)", version) if rc == 0 else None
            if not parsed:
                raise ValueError("restore a readable git --version before reviewing the merge resolution; landing remains held")
            if tuple(map(int, parsed.groups())) < (2, 36):
                raise ValueError("upgrade Git to version 2.36 or newer to review the merge resolution; landing remains held")
            show = core.shlex.join(("git", "--no-replace-objects", "show", *merge_review._REMERGE_FLAGS, head, "--"))
            planned_show = core.shlex.join(("git", "-C", repo_dir, "--no-replace-objects", "show", *merge_review._REMERGE_FLAGS, head, "--"))
            raise ValueError(core._sibling_module("orch_review_plan").Advice(f"review the merge resolution with {show}; record with {command}", planned_show, command))
        raise ValueError(core._sibling_module("orch_review_inputs").rebase_review_action(
            core, a, repo_dir, repo, ref, last_range, (base, head), author, command,
        ))
    print("review evidence: stale for the current range")
    raise ValueError(core._sibling_module("orch_review_plan").full_advice(core, a, repo_dir, repo, ref, base, head, f"re-review the full range {base}..{head}"))
