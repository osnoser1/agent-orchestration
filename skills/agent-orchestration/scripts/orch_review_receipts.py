"""Validate scope evidence and finding resolutions before recording a review."""

from functools import cache
import shlex


def _range_same_family_allowed(core, command_args, options, catalog):
    available = core._review_discovery(command_args)

    def allowed(family):
        if available is None or not options["cross_family_high_risk"]:
            return True
        assets = core._assets_at(core._opt_str(command_args, "assets") or core.def_assets())
        if options["cross_family_high_risk"] == "strict":
            families = core._review_families(core._exposed_review_models(catalog(), assets, available))
        else:
            now = core.get_now(core._opt_str(command_args, "now"))
            models = catalog()
            floor = core._author_reviewer_floor(models, assets, core._opt_str(command_args, "implementer"), risk="high")
            families = core._review_families(core._usable_review_models(models, assets, available, now, floor=floor))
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
    targets = {target.get("run_id"): (m, target) for m, target in enumerate(rows, 1) if core._review_rounds._resolution_target(core, target)}
    resolutions = []
    for run in runs:
        flag = "--resolves " + shlex.quote(run)
        if core._runs.key(run) not in targets or core._runs.same(run, run_id):
            others = [value for value in runs if not core._runs.same(value, run)]
            raise ValueError(f"{flag} requires an earlier findings run for this item; find the recorded ID "
                             f"and add it to {retry(row, others)}")
        m, prior = targets[run]
        if m >= n:
            raise ValueError(f"{run} was recorded after review {run_id}; request a later review "
                             f"and record it with {retry(row, runs)}")
        if issue := core._review_rounds._resolution_issue(core, row, prior, counts[m - 1], options):
            raise ValueError(f"{flag}: {issue}; record the qualifying review with {retry(row, runs)}")
        resolutions.append((counts[m - 1], prior))
    if row.get("delta_from") and (advice := empty_delta_resolution_action(
        core, command_args, repo_dir, row, resolutions, options, history,
    )):
        raise ValueError(f"hold review; {advice}")
    _validate_resolution_ranges(core, repo_dir, row, resolutions, options, history, retry)


def _full_review_after_target_merges(core, repo_dir, source, examined):
    """Verify that a full target-range review includes the fix after automatic merges."""
    if source[0] == examined[0]:
        return False
    merge = core._sibling_module("orch_merge_review")
    try:
        merges, trailing, _ = merge._merge_chain(core, repo_dir, source, examined)
    except ValueError:
        return False
    if not merges or not trailing or merges[-1][0] != examined[0]:
        return False
    previous = source
    for step in merges:
        if not merge._automatic_merge(core, repo_dir, previous, step):
            return False
        previous = step

    def changed_paths(start, end):
        rc, out = core._git(repo_dir, "--no-replace-objects", "diff", "--name-only", "-z", "--no-renames",
                            "--no-ext-diff", "--no-textconv", "--ignore-submodules=none", start, end, "--")
        return set(out.split("\0")) - {""} if rc == 0 else set()

    # An unrelated addition or a fix absent from the reviewed patch is insufficient.
    fixes = changed_paths(previous[1], examined[1]) & changed_paths(*source)
    return bool(fixes & changed_paths(*examined))


def _validate_resolution_ranges(core, repo_dir, row, resolutions, options, history, retry):
    examined = row["base"], row["head"]
    delta = row.get("delta_from")
    deltas = core._review_deltas
    if delta:
        covered, _ = deltas._delta_coverage(core, repo_dir, history, history, examined[0], delta, examined[1])
    else:
        covered = set()
    blocks_landing = core._sibling_module("orch_review_policy").blocks_landing
    merge_sources = None
    patch_id = cache(lambda span: core._review_patch_id(repo_dir, *span))
    for m, prior in resolutions:
        source = prior["base"], prior["head"]
        if source == examined or source in covered:
            continue
        if (current_patch := patch_id(examined)) and patch_id(source) == current_patch:
            continue
        if not delta and blocks_landing(core, prior, m, options):
            if source[0] == examined[0] and deltas._same_tree_successor(core, repo_dir, source[1], examined[1]):
                continue
            if merge_sources is None:
                merge_sources = core._sibling_module("orch_merge_review")._reviewed_merge_sources(core, repo_dir, examined, history)
            if source in merge_sources or (row.get("result") == "clean"
                                           and _full_review_after_target_merges(core, repo_dir, source, examined)):
                continue
        run = prior["run_id"]
        command = retry(prior, [run], fix=True)
        raise ValueError(f"--resolves {shlex.quote(run)} is outside review {row['run_id']}'s range; verify the fixes in a review of "
                         f"{prior['base']}..{prior['head']} and record it with {command}")


def empty_delta_resolution_action(core, args, repo_dir, row, targets, options, verified):
    blocks_landing = core._sibling_module("orch_review_policy").blocks_landing
    blocking = [target for n, target in targets if blocks_landing(core, target, n, options)]
    if not blocking:
        return None
    base, head, delta = row["base"], row["head"], row["delta_from"]
    status = core._review_deltas._delta_diff_status(core, repo_dir, delta, head)
    if status == 1:
        return None
    reason = f"delta {delta}..{head} is empty" if status == 0 else f"cannot read delta {delta}..{head}"
    current = base, head
    sources = {(target["base"], target["head"]) for target in blocking}
    merge = core._sibling_module("orch_merge_review")
    covered = merge._reviewed_merge_sources(core, repo_dir, current, verified)
    advice, pending = (merge._pending_merge_resolutions(
        core, args, repo_dir, row["repo"], row["ref"], current,
        {source for source in sources - covered if source[0] != base}, verified,
    ) if status == 0 else ([], set()))
    covered.update(pending)
    covered.update(source for source in sources - covered
                   if source[0] == base and core._review_deltas._same_tree_successor(core, repo_dir, source[1], head))
    if sources - covered and (patch := core._review_patch_id(repo_dir, *current)):
        covered.update(source for source in sources - covered if core._review_patch_id(repo_dir, *source) == patch)
    resolves = [target["run_id"] for target in blocking if (target["base"], target["head"]) in covered]
    full = core._review_fix_command(args, repo_dir, row["repo"], row["ref"], *current, resolves=resolves)
    prefix = "".join(f"{step}; then " for step in advice)
    runs = ", ".join(target["run_id"] for target in blocking)
    message = f"{reason}; cannot resolve {runs} from this delta; {prefix}verify the fixes with a full review: {full}"
    return core._sibling_module("orch_review_plan").Advice(message, *(command for step in advice for command in step.steps), full)
