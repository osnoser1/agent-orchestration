"""Validate scope evidence and finding resolutions before recording a review."""

import shlex


def _range_same_family_allowed(core, command_args, options, catalog):
    available = core._review_discovery(command_args)

    def allowed(family):
        if available is None or not options["cross_family_high_risk"]:
            return True
        assets = core._assets_at(core._opt_str(command_args, "assets") or core.def_assets())
        families = core._review_families(core._exposed_review_models(catalog(), assets, available))
        return not (families - {family})

    return allowed


def validate_review_evidence(core, effective, n, rows, explicit, repo_dir, catalog, options, path, names,
                              aliases, implementer_runs, command_args, retry, requested):
    range_diff = core._has_range_diff(effective)
    earlier = rows[:n - 1]
    resolution_history = earlier
    delta = effective.get("delta_from")
    if range_diff or (explicit and any(row.get("scope") == "merge-resolution" for row in earlier)):
        author_for = core._sibling_module("orch_scope")._implementation_receipts(
            core, path, effective["repo"], effective["ref"], aliases,
        )

        range_author_runs = implementer_runs | core._review_author_runs(
            path, effective["ref"], names, aliases, strict=True, roles=("orchestrator",),
        )
        allow_same_family = _range_same_family_allowed(core, command_args, options, catalog)
        checked = core._review_resolution_rows(earlier, options, implementer_runs, repo_dir)
        evidence = checked if range_diff else [*checked, effective]
        verified, errors = core._checked_range_diffs(
            evidence, repo_dir, catalog, author_for, options, allow_same_family=allow_same_family,
            implementer_runs=range_author_runs, command_args=command_args,
        )
        if not range_diff and n in errors:
            raise ValueError(errors[n])
        resolution_history = [row for m, row in verified if m < n]
    if range_diff:
        if explicit and not delta:
            raise ValueError(f"review {effective['run_id']} covers only the range-diff; record a full review with "
                             + retry(effective, explicit))
        command = core._rebase_review_command(command_args, repo_dir, effective["repo"], effective["ref"],
                                               (effective["old_base"], effective["old_head"]),
                                               effective["base"], effective["head"],
                                               {"model": effective.get("implementer", "MODEL")},
                                               merge=effective["scope"] == "merge-resolution", delta=delta)
        try:
            core._check_range_diff(effective, verified, repo_dir, catalog, author_for, options,
                                   allow_same_family=allow_same_family, implementer_runs=range_author_runs,
                                   retry_command=command, command_args=command_args)
        except ValueError as exc:
            merge_review = core._sibling_module("orch_merge_review")
            if requested is None or not isinstance(exc, merge_review.MergeChainVerificationError):
                raise
            raise merge_review._full_merge_review_error(
                core, command_args, repo_dir, effective["repo"], effective["ref"], requested, exc.diagnostic,
            ) from exc
    if explicit:
        _validate_resolutions(core, effective, n, options, explicit, rows, repo_dir, retry, resolution_history, command_args)


def _validate_resolutions(core, row, n, options, runs, rows, repo_dir, retry, history, command_args):
    run_id = row["run_id"]
    cap = core._sibling_module("orch_review_cap")
    counts = [count for count, _ in cap.numbered_rounds([*rows[:n - 1], row], options)]
    if not core._review_rounds._resolution_source_ready(core, row, counts[-1], options):
        reasons = []
        classes = row.get("finding_classes")
        if (options["block_followups_before_cap"] and counts[-1] < options["max_rounds"]
                and row.get("result") in ("findings", "clean") and classes):
            reasons.append("block_followups_before_cap is enabled")
        if isinstance(classes, dict) and (blocking := sorted(set(classes) - set(core._review_rounds.REVIEW_NONBLOCKING_CLASSES))):
            reasons.append("remaining findings: " + ", ".join(blocking))
        policy = f" ({'; '.join(reasons)})" if reasons else ""
        raise ValueError(f"review {run_id} needs a clean or non-blocking result on a committed range{policy} to record "
                         f"--resolves for {', '.join(runs)}; record this report with {retry(row, [])} "
                         "and follow its action")
    examined = row["base"], row["head"]
    delta = row.get("delta_from")
    covered = set()
    if delta:
        covered, _ = core._review_deltas._delta_coverage(core, repo_dir, history, history, examined[0], delta, row["head"])
    targets = {target.get("run_id"): (m, target) for m, target in enumerate(rows, 1) if core._review_rounds._resolution_target(core, target)}
    current_patch = None
    for run in runs:
        flag = "--resolves " + shlex.quote(run)
        if run not in targets or run == run_id:
            others = [value for value in runs if value != run]
            raise ValueError(f"{flag} requires an earlier findings run for this item; find the recorded ID "
                             f"and add it to {retry(row, others)}")
        m, prior = targets[run]
        if m >= n:
            raise ValueError(f"{run} was recorded after review {run_id}; request a later review "
                             f"and record it with {retry(row, runs)}")
        if issue := core._review_rounds._resolution_issue(core, row, prior, counts[m - 1], options):
            raise ValueError(f"{flag}: {issue}; record the qualifying review with {retry(row, runs)}")
        previous_range = prior["base"], prior["head"]
        if previous_range == examined or previous_range in covered:
            continue
        current_patch = current_patch or core._review_patch_id(repo_dir, *examined)
        if current_patch and core._review_patch_id(repo_dir, *previous_range) == current_patch:
            continue
        if not delta and core._review_rounds._has_blocking_findings(prior):
            covered_merge_source = core._sibling_module("orch_merge_review")._covered_merge_source
            if covered_merge_source(core, repo_dir, examined, previous_range, history):
                continue
        command = retry(prior, [run], fix=True)
        raise ValueError(f"{flag} is outside review {run_id}'s range; verify the fixes in a review of "
                         f"{prior['base']}..{prior['head']} and record it with {command}")
    if delta and (advice := empty_delta_resolution_action(
        core, command_args, repo_dir, row, [targets[run][1] for run in runs],
    )):
        raise ValueError(f"hold review; {advice}")


def empty_delta_resolution_action(core, args, repo_dir, row, targets):
    blocking = [target["run_id"] for target in targets if core._review_rounds._has_blocking_findings(target)]
    if not blocking:
        return None
    base, head, delta = row["base"], row["head"], row["delta_from"]
    status = core._review_deltas._delta_diff_status(core, repo_dir, delta, head)
    if status == 1:
        return None
    reason = f"delta {delta}..{head} is empty" if status == 0 else f"cannot read delta {delta}..{head}"
    merge = core._sibling_module("orch_merge_review")._empty_delta_merge_review(core, args, repo_dir, row) if status == 0 else None
    advice, source = merge if merge else (None, None)
    ranges = {(base, delta), (base, head)}
    resolves = [target["run_id"] for target in targets if (target["base"], target["head"]) in ranges
                or ((target["base"], target["head"]) == source and target["run_id"] in blocking)]
    full = core._review_fix_command(args, repo_dir, row["repo"], row["ref"], base, head, resolves=resolves)
    review = f"{advice}; then " if advice else ""
    message = f"{reason}; cannot resolve {', '.join(blocking)} from this delta; {review}verify the fixes with a full review: {full}"
    return core._sibling_module("orch_review_plan").Advice(message, *(advice.steps if advice else ()), full)
