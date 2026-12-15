"""Review cap decisions and the one exact-range final review."""

import os
import re
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from uuid import uuid4


_spec = spec_from_file_location("orch_review_policy", Path(__file__).with_name("orch_review_policy.py"))
_policy = module_from_spec(_spec)
_spec.loader.exec_module(_policy)

POLICIES = ("final-review", "close-and-redesign", "ask")
FINAL_BLOCKING = _policy.REVIEW_CAP_BLOCKING_CLASSES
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
              and core._refs.shadow_match(row, cap_ref_key(core, row.get("ref")) == ref_key, "cap", repo, aliases=aliases)]
    scoped = core._runs.historical(scoped, evidence=core._review_rounds._round_evidence)
    rounds = core._review_rows(path, repo, entries=scoped, aliases=aliases, ref_key=lambda value: cap_ref_key(core, value),
                               defer_range_diff_validation=True)
    decision = next((row for _, row in reversed(scoped) if row.get("event") == "review-cap"), {})
    final = next((row for row in rounds if row.get("cap_decision") and core._runs.same(row.get("run_id"), decision.get("worker_run"))), {})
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


def _filter_authors(core, a, assets, root, repo, ref, authors, *, policy=None):
    update = core._sibling_module("orch_cap_update")
    catalog = core.load_catalog_with_local(core._opt_str(a, "catalog") or core.DEF_CATALOG,
                                           core._opt_str(a, "assets") or core.def_assets())
    offers = core._review_discovery(a)
    if policy is None:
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


def _update_conflict(core, path, repo, assets, decision, selection, run, base, head):
    aliases = core._repo_aliases(assets)
    entries = core._sibling_module("orch_selection_history").ranking_rows(core, path, strict=True)
    for _, row in entries:
        if (row.get("event") != "select" or row.get("role") != "reviewer"
                or not core._repo_identity.matches_row(core, row, {repo}, aliases)
                or row.get("cycle") != decision.get("cycle")):
            continue
        bound = core._runs.replays(row, "worker_run", run, core._ledger.backend(path).iter_decisions())
        if _reviewed_range(row) == (base, head):
            if not core._runs.same(row.get("run_id"), selection) or not bound:
                return f"rerun dispatch-check --final-review with --selection={row['run_id']} and --worker-run={row['worker_run']}"
        elif bound:
            return "dispatch a fresh reviewer turn and rerun dispatch-check --final-review with its --worker-run"
    return None


def dispatch_hold(core, a, path, assets, ref, role, repo=None, *, run=None, now=None, entries=None, verifying=False, bind=None):
    final_flag = core._opt_bool(a, "final_review")
    if not ref or (role not in WORKERS and not final_flag):
        return None
    root, repo, options = context(core, a, assets, repo)

    def check():
        rounds, decision, final = history(core, path, repo, ref, assets, entries)
        if decision.get("repair") and not final:
            return core._sibling_module("orch_merge_repair").dispatch_repair(
                core, a, path, assets, root, repo, ref, role, rounds, decision, run, now, bind)
        if (role == "reviewer" and decision.get("decision") in ("final-review", "merge-repair")
                and final.get("cap_decision") == "land"):
            base, head = core._opt_str(a, "base"), core._opt_str(a, "head")
            if (base and head and base != head and head != final["head"]
                    and core._review_commit(root, head) == head and core._review_commit(root, base) == base
                    and core._landing_preflight._landing_merge_base(core, root, base, head) == base
                    and (core._opt_str(a, "selection") or core._opt_str(a, "available"))):
                update = core._sibling_module("orch_cap_update")
                if hold := update.patch_hold(core, a, root, repo, ref, final, base, head):
                    return hold
                try:
                    authors, _ = update.authors(core, root, path, repo, ref, core._repo_aliases(assets), final, base, head, a=a)
                except ValueError as exc:
                    return str(exc)
                if core._opt_str(a, "available"):
                    a.review_cycle = decision.get("cycle")
                    a.final_review = True
                    a.run_id = core._opt_str(a, "run_id") or "auto"
                    return _filter_authors(core, a, assets, root, repo, ref, authors)
                if bind:
                    conflict = _update_conflict(core, path, repo, assets, decision, a.selection, run, base, head)
                    if conflict:
                        return conflict
                    bind(None)
                return None
        if final_flag:
            if (role == "reviewer" and decision.get("decision") == "final-review" and not final
                    and (not decision.get("worker_run") or verifying or (now is not None and core._runs.replays(
                        decision, "worker_run", run, core._ledger.backend(path).iter_decisions())))):
                if now is not None:
                    if not isinstance(run, str) or not core._runs.key(run):
                        retry = core._orch_command(a, "dispatch-check", "--final-review", "--ref", ref,
                                                   "--role", "reviewer", preserve=("selection", "expected", "assets", "ledger"))
                        return f'run {retry} --worker-run "$REVIEW_RUN_ID"'
                    if any(core._runs.same(row.get("run_id"), run) for row in rounds):
                        return "dispatch a fresh reviewer turn and rerun dispatch-check --final-review with its --worker-run"
                    decision = dict(decision, ref_identity=core._refs.inherited_ref(core, decision))
                    bind(core._runs.claim(decision, core._opt_str(a, "selection"), decision.get("worker_run") or run,
                                         core._opt_str(a, "base"), core._opt_str(a, "head"), now.isoformat(timespec="seconds")))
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


def redesign_rounds(core, path, assets, repo, ref):
    return core._review_rows(path, repo, cap_ref_key(core, ref), aliases=core._repo_aliases(assets),
                             ref_key=lambda value: cap_ref_key(core, value),
                             strict=True, defer_range_diff_validation=True)


def _redesign(core, a, path, assets, repo, ref, rounds=None):
    if rounds is None:
        rounds = redesign_rounds(core, path, assets, repo, ref)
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
        core._sibling_module("orch_review_policy").followup_disposition(sum(counts.values()) - accepted, accepted, options) + ", then "
        if counts else ""
    )
    retry_ci = f'rerun the failing checks on {row["head"]}, then ' if row.get("red_ci") else ""
    core._action(f'{retry_ci}{followups}run {command_line} --risk "$REVIEW_RISK" and follow its landing action')


def report_cap_decision(core, a, root, repo, ref, path, assets, decision, final, options, *, rounds=None):
    outcome = "close-and-redesign" if decision["decision"] == "close-and-redesign" else (final.get("cap_decision") or decision["decision"])
    print(f"review cap: {ref}: {outcome}")
    if outcome == "land":
        _land(core, a, root, repo, ref, final, options)
    elif outcome == "close-and-redesign":
        _redesign(core, a, path, assets, repo, ref, rounds)
    elif outcome == "ask":
        core._action("report it to the user with the round evidence and ask whether to land or close and redesign")
    else:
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


def _reserve_repair(core, a, root, repo, ref, path, assets, rounds, now, decision, source):
    repair = core._sibling_module("orch_merge_repair")
    aliases = core._repo_aliases(assets)
    authors = core._review_author_runs(path, ref, {repo}, aliases, strict=True,
                                       key=lambda label: cap_ref_key(core, label), roles=("implementer", "orchestrator"))
    details = repair.reserve(core, a, root, source, rounds, decision, authors, assets)
    if isinstance(details, str):
        return details
    _, author = core._sibling_module("orch_cap_update").authors(
        core, root, path, repo, ref, aliases, source, a.base, a.head, a=a)
    reserved = dict(event="review-cap", repo=repo, ref=ref, decision="merge-repair",
                    cycle=decision.get("cycle") or uuid4().hex, base=a.base, head=a.head,
                    repair=details, implementer=author, ts=now.isoformat(timespec="seconds"))
    core._append_ledger(path, reserved)
    return reserved


def decide(core, a, root, repo, ref, path, assets, options, now, receipt_fields):
    if any((a.text_only, a.brief, a.self_review, a.run_id, *receipt_fields)):
        core._action("run " + cap_command(core, a, ref, repo, root))
        return 1
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with core._file_lock(os.path.realpath(path) + ".reviews.lock"):
        rounds, decision, final = history(core, path, repo, ref, assets)
        ref = recorded_ref(rounds, decision, ref)
        count = ordinary_rounds(rounds, options)
        if a.merge_repair and rounds and not a.close_and_redesign and not decision.get("repair"):
            try:
                reserved = _reserve_repair(core, a, root, repo, ref, path, assets, rounds, now,
                                           decision, final if decision else rounds[-1])
            except ValueError as exc:
                core._action(str(exc))
                return 3
            if isinstance(reserved, dict):
                decision, final = reserved, {}
            else:
                print(f"merge-repair unavailable: {reserved}. The regular cap route follows.")
        if not decision and count < options["max_rounds"]:
            core._action(_resume_regular_review(core, a, root, repo, ref, count, options["max_rounds"]))
            return 3
        if not a.close_and_redesign and decision.get("repair") and not final:
            repair = core._sibling_module("orch_merge_repair")
            repair.brief(core, decision)
            core._action(repair.pending(core, a, root, repo, ref, repair.original(core, rounds, decision), decision))
            return 0
        if not a.close_and_redesign and final.get("cap_decision") == "land" and a.head and a.head != final["head"]:
            base = a.base or final["base"]
            hold = core._sibling_module("orch_cap_update").patch_hold(core, a, root, repo, ref, final, base, a.head)
            core._action(hold or updated_range_action(core, a, root, repo, ref, final, base, a.head))
            return 3
        if (a.close_and_redesign and decision.get("decision") != "close-and-redesign"
                and (decision or options["on_cap"] != "ask")):
            inherited = {"ref_identity": core._refs.inherited_ref(core, decision)} if decision else {}
            decision = {**inherited, "event": "review-cap", "repo": repo, "ref": ref, "decision": "close-and-redesign",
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
                decision.update(base=base, head=head, cycle=uuid4().hex)
            core._append_ledger(path, decision)
    report_cap_decision(core, a, root, repo, ref, path, assets, decision, final, options)
    return 0


def _check_bound_worker(core, a, row, decision, final, root):
    if (decision["decision"] not in ("final-review", "merge-repair")
            or final or not core._runs.same(decision.get("worker_run"), row["run_id"])):
        raise ValueError("run " + cap_command(core, a, row["ref"], row["repo"], root))


def check_result(core, a, row, decision, final, root, retry):
    _check_bound_worker(core, a, row, decision, final, root)
    if ((row.get("base"), row.get("head")) != (decision["base"], decision["head"])
            or row.get("dirty") is not False or row.get("delta_from") or row.get("scope")):
        pinned = {**row, "base": decision["base"], "head": decision["head"], "delta_from": None}
        raise ValueError("record a clean-tree full review of the pinned range with " + retry(pinned, ()))
    if not core._review_ranges._identified_review_run(core, row):
        raise ValueError("record the pinned reviewer identity and evidence with " + retry(row, ()))
    _classify_cap_result(row)


def _classify_cap_result(row):
    finding_classes = row.get("finding_classes") or {}
    result = row["result"]
    blocking = result == "regression" or any(kind in finding_classes for kind in FINAL_BLOCKING)
    if row.get("repair_tree") and result == "design-gap":
        blocking = True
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
        return rounds, decision, final
    if decision.get("repair") and not final:
        repair = core._sibling_module("orch_merge_repair")
        source = repair.original(core, rounds, decision)
        _check_bound_worker(core, command_args, row, decision, final, repo_dir)
        if (_reviewed_range(row) != _reviewed_range(decision)
                or not selected_review(core, path, aliases, row, source, repo_dir, command_args, assets, options, repair=True)):
            raise ValueError("run " + cap_command(core, command_args, row["ref"], row["repo"], repo_dir))
        row["repair_tree"] = decision["repair"]["tree"]
        _classify_cap_result(row)
    elif final.get("cap_decision") == "land":
        check_cap_rebase(core, command_args, row, final, rounds, repo_dir)
        if not selected_review(core, path, aliases, row, final, repo_dir, command_args, assets, options):
            raise ValueError(updated_range_action(core, command_args, repo_dir, row["repo"], row["ref"],
                                                  final, row["base"], row["head"]))
    else:
        check_result(core, command_args, row, decision, final, repo_dir, retry)
    if core._runs.key(row["run_id"]) in core._review_author_runs(path, row["ref"], names, aliases, strict=True,
                                                 key=lambda label: cap_ref_key(core, label)):
        command = cap_command(core, command_args, row["ref"], row["repo"], repo_dir)
        raise ValueError(f"run {command} and record the independent reviewer run")
    return rounds, decision, final


def report_recorded_cap(core, a, root, repo, ref, path, assets, n, recorded, options, snapshot):
    rounds, decision, _ = snapshot
    # An amendment can add evidence such as --report to a round in the pre-write snapshot.
    if any(core._runs.same(row.get("run_id"), recorded["run_id"]) for row in rounds):
        rounds = [recorded if core._runs.same(row.get("run_id"), recorded["run_id"]) else row for row in rounds]
    else:
        rounds = [*rounds, recorded]
    number = next((count for count, row in numbered_rounds(rounds, options)
                   if core._runs.same(row.get("run_id"), recorded["run_id"])), n)
    if not recorded.get("cap_decision"):
        return number, False
    if cap_rebase_receipt(recorded):
        core._action("review complete")
        return number, True
    if recorded.get("repair_tree"):
        print(f"merge-repair review: {recorded['repair_tree']}..{recorded['head']} (delta)")
    else:
        print(f"round: {number + 1}/{options['max_rounds']} for {ref} (final review)")
    report_cap_decision(core, a, root, repo, ref, path, assets, decision, recorded, options, rounds=rounds)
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


def selected_review(core, path, aliases, row, final, root, a, assets, options, *, required=None, repair=False):
    """Require a fresh selection and bound worker between the final and updated reviews."""
    if not (selected := bound_review(core, path, aliases, row, final, root, a, repair=repair)):
        return False
    catalog, authors, reviewer, bound = selected
    policy = (core._sibling_module("orch_merge_repair").target_policy(core, root, row["base"])
              if repair else core._project_options(root))
    if repair:
        options = core._review_options(assets, policy)
    if required is None:
        required = options["cross_family_high_risk"] and bound.get("risk") == "high"
        families = set(bound.get("review_families", ()))
    else:
        families = core._review_families(core._exposed_review_models(catalog, assets, core._review_discovery(a)))
    ids, blocked = core._sibling_module("orch_cap_update").exclusions(core, catalog, authors, required, options, policy, families)
    return reviewer["id"] not in ids and core.review_family(reviewer) not in blocked


def bound_review(core, path, aliases, row, final, root, a, *, repair=False):
    """Return the catalog, authors, reviewer and selection that bind this review, or None."""
    if (not repair and row.get("result") != "clean"
            or row.get("dirty") is not False or row.get("delta_from") or core._has_range_diff(row)
            or not core._review_ranges._identified_review_run(core, row)):
        return None
    update = core._sibling_module("orch_cap_update")
    authors, primary = update.authors(core, root, path, row["repo"], row["ref"], aliases, final, *_reviewed_range(row), a=a)
    if core._runs.key(row["run_id"]) in core._review_author_runs(path, row["ref"], {row["repo"]}, aliases, strict=True,
                                                 key=lambda label: cap_ref_key(core, label),
                                                 roles=("implementer", "orchestrator")):
        return None
    catalog = core.load_catalog_with_local(core._opt_str(a, "catalog") or core.DEF_CATALOG,
                                           core._opt_str(a, "assets") or core.def_assets())
    resolve = core._catalog_model_resolver(catalog)
    reviewer, _ = resolve(row["model"])
    implementer = row.get("implementer")
    if (not reviewer or not isinstance(implementer, str) or not isinstance(primary, str)
            or not (author := resolve(implementer)[0]) or author != resolve(primary)[0]):
        return None
    receipts = {}
    started = bound = False
    target = core._refs.comparison_target(core, row)
    key = cap_ref_key(core, row["ref"])
    for _, entry in core._sibling_module("orch_selection_history").ranking_rows(core, path, strict=True):
        if (not core._repo_identity.matches_row(core, entry, {row["repo"]}, aliases)
                or not core._refs.shadow_match(entry, cap_ref_key(core, entry.get("ref")) == key,
                                               "selected-review", row["repo"], aliases=aliases, target=target)):
            continue
        event, run = entry.get("event"), entry.get("run_id")
        if event == "review-round":
            if core._runs.same(run, row["run_id"]):
                break
            if core._runs.same(run, final["run_id"]):
                started = True
        if not started or entry.get("role") != "reviewer" or _reviewed_range(entry) != _reviewed_range(row):
            continue
        if event == "select-receipt":
            receipts[run] = entry.get("rung")
        if event == "select" and entry.get("worker_run") and not core._runs.same(entry["worker_run"], row["run_id"]):
            return None
        if (event == "select" and core._runs.same(entry.get("worker_run"), row["run_id"])
                and receipts.get(run) and receipts[run] == entry.get("requested")
                and all(entry.get(k) == row.get(k) for k in ("provider", "effort"))
                and isinstance(model := entry.get("model"), str) and resolve(model)[0] == reviewer):
            bound = entry
            break
    return (catalog, authors, reviewer, bound) if bound else None


def updated_range_action(core, a, root, repo, ref, final, base, head, *, required=False, repair=False):
    ap = core._opt_str(a, "assets") or core.def_assets()
    path = core._opt_str(a, "ledger") or core.def_ledger(ap)
    aliases = core._repo_aliases(core._assets_at(ap))
    try:
        _, implementer = core._sibling_module("orch_cap_update").authors(core, root, path, repo, ref, aliases, final, base, head, a=a)
    except ValueError as exc:
        return str(exc)
    prefix = "review-" + head
    used = {core._runs.key(row.get("run_id")) for _, row in core._sibling_module("orch_selection_history").ranking_rows(core, path)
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
    scope = "the merge-repair delta only" if repair else f"{base}..{head} (full)"
    return (f"{setup}run {select}; dispatch the selected reviewer for {scope}, "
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
            and all(not core._runs.same(prior.get("run_id"), row["run_id"]) for prior in rounds)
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
                or not core._refs.shadow_match(row, (row["ref"] if preflight.item else core._ledger_ref_key(row["ref"])) == policy.ref,
                                               "cap-update", policy.repo, aliases=policy.aliases)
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
    if decision.get("decision") in ("ask", "close-and-redesign") or (decision and not final and not decision.get("repair")):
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
        if not base:
            command = core.shlex.join(("git", "-C", root, "fetch", "--all"))
            return gate.hold("review-cap", f"hold landing; run {command} and restore a unique merge base"), None, None
    if decision.get("repair"):
        repair = core._sibling_module("orch_merge_repair")
        source = repair.original(core, rounds, decision)
        close = "run " + close_cap_command(core, a, ref, repo, root)
        if not head or not base or head == base:
            retry = core._land_check_command(a, "--head", decision["head"], omit=("head",))
            return gate.hold("review-cap", f"hold landing; verify the PR head and run {retry}"), None, None
        if not final:
            if (base, head) != _reviewed_range(decision):
                hold = core._sibling_module("orch_cap_update").patch_hold(core, a, root, repo, ref, decision, base, head)
                if hold:
                    return gate.hold("review-cap", f"hold landing; {hold}"), None, None
            repair.brief(core, decision)
            pending = repair.pending(core, a, root, repo, ref, source, decision)
            return gate.hold("review-cap", f"hold landing; {pending}"), None, None
        if (_reviewed_range(final) != _reviewed_range(decision)
                or final.get("repair_tree") != decision["repair"]["tree"]
                or not bound_review(core, policy.ledger_path, policy.aliases, final, source, root, a, repair=True)):
            return gate.hold("review-cap", f"hold landing; {close}"), None, None
        if (base, head) == _reviewed_range(final):
            repair.brief(core, decision)
            a.cap_source = _reviewed_range(source)
            a.base = base
            return None, None, final
    if base and head and (base, head) != _reviewed_range(final):
        try:
            if hold := core._sibling_module("orch_cap_update").patch_hold(core, a, root, repo, ref, final, base, head):
                return gate.hold("review-cap", f"hold landing; {hold}"), None, None
            verified = _accepted_update(core, a, preflight, policy, rounds, final, base, head)
            if verified:
                a.base = base
                a.cap_source = _reviewed_range(final)
                if final.get("repair_tree"):
                    verified = dict(verified, repair_tree=final["repair_tree"])
                return None, None, verified
            action = updated_range_action(core, a, root, repo, policy.ref, final, base, head, required=policy.required)
        except (OSError, ValueError) as exc:
            action = (str(exc) if isinstance(exc, ValueError) else
                      "restore ledger and catalog access, then run " + core._land_check_command(a))
        return gate.hold("review-cap", f"hold landing; {action}"), None, None
    return None, None, final


def rebase_stale_action(core, a, root, repo, ref, final, tip):
    git = ("git", "-C", root)
    check = core.shlex.join((*git, "rev-parse", "HEAD"))
    update = ("merge", "--no-ff", "--no-edit", tip) if final.get("repair_tree") else ("rebase", "--onto", tip, final["base"])
    command = core.shlex.join((*git, *update))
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
