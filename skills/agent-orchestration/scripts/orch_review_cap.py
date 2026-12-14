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
    final = next((row for row in rounds if row.get("cap_decision") and row.get("run_id") == decision.get("worker_run")), {})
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


def dispatch_hold(core, a, path, assets, ref, role, repo=None, *, run=None, now=None, entries=None, verifying=False):
    final_flag = core._opt_bool(a, "final_review")
    if not ref or (role not in WORKERS and not final_flag):
        return None
    root, repo, options = context(core, a, assets, repo)

    def check():
        rounds, decision, final = history(core, path, repo, ref, assets, entries)
        canonical = recorded_ref(rounds, decision, ref)
        if final_flag:
            if role == "reviewer" and decision.get("decision") == "final-review" and final.get("cap_decision") == "land":
                return _updated_dispatch_hold(core, a, root, repo, canonical, final)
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
        elif not decision and len(rounds) < options["max_rounds"]:
            return None
        checkout = root if core._opt_str(a, "repo_dir") else None
        return cap_action(core, a, canonical, repo, options, checkout, decision.get("decision"))

    if final_flag and now is not None:
        with core._file_lock(os.path.realpath(path) + ".reviews.lock"):
            return check()
    return check()


def _updated_dispatch_hold(core, a, root, repo, ref, final):
    base, head = (core._review_commit(root, value) if core.COMMIT_SHA.fullmatch(value.lower()) else None
                  for value in (core._opt_str(a, "base", ""), core._opt_str(a, "head", "")))
    if (not base or not head or base in (head, final["base"]) or head == final["head"]
            or core._git(root, "--no-replace-objects", "merge-base", "--is-ancestor", base, head)[0]):
        return "run " + cap_command(core, a, ref, repo, root) + ' --base "$UPDATED_BASE" --head "$UPDATED_HEAD"'
    same_patch = _same_reviewed_patch(core, root, final, base, head)
    if same_patch is False:
        return "run " + close_cap_command(core, a, ref, repo, root)
    if same_patch is None:
        retry = _select_final(core, a, root, repo, ref, "--base", base, "--head", head)
        return f"restore readable patch evidence for {base}..{head} and run {retry}"
    return None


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
            core._action("run " + _select_final(core, a, root, repo, ref))


def _select_final(core, a, root, repo, ref, *range_args):
    command = core._orch_command(a, "select", "--final-review", "--role", "reviewer", "--ref", ref,
                                 "--repo", repo, "--repo-dir", root, "--run-id", "auto", *range_args,
                                 preserve=("assets", "catalog", "ledger"))
    return (f'{command} --implementer "$IMPLEMENTER" --available "$AVAILABLE_MODELS" '
            '--complexity "$TASK_COMPLEXITY" --risk "$REVIEW_RISK"')


def decide(core, a, root, repo, ref, path, assets, options, now, receipt_fields):
    if any((a.text_only, a.brief, a.self_review, a.run_id, *receipt_fields)):
        core._action("run " + cap_command(core, a, ref, repo, root))
        return 1
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with core._file_lock(os.path.realpath(path) + ".reviews.lock"):
        rounds, decision, final = history(core, path, repo, ref, assets)
        ref = recorded_ref(rounds, decision, ref)
        if not decision and len(rounds) < options["max_rounds"]:
            core._action(_resume_regular_review(core, a, root, repo, ref, len(rounds), options["max_rounds"]))
            return 3
        if not a.close_and_redesign and final.get("cap_decision") == "land" and a.head and a.head != final["head"]:
            base = a.base or final["base"]
            core._action(updated_range_action(core, a, root, repo, ref, final, base, a.head, rounds))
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
    if not decision:
        if len(rounds) >= options["max_rounds"]:
            ref = recorded_ref(rounds, decision, row["ref"])
            raise ValueError(cap_action(core, command_args, ref, row["repo"], options, command_args.repo_dir))
        return
    if final.get("cap_decision") == "land":
        check_cap_rebase(core, command_args, row, final, rounds, repo_dir)
    else:
        check_result(core, command_args, row, decision, final, repo_dir, retry)
    if row["run_id"] in core._review_author_runs(path, row["ref"], names, aliases, strict=True):
        command = cap_command(core, command_args, row["ref"], row["repo"], repo_dir)
        raise ValueError(f"run {command} and record the independent reviewer run")


def report_recorded_cap(core, a, root, repo, ref, path, assets, n, recorded, options):
    rounds, decision, final = history(core, path, repo, ref, assets)
    number = next((index for index, row in enumerate(rounds, 1) if row.get("run_id") == recorded["run_id"]), n)
    if not recorded.get("cap_decision"):
        return number, False
    if cap_rebase_receipt(recorded):
        core._action("review complete")
        return number, True
    print(f"round: {number}/{options['max_rounds']} for {ref} (final review)")
    report_cap_decision(core, a, root, repo, ref, path, assets, decision, final, options)
    return number, True


def cap_rebase_receipt(row):
    return row.get("cap_decision") == "land" and (row.get("scope") in ("range-diff", "merge-resolution")
                                                  or row.get("full_rebase") is True)


def ordinary_rounds(rows):
    ordinary = [row for row in rows if not cap_rebase_receipt(row)]
    return len(ordinary) - any(row.get("cap_decision") for row in ordinary)


def _reviewed_range(row):
    return row.get("base"), row.get("head")


def _same_reviewed_patch(core, root, final, base, head):
    source = core._review_patch_id(root, *_reviewed_range(final))
    target = core._review_patch_id(root, base, head)
    return source == target if source and target else None


def _record_cap_rebase(core, a, root, repo, ref, final, base, head, rounds=()):
    merges = core._sibling_module("orch_merge_review")
    sources = [final, *(row for row in reversed(rounds) if cap_rebase_receipt(row))]
    merge = next((row for row in sources
                  if merges._merge_update(core, root, _reviewed_range(row), (base, head))), None)
    source = _reviewed_range(merge or final)
    cmd = core._rebase_review_command(a, root, repo, ref, source, base, head,
                                      {"model": final["implementer"]}, merge=merge is not None)
    scope = core._sibling_module("orch_scope")._committed_scope_command
    old = scope(core, a, root, ref, *source, author="OLD_AUTHOR")
    new = scope(core, a, root, ref, base, head, author="REBASED_AUTHOR")
    old_range = "..".join(source)
    review = ("review the merge resolution with " + merges._remerge_show(core, root, head) if merge else
              f"verify the unchanged patch with git range-diff {old_range} {base}..{head}")
    pick = _select_final(core, a, root, repo, ref, "--base", base, "--head", head)
    return f"record any missing scope with {old} and {new}; run {pick}; {review}, then record with {cmd}"


def updated_range_action(core, a, root, repo, ref, final, base, head, rounds):
    if _same_reviewed_patch(core, root, final, base, head) is False:
        return "run " + close_cap_command(core, a, ref, repo, root)
    return _record_cap_rebase(core, a, root, repo, ref, final, base, head, rounds)


def check_cap_rebase(core, a, row, final, rounds, root):
    ref, repo = row["ref"], row["repo"]
    base, head = _reviewed_range(row)
    sources = {_reviewed_range(prior) for prior in rounds if cap_rebase_receipt(prior)}
    sources.add(_reviewed_range(final))
    old = row.get("old_base"), row.get("old_head")
    merge = row.get("scope") == "merge-resolution"
    scoped = (base and head and base != final["base"] and head != final["head"]
              and row.get("scope") in ("range-diff", "merge-resolution") and old in sources)
    full = (base and head and base != final["base"] and head != final["head"]
            and not row.get("scope") and not row.get("delta_from") and row.get("dirty") is False
            and core._review_ranges._identified_review_run(core, row)
            and all(prior.get("run_id") != row["run_id"] for prior in rounds))
    if full or scoped:
        same_patch = _same_reviewed_patch(core, root, final, base, head)
        if same_patch is False:
            raise ValueError("run " + close_cap_command(core, a, ref, repo, root))
        if same_patch is None:
            retry = (core._review_fix_command(a, root, repo, ref, base, head) if full else
                     core._rebase_review_command(a, root, repo, ref, old, base, head, None, merge=merge))
            raise ValueError(f"restore readable patch evidence for {base}..{head} and rerun {retry}")
        if row["result"] == "clean":
            if full:
                row["full_rebase"] = True
            row["cap_decision"] = "land"
            return
        close = close_cap_command(core, a, ref, repo, root)
        raise ValueError(f"verification of an unchanged patch requires a clean result; "
                         f"if the review reported findings, run {close}")
    if base and head and head != final["head"]:
        raise ValueError(updated_range_action(core, a, root, repo, ref, final, base, head, rounds))
    raise ValueError("run " + cap_command(core, a, ref, repo, root))


def rejected_resolution(core, a, root, receipt, rounds, verified, retry_for_row):
    """An equivalent patch cannot replace a rejected review of a manual resolution."""
    target = _reviewed_range(receipt)
    accepted = {_reviewed_range(row) for _, row in verified if cap_rebase_receipt(row)}
    merges = core._sibling_module("orch_merge_review")
    for row in reversed(rounds):
        if target in accepted:
            return None
        if row.get("scope") != "merge-resolution" or not cap_rebase_receipt(row) or _reviewed_range(row) != target:
            continue
        if not core._review_row_shape(row) or not merges._remerge_empty(core, root, target[1]):
            select = _select_final(core, a, root, row["repo"], row["ref"], "--base", target[0], "--head", target[1])
            show = merges._remerge_show(core, root, target[1])
            record = retry_for_row(row) or core._review_fix_command(a, root, row["repo"], row["ref"], *target)
            return f"run {select}; review the merge resolution with {show}; record with {record}"
        target = row.get("old_base"), row.get("old_head")
    return None


def landing_recovery(core, a, preflight, policy, entries):
    rounds, decision, final = history(core, policy.ledger_path, policy.repo, policy.ref, policy.assets, entries)
    if not decision and len(rounds) < policy.options["max_rounds"]:
        return None, None, None
    ref = recorded_ref(rounds, decision, policy.ref)
    root, repo = preflight.repo_dir, policy.repo
    pending = cap_action(core, a, ref, repo, policy.options, root, decision.get("decision"))
    gate = preflight.gate
    if decision.get("decision") in ("ask", "close-and-redesign") or (decision and not final):
        return gate.hold("review-cap", f"hold landing; {pending}"), None, None
    if not final:
        return None, pending, None
    if final["cap_decision"] != "land":
        close = close_cap_command(core, a, ref, repo, root)
        return gate.hold("review-cap", f"hold landing; run {close}"), None, None
    head = core._review_commit(root, core._opt_str(a, "head") or "HEAD")
    base = core._review_commit(root, core._opt_str(a, "base")) or preflight.local_tip
    if base and head and head != final["head"]:
        verified = next((row for row in reversed(rounds)
                         if cap_rebase_receipt(row) and _reviewed_range(row) == (base, head)), None)
        if verified:
            return None, None, verified
        same_patch = _same_reviewed_patch(core, root, final, base, head)
        if same_patch is not None and (not same_patch or base != final["base"]):
            action = (_record_cap_rebase(core, a, root, repo, ref, final, base, head, rounds) if same_patch else
                      "run " + close_cap_command(core, a, ref, repo, root))
            return gate.hold("review-cap", f"hold landing; {action}"), None, None
    return None, None, final


def rebase_stale_action(core, a, root, repo, ref, final, tip):
    git = ("git", "-C", root)
    check = core.shlex.join((*git, "rev-parse", "HEAD"))
    command = core.shlex.join((*git, "rebase", "--onto", tip, final["base"]))
    review = _record_cap_rebase(core, a, root, repo, ref, final, tip, "$REVIEW_HEAD")
    review = review.replace("'$REVIEW_HEAD'", '"$REVIEW_HEAD"')
    review = review.replace('..$REVIEW_HEAD,', '.."$REVIEW_HEAD",')
    return f'run test "$({check})" = {final["head"]} && {command} && REVIEW_HEAD="$({check})"; then {review}'


def exhausted_escalation_action(core, a, ref, repo, options):
    if options["on_cap"] == "ask":
        return "report it to the user with the evidence"
    command = core._orch_command(a, "log", "--event", "friction", "--repo", repo or "$REVIEW_REPO",
                                 "--ref", ref, preserve=("assets", "ledger"))
    command = command.replace("'$REVIEW_REPO'", '"$REVIEW_REPO"')
    return ("close or park the PR, keep the base behavior, and file a redesign issue with the round evidence, "
            f'then run {command} --note "redesign: $REDESIGN_REF"')
