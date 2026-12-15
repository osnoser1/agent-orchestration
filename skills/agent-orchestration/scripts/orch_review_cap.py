"""Review cap decisions and the one exact-range final review."""

import os
import re


POLICIES = ("final-review", "close-and-redesign", "ask")
FINAL_BLOCKING = ("regression-vs-base", "security", "data-loss", "false-pass", "hang")
WORKERS = ("implementer", "reviewer")


def valid_policy(value):
    return value in POLICIES


def cap_ref_key(core, ref):
    key = core._ledger_ref_key(ref)
    if key and (match := re.fullmatch(r"(?:pr-|.*#)([0-9]+)", ref.strip(), re.IGNORECASE)):
        return "PR-" + (match[1].lstrip("0") or "0")
    return key


def history(core, path, repo, ref, assets, entries=None):
    aliases = core._repo_aliases(assets)
    ref_key = cap_ref_key(core, ref)
    reader = core._sibling_module("orch_selection_history")
    rows = reader.ranking_rows(core, path, strict=True) if entries is None else entries
    scoped = [(pos, row) for pos, row in rows if row.get("event") in ("review-round", "review-cap")
              and core._repo_identity.matches_row(core, row, {repo}, aliases)
              and cap_ref_key(core, row.get("ref")) == ref_key]
    rounds = core._review_rows(path, repo, entries=scoped, aliases=aliases, ref_key=lambda value: cap_ref_key(core, value),
                               defer_range_diff_validation=True)
    decision = next((row for _, row in reversed(scoped) if row.get("event") == "review-cap"), {})
    runs = cycle_runs(core, scoped, repo, ref, aliases, decision) if decision else []
    final = next((row for row in rounds if row.get("cap_decision") and row.get("run_id") in runs), {})
    if final and final.get("head") != decision.get("head"):
        final = {**final, "post_cap_fix": True}
    return rounds, decision, final


def recorded_ref(rounds, decision, fallback):
    return decision.get("ref") or (rounds[-1]["ref"] if rounds else fallback)


def context(core, a, assets, repo=None):
    root = core._default_repo_dir(core._opt_str(a, "repo_dir"))
    aliases = core._repo_aliases(assets)
    local = core._log_repo(None, aliases, root)
    repo = repo or core._log_repo(a, aliases, root)
    policy = core._project_options(root) if repo == local or core._opt_str(a, "repo_dir") else {}
    return root, repo, core._review_options(assets, policy)


def cap_command(core, a, ref, repo, root=None, *range_args):
    return core._orch_command(
        a, "review-round", "--cap", "--ref", ref, *(("--repo-name", repo) if repo else ()),
        *(("--repo-dir", root) if root else ()), *range_args, preserve=("assets", "catalog", "ledger"),
    )


def cap_action(core, a, ref, repo, options, root=None, decision=None):
    next_command = cap_command(core, a, ref, repo, root)
    if (decision or options["on_cap"]) == "ask":
        return f"run {next_command}, then report it to the user with the evidence"
    return f"run {next_command}"


def _filter_authors(core, a, assets, root, repo, ref, authors):
    update = core._sibling_module("orch_cap_update")
    catalog = core.load_catalog_with_local(core._opt_str(a, "catalog") or core.DEF_CATALOG,
                                           core._opt_str(a, "assets") or core.def_assets())
    offers = core._review_discovery(a)
    policy = core._project_options(root)
    options = core._review_options(assets, policy)
    required = options["cross_family_high_risk"] and a.risk == "high"
    families = core._review_families(core._exposed_review_models(catalog, assets, offers))
    excluded, blocked = update.exclusions(core, catalog, authors, required, options, policy, families)
    a.review_families = sorted(families)
    allowed = [offer for offer in offers if not any(model["id"] in excluded or core.review_family(model) in blocked
               for model in core._exposed_review_models(catalog, assets, [offer]))]
    if not allowed:
        retry = core._orch_command(a, "select", "--role", "reviewer", "--final-review", "--repo", repo,
                                   "--repo-dir", root, "--ref", ref, "--available", "@available-models.txt",
                                   preserve=("base", "head", "implementer", "complexity", "risk", "run_id",
                                             "assets", "catalog", "ledger"))
        return f"save offers including an independent reviewer in available-models.txt and run {retry}"
    a.review_discovery = a.available
    a.available = ",".join(allowed)
    return None


def cycle_runs(core, rows, repo, ref, aliases, decision):
    """Return the worker runs bound to the current cap decision, oldest first."""
    runs = []
    for _, row in reversed(rows):
        if (row.get("event") != "review-cap" or cap_ref_key(core, row.get("ref")) != cap_ref_key(core, ref)
                or not core._repo_identity.matches_row(core, row, {repo}, aliases)):
            continue
        if row.get("decision") != decision.get("decision") or _reviewed_range(row) != _reviewed_range(decision):
            break
        if (run := row.get("worker_run")) and run not in runs:
            runs.append(run)
    return runs[::-1]


def bound_worker(core, path, repo, ref, aliases, decision, root, options, entries=None, *, span=None):
    """Return a bound worker's selection and the range it reviews, or ({}, None) when unbound.

    A binding keeps its selected range only when that range qualifies for the post-cap fix review; any other
    binding reviews the pinned range. Without span, return the cap's latest worker. With span, return the
    first worker bound to that range in this cap cycle, so a later binding cannot replace its verdict.
    """
    rows = core._sibling_module("orch_selection_history").ranking_rows(core, path, strict=True) if entries is None else entries
    runs = cycle_runs(core, rows, repo, ref, aliases, decision) if span else [decision.get("worker_run")]
    selections = {}
    for _, row in rows:
        if (row.get("event") == "select" and row.get("worker_run") in runs and row.get("role") == "reviewer"
                and cap_ref_key(core, row.get("ref")) == cap_ref_key(core, ref)
                and core._repo_identity.matches_row(core, row, {repo}, aliases)):
            selections[row["worker_run"]] = row
    update = core._sibling_module("orch_cap_update")
    for run in filter(None, runs):
        binding = selections.get(run) or {"worker_run": run}
        selected = _reviewed_range(binding)
        bound = selected if all(selected) and update.fix_range(core, root, decision, options, *selected,
                                                               forward=True) else _reviewed_range(decision)
        if span is None or bound == span:
            return binding, bound
    return {}, None


def bound_record_action(core, a, root, repo, ref, path, aliases, source, binding, base, head):
    """Name the record command of the worker already bound to this range."""
    try:
        _, implementer = core._sibling_module("orch_cap_update").authors(core, root, path, repo, ref, aliases, source, base, head, a=a)
    except ValueError as exc:
        return str(exc)
    selection, run = binding["run_id"], binding["worker_run"]
    files = ("assets", "catalog", "ledger")
    record = core._orch_command(a, "review-round", "--repo-name", repo, "--ref", ref, "--repo-dir", root,
                                "--base", base, "--head", head, "--run-id", run,
                                "--reviewer", binding.get("effective") or binding["requested"], "--implementer", implementer,
                                "--from-report", selection + ".md", "--evidence", selection, preserve=files)
    land = core._land_check_command(a, "--repo", root, "--repo-name", repo, "--ref", ref,
                                    "--risk", core._opt_str(a, "risk") or "high", "--base", base, "--head", head,
                                    omit=("repo", "repo_name", "ref", "risk", "base", "head"))
    return (f"reviewer run {run} is bound to {base}..{head}; save its verdict in {selection}.md, "
            f"run {record}; run {land}")


def fix_action(core, a, root, repo, ref, path, assets, options, source, base, head, *, required=False, tip=None,
               entries=None, select_ref=None):
    """Return the next step for a changed patch before the first final verdict."""
    if hold := core._sibling_module("orch_cap_update").patch_hold(core, a, root, repo, ref, source, base, head, tip=tip):
        return hold
    aliases = core._repo_aliases(assets)
    binding, bound = bound_worker(core, path, repo, ref, aliases, source, root, options, entries, span=(base, head))
    if bound:
        return bound_record_action(core, a, root, repo, ref, path, aliases, source, binding, base, head)
    return updated_range_action(core, a, root, repo, select_ref or ref, source, base, head, required=required)


def dispatch_hold(core, a, path, assets, ref, role, repo=None, *, run=None, now=None, entries=None, verifying=False):
    final_flag = core._opt_bool(a, "final_review")
    if not ref or (role not in WORKERS and not final_flag):
        return None
    root, repo, options = context(core, a, assets, repo)

    def check():
        rounds, decision, final = history(core, path, repo, ref, assets, entries)
        base, head = core._opt_str(a, "base"), core._opt_str(a, "head")
        if (role == "reviewer" and decision.get("decision") == "final-review"
                and base and head and base != head and head != (final or decision).get("head")
                and core._review_commit(root, head) == head and core._review_commit(root, base) == base
                and core._landing_preflight._landing_merge_base(core, root, base, head) == base
                and (core._opt_str(a, "selection") or core._opt_str(a, "available"))):
            update = core._sibling_module("orch_cap_update")
            source = (final if final.get("cap_decision") == "land" else None) if final else (
                update.pending_source(core, root, rounds, decision, options, base, head))
            if source:
                if hold := update.patch_hold(core, a, root, repo, ref, source, base, head):
                    return hold
                aliases = core._repo_aliases(assets)
                binding, bound = ({}, None) if final else bound_worker(core, path, repo, ref, aliases, decision, root,
                                                                       options, entries, span=(base, head))
                if bound and now is not None and run == binding["worker_run"]:
                    return None
                if bound and (core._opt_str(a, "available") or now is not None):
                    return bound_record_action(core, a, root, repo, ref, path, aliases, source, binding, base, head)
                try:
                    authors, _ = update.authors(core, root, path, repo, ref, aliases, source, base, head, a=a)
                except ValueError as exc:
                    return str(exc)
                if core._opt_str(a, "available"):
                    a.final_review = True
                    a.run_id = core._opt_str(a, "run_id") or "auto"
                    return _filter_authors(core, a, assets, root, repo, ref, authors)
                if final:
                    return None
                if now is not None:
                    decision = {k: v for k, v in decision.items() if k != "worker_run"}
        if final_flag:
            if (role == "reviewer" and decision.get("decision") == "final-review" and not final
                    and (not decision.get("worker_run") or verifying or (now is not None and decision["worker_run"] == run))):
                if now is not None:
                    if not isinstance(run, str) or not core.RUN_ID.fullmatch(run):
                        retry = core._orch_command(a, "dispatch-check", "--final-review", "--ref", ref,
                                                   "--role", "reviewer", preserve=("selection", "expected", "assets", "ledger"))
                        return f'run {retry} --worker-run "$REVIEW_RUN_ID"'
                    if not decision.get("worker_run"):
                        core._append_ledger(path, {**{k: v for k, v in decision.items() if k != "idempotency_key"},
                                                   "worker_run": run, "ts": now.isoformat(timespec="seconds")})
                return None
        elif not decision and ordinary_rounds(rounds, options) < options["max_rounds"]:
            return None
        canonical = recorded_ref(rounds, decision, ref)
        checkout = root if core._opt_str(a, "repo_dir") else None
        return cap_action(core, a, canonical, repo, options, checkout, decision.get("decision"))

    if final_flag and now is not None:
        with core._file_lock(os.path.realpath(path) + ".reviews.lock"):
            return check()
    return check()


def _redesign(core, a, path, assets, repo, ref):
    rounds = core._review_rows(path, repo, cap_ref_key(core, ref), aliases=core._repo_aliases(assets),
                               ref_key=lambda value: cap_ref_key(core, value),
                               strict=True, defer_range_diff_validation=True)
    print(f"redesign evidence for {ref}:")
    for row in rounds:
        details = [row.get("run_id"), row.get("result"), row.get("report"), *(row.get("evidence") or [])]
        print("  " + " | ".join(core._shown(value, 200) for value in details if isinstance(value, str)))
    receipt = core._orch_command(a, "log", "--event", "friction", "--repo", repo, "--ref", ref,
                                 "--run-id", rounds[-1]["run_id"], preserve=("assets", "ledger")) if (
                                     rounds and rounds[-1].get("run_id")) else None
    action = "close or park the PR, keep the base behavior, and file a redesign issue with the round evidence"
    if receipt:
        action += f'; then run {receipt} --note "redesign: $REDESIGN_REF"'
    core._action(action)


def _land(core, a, root, repo, ref, row, options):
    command_line = core._orch_command(a, "land-check", "--repo", root, "--repo-name", repo, "--ref", ref,
                                      "--base", row["base"], "--head", row["head"], preserve=("assets", "catalog", "ledger"))
    counts = row.get("finding_classes") or {}
    accepted = counts.get("accepted-risk", 0) if "accepted-risk" in options["after_cap_nonblocking"] else 0
    followups = (
        f"file {sum(counts.values()) - accepted} follow-up issue(s) and add {accepted} line(s) to Accepted risk, then "
        if counts else ""
    )
    retry_ci = f'rerun the failing checks on {row["head"]}, then ' if row.get("red_ci") else ""
    core._action(f'{retry_ci}{followups}run {command_line} --risk "$REVIEW_RISK" and follow its landing action')


def report_cap_decision(core, a, root, repo, ref, path, assets, decision, final, options):
    outcome = "close-and-redesign" if decision["decision"] == "close-and-redesign" else (final.get("cap_decision") or decision["decision"])
    print(f"review cap: {ref}: {outcome}")
    if outcome == "land":
        _land(core, a, root, repo, ref, final, options)
    elif outcome == "close-and-redesign":
        _redesign(core, a, path, assets, repo, ref)
    elif outcome == "ask":
        core._action("report it to the user with the round evidence and ask whether to land or close and redesign")
    else:
        aliases = core._repo_aliases(assets)
        binding, bound = bound_worker(core, path, repo, ref, aliases, decision, root, options)
        if bound and bound != (decision["base"], decision["head"]):
            rounds, _, _ = history(core, path, repo, ref, assets)
            source = core._sibling_module("orch_cap_update").cap_source(rounds, decision)
            core._action(bound_record_action(core, a, root, repo, ref, path, aliases, source, binding, *bound))
            return
        print(f"review range: {decision['base']}..{decision['head']} (full)")
        print("Final review brief. Compare the exact head with the base. Block only for regressions vs base, "
              "security issues, data loss, false passes, or hangs. Record any other observations as follow-ups.")
        if run := decision.get("worker_run"):
            retry = core._orch_command(a, "review-round", "--ref", ref, "--repo-name", repo, "--repo-dir", root,
                                       "--base", decision["base"], "--head", decision["head"], "--run-id", run,
                                       preserve=("assets", "catalog", "ledger"))
            core._action(f'record that review with {retry} --reviewer "$REVIEWER" --implementer "$IMPLEMENTER" '
                         '--from-report "$REVIEW_REPORT" --evidence "$REVIEW_EVIDENCE"')
        else:
            select = core._orch_command(a, "select", "--final-review", "--role", "reviewer", "--ref", ref,
                                        "--repo", repo, "--repo-dir", root, "--run-id", "auto",
                                        preserve=("assets", "catalog", "ledger"))
            core._action(f'run {select} --implementer "$IMPLEMENTER" --available "$AVAILABLE_MODELS" '
                         '--complexity "$TASK_COMPLEXITY" --risk "$REVIEW_RISK"')


def decide(core, a, root, repo, ref, path, assets, options, now, receipt_fields):
    if any((a.text_only, a.brief, a.self_review, a.run_id, *receipt_fields)):
        core._action("run " + cap_command(core, a, ref, repo, root))
        return 1
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with core._file_lock(os.path.realpath(path) + ".reviews.lock"):
        rounds, decision, final = history(core, path, repo, ref, assets)
        ref = recorded_ref(rounds, decision, ref)
        count = ordinary_rounds(rounds, options)
        if not decision and count < options["max_rounds"]:
            core._action(_resume_regular_review(core, a, root, repo, ref, count, options["max_rounds"]))
            return 3
        update = core._sibling_module("orch_cap_update")
        if not a.close_and_redesign and final.get("cap_decision") == "land" and a.head and a.head != final["head"]:
            base = a.base or final["base"]
            hold = update.patch_hold(core, a, root, repo, ref, final, base, a.head)
            core._action(hold or updated_range_action(core, a, root, repo, ref, final, base, a.head))
            return 3
        if not a.close_and_redesign and not final and a.head and decision.get("decision") == "final-review":
            head = core._review_commit(root, a.head)
            tip = update.local_tip(core, a, root)
            base = a.base or (head and update.pr_base(core, root, tip or decision["base"], head)) or decision["base"]
            if source := update.pending_source(core, root, rounds, decision, options, base, head):
                core._action(fix_action(core, a, root, repo, ref, path, assets, options, source, base, head, tip=tip))
                return 3
        if (a.close_and_redesign and decision.get("decision") != "close-and-redesign"
                and (decision or options["on_cap"] != "ask")):
            decision = {"event": "review-cap", "repo": repo, "ref": ref, "decision": "close-and-redesign",
                        "ts": now.isoformat(timespec="seconds")}
            core._append_ledger(path, decision)
        if not decision:
            decision = {"event": "review-cap", "repo": repo, "ref": ref, "decision": options["on_cap"],
                        "ts": now.isoformat(timespec="seconds")}
            if decision["decision"] == "final-review":
                last = rounds[-1] if rounds else {}
                base = core._review_commit(root, a.base or last.get("base") or "")
                head = core._review_commit(root, a.head or "HEAD")
                if (not base or not head or base == head
                        or (not a.head and last.get("head") != head)):
                    retry = cap_command(core, a, ref, repo, root)
                    core._action(f'run {retry} --base "$REVIEW_BASE" --head "$REVIEW_HEAD" with the current PR range')
                    return 3
                decision.update(base=base, head=head)
            core._append_ledger(path, decision)
    report_cap_decision(core, a, root, repo, ref, path, assets, decision, final, options)
    return 0


def check_result(core, a, row, decision, final, root, retry):
    if (decision["decision"] != "final-review" or final or decision.get("worker_run") != row["run_id"]):
        raise ValueError("run " + cap_command(core, a, row["ref"], row["repo"], root))
    if ((row.get("base"), row.get("head")) != (decision["base"], decision["head"])
            or row.get("dirty") is not False or row.get("delta_from") or row.get("scope")):
        pinned = {**row, "base": decision["base"], "head": decision["head"], "delta_from": None}
        raise ValueError("record a clean-tree full review of the pinned range with " + retry(pinned, ()))
    if not core._review_ranges._identified_review_run(core, row):
        raise ValueError("record the pinned reviewer identity and evidence with " + retry(row, ()))
    finding_classes = row.get("finding_classes") or {}
    result = row["result"]
    blocking = result == "regression" or any(kind in finding_classes for kind in FINAL_BLOCKING)
    if result != "clean" and not blocking and not finding_classes:
        raise ValueError("classify the final review findings using --finding-class and rerun with the same --run-id")
    row["cap_decision"] = "close-and-redesign" if blocking else "land"


def close_cap_command(core, a, ref, repo, root=None):
    return cap_command(core, a, ref, repo, root, "--close-and-redesign")


def _resume_regular_review(core, a, root, repo, ref, count, maximum):
    command = core._orch_command(a, "select", "--role", "reviewer", "--ref", ref, "--repo", repo, "--repo-dir", root,
                                 preserve=("assets", "catalog", "ledger"))
    return (f'review cap has not been reached ({count}/{maximum}); run {command} --implementer "$IMPLEMENTER" '
            '--available "$AVAILABLE_MODELS" --complexity "$TASK_COMPLEXITY" --risk "$REVIEW_RISK"')


def validate_new_round(core, path, row, assets, command_args, repo_dir, retry, names, aliases, options):
    rounds, decision, final = history(core, path, row["repo"], row["ref"], assets)
    record_patch(core, repo_dir, row, rounds)
    if not decision:
        if ordinary_rounds(rounds, options) >= options["max_rounds"]:
            ref = recorded_ref(rounds, decision, row["ref"])
            raise ValueError(cap_action(core, command_args, ref, row["repo"], options, command_args.repo_dir))
        return
    if final.get("cap_decision") == "land":
        check_cap_rebase(core, command_args, row, final, rounds, repo_dir)
        if not selected_review(core, path, aliases, row, final, repo_dir, command_args, assets, options):
            raise ValueError(updated_range_action(core, command_args, repo_dir, row["repo"], row["ref"],
                                                  final, row["base"], row["head"]))
    elif not final and (source := core._sibling_module("orch_cap_update").pending_source(
            core, repo_dir, rounds, decision, options, *_reviewed_range(row), forward=True)):
        base, head = _reviewed_range(row)
        binding, _ = bound_worker(core, path, row["repo"], row["ref"], aliases, decision, repo_dir, options, span=(base, head))
        if binding.get("worker_run") != row["run_id"]:
            raise ValueError(fix_action(core, command_args, repo_dir, row["repo"], row["ref"], path, assets, options,
                                        source, base, head))
        if hold := core._sibling_module("orch_cap_update").patch_hold(
                core, command_args, repo_dir, row["repo"], row["ref"], source, base, head):
            raise ValueError(hold)
        if not selected_review(core, path, aliases, row, source, repo_dir, command_args, assets, options, allow_findings=True):
            raise ValueError(updated_range_action(core, command_args, repo_dir, row["repo"], row["ref"], source, base, head))
        row["cap_decision"] = "land" if row["result"] == "clean" else "close-and-redesign"
    else:
        if not final and decision["decision"] == "final-review":
            binding, bound = bound_worker(core, path, row["repo"], row["ref"], aliases, decision, repo_dir, options)
            if bound and bound != (decision["base"], decision["head"]):
                source = core._sibling_module("orch_cap_update").cap_source(rounds, decision)
                raise ValueError(bound_record_action(core, command_args, repo_dir, row["repo"], row["ref"], path,
                                                     aliases, source, binding, *bound))
        check_result(core, command_args, row, decision, final, repo_dir, retry)
    if row["run_id"] in core._review_author_runs(path, row["ref"], names, aliases, strict=True,
                                                 key=lambda label: cap_ref_key(core, label)):
        command = cap_command(core, command_args, row["ref"], row["repo"], repo_dir)
        raise ValueError(f"run {command} and record the independent reviewer run")


def report_recorded_cap(core, a, root, repo, ref, path, assets, n, recorded, options):
    rounds, decision, final = history(core, path, repo, ref, assets)
    number = next((count for count, row in numbered_rounds(rounds, options)
                   if row.get("run_id") == recorded["run_id"]), n)
    if not recorded.get("cap_decision"):
        return number, False
    if cap_rebase_receipt(recorded):
        core._action("review complete")
        return number, True
    print(f"round: {number + 1}/{options['max_rounds']} for {ref} (final review)")
    report_cap_decision(core, a, root, repo, ref, path, assets, decision, final, options)
    return number, True


def cap_rebase_receipt(row):
    return row.get("cap_decision") == "land" and (row.get("scope") == "range-diff" or row.get("full_rebase") is True)


def record_patch(core, root, row, earlier):
    """Keep both whitespace-sensitive identity components from the reviewed PR range."""
    if row.get("dirty") is not False or not row.get("base") or not row.get("head"):
        return
    base = core._landing_preflight._landing_merge_base(core, root, row["base"], row["head"])
    if not base or not (patch := core._review_patch_id(root, base, row["head"])):
        return
    row["patch_id"] = patch[0].decode("ascii") + ":" + patch[1].hex()
    prior = next((r for r in reversed(earlier) if not r.get("cap_decision")), {})
    if (prior.get("patch_id") and prior.get("base") and prior.get("head") and prior["base"] != base
            and prior["patch_id"] != row["patch_id"]
            and core._sibling_module("orch_cap_update")._matches_clean_update(core, root, prior, base, row["head"])):
        row["preserved_from"] = prior["patch_id"]


def numbered_rounds(rows, options):
    """Keep every receipt in ledger order, independently of its cap contribution."""
    previous = None
    count = 0
    for row in rows:
        if not row.get("cap_decision"):
            patch = row.get("patch_id")
            if not isinstance(patch, str) or not patch:
                patch = None
            if (options.get("round_counting") == "review" or not previous or not patch
                    or (patch != previous and row.get("preserved_from") != previous)):
                count += 1
            previous = patch
        yield count, row


def ordinary_rounds(rows, options=None):
    return max((count for count, _ in numbered_rounds(rows, options or {})), default=0)


def _reviewed_range(row):
    return row.get("base"), row.get("head")


def selected_review(core, path, aliases, row, final, root, a, assets, options, *, required=None, allow_findings=False):
    """Require a fresh selection and bound worker after the cap or the original final review."""
    if ((not allow_findings and row.get("result") != "clean")
            or row.get("dirty") is not False or row.get("delta_from") or core._has_range_diff(row)
            or not core._review_ranges._identified_review_run(core, row)):
        return False
    update = core._sibling_module("orch_cap_update")
    authors, primary = update.authors(core, root, path, row["repo"], row["ref"], aliases, final, *_reviewed_range(row), a=a)
    if row["run_id"] in core._review_author_runs(path, row["ref"], {row["repo"]}, aliases, strict=True,
                                                 key=lambda label: cap_ref_key(core, label),
                                                 roles=("implementer", "orchestrator")):
        return False
    catalog = core.load_catalog_with_local(core._opt_str(a, "catalog") or core.DEF_CATALOG,
                                           core._opt_str(a, "assets") or core.def_assets())
    resolve = core._catalog_model_resolver(catalog)
    reviewer, _ = resolve(row["model"])
    implementer = row.get("implementer")
    if (not reviewer or not isinstance(implementer, str) or not isinstance(primary, str)
            or not (author := resolve(implementer)[0]) or author != resolve(primary)[0]):
        return False
    receipts = {}
    started = bound = False
    for _, entry in core._sibling_module("orch_selection_history").ranking_rows(core, path, strict=True):
        if (cap_ref_key(core, entry.get("ref")) != cap_ref_key(core, row["ref"])
                or not core._repo_identity.matches_row(core, entry, {row["repo"]}, aliases)):
            continue
        event, run = entry.get("event"), entry.get("run_id")
        if event == "review-cap" and final.get("event") == "review-cap" and _reviewed_range(entry) == _reviewed_range(final):
            started = True
        if event == "review-round":
            if run == row["run_id"]:
                break
            if final.get("run_id") and run == final["run_id"]:
                started = True
        if not started or entry.get("role") != "reviewer" or _reviewed_range(entry) != _reviewed_range(row):
            continue
        if event == "select-receipt":
            receipts[run] = entry.get("rung")
        if (event == "select" and entry.get("worker_run") == row["run_id"]
                and receipts.get(run) and receipts[run] == entry.get("requested")
                and all(entry.get(k) == row.get(k) for k in ("provider", "effort"))
                and isinstance(model := entry.get("model"), str) and resolve(model)[0] == reviewer):
            bound = entry
    if not bound:
        return False
    if required is None:
        required = options["cross_family_high_risk"] and bound.get("risk") == "high"
        families = set(bound.get("review_families", ()))
    else:
        families = core._review_families(core._exposed_review_models(catalog, assets, core._review_discovery(a)))
    ids, blocked = update.exclusions(core, catalog, authors, required, options, core._project_options(root), families)
    return reviewer["id"] not in ids and core.review_family(reviewer) not in blocked


def updated_range_action(core, a, root, repo, ref, final, base, head, *, required=False):
    ap = core._opt_str(a, "assets") or core.def_assets()
    path = core._opt_str(a, "ledger") or core.def_ledger(ap)
    aliases = core._repo_aliases(core._assets_at(ap))
    try:
        _, implementer = core._sibling_module("orch_cap_update").authors(core, root, path, repo, ref, aliases, final, base, head, a=a)
    except ValueError as exc:
        return str(exc)
    prefix = "review-" + head
    used = {row.get("run_id") for _, row in core._sibling_module("orch_selection_history").ranking_rows(core, path)
            if row.get("event") in ("select-receipt", "dispatch-check", "select")}
    selection = next(f"{prefix}-{n}" for n in range(1, len(used) + 2) if f"{prefix}-{n}" not in used)
    risk = core._opt_str(a, "risk") or "high"
    offers = core._opt_str(a, "available") or "@available-models.txt"
    common = ("--ref", ref, "--repo-dir", root, "--base", base, "--head", head)
    files = ("assets", "catalog", "ledger")
    select = core._orch_command(a, "select", "--role", "reviewer", "--final-review", "--repo", repo, *common,
                                "--implementer", implementer, "--complexity", "hard", "--risk", "high" if required else risk,
                                "--available", offers, "--run-id", selection, preserve=files)
    dispatch = core._orch_command(a, "dispatch-check", "--final-review", *common, "--selection", selection,
                                  "--observed", selection + ".json", preserve=files)
    record = core._orch_command(a, "review-round", "--repo-name", repo, *common, "--selection", selection,
                                "--implementer", implementer, "--from-report", selection + ".md",
                                "--evidence", selection, preserve=files)
    land = core._land_check_command(a, "--repo", root, "--repo-name", repo, "--ref", ref, "--risk", risk,
                                    "--base", base, "--head", head, omit=("repo", "repo_name", "ref", "risk", "base", "head"))
    setup = ""
    if offers.startswith("@"):
        setup = "save current provider:model offers in available-models.txt; "
        land += " --available @available-models.txt"
    return (f"{setup}run {select}; dispatch the selected reviewer for {base}..{head} (full), "
            f"save the observation in {selection}.json and the verdict in {selection}.md; "
            f"run {dispatch}; run {record}; run {land}")


def check_cap_rebase(core, a, row, final, rounds, root):
    ref, repo = row["ref"], row["repo"]
    base, head = _reviewed_range(row)
    if hold := core._sibling_module("orch_cap_update").patch_hold(core, a, root, repo, ref, final, base, head):
        raise ValueError(hold)
    if (base and head and base != final["base"] and head != final["head"] and base != head
            and not core._has_range_diff(row) and not row.get("delta_from") and row.get("dirty") is False
            and core._review_ranges._identified_review_run(core, row)
            and all(prior.get("run_id") != row["run_id"] for prior in rounds)
            and core._landing_preflight._landing_merge_base(core, root, base, head) == base):
        if row["result"] != "clean":
            raise ValueError("review findings require redesign; run " + close_cap_command(core, a, ref, repo, root))
        row.update(full_rebase=True, cap_decision="land")
        return
    if base and head and head != final["head"] and base != final["base"]:
        raise ValueError(updated_range_action(core, a, root, repo, ref, final, base, head))
    raise ValueError("run " + close_cap_command(core, a, ref, repo, root))


def _accepted_update(core, a, preflight, policy, rounds, final, base, head):
    for row in reversed(rounds):
        if (row.get("full_rebase") is not True or row.get("cap_decision") != "land"
                or _reviewed_range(row) != (base, head)
                or (row["ref"] if preflight.item else core._ledger_ref_key(row["ref"])) != policy.ref
                or not selected_review(core, policy.ledger_path, policy.aliases, row, final, preflight.repo_dir,
                                       a, policy.assets, policy.options, required=policy.required)):
            continue
        catalog = core._range_diff_catalog(preflight.catalog_path, preflight.assets_path)
        author = core.resolve_implementer(catalog, row["implementer"])
        if not author:
            raise ValueError(f"restore model {row['implementer']!r} in the catalog and run orch.py check")
        families = core._review_families(core._exposed_review_models(catalog, policy.assets, core._review_discovery(a)))
        explicit = core._map(policy.parsed.get("Review-options")).get("cross_family_high_risk") is True
        same = core._sibling_module("orch_review_policy").same_family_allowed(
            policy.required, policy.options, explicit, families, core.review_family(author))
        if core._qualifying_review([row], [row], catalog, {"model": author["id"]}, core.review_family(author),
                                   same_family_range=(base, head) if same else None):
            return row
    return None


def landing_recovery(core, a, preflight, policy, entries):
    rounds, decision, final = history(core, policy.ledger_path, policy.repo, policy.ref, policy.assets, entries)
    if not decision and ordinary_rounds(rounds, policy.options) < policy.options["max_rounds"]:
        return None, None, None
    ref = recorded_ref(rounds, decision, policy.ref)
    root, repo = preflight.repo_dir, policy.repo
    pending = cap_action(core, a, ref, repo, policy.options, root, decision.get("decision"))
    gate = preflight.gate
    if decision and decision.get("decision") != "final-review":
        return gate.hold("review-cap", f"hold landing; {pending}"), None, None
    if not decision:
        return None, pending, None
    if final and final["cap_decision"] != "land":
        close = close_cap_command(core, a, ref, repo, root)
        return gate.hold("review-cap", f"hold landing; run {close}"), None, None
    head = core._review_commit(root, core._opt_str(a, "head") or "HEAD")
    base = core._review_commit(root, core._opt_str(a, "base")) or preflight.local_tip
    if head and preflight.target_tip:
        base = core._landing_preflight._landing_merge_base(core, root, preflight.target_tip, head)
        if not base and final:
            command = core.shlex.join(("git", "-C", root, "fetch", "--all"))
            return gate.hold("review-cap", f"hold landing; run {command} and restore a unique merge base"), None, None
    update = core._sibling_module("orch_cap_update")
    if not final:
        source = update.pending_source(core, root, rounds, decision, policy.options, base, head)
        if not source:
            return gate.hold("review-cap", f"hold landing; {pending}"), None, None
        try:
            action = fix_action(core, a, root, repo, ref, policy.ledger_path, policy.assets, policy.options, source, base,
                                head, required=policy.required, tip=preflight.target_tip, entries=entries,
                                select_ref=policy.ref)
        except (OSError, ValueError) as exc:
            action = (str(exc) if isinstance(exc, ValueError) else
                      "restore ledger and catalog access, then run " + core._land_check_command(a))
        return gate.hold("review-cap", f"hold landing; {action}"), None, None
    if base and head and (base, head) != _reviewed_range(final):
        try:
            if hold := update.patch_hold(core, a, root, repo, ref, final, base, head, tip=preflight.target_tip):
                return gate.hold("review-cap", f"hold landing; {hold}"), None, None
            verified = _accepted_update(core, a, preflight, policy, rounds, final, base, head)
            if verified:
                a.base = base
                a.cap_source = _reviewed_range(final)
                return None, None, verified
            action = updated_range_action(core, a, root, repo, policy.ref, final, base, head, required=policy.required)
        except (OSError, ValueError) as exc:
            action = (str(exc) if isinstance(exc, ValueError) else
                      "restore ledger and catalog access, then run " + core._land_check_command(a))
        return gate.hold("review-cap", f"hold landing; {action}"), None, None
    if final.get("post_cap_fix"):
        return _fix_landing(core, a, preflight, policy, rounds, decision, final, ref, base, head), None, None
    return None, None, final


def _fix_landing(core, a, preflight, policy, rounds, decision, final, ref, base, head):
    """Admit the one fix-route verdict only for its exact range, checkout and current eligibility."""
    root, repo, gate = preflight.repo_dir, policy.repo, preflight.gate
    update = core._sibling_module("orch_cap_update")
    source = update.cap_source(rounds, decision)

    def close():
        return gate.hold("review-cap", "hold landing; run " + close_cap_command(core, a, ref, repo, root))

    if policy.options["post_cap_fix_review"] != "once" or not source["implementer"]:
        return close()
    if (base, head) != _reviewed_range(final):
        return gate.hold("review-cap", "hold landing; " + update.head_hold(core, a, root, repo, ref))
    tip = preflight.target_tip or update.local_tip(core, a, root) or decision["base"]
    if hold := update.current_hold(core, a, root, repo, ref, tip, head):
        return gate.hold("review-cap", "hold landing; " + hold)
    try:
        eligible = selected_review(core, policy.ledger_path, policy.aliases, final, source, root,
                                   a, policy.assets, policy.options, required=policy.required)
    except (OSError, ValueError) as exc:
        action = str(exc) if isinstance(exc, ValueError) else "restore ledger access and run " + core._land_check_command(a)
        return gate.hold("review-cap", f"hold landing; {action}")
    return None if eligible else close()


def rebase_stale_action(core, a, root, repo, ref, final, tip):
    git = ("git", "-C", root)
    check = core.shlex.join((*git, "rev-parse", "HEAD"))
    command = core.shlex.join((*git, "rebase", "--onto", tip, final["base"]))
    retry = core._land_check_command(a, "--base", tip, omit=("base", "head"))
    return f'run test "$({check})" = {final["head"]} && {command} && {retry} --head "$({check})"'


def exhausted_escalation_action(core, a, ref, repo, options):
    if options["on_cap"] == "ask":
        return "report it to the user with the evidence"
    command = core._orch_command(a, "log", "--event", "friction", "--repo", repo or "$REVIEW_REPO",
                                 "--ref", ref, preserve=("assets", "ledger"))
    command = command.replace("'$REVIEW_REPO'", '"$REVIEW_REPO"')
    return ("close or park the PR, keep the base behavior, and file a redesign issue with the round evidence, "
            f'then run {command} --note "redesign: $REDESIGN_REF"')
