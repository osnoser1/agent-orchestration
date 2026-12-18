"""Review evidence, recording, and round limits."""

import os
import shlex


try:
    from orch_review_identity_reporting import (
        _review_pointer as _review_pointer,
        _receipt_family as _receipt_family,
        _review_finding_counts as _review_finding_counts,
        _passed_github_checks as _passed_github_checks,
        _review_brief as _review_brief,
        _pr_text_review as _pr_text_review,
        _review_effective as _review_effective,
        _review_relation as _review_relation,
        _review_model as _review_model,
        _review_identity as _review_identity,
        _review_report as _review_report,
        _print_review_range as _print_review_range,
        _report_review_round as _report_review_round,
    )
except ModuleNotFoundError:
    from importlib.util import module_from_spec, spec_from_file_location
    from pathlib import Path

    _spec = spec_from_file_location("orch_review_identity_reporting", Path(__file__).with_name("orch_review_identity_reporting.py"))
    _module = module_from_spec(_spec)
    _spec.loader.exec_module(_module)
    _review_pointer = _module._review_pointer
    _receipt_family = _module._receipt_family
    _review_finding_counts = _module._review_finding_counts
    _passed_github_checks = _module._passed_github_checks
    _review_brief = _module._review_brief
    _pr_text_review = _module._pr_text_review
    _review_effective = _module._review_effective
    _review_relation = _module._review_relation
    _review_model = _module._review_model
    _review_identity = _module._review_identity
    _review_report = _module._review_report
    _print_review_range = _module._print_review_range
    _report_review_round = _module._report_review_round

try:
    from orch_review_policy import (
        DEFAULT_REVIEW_RESULT as DEFAULT_REVIEW_RESULT,
        REVIEW_BLOCKING_CLASSES as REVIEW_BLOCKING_CLASSES,
        REVIEW_FINDING_CLASSES as REVIEW_FINDING_CLASSES,
        REVIEW_NONBLOCKING_CLASSES as REVIEW_NONBLOCKING_CLASSES,
        REVIEW_CAP_BLOCKING_CLASSES as REVIEW_CAP_BLOCKING_CLASSES,
        REVIEW_RESULTS as REVIEW_RESULTS,
        _valid_finding_classes as _valid_finding_classes,
        _text_only_paths as _text_only_paths,
        _review_blocking_classes as _review_blocking_classes,
        _review_nonblocking_classes as _review_nonblocking_classes,
        _review_options as _review_options,
        _review_outcome as _review_outcome,
    )
except ModuleNotFoundError:
    from importlib.util import module_from_spec, spec_from_file_location
    from pathlib import Path

    _spec = spec_from_file_location("orch_review_policy", Path(__file__).with_name("orch_review_policy.py"))
    _module = module_from_spec(_spec)
    _spec.loader.exec_module(_module)
    DEFAULT_REVIEW_RESULT = _module.DEFAULT_REVIEW_RESULT
    REVIEW_BLOCKING_CLASSES = _module.REVIEW_BLOCKING_CLASSES
    REVIEW_FINDING_CLASSES = _module.REVIEW_FINDING_CLASSES
    REVIEW_NONBLOCKING_CLASSES = _module.REVIEW_NONBLOCKING_CLASSES
    REVIEW_CAP_BLOCKING_CLASSES = _module.REVIEW_CAP_BLOCKING_CLASSES
    REVIEW_RESULTS = _module.REVIEW_RESULTS
    _valid_finding_classes = _module._valid_finding_classes
    _text_only_paths = _module._text_only_paths
    _review_blocking_classes = _module._review_blocking_classes
    _review_nonblocking_classes = _module._review_nonblocking_classes
    _review_options = _module._review_options
    _review_outcome = _module._review_outcome


def _review_rows(core, path, repo, ref=None, *, event="review-round", aliases=None, strict=False,
                 validate=False, legacy=False, defer_range_diff_validation=False, names=None, row_filter=None, entries=None, ref_key=None,
                 candidate=None, peers=None, audit=None):
    """Collect equivalent reviews before projecting the incoming turn onto the local history."""
    rounds = {}
    if entries is None:
        entries = core._ledger.backend(path).iter_entries(strict=strict, validate=validate)
    if audit:
        entries = tuple(entries)
        audit(entries)
    matched = []
    if candidate:
        cap_key = core._sibling_module("orch_review_cap").cap_ref_key
        target = cap_key(core, ref)
    for pos, row in entries:
        if row.get("event") != event or (row_filter is not None and not row_filter(row)):
            continue
        row_ref = ref_key(row.get("ref")) if ref_key else (core._ledger_ref_key(row.get("ref")) if legacy else row.get("ref"))
        if (ref is None and core._refs.active_scope()) or core._refs.reader_match(
                core, row, ref is None or row_ref == ref, event, repo, aliases=aliases, names=names):
            matched.append(((pos, ref or row_ref), row))
        if candidate and core._refs.reader_match(core, row, cap_key(core, row_ref) == target, "peers", repo, aliases=aliases, names=names):
            peers[(row_ref, core._runs.key(row.get("run_id")))] = row
    if ref is not None:
        matched = core._runs.historical(matched, evidence=_round_evidence, candidate=candidate)
    for (pos, row_ref), row in matched:
        remember_round(core, rounds, row_ref, pos, row, validate, defer_range_diff_validation)
    return list(rounds.values())


def remember_round(core, rounds, row_ref, pos, row, validate=False, defer_range_diff_validation=False):
    validate_row = not defer_range_diff_validation if _has_range_diff(row) else validate
    if validate_row and not _review_row_shape(core, row):
        raise ValueError("repair the malformed review round in the review ledger")
    key = (str(row_ref), core._runs.key(row.get("run_id")) or pos)
    rounds[key] = row  # an evidence update preserves the round's original position


def _review_author_runs(core, path, ref, names, aliases, *, strict, roles=("implementer",), key=None):
    key = key or core._ledger_ref_key
    ref_key = key(ref)
    scope = core._refs.active_scope()
    entries = scope.entries if scope and scope.complete else core._ledger.backend(path).iter_entries(strict=strict)
    return {
        run for _, row in entries
        for field in ("run_id", "worker_run")
        if (run := core._runs.key(row.get(field)))
        and (("implementer" in roles and row.get("event") == "self-review") or (
            row.get("event") in ("complete", "select") and core._entry_role(row) in roles
        ))
        and core._refs.reader_match(core, row, key(row.get("ref")) == ref_key, "author", row.get("repo"),
                                    aliases=aliases, names=names)
    }


def _review_commit(core, root, revision):
    if not isinstance(revision, str):
        return None
    value = revision if revision == "HEAD" else revision.lower()
    if value != "HEAD" and not core.COMMIT_SHA.fullmatch(value):
        return None
    rc, out = core._git(root, "--no-replace-objects", "rev-parse", "--verify", "--end-of-options", value + "^{commit}")
    commit = out.strip()
    return commit if rc == 0 and core.COMMIT_SHA.fullmatch(commit) and value in ("HEAD", commit) else None


def _has_range_diff(row):
    return any(key in row for key in ("scope", "old_base", "old_head"))


def _review_row_shape(core, row):
    def sha(value):
        return isinstance(value, str) and core.COMMIT_SHA.fullmatch(value)

    if row.get("checkout_head") is not None and not sha(row["checkout_head"]):
        return False
    resolves = row.get("resolves", [])
    if not isinstance(resolves, list) or not all(isinstance(run, str) and core._runs.key(run) for run in resolves):
        return False
    if _has_range_diff(row) and not (
        row.get("scope") in ("range-diff", "merge-resolution") and sha(row.get("old_base")) and sha(row.get("old_head"))
        and row.get("base") and row["old_base"] not in (row["base"], row["old_head"])
        and row["old_head"] != row.get("head")
        and (row.get("scope") == "range-diff" or row.get("delta_from") is None)
    ):
        return False
    if row.get("base") is None:
        return row.get("delta_from") is None
    return (sha(row["base"]) and sha(row.get("head")) and isinstance(row.get("dirty"), bool)
            and (row.get("delta_from") is None or sha(row["delta_from"])))


def _unresolved_reviews(core, reviews):
    resolved = {run for _, row in reviews if not _has_range_diff(row) or row.get("delta_from") for run in row.get("resolves", ())}
    return [(n, row) for n, row in reviews if core._runs.key(row.get("run_id")) not in resolved]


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


def _review_history_context(core, path, aliases, record, now, catalog, assets, command_args, emit):
    """Return the implementer context, or warn and return none so the review row is still written."""
    try:
        return core._sibling_module("orch_outcomes").review_context(core, path, aliases, record, now, catalog, assets)
    except Exception:
        command = core._orch_command(command_args, "ledger-check", "--ledger", path, preserve=("assets",))
        emit(f"advisory: implementer history context unavailable. Run {command}")
        return {}


def _merge_request(core, repo_dir, record, command_args):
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
    if merge_range != requested:
        core._sibling_module("orch_review_inputs").require_full_review(
            core, repo_dir, record, command_args, "review the merge and subsequent commits")
    return requested


_EVIDENCE = ("base", "head", "delta_from", "scope", "old_base", "old_head", "result", "finding_classes")


def _round_evidence(row):
    return [(row.get(field) or DEFAULT_REVIEW_RESULT) if field == "result" else (row.get(field) or None) for field in _EVIDENCE]


def _moved_review(core, peers, record, aliases):
    """Check the incoming spelling against the latest evidence for each equivalent ref and run."""
    projected = core._runs.historical(list(peers.items()), candidate=record["run_id"])
    for (ref, original), row in projected:
        if not core._runs.same(row.get("run_id"), record["run_id"]):
            continue
        stored, incoming = _round_evidence(row), _round_evidence(record)
        if core._runs.same(original, record["run_id"]):
            if (core._refs.shadow_match(row, ref == record["ref"], "moved", record["repo"], aliases=aliases)
                    or all(old in (None, new) for old, new in zip(stored, incoming))):
                continue
        elif stored == incoming:
            continue
        return original, row
    return None


class _IdentityHold(Exception):
    pass


def _record_history(core, path, record, aliases, assets, options, cap):
    event, run_id = record["event"], record["run_id"]
    names = {record["repo"]}

    def audit(entries):
        nonlocal snapshot, count
        snapshot = cap.history(core, path, record["repo"], record["ref"], assets, entries)
        count, scope = cap.evaluate_scope(core, snapshot, options)
        if hold := cap.review_hold(scope, count, options):
            raise _IdentityHold(hold)
        if scope and (bound := vars(scope.change.args).get("_review_binding")):
            if not any(row == bound for _, row in entries) or not scope.match(
                    bound, bound["ref"] == core._ledger_ref_key(scope.change.raw), "binding"):
                raise ValueError("pass the same --ref used for select and rerun review-round with the bound selection")

    snapshot, count = None, 0
    peers = {}
    rows = _review_rows(core, path, record["repo"], record["ref"], event=event, aliases=aliases, strict=True, names=names,
                        candidate=run_id if event == "review-round" else None, peers=peers, audit=audit)
    if scope := core._refs.active_scope():
        scope.observe_cap()
    return rows, peers, snapshot, count


def _record_review(core, path, record, now, self_limit, aliases, repo_dir, *, rebase_from, merge_from, catalog, assets, options,
                   command_args, retry):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with core._file_lock(os.path.realpath(path) + ".reviews.lock"):
        event, run_id = record["event"], record["run_id"]
        names = {record["repo"]}
        cap = core._sibling_module("orch_review_cap")
        rows, peers, snapshot, count = _record_history(core, path, record, aliases, assets, options, cap)
        n = next((i for i, row in enumerate(rows, 1) if core._runs.same(row.get("run_id"), run_id)), len(rows) + 1)
        ci_lines = []
        failed_checks, ci_fixes = [], []
        if event == "self-review" and (n <= len(rows) or len(rows) >= self_limit):
            return len(rows), record, (ci_lines, failed_checks, ci_fixes), (None, 0, None), False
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
                requested = _merge_request(core, repo_dir, record, command_args)
        if peers and (moved := _moved_review(core, peers, record, aliases)):
            original, prior = moved
            spelling = "" if core._runs.same(original, run_id) else f" as {original}"
            classify = (f"classify it with --run-id {original} and --finding-class CLASS; "
                        if prior.get("result") == "findings" and not prior.get("finding_classes") else "")
            raise ValueError(f"review turn {run_id} is already recorded{spelling} for {prior.get('repo')} {prior.get('ref')} "
                             f"at head {prior.get('head') or '(none)'} with other evidence; {classify}replay it only with that "
                             f"record's range and result, or dispatch a fresh reviewer turn and record it with {retry(record, ())}")

        explicit = record.get("resolves", [])
        saved = previous.get("resolves") or []
        added = [run for run in explicit if core._runs.key(run) not in saved]
        changes = {k: v for k, v in record.items() if k not in ("repo", "resolves", "checkout_head")}
        if previous and (any(previous.get(k) not in (None, val) for k, val in changes.items())
                         or (added and any(previous.get(k) != val for k, val in changes.items()))):
            message = f"use the original result and evidence for review {run_id} or pass a new reviewer turn ID"
            if explicit:
                message += "; record the new report with " + retry(previous, explicit)
            raise ValueError(message)
        effective = dict(previous) if previous and added else {**previous, **record}
        if event == "review-round":
            if not previous:
                effective.update(_review_history_context(core, path, aliases, record, now, catalog, assets, command_args,
                                                         ci_lines.append))
            if record.get("risk") == "high":
                effective["risk"] = "high"
            implementer_runs = (_review_author_runs(core, path, record["ref"], names, aliases, strict=True)
                                if explicit or _has_range_diff(effective) else set())
            if explicit and core._runs.key(run_id) in implementer_runs:
                raise ValueError(f"implementer run {run_id} cannot record --resolves; "
                                 f"request an independent review and record with {retry(effective, explicit)}")
            delta = effective.get("delta_from")
            if delta and not _has_range_diff(effective) and not any(
                row.get("base") == effective["base"] and row.get("head") == delta and row.get("dirty") is False
                for row in earlier
            ):
                raise ValueError(f"record the review of {delta} first with clean-tree evidence on this base, "
                                 "or record a full review with "
                                 + retry({**effective, "delta_from": None}, ()))
            result = effective.get("result") or DEFAULT_REVIEW_RESULT
            if (result == "clean" and previous and "finding_classes" not in previous
                    and "finding_classes" in record):
                raise ValueError("pass --finding-class for a review with findings")
            if result == "clean" and any(k not in REVIEW_NONBLOCKING_CLASSES for k in effective.get("finding_classes", {})):
                raise ValueError("pass only follow-up or accepted-risk --finding-class for a clean review")
            effective["result"] = result
            if not previous:
                snapshot = cap.validate_new_round(
                    core, path, effective, assets, command_args, repo_dir, retry, names, aliases, options, snapshot, count,
                )
            core._sibling_module("orch_review_receipts").validate_review_evidence(
                core, effective, n, rows, explicit, repo_dir, catalog, options, path, names,
                aliases, implementer_runs, command_args, retry, requested,
            )
            failed_checks, ci_fixes = _record_review_ci(core, command_args, effective, ci_lines.append)
            if explicit:
                effective["resolves"] = [*saved, *added]
            if result != "clean":
                # A null map lets a later call classify this round with the same ID.
                effective.setdefault("finding_classes", None)
        report = _report_inputs(core, path, record, effective, previous, aliases, assets, snapshot)
        written = effective != previous
        if written:
            _append_review(core, path, effective, previous, added, now)
        return n, effective, (ci_lines, failed_checks, ci_fixes), report, written


def _report_inputs(core, path, record, effective, previous, aliases, assets, snapshot):
    """Gather reporting inputs under the review lock before the new row is visible."""
    if not snapshot:
        return None, 0, None
    repo, ref, author = record["repo"], record["ref"], effective.get("implementer")
    if effective.get("cap_decision"):
        if effective["cap_decision"] == "close-and-redesign":
            # The compact cap projection intentionally omits report and evidence.
            evidence = core._sibling_module("orch_review_cap").redesign_rounds(core, path, assets, repo, ref)
            snapshot = evidence, snapshot[1], snapshot[2]
        return snapshot, 0, None
    pending = effective if effective != previous else None
    total = _finding_total(core, path, repo, ref, author, aliases, pending)
    return snapshot, total, _selected_rung(core, path, repo, ref, author, aliases)


def _append_review(core, path, effective, previous, added, now):
    if previous:
        effective["ref_identity"] = core._refs.inherited_ref(core, previous)
    effective["exact_run"] = True
    effective["ts"] = previous.get("ts") or now.isoformat(timespec="seconds")
    effective.pop("resolves_added", None)
    effective.pop("resolves_amended_at", None)
    if previous and added:
        effective["resolves_added"] = added
        effective["resolves_amended_at"] = now.isoformat(timespec="seconds")
    core._append_ledger(path, {k: v for k, v in effective.items() if k != "idempotency_key"})


def _record_review_ci(core, args, row, emit):
    if row.get("candidate_sha256"):
        if core._opt_str(args, "forge_state"):
            emit("advisory: verify forge CI on the resulting commit")
        return [], []
    failed_checks, fixes, red_ci = core._landing_preflight._review_forge_ci(
        core, core._opt_str(args, "forge_state"), row["ref"], row.get("head"), emit=emit,
    )
    if red_ci is not None:
        if row.get("red_ci") not in (None, red_ci):
            raise ValueError(f"use the original CI result for review {row['run_id']} or pass a new reviewer turn ID")
        row["red_ci"] = red_ci
    return failed_checks, fixes


def _resolution_issue(core, source, target, n, options):
    if source.get("result") == "clean":
        return None
    result = target.get("result")
    if result in ("regression", "design-gap"):
        return f"result {result} requires a clean independent review"
    if _review_outcome(core, target, n, options) == "redesign":
        return "outcome redesign requires a clean independent review"
    counts = target.get("finding_classes")
    if not _valid_finding_classes(core, counts):
        return "unclassified findings require a clean independent review"
    if set(counts).intersection(REVIEW_BLOCKING_CLASSES):
        remaining = source.get("finding_classes")
        if (source.get("result") != "findings" or not _valid_finding_classes(core, remaining)
                or not set(remaining).issubset(REVIEW_NONBLOCKING_CLASSES)):
            return "blocking findings require a clean verdict or findings with only follow-up or accepted-risk"
    return None


def _resolution_source_ready(core, row, n, options):
    return (bool(row.get("base")) and row.get("dirty") is False and row.get("role") != "implementer"
            and _review_row_shape(core, row) and _review_outcome(core, row, n, options) in ("clean", "nonblocking"))


def _resolution_target(core, row):
    run = row.get("run_id")
    return (isinstance(run, str) and core._runs.key(run) and row.get("base")
            and row.get("dirty") is False and row.get("result") in REVIEW_RESULTS[1:] and _review_row_shape(core, row))


def _review_resolution_rows(core, rows, options, implementer_runs, repo_dir):
    """Use only recorded resolutions from eligible reviews of earlier findings."""
    earlier = {}
    checked = []
    cap = core._sibling_module("orch_review_cap")
    blocks_landing = core._sibling_module("orch_review_policy").blocks_landing
    for n, (count, row) in enumerate(cap.numbered_rounds(rows, options), 1):
        run = row.get("run_id")
        row = {**row, "_cap_round": count, "_implementer_run": isinstance(run, str) and core._runs.key(run) in implementer_runs}
        if "resolves" in row and (not _has_range_diff(row) or row.get("delta_from")):
            independent = not row["_implementer_run"] and _resolution_source_ready(core, row, n, options)
            row["resolves"] = [
                target_run for target_run in row["resolves"] if target_run in earlier
                and not _resolution_issue(core, row, *earlier[target_run], options)
            ] if independent else []
            if row.get("delta_from"):
                blocking = {target_run for target_run in row["resolves"]
                            if blocks_landing(core, *earlier[target_run], options)}
                if blocking and core._review_deltas._delta_diff_status(core, repo_dir, row["delta_from"], row["head"]) != 1:
                    row["resolves"] = [target_run for target_run in row["resolves"] if target_run not in blocking]
        checked.append(row)
        if isinstance(run, str) and _resolution_target(core, row):
            earlier[run] = (row, n)
    return checked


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
    inputs = core._sibling_module("orch_review_inputs")
    resolved = inputs.review_merge_base(core, a, repo_dir, base, head)
    inputs.print_review_base(base, resolved)
    base = resolved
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
    if bad := core._review_deltas._non_text_delta(core, repo_dir, prior, head, paths):
        retry = core._review_fix_command(a, repo_dir, repo, ref, base, head, delta=prior)
        names = ", ".join(repr(name) if not name.isprintable() else name for name in bad)
        raise ValueError(f"{names} outside the text-only allowance for {prior}..{head}; review the delta and run {retry}")
    core._action(f"diff-check {prior}..{head} and record the result in the PR")
    return 0


def _inspect_review(core, a, receipt_fields, repo_dir, repo, ref, assets, policy, path, aliases):
    if a.close_and_redesign:
        cap = core._sibling_module("orch_review_cap")
        core._action("run " + cap.close_cap_command(core, a, ref, repo, repo_dir))
        return 1
    head = core._review_commit(repo_dir, a.head or "HEAD") if a.brief else None
    diff = a.brief and not head and core._sibling_module("orch_review_candidate").brief_diff(core, a, repo_dir)
    if any((a.run_id, a.self_review, *receipt_fields)) or (a.brief and (a.text_only or a.delta_from or (a.base and not diff))):
        flag = "--brief" if a.brief else "--text-only"
        raise ValueError(f"{flag} cannot record a review for {ref}; "
                         f"run {core._review_fix_command(a, repo_dir, repo, ref)}")
    if a.brief:
        return _review_brief(core, a, assets, policy, head, diff)
    return _text_only_round(core, a, repo_dir, repo, ref, policy, path, aliases)


def _report_review_record_error(core, exc):
    if isinstance(exc, core._sibling_module("orch_merge_review").MergeChainVerificationError):
        print(f"advisory: {exc.diagnostic}")
    core._action(str(exc))
    return 1


def _selection_review_range(core, a, bound):
    if not (bound.get("base") or bound.get("head")) or (bound.get("base"), bound.get("head")) == (a.base, a.head):
        return True
    if not a.base or not a.head or a.head != bound.get("head"):
        return False
    root = core._opt_str(a, "repo_dir") or core._default_repo_dir()
    if core._review_commit(root, a.base) != a.base or core._review_commit(root, a.head) != a.head:
        return False
    inputs = core._sibling_module("orch_review_inputs")
    return inputs.review_merge_base(core, a, root, a.base, a.head) == bound.get("base")


def _load_selection(core, a):
    if selection := core._opt_str(a, "selection"):
        ap = core._opt_str(a, "assets") or core.def_assets()
        path = core._opt_str(a, "ledger") or core.def_ledger(ap)
        try:
            receipts = core._sibling_module("orch_selection_receipts")
            receipt, bound = receipts.lookup(
                core, selection, core._assets_at(ap), path, core.get_now(a.now))
            if receipt["role"] != "reviewer" or (bound and bound["role"] != "reviewer"):
                raise ValueError(receipts.fresh_reviewer(core, a, receipt, bound))
            if (not bound or a.run_id or a.reviewer
                    or not _selection_review_range(core, a, bound)):
                dispatch = receipts.retry_dispatch(core, a, receipt)
                retry = core._orch_command(a, "review-round", "--repo-name", receipt["repo"],
                                           *receipts.retry_args(core, a, receipt, "ref", "base", "head"),
                                           "--selection=" + selection, "--from-report", a.from_report or selection + ".md",
                                           "--evidence", selection, preserve=("repo_dir", "implementer", "assets", "catalog", "ledger"))
                raise ValueError(f"run {dispatch}, then run {retry}")
            a._review_binding = bound
            a.run_id = bound["worker_run"]
            a.reviewer = bound.get("effective") or bound["rung"]
        except (OSError, ValueError) as exc:
            core._action(str(exc))
            return 1


def _repeat_report_import(core, a):
    identity = ("selection",) if a.selection else ("run_id", "reviewer")
    evidence = [flag for value in a.evidence for flag in ("--evidence", value)]
    return core._orch_command(
        a, "review-round", "--ref", a.ref, "--from-report", a.from_report, *evidence,
        *(("--dirty",) if a.dirty else ()),
        preserve=(*identity, "repo", "repo_dir", "base", "head", "delta_from", "rebase_from", "merge_from",
                  "implementer", "report", "forge_state", "available", "assets", "catalog", "ledger", "now"),
    )


def _review_result(core, a):
    if not a.from_report:
        return a.result, _review_finding_counts(a.finding_class)
    if a.result is not None or a.finding_class:
        raise ValueError("use --from-report or --result and --finding-class")
    report = core._sibling_module("orch_review_report")
    try:
        return report.review_report_result(
            a.from_report, _review_finding_counts, REVIEW_RESULTS, REVIEW_FINDING_CLASSES,
            REVIEW_NONBLOCKING_CLASSES, REVIEW_CAP_BLOCKING_CLASSES,
        )
    except report.BlockingReportError as exc:
        resolves = "; omit --resolves while blocking findings remain" if a.resolves else ""
        raise ValueError(f"{exc}{resolves}; then run {_repeat_report_import(core, a)}") from None


def review_round_cmd(core, a):
    core._begin(a)
    try:
        return _load_selection(core, a) or _review_round(core, a)
    except _IdentityHold as exc:
        core._action(str(exc))
        return 3


def _round_policy(core, a, target, root, aliases, repo, assets):
    local = a.repo_dir is not None or a.repo is None or repo == core._log_repo(None, aliases, root)
    fresh = local and target is not None and target.reviewable
    checkout = core._project_options(root, strict_review=a.text_only and not fresh) if local else {}
    policy = target.policy if fresh else checkout
    options = _review_options(core, assets, policy)
    if fresh:
        # Budget ownership stays with the existing cap path until #910.
        budget = _review_options(core, assets, checkout)
        for key in ("max_rounds", "on_cap"):
            options[key] = budget[key]
    return policy, options


def _review_round(core, a):
    receipt_fields = (a.result, a.reviewer, a.implementer, a.report, a.finding_class,
                      a.rebase_from is not None, a.merge_from is not None, a.evidence, a.dirty, a.resolves, a.from_report,
                      core._opt_str(a, "forge_state"))
    review_fields = (*receipt_fields, a.base, a.head, a.delta_from)
    if a.text_only and not any((a.base, a.head, a.delta_from)):
        return _pr_text_review(core, (a.run_id, a.self_review, a.brief, *receipt_fields))
    if a.self_review and a.resolves:
        pass_id = a.run_id if a.run_id and core._runs.key(a.run_id) else None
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
    inspection = a.text_only or a.brief or a.cap or a.close_and_redesign
    if not inspection and not core._runs.key(a.run_id or ""):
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
    reader = core._sibling_module("orch_gate_target")
    target = reader.round_target(core, a, repo_dir, assets)
    repo = core._log_repo(a, aliases, repo_dir)
    if not repo:
        core._action("pass --repo-name with the canonical repository name")
        return 1
    path = core._opt_str(a, "ledger") or core.def_ledger(ap)
    now = core.get_now(core._opt_str(a, "now"))
    gate = core._Gate(a, "review-round", a.ref, assets=assets, repo=repo, now=now)
    try:
        policy, options = _round_policy(core, a, target, repo_dir, aliases, repo, assets)
        self_limit = options["max_self_passes"]
        ref = core._review_checkout_ref(repo_dir, a.ref)
        if a.cap:
            cap = core._sibling_module("orch_review_cap")
            return cap.decide(core, a, repo_dir, repo, ref, path, assets, options, now, receipt_fields)
        if inspection:
            return _inspect_review(core, a, receipt_fields, repo_dir, repo, ref, assets, policy, path, aliases)

        def retry(review, runs, *, fix=False):
            rebase = ((review["old_base"], review["old_head"])
                      if not fix and review.get("scope") == "range-diff" and review.get("delta_from") else None)
            return core._review_fix_command(a, repo_dir, repo, ref, review.get("base"),
                                            None if fix else review.get("head"),
                                            delta=review.get("head") if fix else review.get("delta_from"),
                                            rebase=rebase, resolves=runs)

        row = {"repo": repo, "ref": ref, "run_id": a.run_id}
        review_catalog = None
        if a.self_review:
            row.update(event="self-review", role="implementer")
        else:
            result, counts = _review_result(core, a)
            identity, review_catalog = _review_identity(core, a, ap)
            row.update(event="review-round", role="reviewer", **identity)
            row.update(core._review_range(a, repo_dir, result, counts))
            if reader.promote(core, a, repo_dir, target, row.get("base"), row.get("head")):
                row["risk"] = "high"
            if result is not None:
                row["result"] = result
            if counts:
                row["finding_classes"] = counts
            if a.resolves:
                row["resolves"] = list(dict.fromkeys(a.resolves))
        n, recorded, ci, report, written = _record_review(
            core, path, row, now, self_limit, aliases, repo_dir,
            rebase_from=a.rebase_from, merge_from=a.merge_from, assets=assets, options=options, command_args=a, retry=retry,
            catalog=lambda: review_catalog if review_catalog is not None else
            core._range_diff_catalog(core._opt_str(a, "catalog") or core.DEF_CATALOG, ap),
        )
    except (OSError, UnicodeError):
        core._action("restore ledger access before recording the review round")
        return 1
    except ValueError as exc:
        return _report_review_record_error(core, exc)
    _store_imported_report(core, a, assets, aliases, repo, repo_dir, ref, written, path)
    return _finish_recording(core, a, path, repo_dir, repo, ref, options, gate, self_limit,
                             n, recorded, row, retry, ci, report)


def _store_imported_report(core, a, assets, aliases, repo, repo_dir, ref, written, ledger_path):
    # Import is best-effort. Replaying an unchanged review does not retry a failed put.
    if not (a.from_report and written):
        return
    local = a.repo is None or a.repo_dir is not None or repo == core._log_repo(None, aliases, repo_dir)
    core._sibling_module("orch_evidence_sink").put_file(
        core, assets, a.from_report, ledger_path=ledger_path, checkout=repo_dir if local else None, repo=repo,
        identity=("review-round", ref, a.run_id))


def _finding_total(core, path, repo, ref, implementer, aliases, pending=None):
    if not implementer or not repo:
        return 0
    rounds = {}
    scope = core._refs.active_scope()
    entries = scope.entries if scope else core._ledger.backend(path).iter_entries(strict=True)
    scoped = [(pos, row) for pos, row in entries
              if row.get("event") in ("review-round", "escalate") and core._alias_repo(row.get("repo"), aliases) == repo
              and core._refs.shadow_match(row, core._ledger_ref_key(row.get("ref")) == core._ledger_ref_key(ref),
                                           "findings", repo, aliases=aliases)]
    if pending:
        scoped.append((scoped[-1][0] + 1 if scoped else 0, dict(pending, exact_run=True)))
    start = max((i for i, (_, row) in enumerate(scoped, 1)
                 if row.get("event") == "escalate" and core._entry_role(row) == "implementer"), default=0)
    current = [(pos, row) for pos, row in scoped[start:] if row.get("event") == "review-round"]
    for pos, row in core._runs.historical(current, evidence=_round_evidence):
        rounds[core._runs.key(row.get("run_id")) or pos] = row
    return sum(value for row in rounds.values() if row.get("implementer") == implementer
               for kind, value in (row.get("finding_classes") or {}).items()
               if kind in REVIEW_BLOCKING_CLASSES and type(value) is int and value > 0)

def _selected_rung(core, path, repo, ref, implementer, aliases):
    rung = None
    scope = core._refs.active_scope()
    entries = scope.entries if scope else core._ledger.backend(path).iter_entries(strict=True)
    for _, row in entries:
        if (row.get("event") == "select" and core._entry_role(row) == "implementer"
                and core._alias_repo(row.get("repo"), aliases) == repo and core._refs.shadow_match(row, row.get("ref") == ref, "selection", repo, aliases=aliases)):
            candidate = row.get("effective") or row.get("requested")
            parsed = core._parse_pme(candidate, allow_slash=True) if isinstance(candidate, str) else None
            if parsed and (not implementer or parsed[1] == implementer):
                rung = candidate
    return rung or "<provider:model@effort>"

def _finish_recording(core, a, path, repo_dir, repo, ref, options, gate, self_limit, n, recorded, row, retry, ci, report):
    snapshot, total, rung = report
    try:
        if not a.self_review:
            cap = core._sibling_module("orch_review_cap")
            n, handled = cap.report_recorded_cap(core, a, repo_dir, repo, ref, path, gate.assets, n, recorded, options, snapshot)
            if handled:
                return 0
    except (OSError, UnicodeError, ValueError):
        core._action("restore ledger access before reading review findings")
        return 1
    return _report_review_round(core, a, self_limit, ref, n, recorded, options, gate, row,
                                total, rung, core._escalation_prefs(gate.assets)["findings"], retry, ci)
