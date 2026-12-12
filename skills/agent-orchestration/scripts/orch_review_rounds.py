"""Review evidence, recording, and round limits."""

import json
import os
import re
import shlex


def _review_relation(author_family, reviewer_family):
    return "same-family" if author_family == reviewer_family else "cross-family"


DEFAULT_REVIEW_RESULT = "findings"
REVIEW_RESULTS = ("clean", "findings", "regression", "design-gap")
REVIEW_BLOCKING_CLASSES = ("regression-vs-base", "security", "data-loss")
REVIEW_NONBLOCKING_CLASSES = ("follow-up", "accepted-risk")
REVIEW_FINDING_CLASSES = (*REVIEW_BLOCKING_CLASSES, *REVIEW_NONBLOCKING_CLASSES, "other")


def _review_rows(core, path, repo, ref=None, *, event="review-round", aliases=None, strict=False,
                 validate=False, legacy=False, defer_range_diff_validation=False, names=None, row_filter=None, entries=None):
    rounds = {}
    if entries is None:
        entries = core._ledger_entries(path, strict=strict, validate=validate)
    for pos, row in entries:
        row_ref = core._ledger_ref_key(row.get("ref")) if legacy else row.get("ref")
        if (row_filter is None or row_filter(row)) and row.get("event") == event and core._repo_identity.matches_row(core, row, names if names is not None else {repo}, aliases or {}) and (ref is None or row_ref == ref):
            validate_row = not defer_range_diff_validation if _has_range_diff(row) else validate
            if validate_row and not _review_row_shape(core, row):
                raise ValueError("repair the malformed review round in the review ledger")
            key = (str(row_ref), str(row.get("run_id")) if row.get("run_id") else pos)
            rounds[key] = row  # an evidence update preserves the round's original position
    return list(rounds.values())


def _review_author_runs(core, path, ref, names, aliases, *, strict, roles=("implementer",)):
    ref_key = core._ledger_ref_key(ref)
    return {
        run for _, row in core._ledger_entries(path, strict=strict)
        if isinstance(run := row.get("run_id"), str)
        and (("implementer" in roles and row.get("event") == "self-review") or (
            row.get("event") in ("complete", "select") and core._entry_role(row) in roles
        ))
        and core._ledger_ref_key(row.get("ref")) == ref_key
        and core._repo_identity.matches_row(core, row, names, aliases)
    }


def _finding_total(core, path, repo, ref, implementer, aliases):
    if not implementer or not repo:
        return 0
    rounds = {}
    for pos, row in core._ledger_entries(path, strict=True):
        if core._alias_repo(row.get("repo"), aliases) != repo or core._ledger_ref_key(row.get("ref")) != core._ledger_ref_key(ref):
            continue
        if row.get("event") == "escalate" and core._entry_role(row) == "implementer":
            rounds.clear()
        elif row.get("event") == "review-round":
            rounds[row.get("run_id") or pos] = row
    return sum(value for row in rounds.values() if row.get("implementer") == implementer
               for kind, value in (row.get("finding_classes") or {}).items()
               if kind in REVIEW_BLOCKING_CLASSES and type(value) is int and value > 0)


def _selected_rung(core, path, repo, ref, implementer, aliases):
    rung = None
    for _, row in core._ledger_entries(path, strict=True):
        if (row.get("event") == "select" and core._entry_role(row) == "implementer"
                and core._alias_repo(row.get("repo"), aliases) == repo and row.get("ref") == ref):
            candidate = row.get("effective") or row.get("requested")
            parsed = core._parse_pme(candidate, allow_slash=True) if isinstance(candidate, str) else None
            if parsed and (not implementer or parsed[1] == implementer):
                rung = candidate
    return rung or "<provider:model@effort>"


def _review_model(core, catalog, flag, value, selection=None):
    model_name = selection[1] if selection else value
    if model_name and (model := core.resolve_implementer(catalog, model_name)):
        return model
    rejected = repr(value) if value is not None else "missing"
    suggestion = core._sibling_module("orch_assets").suggest_review_model(catalog, model_name or "")
    if suggestion:
        replacement = f"{selection[0]}:{suggestion}@{selection[2]}" if selection else suggestion
        raise ValueError(f"--{flag} {rejected}: unresolved model; replace with "
                         f"--{flag} {shlex.quote(replacement)} and rerun review-round")
    raise ValueError(f"--{flag} {rejected}: model required; copy the catalog model ID from the dispatch "
                     f"receipt into --{flag} and rerun review-round")


def _review_identity(core, a, assets_path):
    identity = (a.reviewer, a.implementer, a.report, a.head if a.base is None else None)
    if all(value is None for value in identity):
        return {}
    head = core._sibling_module("orch_review_inputs").review_head(core, a.head)
    selection = core._parse_pme(a.reviewer, allow_slash=True)
    if not selection:
        rejected = repr(a.reviewer) if a.reviewer is not None else "missing"
        raise ValueError(f"--reviewer {rejected}: pass --reviewer P:M@E from the dispatch receipt and rerun review-round")
    load_catalog = core._range_diff_catalog if a.rebase_from is not None else core.load_catalog_with_local
    catalog = load_catalog(core._opt_str(a, "catalog") or core.DEF_CATALOG, assets_path)
    reviewed = _review_model(core, catalog, "reviewer", a.reviewer, selection)
    implemented = _review_model(core, catalog, "implementer", a.implementer)
    if a.report and not _review_report(a.report):
        raise ValueError("pass the reviewer's report link with --report URL")
    if a.report:
        authority_and_path = a.report.split("://", 1)[1].split("#", 1)[0]
        authority = re.split(r"[/?]", authority_and_path, maxsplit=1)[0]
        if "@" in authority or "?" in authority_and_path:
            raise ValueError("remove credentials or query string from --report URL")
    return {"head": head, "provider": selection[0], "model": reviewed["id"], "effort": selection[2],
            "implementer": implemented["id"], "family": reviewed["family"], "author_family": implemented["family"],
            "relation": _review_relation(implemented["family"], reviewed["family"]),
            **({"report": a.report} if a.report else {})}


def _review_commit(core, root, revision):
    if not isinstance(revision, str):
        return None
    value = revision if revision == "HEAD" else revision.lower()
    if value != "HEAD" and not core.COMMIT_SHA.fullmatch(value):
        return None
    rc, out = core._git(root, "--no-replace-objects", "rev-parse", "--verify", "--end-of-options", value + "^{commit}")
    commit = out.strip()
    return commit if rc == 0 and core.COMMIT_SHA.fullmatch(commit) and value in ("HEAD", commit) else None


def _review_pointer(value):
    return isinstance(value, str) and bool(re.fullmatch(
        r"(?:[A-Za-z0-9][A-Za-z0-9._:-]*|https?://[^\s/@?#]+(?:/[^\s?#]*)?)", value))


def _review_report(value):
    return isinstance(value, str) and bool(re.fullmatch(r"[a-z][a-z0-9+.-]*://\S+", value))


def _has_range_diff(row):
    return any(key in row for key in ("scope", "old_base", "old_head"))


def _review_row_shape(core, row):
    def sha(value):
        return isinstance(value, str) and core.COMMIT_SHA.fullmatch(value)

    if row.get("checkout_head") is not None and not sha(row["checkout_head"]):
        return False
    resolves = row.get("resolves", [])
    if not isinstance(resolves, list) or not all(isinstance(run, str) and core.RUN_ID.fullmatch(run) for run in resolves):
        return False
    if _has_range_diff(row) and not (
        row.get("scope") in ("range-diff", "merge-resolution") and sha(row.get("old_base")) and sha(row.get("old_head"))
        and row.get("base") and row["old_base"] not in (row["base"], row["old_head"])
        and row["old_head"] != row.get("head") and row.get("delta_from") is None
    ):
        return False
    if row.get("base") is None:
        return row.get("delta_from") is None
    return (sha(row["base"]) and sha(row.get("head")) and isinstance(row.get("dirty"), bool)
            and (row.get("delta_from") is None or sha(row["delta_from"])))


def _receipt_family(core, catalog, row):
    name = row.get("model")
    model = core.resolve_implementer(catalog, name) if isinstance(name, str) else None
    if (model and model["family"] == row.get("family") and isinstance(row.get("provider"), str)
            and core.POOL_ID.fullmatch(row["provider"]) and isinstance(row.get("effort"), str)
            and core._parse_pme(f"{row['provider']}:{name}@{row['effort']}")):
        return model["family"]
    return None


def _unresolved_reviews(reviews):
    resolved = {run for _, row in reviews if not _has_range_diff(row) for run in row.get("resolves", ())}
    return [(n, row) for n, row in reviews if row.get("run_id") not in resolved]


def _review_finding_counts(values):
    counts = {}
    message = "pass --finding-class CLASS or CLASS=COUNT (" + ", ".join(REVIEW_FINDING_CLASSES) + ")"
    for value in values:
        kind, sep, count = value.partition("=")
        try:
            n = int(count) if sep else 1
        except ValueError:
            raise ValueError(message) from None
        if kind not in REVIEW_FINDING_CLASSES or n < 1:
            raise ValueError(message)
        counts[kind] = counts.get(kind, 0) + n
    return counts


def _review_report_result(path):
    headers = {}
    try:
        with open(os.path.expanduser(path), encoding="utf-8") as stream:
            for line in stream:
                key, _, value = line.partition(":")
                if key not in ("VERDICT", "FINDINGS"):
                    continue
                if key in headers:
                    raise ValueError(f"use one {key}: line in --from-report")
                headers[key] = value.strip()
    except (OSError, UnicodeError):
        raise ValueError("pass a readable UTF-8 review file with --from-report") from None
    result = headers.get("VERDICT")
    if result not in REVIEW_RESULTS:
        raise ValueError("use VERDICT: " + "|".join(REVIEW_RESULTS) + " in --from-report")
    counts = _review_finding_counts(headers.get("FINDINGS", "").split())
    if result == "clean" and counts:
        raise ValueError("omit FINDINGS: for VERDICT: clean")
    if result == "findings" and not counts:
        raise ValueError("include FINDINGS: CLASS=COUNT ... for VERDICT: findings")
    return result, counts


def _rebase_review_range(core, value, row, earlier, *, flag="--rebase-from"):
    old_base, sep, old_head = value.lower().partition("..")
    if not sep:
        old_head = old_base
    if not core.COMMIT_SHA.fullmatch(old_head) or old_head == row["head"]:
        raise ValueError(f"pass a distinct full old head SHA or OLD_BASE..OLD_HEAD with {flag}")
    bases = {prior["base"] for prior in earlier if prior.get("head") == old_head
             and prior.get("base") not in (None, row["base"])}
    if not sep:
        if len(bases) != 1:
            raise ValueError(f"pass the earlier reviewed OLD_BASE..OLD_HEAD with {flag}, or use --delta-from on the same base")
        old_base = next(iter(bases))
    return {"scope": "range-diff", "old_base": old_base, "old_head": old_head}


def _range_same_family_allowed(core, command_args, options, catalog):
    available = core._review_discovery(command_args)

    def allowed(family):
        if available is None or not options["cross_family_high_risk"]:
            return True
        assets = core._assets_at(core._opt_str(command_args, "assets") or core.def_assets())
        families = core._review_families(core._exposed_review_models(catalog(), assets, available))
        return not (families - {family})

    return allowed


def _validate_review_evidence(core, effective, n, rows, explicit, repo_dir, catalog, options, path, names,
                              aliases, implementer_runs, command_args, retry, requested):
    range_diff = _has_range_diff(effective)
    earlier = rows[:n - 1]
    resolution_history = earlier
    delta = effective.get("delta_from")
    if range_diff or (explicit and delta and any(row.get("scope") == "merge-resolution" for row in earlier)):
        def author_for(base, head):
            return core._implementation_receipt(path, effective["repo"], effective["ref"], aliases, base, head)

        range_author_runs = implementer_runs | _review_author_runs(
            core, path, effective["ref"], names, aliases, strict=True, roles=("orchestrator",),
        )
        allow_same_family = _range_same_family_allowed(core, command_args, options, catalog)
        checked = _review_resolution_rows(core, earlier, options, implementer_runs)
        verified, _ = core._checked_range_diffs(checked, repo_dir, catalog, author_for, options,
                                                implementer_runs=range_author_runs, command_args=command_args)
        resolution_history = [row for _, row in verified]
    if range_diff:
        if explicit:
            raise ValueError(f"review {effective['run_id']} covers only the range-diff; record a full review with "
                             + retry(effective, explicit))
        command = core._rebase_review_command(command_args, repo_dir, effective["repo"], effective["ref"],
                                               (effective["old_base"], effective["old_head"]),
                                               effective["base"], effective["head"],
                                               {"model": effective.get("implementer", "MODEL")},
                                               merge=effective["scope"] == "merge-resolution")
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
        _validate_resolutions(core, effective, n, options, explicit, rows, repo_dir, retry, resolution_history)


def _record_review(core, path, record, now, self_limit, aliases, repo_dir, *, rebase_from, merge_from, catalog, options,
                   command_args, retry):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with core._file_lock(os.path.realpath(path) + ".reviews.lock"):
        event, run_id = record["event"], record["run_id"]
        names = core._repo_identity.checkout_identity(core, repo_dir, base_tip=None, aliases=aliases)
        names.add(record["repo"])
        core._repo_identity.ref_rows(core, path, record["ref"], names, repo_dir, None, strict=True)
        names.update(core._alias_repo(name, aliases) for name in tuple(names))
        rows = _review_rows(core, path, record["repo"], record["ref"], event=event, aliases=aliases,
                            strict=True, names=names)
        n = next((i for i, row in enumerate(rows, 1) if row.get("run_id") == run_id), len(rows) + 1)
        if event == "self-review" and (n <= len(rows) or len(rows) >= self_limit):
            return len(rows), record
        previous = rows[n - 1] if n <= len(rows) else {}
        earlier = rows[:n - 1]
        if not previous.get("checkout_head") and (checkout_head := _review_commit(core, repo_dir, "HEAD")):
            record["checkout_head"] = checkout_head
        requested = None
        if rebase_from is not None or merge_from is not None:
            scope = "merge-resolution" if merge_from is not None else "range-diff"
            if previous and previous.get("scope") != scope:
                raise ValueError(f"pass a new reviewer turn ID for the {scope}")
            record.update(_rebase_review_range(core, merge_from if merge_from is not None else rebase_from,
                                               record, earlier, flag="--merge-from" if merge_from is not None else "--rebase-from"))
            record["scope"] = scope
            if merge_from is not None and options.get("chain_automatic_merges"):
                merge_review = core._sibling_module("orch_merge_review")
                old = record["old_base"], record["old_head"]
                requested = record["base"], record["head"]
                try:
                    source, merge_range = merge_review._merge_review_endpoints(core, repo_dir, old, requested)
                except ValueError as exc:
                    raise merge_review._full_merge_review_error(
                        core, command_args, repo_dir, record["repo"], record["ref"], requested, exc,
                    ) from exc
                record["old_base"], record["old_head"] = source
                record["base"], record["head"] = merge_range

        explicit = record.get("resolves", [])
        saved = previous.get("resolves") or []
        added = [run for run in explicit if run not in saved]
        changes = {k: v for k, v in record.items() if k not in ("repo", "resolves", "checkout_head")}
        if previous and (any(previous.get(k) not in (None, val) for k, val in changes.items())
                         or (added and any(previous.get(k) != val for k, val in changes.items()))):
            message = f"use the original result and evidence for review {run_id} or pass a new reviewer turn ID"
            if explicit:
                message += "; record the new report with " + retry(previous, explicit)
            raise ValueError(message)
        effective = dict(previous) if previous and added else {**previous, **record}
        if event == "review-round":
            implementer_runs = (_review_author_runs(core, path, record["ref"], names, aliases, strict=True)
                                if explicit or _has_range_diff(effective) else set())
            if explicit and run_id in implementer_runs:
                raise ValueError(f"implementer run {run_id} cannot record --resolves; "
                                 f"request an independent review and record with {retry(effective, explicit)}")
            delta = effective.get("delta_from")
            if delta and not any(
                row.get("base") == effective["base"] and row.get("head") == delta and row.get("dirty") is False
                for row in earlier
            ):
                raise ValueError(f"record the review of {delta} first with clean-tree evidence on this base, "
                                 "or record a full review without --delta-from")
            result = effective.get("result") or DEFAULT_REVIEW_RESULT
            if result == "clean" and "finding_classes" in record:
                raise ValueError("pass --finding-class for a review with findings")
            effective["result"] = result
            _validate_review_evidence(core, effective, n, rows, explicit, repo_dir, catalog, options, path, names,
                                      aliases, implementer_runs, command_args, retry, requested)
            if explicit:
                effective["resolves"] = [*saved, *added]
            if result != "clean":
                # A null map lets a later call classify this round with the same ID.
                effective.setdefault("finding_classes", None)
        if effective != previous:
            effective["ts"] = previous.get("ts") or now.isoformat(timespec="seconds")
            effective.pop("resolves_added", None)
            effective.pop("resolves_amended_at", None)
            if previous and added:
                effective["resolves_added"] = added
                effective["resolves_amended_at"] = now.isoformat(timespec="seconds")
            core._append_ledger(path, effective)
        return n, effective


def _valid_finding_classes(core, counts):
    return isinstance(counts, dict) and bool(counts) and all(
        kind in REVIEW_FINDING_CLASSES and core._POSITIVE_INT(count) for kind, count in counts.items()
    )


def _nonblocking_resolution_issue(core, target, n, options):
    result = target.get("result")
    if result in ("regression", "design-gap"):
        return f"result {result}"
    if _review_outcome(core, target, n, options) == "redesign":
        return "outcome redesign"
    counts = target.get("finding_classes")
    if not _valid_finding_classes(core, counts):
        return "unclassified findings"
    if blocking := [kind for kind in REVIEW_BLOCKING_CLASSES if kind in counts]:
        return "blocking classes " + ", ".join(blocking)
    return None


def _resolution_source_ready(core, row, n, options):
    return (bool(row.get("base")) and row.get("dirty") is False and row.get("role") != "implementer"
            and _review_row_shape(core, row) and _review_outcome(core, row, n, options) in ("clean", "nonblocking"))


def _resolution_target(core, row):
    run = row.get("run_id")
    return (isinstance(run, str) and core.RUN_ID.fullmatch(run) and row.get("base")
            and row.get("dirty") is False and row.get("result") in REVIEW_RESULTS[1:] and _review_row_shape(core, row))


def _review_resolution_rows(core, rows, options, implementer_runs):
    """Use only recorded resolutions from eligible reviews of earlier findings."""
    earlier = {}
    checked = []
    for n, row in enumerate(rows, 1):
        run = row.get("run_id")
        row = {**row, "_implementer_run": isinstance(run, str) and run in implementer_runs}
        if "resolves" in row and not _has_range_diff(row):
            independent = not row["_implementer_run"] and _resolution_source_ready(core, row, n, options)
            row["resolves"] = [
                target_run for target_run in row["resolves"] if target_run in earlier
                and (row.get("result") == "clean" or not _nonblocking_resolution_issue(core, *earlier[target_run], options))
            ] if independent else []
        checked.append(row)
        if isinstance(run, str) and _resolution_target(core, row):
            earlier[run] = (row, n)
    return checked


def _validate_resolutions(core, row, n, options, runs, rows, repo_dir, retry, history):
    run_id = row["run_id"]
    if not _resolution_source_ready(core, row, n, options):
        raise ValueError(f"review {run_id} needs a clean or non-blocking result on a committed range to record "
                         f"--resolves for {', '.join(runs)}; record this report with {retry(row, [])} "
                         "and follow its action")
    examined = row["base"], row["head"]
    delta = row.get("delta_from")
    ancestors, _ = core._review_delta_history(history, examined[0], delta) if delta else (set(), [])
    targets = {target.get("run_id"): (m, target) for m, target in enumerate(rows, 1) if _resolution_target(core, target)}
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
        if row["result"] != "clean" and (issue := _nonblocking_resolution_issue(core, prior, m, options)):
            raise ValueError(f"{flag} requires a clean independent review because of {issue}; "
                             f"record its report with {retry(row, runs)}")
        previous_range = prior["base"], prior["head"]
        if previous_range == examined or previous_range in ancestors:
            continue
        current_patch = current_patch or core._review_patch_id(repo_dir, *examined)
        if current_patch and core._review_patch_id(repo_dir, *previous_range) == current_patch:
            continue
        command = retry(prior, [run], fix=True)
        raise ValueError(f"{flag} is outside review {run_id}'s range; verify the fixes in a review of "
                         f"{prior['base']}..{prior['head']} and record it with {command}")


def _text_only_paths(core, policy):
    project = core._map(policy.get("Review-options"))
    directory = project.get("changelog_fragment_dir")
    return tuple(project.get("text_only_paths", [directory.rstrip("/") + "/"] if directory else []))


def _text_review_range(core, a, repo_dir, repo, ref, path, aliases, command):
    commits = []
    for flag, value in (("base", a.base), ("head", a.head), ("delta-from", a.delta_from)):
        if not value or not core.COMMIT_SHA.fullmatch(value.lower()):
            raise ValueError(f"--{flag} {value or '(missing)'!r} needs a full commit ID; run {command}")
        commit = core._review_commit(repo_dir, value)
        if not commit:
            raise ValueError(f"cannot resolve {flag} {value}; fetch that commit and run {command}")
        commits.append(commit)
    base, head, prior = commits
    if head == prior:
        raise ValueError(f"head {head} equals the prior head; supply the edited commit and run {command}")
    if core._git(repo_dir, "--no-replace-objects", "merge-base", "--is-ancestor", prior, head)[0]:
        raise ValueError(f"head {head} is not a descendant of {prior}; select a recorded ancestor and run {command}")
    rows = _review_rows(core, path, repo, ref, aliases=aliases, strict=True, validate=True)
    if not any(row.get("base") == base and row.get("head") == prior and row.get("dirty") is False for row in rows):
        retry = core._review_fix_command(a, repo_dir, repo, ref, base, head)
        raise ValueError(f"no prior review row for {base}..{prior} on {ref}; review the full range and run {retry}")
    return base, head, prior


def _text_only_round(core, a, repo_dir, repo, ref, policy, path, aliases):
    args = ("--ref", ref, "--repo-dir", repo_dir, "--repo", repo)
    command = core._orch_command(a, "review-round", *args, "--text-only",
                                 preserve=("assets", "catalog", "ledger"))
    command += ' --base "$REVIEW_BASE" --head "$REVIEW_HEAD" --delta-from "$PRIOR_HEAD"'
    base, head, prior = _text_review_range(core, a, repo_dir, repo, ref, path, aliases, command)
    paths = _text_only_paths(core, policy)
    if not paths:
        project = core._map(policy.get("Review-options"))
        reason = ("text_only_paths is explicitly set to []" if "text_only_paths" in project
                  else "neither text_only_paths nor a changelog fragment directory is configured")
        retry = core._review_fix_command(a, repo_dir, repo, ref, base, head, delta=prior)
        source = shlex.quote(os.path.join(repo_dir, ".agents/orchestration.md"))
        raise ValueError(f"{prior}..{head}: {reason}; set Review-options to "
                         f'{{"text_only_paths":["docs/"]}} or {{"changelog_fragment_dir":"changes"}} in {source}; '
                         f"otherwise review the delta and run {retry}")
    if bad := core._review_ranges._non_text_delta(core, repo_dir, prior, head, paths):
        retry = core._review_fix_command(a, repo_dir, repo, ref, base, head, delta=prior)
        names = ", ".join(repr(name) if not name.isprintable() else name for name in bad)
        raise ValueError(f"{names} outside the text-only allowance for {prior}..{head}; review the delta and run {retry}")
    core._action(f"diff-check {prior}..{head} and record the result in the PR")
    return 0


def _passed_github_checks(core, item, head):
    checks, unavailable = core._sibling_module("orch_landing").github_check_evidence(item, head)
    return [check["name"] for check in checks if check["status"] == "passed"], unavailable


def _review_brief(core, a, assets, policy, repo_dir):
    head = core._review_commit(repo_dir, a.head or "HEAD")
    if not head:
        retry = core._orch_command(a, "review-round", "--brief", "--ref", a.ref,
                                   preserve=("repo", "repo_dir", "assets"))
        raise ValueError(f"review head {a.head or 'HEAD'!r} is unavailable; run {retry}" + ' --head "$REVIEW_HEAD"')
    project = core._map(policy.get("Review-options"))
    rerun = core._process_option(project, "reviewer_runs_ci_suites",
                                 core._preference(assets, "review.reviewer_runs_ci_suites"), False, core._BOOL)
    item = core.ForgeItem.parse(a.ref)
    checks, unavailable = (_passed_github_checks(core, item, head)
                          if item and item.repo.startswith("github.com/") and item.item_id.isdecimal()
                          else ([], f"non-GitHub PR ref {core._shown(a.ref, 120)}"))
    print(f"review head: {head}")
    print(f"reviewer_runs_ci_suites: {str(rerun).lower()}")
    if unavailable:
        print(f"advisory: CI read unavailable ({unavailable})")
        core._action("have the reviewer run the suites in VERIFICATION; include the reviewed head in the brief")
    else:
        print("passed CI checks: " + json.dumps(checks))
        core._action("include the reviewed head, passed CI checks, and the suite setting in the reviewer brief")
    return 0


def _pr_text_review(core, incompatible):
    if any(incompatible):
        core._action("use --text-only by itself or record a review run with its result and evidence")
        return 1
    core._action("diff-check the text and record the result in the PR")
    return 0


def _inspect_review(core, a, receipt_fields, repo_dir, repo, ref, assets, policy, path, aliases):
    if any((a.run_id, a.self_review, *receipt_fields)) or (a.brief and any((a.text_only, a.base, a.delta_from))):
        flag = "--brief" if a.brief else "--text-only"
        raise ValueError(f"{flag} cannot record a review for {ref}; "
                         f"run {core._review_fix_command(a, repo_dir, repo, ref)}")
    if a.brief:
        return _review_brief(core, a, assets, policy, repo_dir)
    return _text_only_round(core, a, repo_dir, repo, ref, policy, path, aliases)


def _report_review_record_error(core, exc):
    if isinstance(exc, core._sibling_module("orch_merge_review").MergeChainVerificationError):
        print(f"advisory: {exc.diagnostic}")
    core._action(str(exc))
    return 1


def review_round_cmd(core, a):
    core._begin(a)
    receipt_fields = (a.result, a.reviewer, a.implementer, a.report, a.finding_class,
                      a.rebase_from is not None, a.merge_from is not None, a.evidence, a.dirty, a.resolves, a.from_report,
                      core._opt_str(a, "forge_state"))
    review_fields = (*receipt_fields, a.base, a.head, a.delta_from)
    if a.text_only and not any((a.base, a.head, a.delta_from)):
        return _pr_text_review(core, (a.run_id, a.self_review, a.brief, *receipt_fields))
    if a.self_review and a.resolves:
        pass_id = a.run_id if a.run_id and core.RUN_ID.fullmatch(a.run_id) else None
        args = ("--ref", a.ref, "--self", *(("--run-id", pass_id) if pass_id else ()))
        command = core._orch_command(a, "review-round", *args, preserve=("repo", "repo_dir", "assets", "ledger"))
        if not pass_id:
            command += ' --run-id "$SELF_RUN_ID"'
        core._action(f"implementer pass {pass_id or '(missing ID)'} cannot record --resolves; record the pass with {command} "
                     "and request an independent review")
        return 1
    if a.self_review and a.from_report:
        core._action("use --from-report for an independent review round; record --self with a pass ID")
        return 1
    if a.self_review and any(review_fields):
        core._action("record --self with a pass ID or record the independent review with its result and evidence")
        return 1
    inspection = a.text_only or a.brief
    if not inspection and not core.RUN_ID.fullmatch(a.run_id or ""):
        source = "the self-review pass" if a.self_review else "the independent reviewer run"
        core._action(f"pass --run-id from {source}")
        return 1
    ap = core._opt_str(a, "assets") or core.def_assets()
    assets = core._assets_at(ap)
    aliases = core._repo_aliases(assets)
    if a.repo is not None and not core._typed_process_field("Repo-name", a.repo.strip()):
        core._action("pass a canonical name with --repo-name and a checkout with --repo-dir")
        return 1
    repo_dir = os.path.expanduser(a.repo_dir) if a.repo_dir is not None else core._default_repo_dir()
    if a.repo_dir is not None and not os.path.isdir(repo_dir):
        core._action("pass a readable repository directory with --repo-dir")
        return 1
    repo = core._log_repo(a, aliases, repo_dir)
    if not repo:
        core._action("pass --repo-name with the canonical repository name")
        return 1
    path = core._opt_str(a, "ledger") or core.def_ledger(ap)
    use_local_policy = a.repo_dir is not None or a.repo is None or repo == core._log_repo(None, aliases, repo_dir)
    now = core.get_now(core._opt_str(a, "now"))
    gate = core._Gate(a, "review-round", a.ref, assets=assets, repo=repo, now=now)
    try:
        policy = core._project_options(repo_dir, strict_review=a.text_only) if use_local_policy else {}
        options = _review_options(core, assets, policy)
        self_limit = options["max_self_passes"]
        ref = core._review_checkout_ref(repo_dir, a.ref)
        if inspection:
            return _inspect_review(core, a, receipt_fields, repo_dir, repo, ref, assets, policy, path, aliases)

        def retry(review, runs, *, fix=False):
            return core._review_fix_command(a, repo_dir, repo, ref, review.get("base"),
                                            None if fix else review.get("head"),
                                            delta=review.get("head") if fix else review.get("delta_from"), resolves=runs)

        row = {"repo": repo, "ref": ref, "run_id": a.run_id}
        if a.self_review:
            row.update(event="self-review", role="implementer")
        else:
            if a.from_report and (a.result is not None or a.finding_class):
                raise ValueError("use --from-report or --result and --finding-class")
            result, counts = (_review_report_result(a.from_report) if a.from_report
                              else (a.result, _review_finding_counts(a.finding_class)))
            row.update(event="review-round", role="reviewer", **_review_identity(core, a, ap))
            row.update(core._review_range(a, repo_dir))
            if result is not None:
                row["result"] = result
            if counts:
                row["finding_classes"] = counts
            if a.resolves:
                row["resolves"] = list(dict.fromkeys(a.resolves))
        n, recorded = _record_review(
            core, path, row, now, self_limit, aliases, repo_dir,
            rebase_from=a.rebase_from, merge_from=a.merge_from, options=options, command_args=a, retry=retry,
            catalog=lambda: core._range_diff_catalog(core._opt_str(a, "catalog") or core.DEF_CATALOG, ap),
        )
    except (OSError, UnicodeError):
        core._action("restore ledger access before recording the review round")
        return 1
    except ValueError as exc:
        return _report_review_record_error(core, exc)
    try:
        total = _finding_total(core, path, repo, ref, recorded.get("implementer"), aliases)
        rung = _selected_rung(core, path, repo, ref, recorded.get("implementer"), aliases)
    except (OSError, UnicodeError, ValueError):
        core._action("restore ledger access before reading review findings")
        return 1
    return _report_review_round(core, a, self_limit, ref, n, recorded, options, gate, row,
                                total, rung, core._escalation_prefs(assets)["findings"], retry)


def _report_review_round(core, a, self_limit, ref, n, recorded, options, gate, row, total, rung, threshold, retry):
    if a.self_review:
        print(f"self-review: {n}/{self_limit} for {ref}")
        description = "cross-family review" if core._review_discovery(a) is None else "independent review"
        core._action(f"stop self-review; request the {description}" if n >= self_limit
                else f"continue self-review if needed or request the {description}")
        return 0
    print(f"round: {n}/{options['max_rounds']} for {ref}")
    if recorded.get("family") and recorded.get("base"):
        if core._review_discovery(a) is None:
            print(f"review families: {recorded['author_family']} -> {recorded['family']}; run {a.run_id}")
        else:
            relation = _review_relation(recorded["author_family"], recorded["family"])
            print(f"review relation: {relation}; run {a.run_id}")
    if recorded.get("base"):
        delta = recorded.get("delta_from")
        scope = "delta" if delta else "full"
        dirty = ", dirty tree" if recorded.get("dirty") else ""
        if recorded.get("scope") in ("range-diff", "merge-resolution"):
            print(f"evidence: {recorded['old_base']}..{recorded['old_head']} -> "
                  f"{recorded['base']}..{recorded['head']} ({recorded['scope']})")
        else:
            print(f"evidence: {delta or recorded['base']}..{recorded['head']} ({scope}{dirty})")
    if resolved := recorded.get("resolves"):
        print("resolved findings: " + ", ".join(resolved))
    forge_state = core._opt_str(a, "forge_state")
    failed_checks, ci_fixes = core._landing_preflight._review_forge_ci(core, forge_state, ref, recorded.get("head"))
    ci_action = None
    warn_ci = (recorded.get("result") == "clean" and failed_checks
               and core._preference(gate.assets, "review.warn_red_ci_on_clean", True) is not False)
    if warn_ci:
        failures = ", ".join(failed_checks)
        print(f"advisory: clean review at {recorded['head']} has failed checks: {failures}")
        command = retry(recorded, (), fix=True) + " --forge-state " + shlex.quote(forge_state)
        ci_action = (f"rerun {failures} on {recorded['head']}, or fix the failures, review the delta, "
                     f"refresh the forge state for the fixed head, and record the new review with {command}")
    outcome = _review_outcome(core, recorded, n, options)

    def escalation(action):
        if outcome != "clean" and (outcome == "redesign" or total >= threshold):
            quoted_rung = shlex.quote(rung) if not rung.startswith("<") else rung
            cause = f"findings --findings {total}" if total >= threshold else "rework"
            action += (f"; run orch.py escalate --role implementer --ref {shlex.quote(ref)} "
                       f"--current {quoted_rung} --cause {cause} "
                       "--available <provider:model,...> --complexity <complexity> --risk <risk>")
        return action

    def with_ci_fixes(action):
        steps = (action, *ci_fixes) if outcome == "redesign" else (*ci_fixes, action)
        return "; ".join(steps)

    gate.inputs = {"review": row, "options": options, "round": n}
    if recorded.get("dirty") and outcome in ("clean", "nonblocking"):
        action = "review the committed range from a clean tree before landing"
        action = f"{action}; {ci_action}" if ci_action else escalation(action)
        gate.hold("dirty-range", with_ci_fixes(action))
        return 0
    if outcome == "nonblocking":
        gate.passed(manual="override" if recorded["finding_classes"].get("accepted-risk")
                    and "accepted-risk" in options["after_cap_nonblocking"] else None)
        counts = recorded["finding_classes"]
        accepted = counts.get("accepted-risk", 0) if "accepted-risk" in options["after_cap_nonblocking"] else 0
        issues = sum(counts.values()) - accepted
        args = ["--ref", ref, "--repo-name", recorded["repo"]]
        if a.repo_dir is not None:
            args.extend(("--repo", a.repo_dir))
        if recorded.get("base"):
            args.extend(("--base", recorded["base"], "--head", recorded["head"]))
        command = core._orch_command(a, "land-check", *args, preserve=("assets", "catalog", "ledger"))
        action = (f"file {issues} follow-up issue(s) and add {accepted} line(s) to Accepted risk "
                  f'in the PR body for {ref}, then run {command} --risk "$REVIEW_RISK"')
        core._action(with_ci_fixes(escalation(action) if n >= options["max_rounds"] else action))
        return 0
    actions = {
        "clean": "review complete",
        "classify": "classify remaining findings and rerun review-round with --finding-class and the same --run-id",
        "redesign": "stop-and-redesign; report the finding and round evidence to the orchestrator",
        "continue": "fix the findings and re-review the delta",
    }
    if outcome == "clean":
        gate.passed()
    else:
        gate.hold(outcome)
    core._action(with_ci_fixes(ci_action or escalation(actions[outcome])))
    return 0


def _review_effective(core, attempt, catalog):
    select, complete = attempt.get("select"), attempt.get("complete") or {}
    if not select:
        return None
    value = core._parse_pme(complete.get("effective") or select.get("effective"), allow_slash=True)
    if value and (model := core.resolve_implementer(catalog, value[1])):
        return value[0], model
    return None


def _review_blocking_classes(value):
    return (isinstance(value, list) and all(isinstance(kind, str) and kind in REVIEW_BLOCKING_CLASSES for kind in value)
            and len(set(value)) == len(value))


def _review_nonblocking_classes(value):
    if not isinstance(value, list) or any(kind not in REVIEW_NONBLOCKING_CLASSES for kind in value):
        return False
    return "follow-up" in value and len(set(value)) == len(value)


def _review_options(core, assets, policy):
    project = core._map(policy.get("Review-options"))
    scoped = core._map(core._map(project.get("by_harness")).get(getattr(assets, "harness", None)))
    user_scope = getattr(assets, "scoped_review_requirement", None)
    if user_scope is False and project.get("cross_family_high_risk") is True:
        user_scope = None
    requirement = scoped.get("cross_family_high_risk", user_scope)
    global_requirement = core._process_option(project, "cross_family_high_risk",
                                         core._preference(assets, "review.cross_family_high_risk"), False, core._BOOL)
    return {
        "chain_automatic_merges": project.get("chain_automatic_merges", True),
        "max_rounds": core._process_option(project, "max_rounds", core._preference(assets, "review.max_rounds"), 3),
        "stop_on_regression": core._process_option(project, "stop_on_regression", core._preference(assets, "review.stop_on_regression"), True, core._BOOL),
        "block_followups_before_cap": core._process_option(
            project, "block_followups_before_cap", core._preference(assets, "review.block_followups_before_cap"),
            False, core._BOOL),
        "after_cap_blocking": core._process_option(project, "after_cap_blocking", core._preference(assets, "review.after_cap_blocking"),
                                              REVIEW_BLOCKING_CLASSES, _review_blocking_classes),
        "after_cap_nonblocking": core._process_option(project, "after_cap_nonblocking", core._preference(assets, "review.after_cap_nonblocking"),
                                                 REVIEW_NONBLOCKING_CLASSES, _review_nonblocking_classes),
        "max_self_passes": core._process_option(project, "max_self_passes", core._preference(assets, "review.max_self_passes"), 2, core._RETRY_COUNT),
        **({"text_only_paths": paths} if (paths := _text_only_paths(core, policy)) else {}),
        "cross_family_high_risk": global_requirement if requirement is None else requirement,
        "scoped_cross_family_requirement": requirement,
        "allow_authorized_exception": core._process_option(project, "allow_authorized_exception",
                                                      core._preference(assets, "review.allow_authorized_exception"), False, core._BOOL),
    }


def _review_outcome(core, record, rounds, options):
    result = record.get("result")
    if result == "clean":
        return "clean"
    if result == "design-gap" or (result == "regression" and options["stop_on_regression"]):
        return "redesign"
    at_cap = rounds >= options["max_rounds"]
    if result in REVIEW_RESULTS and "finding_classes" in record:
        counts = record["finding_classes"]
        if at_cap and (counts is None or counts == {}):
            return "classify"
        if _valid_finding_classes(core, counts) and not any(kind in counts for kind in options["after_cap_blocking"]):
            if at_cap or (result == "findings" and not options.get("block_followups_before_cap")
                          and set(counts).issubset(REVIEW_NONBLOCKING_CLASSES)):
                return "nonblocking"
    return "redesign" if at_cap else "continue"
