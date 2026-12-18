"""Review and follow-up decisions for land-check."""

from __future__ import annotations

import io
import os
from contextlib import redirect_stdout
from functools import partial
from typing import NamedTuple, Optional, TYPE_CHECKING

if TYPE_CHECKING:
    from orch_core import ForgeItem


try:
    from orch_landing_policy import (
        _LandingInputs as _LandingInputs,
        _LandingPolicy as _LandingPolicy,
        _landing_inputs as _landing_inputs,
        _landing_repo_identity as _landing_repo_identity,
        _landing_policy as _landing_policy,
        _landing_high_risk as _landing_high_risk,
        _read_review_attestation as _read_review_attestation,
        _review_signal as _review_signal,
    )
except ModuleNotFoundError:
    from importlib.util import module_from_spec, spec_from_file_location
    from pathlib import Path

    _spec = spec_from_file_location("orch_landing_policy", Path(__file__).with_name("orch_landing_policy.py"))
    _module = module_from_spec(_spec)
    _spec.loader.exec_module(_module)
    _LandingInputs = _module._LandingInputs
    _LandingPolicy = _module._LandingPolicy
    _landing_inputs = _module._landing_inputs
    _landing_repo_identity = _module._landing_repo_identity
    _landing_policy = _module._landing_policy
    _landing_high_risk = _module._landing_high_risk
    _read_review_attestation = _module._read_review_attestation
    _review_signal = _module._review_signal


class _RetroAdvisoryGate:
    """Emit the advisory only after the landing gate has passed."""

    def __init__(self, gate, core, a, policy):
        object.__setattr__(self, "_gate", gate)
        object.__setattr__(self, "_advisory_args", (core, a, policy))

    def __getattr__(self, name):
        return getattr(self._gate, name)

    def __setattr__(self, name, value):
        setattr(self._gate, name, value)

    def passed(self, **kwargs):
        result = self._gate.passed(**kwargs)
        core, a, policy = self._advisory_args
        retro = core._sibling_module("orch_retro").retro_advisory(
            core, a, policy.assets, policy.parsed, policy.ledger_path, policy.repo, policy.now, "advise_on_land")
        if retro:
            print("advisory: " + retro)
        return result


class _LandingReviewEvidence(NamedTuple):
    available: Optional[list[str]]
    catalog: Optional[dict]
    rebase_errors: dict[int, str]
    rows: list[dict]
    head: str
    ready: list[dict]
    chain: dict


class _LandingReviewApproval(NamedTuple):
    catalog: Optional[dict]
    attested: dict[int, dict]
    qualifying: Optional[dict]
    ready: list[dict]


def land_check_cmd(core, a):
    if core._opt_str(a, "queue_confirmation") and (
            not a.receipt or a.operation != "merge" or a.adapter in (None, "github") or a.status or a.plan
            or not a.head or not core.COMMIT_SHA.fullmatch(a.head)):
        core._action("hold landing; use --queue-confirmation with --adapter EXECUTABLE --receipt FILE "
                     "--operation merge --head FULL_SHA as printed by queue recovery")
        return 3
    if core._opt_bool(a, "status"):
        return core._sibling_module("orch_landing_queue_receipt").queue_status(core, a)
    if core._opt_bool(a, "plan"):
        return core._sibling_module("orch_review_plan").land_plan_cmd(
            core, a, _landing_inputs, _landing_policy, _review_evidence_with_cap, _landing_review_approval,
        )
    if core._landing_preflight._one_call(a):
        return _land_one_call(core, a)
    return _check_landing(core, a)


def _land_one_call(core, a):
    forge = core._sibling_module("orch_landing_once")
    if not a.target and (item := core.ForgeItem.parse(a.ref)):
        a.target = item.ref
    a._landing_recovery = None
    a._observed_landing = None
    manual = not (a.adapter or a.forge_state or a.clear_followup)
    output = io.StringIO()
    with redirect_stdout(output):
        try:
            if manual:
                local = type(a)(**{**vars(a), "operation": None, "target": None})
                result = _check_landing(core, local)
            else:
                result = _check_landing(core, a)
        except forge._LandingSettled as settled:
            print(str(settled))
            result = 0
    lines = output.getvalue().splitlines()
    if vars(a).get("_identity_stop") or (manual and vars(local).get("_identity_stop")):
        print(output.getvalue(), end="")
        return result
    if lines and lines[-1] in ("queued", "merged") and result == 0:
        print(output.getvalue(), end="")
        return 0
    detail = lines.pop().removeprefix("action: ").removeprefix("hold landing; ") if lines else "landing preflight failed"
    for line in lines:
        print(line)
    retry = vars(a).get("_landing_recovery")
    if (observed := vars(a).get("_observed_landing")) and not detail.startswith("removed from the merge queue"):
        status, head = observed
        if not retry and a.head == head:
            retry = core._review_fix_command(a, core._default_repo_dir(a.repo or "."), a.repo_name, a.target, a.base, head)
        detail = f"{status} head {head} could not be confirmed against the reviewed range; {detail}"
    if manual:
        retry = core._land_check_command(a, omit=("operation", "target"))
        if result == 0:
            if land := vars(local).get("_manual_land"):
                retry = " ".join(land.split())
            detail = "no live forge adapter; use the repository landing process after local preflight"
    if not retry:
        if detail.startswith("live review range ") and "; rerun with " in detail:
            detail, retry = detail.split("; rerun with ", 1)
        elif detail.startswith("use the PR ref") and a.target:
            retry = core._land_check_command(a, "--ref", a.target, omit=("ref",))
        else:
            retry = core._land_check_command(a, "--plan", omit=("operation", "adapter", "forge_state", "target", "merge_method"))
    detail = " ".join(detail.split()).replace("; action:", ", action:")
    print(f"held: {detail}; action: {retry}")
    return 3


def _check_landing(core, a):
    preflight = _landing_inputs(core, a)
    if isinstance(preflight, int):
        return preflight
    policy = _landing_policy(core, a, preflight)
    if isinstance(policy, int):
        return policy
    if (preflight.prepared is not None and a.adapter == "github" and not a.forge_state
            and core._preference(policy.assets, "landing.github_check_evidence", False) is True):
        core._landing_preflight._report_github_landing_ci(core, preflight.replay, preflight.prepared)
    if preflight.clearing:
        return _checked_reviews(core, a, preflight, policy)
    try:
        path = os.path.realpath(policy.ledger_path)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with core._file_lock(path + ".reviews.lock"):
            return _checked_reviews(core, a, preflight, policy)
    except OSError:
        return preflight.gate.hold("review-ledger", "hold landing; restore access to the review ledger")


def _checked_reviews(core, a, preflight, policy):
    evidence, cap_recovery, cap_final = _review_evidence_with_cap(core, a, preflight, policy)
    if isinstance(evidence, int):
        return evidence
    approval = _landing_review_approval(core, a, preflight, policy, evidence, cap_recovery)
    if isinstance(approval, int):
        return approval
    if vars(a).get("_observed_landing"):
        return core._sibling_module("orch_landing_once").confirm_reviewed_status(core, a, preflight, policy, approval)
    return _approved_landing(core, a, preflight, policy, evidence, approval, cap_recovery, cap_final)


def _approved_landing(core, a, preflight, policy, evidence, approval, cap_recovery, cap_final):
    gate, prepared = preflight.gate, preflight.prepared
    assets, available, catalog = policy.assets, evidence.available, approval.catalog
    qualifying = approval.qualifying
    check_followups = a.risk == "high" or (prepared is not None and policy.required)

    if qualifying and "exception" in qualifying:
        gate.grants["exception"] = core._landing_fingerprint(qualifying["exception"])

    def approve(action="land now"):
        if preflight.clearing:
            return gate.hold("followup-clear-missing", "hold landing; no unscoped follow-up blocks this decision; "
                             "rerun without --clear-followup")
        if (result := _check_landing_target(core, a, preflight, policy, evidence.head, cap_recovery, cap_final)) is not None:
            return result
        if vars(a).get("_revalidate_only"):
            return 0
        if evidence.chain:
            entry = {"event": "merge-review-chain", "repo": policy.repo, "ref": policy.ref,
                     "head": evidence.head, **evidence.chain}
            selected_review = qualifying.get("review") if qualifying else None
            if "review_run" in entry and selected_review:
                entry["review_run"] = selected_review["run_id"]
            try:
                core._append_ledger(policy.ledger_path, {**entry, "ts": policy.now.isoformat(timespec="seconds")},
                                    tuple(entry))
            except (OSError, UnicodeError, ValueError):
                return gate.hold("merge-chain-ledger", f"hold landing; restore write access to {policy.ledger_path}, "
                                 "then rerun land-check with the same range")
            for sha in evidence.chain["merges"]:
                print(f"advisory: chained merge {sha}")
        gate_for_landing = _RetroAdvisoryGate(gate, core, a, policy)
        if prepared is None:
            a._manual_land = policy.target_policy.get("Land")
            gate_for_landing.passed()
            if policy.queue:
                core._landing_preflight.manual_queue(core, a.ref, evidence.head, policy.target_policy)
                action = "use the queue commands above" + action.removeprefix("land now")
            core._action(action)
            return 0
        selected = qualifying or {"reviews": approval.ready}
        inputs = {
            "signal": policy.signal, "options": policy.options, "independent_review_required": policy.required,
            "legacy_item": policy.legacy_item, "policy_source": preflight.loaded.get("source_rel"),
            "attest": core._process_choice(policy.parsed, "Review-attest", core._preference(assets, "review.attest"), "reviewer"),
            "high_risk": policy.parsed.get("High risk", []), "land": policy.parsed.get("Land"),
            "merge_queue": policy.parsed.get("Merge-queue"), "merged_result_check": policy.parsed.get("Merged-result check"),
            "merged_result_env": policy.parsed.get("Merged-result env", []),
            "adapter": (os.path.realpath(os.path.expanduser(a.adapter))
                        if a.adapter and a.adapter != "github" else a.adapter),
            "merge_method": (a.merge_method or core.DEFAULT_GITHUB_MERGE_METHOD) if a.adapter == "github" else None,
            "harness": getattr(assets, "harness", None), "available": available, "catalog": catalog,
            "families": sorted(core._review_families(core._exposed_review_models(catalog, assets, available))) if catalog else [],
        }
        if policy.queue:
            inputs["enqueue"] = True
        if check_followups:
            inputs.update(hold_hours=hold_hours, followups=[fu for fu, _ in fus], landing_action=action)
        receipt_evidence = {
            "selected": selected, "rounds": evidence.rows,
            "attestations": [approval.attested[id(row)] for row in approval.ready if id(row) in approval.attested],
        }
        if evidence.chain:
            receipt_evidence["merge_chain"] = evidence.chain
        return core._finish_landing(
            a, prepared, policy.repo, inputs, receipt_evidence, action, policy.adapter_attestation, gate_for_landing,
        )

    if not check_followups:
        return approve()
    catalog, exposed, hold_hours, all_fus, fus, hold = core._landing_followups._landing_followup_inputs(
        core, a, preflight, policy, catalog, available,
    )
    if not fus and hold is None:
        return approve()
    return core._landing_followups._landing_followup_decision(
        core=core, a=a, replay=preflight.replay, assets_path=preflight.assets_path, gate=gate,
        blocking_followups=preflight.blocking_followups, assets=assets, now=policy.now, available=available,
        catalog=catalog, approve=approve, exposed=exposed, hold_hours=hold_hours,
        all_fus=all_fus, fus=fus, hold=hold, land_check=land_check_cmd,
    )


def _check_landing_target(core, a, preflight, policy, head, cap_recovery=None, cap_final=None):
    gate = preflight.gate
    tip = preflight.target_tip
    if preflight.local_remote and core._git(preflight.repo_dir, "remote", "get-url", "--", preflight.local_remote)[0] == 0:
        remote = core.shlex.quote(preflight.local_remote)
        print(f"advisory: run git fetch {remote} immediately before land-check to verify the current target")
    stale = tip != head and core._git(
        preflight.repo_dir, "--no-replace-objects", "merge-base", "--is-ancestor", tip, head,
    )[0] != 0
    landing_policy = policy.target_policy
    if (stale and (not policy.queue or landing_policy.get("Merged-result check"))
            and not core._landing_preflight._merged_result_check(
                preflight.repo_dir, tip, head, landing_policy.get("Merged-result check"),
                landing_policy.get("Merged-result env", ()))):
        cap = core._sibling_module("orch_review_cap")
        if cap_final:
            cap_recovery = cap.rebase_stale_action(core, a, preflight.repo_dir, policy.repo, policy.ref, cap_final, tip)
        if cap_recovery:
            return gate.hold("stale-base", f"hold landing; target moved since the branch base; {cap_recovery}")
        command = core._sibling_module("orch_merge_review")._update_stale_base_command(
            core, a, preflight.repo_dir, policy.ref, tip, head,
        )
        if core._preference(policy.assets, "review.chain_plan") == "advisory":
            core._sibling_module("orch_review_plan").review_advisory(core, gate, preflight.replay, None)
        return gate.hold("stale-base", "hold landing; target moved since the branch base; " + command)
    return None


def _review_evidence_with_cap(core, a, preflight, policy):
    protocol = core._sibling_module("orch_protocol_advisories")

    targets = {(policy.repo, core._ledger_ref_key(policy.ref))} if policy.repo else set()
    try:
        snapshot = list(core._ledger.backend(policy.ledger_path).iter_entries(strict=True, validate=True))
    except (OSError, UnicodeError):
        return preflight.gate.hold("review-ledger", "hold landing; restore access to the review ledger"), None, None
    except ValueError as exc:
        return preflight.gate.hold("review-evidence", f"hold landing; {exc}"), None, None
    entries = list(protocol.review_entries(snapshot))
    advisories = protocol.review_actions(core, a, entries, targets, policy.assets, policy.options, policy.ledger_path)
    for advisory in core._capped("advisory: " + message for _, state, kind, message in advisories
                                 if (kind, state) != ("review-cap", "land")):
        print(advisory)
    cap = core._sibling_module("orch_review_cap")
    linked = []
    primary = None
    if preflight.item and core._landing_preflight._one_call(a):
        try:
            primary = core._sibling_module("orch_gate_identity_scope").Scope(core._refs.current_change(), policy.repo, policy.aliases)
            a._landing_ref_keys, issues = _one_call_evidence_keys(core, a, policy, snapshot, primary)
        except (OSError, UnicodeError, ValueError):
            return preflight.gate.hold("review-ledger", "hold landing; restore access to the review ledger"), None, None
        for issue, linked_scope in issues.items():
            stopped, recovery, final = cap.landing_recovery(core, a, preflight, policy._replace(ref=issue), snapshot, item_scope=linked_scope)
            if stopped:
                return stopped, recovery, final
            linked.append(core._refs.active_scope())
    stopped, recovery, final = cap.landing_recovery(core, a, preflight, policy, snapshot, item_scope=primary)
    if linked and (scope := core._refs.active_scope()):
        scope.linked = linked
    return (stopped or _landing_review_evidence(core, a, preflight, policy, recovery)), recovery, final


def _github_receipt_key(core, ref):
    return core._forge.github_receipt_key(core, ref)


def _one_call_evidence_keys(core, a, policy, snapshot, primary):
    forge = core._sibling_module("orch_forge")
    pr = forge.landing_ref_key(core, policy.ref)
    issues = {}
    implementations = [row for _, row in snapshot if row.get("event") == "implementation"
                       and (row.get("base"), row.get("head")) == (a.base, a.head)
                       and isinstance(row.get("ref"), str)] if a._linked_issues else []
    for issue in a._linked_issues:
        issue_key = forge.landing_ref_key(core, issue)
        scope = core._sibling_module("orch_gate_identity_scope").Scope(
            core._refs.current_change(), policy.repo, policy.aliases, issue)
        if any(issue_key(row["ref"]) == issue and (scope.match(row, True, "linked-issue")
                                                    or primary.match(row, True, "linked-issue")) for row in implementations):
            issues[issue] = scope
    joined = forge.landing_ref_key(core, policy.ref, issues=issues) if issues else pr

    def pr_key(_, label):
        return pr(label)

    def joined_key(_, label):
        return joined(label)

    return (pr_key, joined_key if issues else pr_key), issues


def _set_review_recovery(a, exc, cap_recovery):
    if not cap_recovery and exc.args and (steps := getattr(exc.args[0], "steps", ())):
        a._landing_recovery = " && ".join(steps)


def _landing_rows(core, a, policy, strict, names, *, key, pr_key, legacy, hold_only=False):
    ref = policy.ref

    def included(row):
        if pr_key and pr_key(core, row.get("ref")) != pr_key(core, ref):
            if (row.get("base"), row.get("head")) != (a.base, a.head):
                return False
        return (not hold_only or core._refs.reader_match(core, row, True, "trusted", policy.repo, names=policy.trusted_names, aliases=policy.aliases)
                or core._review_outcome(row, policy.options["max_rounds"], policy.options) not in ("clean", "nonblocking"))

    scope = core._refs.active_scope()
    if scope and not scope.restricted and not policy.repo:
        names = {row.get("repo") for _, row in scope.possible}
        hold_only = False
    return core._review_rows(
        policy.ledger_path, policy.repo, key(ref) if key else ref, aliases=policy.aliases, strict=strict, ref_key=key,
        validate=policy.required, legacy=legacy,
        defer_range_diff_validation=True, names=names, row_filter=included,
        entries=core._refs.active_scope().entries if core._refs.active_scope() else None,
    )


def _budget_ready(core, rows, accepted, cap_recovery):
    ready = core._review_ranges.ready_reviews(rows, accepted)
    if (scope := core._refs.active_scope()) and scope.limit_run:
        ready = [row for row in ready if core._runs.key(row.get("run_id")) == scope.limit_run]
        if not ready:
            raise ValueError(cap_recovery)
    return ready


def _landing_review_evidence(core, a, preflight: _LandingInputs, policy: _LandingPolicy,
                             cap_recovery=None) -> _LandingReviewEvidence | int:
    gate, prepared, repo_dir = preflight.gate, preflight.prepared, preflight.repo_dir
    repo, ref, options = policy.repo, policy.ref, policy.options
    available = core._review_discovery(a)
    gate.inputs = {
        "operation": core._opt_str(a, "operation"), "risk": a.risk, "required": policy.required,
        "base": core._opt_str(a, "base"), "head": core._opt_str(a, "head"),
        "forge": core._landing_preflight._forge_range(prepared.state) if prepared is not None else None,
        "receipt": prepared.saved if prepared is not None else None,
        "signal": policy.signal, "options": options, "attestation": policy.attestation,
        "available": available, "association": policy.legacy_item,
    }
    if policy.required and (not repo or not core._opt_str(a, "base")):
        gate.hold("missing-range")
        core._action("hold landing; pass --base and a canonical repo name")
        return 3
    strict = policy.signal != "none" or core._opt_str(a, "base") is not None
    catalog = None

    author_receipts = {}
    pr_key = ref_key = _github_receipt_key(core, ref) if preflight.item else None
    key = partial(ref_key, core) if ref_key else None

    def author_for(base, head):
        range_key = ref_key if (base, head) == (a.base, a.head) else pr_key
        if range_key not in author_receipts:
            author_receipts[range_key] = core._sibling_module("orch_scope")._implementation_receipts(
                core, policy.ledger_path, repo, ref, policy.aliases, legacy=preflight.item is None, ref_key=range_key,
            )
        return author_receipts[range_key](base, head)

    def model_catalog():
        nonlocal catalog
        if catalog is None:
            catalog = core._range_diff_catalog(preflight.catalog_path, preflight.assets_path)
        return catalog

    def rebase_author(old, current, earlier, *, merge=False):
        models = model_catalog()
        author, _ = core._range_diff_prerequisites(old, current, earlier, repo_dir, models, author_for, options,
                                                   merge=merge, allow_same_family=allow_same_family,
                                                   implementer_runs=range_author_runs, command_args=a)
        return author

    def allow_same_family(family):
        exposed = core._exposed_review_models(model_catalog(), policy.assets, available)
        explicit = core._map(policy.parsed.get("Review-options")).get("cross_family_high_risk") is True
        return core._sibling_module("orch_review_policy").same_family_allowed(
            policy.required, options, explicit, core._review_families(exposed), family)

    def retry_for_row(row):
        if not all(isinstance(row.get(key), str)
                   for key in ("base", "head", "old_base", "old_head", "implementer")):
            return None
        return core._rebase_review_command(a, repo_dir, repo, ref, (row["old_base"], row["old_head"]),
                                           row["base"], row["head"], {"model": row["implementer"]},
                                           merge=row.get("scope") == "merge-resolution", delta=row.get("delta_from"))

    rebase_errors = {}
    chain = {}
    try:
        if keys := vars(a).get("_landing_ref_keys"):
            pr_key, ref_key = keys
            key = partial(ref_key, core)
        read_rows = partial(_landing_rows, core, a, policy, strict, key=key, pr_key=pr_key if pr_key is not ref_key else None,
                            legacy=preflight.item is None)
        trusted_rows = read_rows(policy.trusted_names)
        all_rows = read_rows(policy.names, hold_only=True)
        implementer_runs, range_author_runs = set(), set()
        if all_rows:
            author_key = key
            if vars(a).get("cap_source"):
                author_key = partial(core._sibling_module("orch_review_cap").cap_ref_key, core)

            implementer_runs = core._review_author_runs(
                policy.ledger_path, ref, policy.names, policy.aliases, key=author_key, strict=strict,
            )
            range_author_runs = implementer_runs | core._review_author_runs(
                policy.ledger_path, ref, policy.names, policy.aliases, key=author_key, strict=strict, roles=("orchestrator",),
            )
        # Inferred-only rows may add holds; approval state comes from the trusted pass, evaluated last.
        for rows in (all_rows, trusted_rows) if policy.names != policy.trusted_names else (all_rows,):
            invalid_runs = core._sibling_module("orch_review_policy").disqualified_runs(core, rows, model_catalog)
            classified = core._review_resolution_rows(rows, options, implementer_runs.union(invalid_runs), repo_dir)
            rebase_errors = {}
            if any(core._has_range_diff(row) for row in rows):
                _, rebase_errors = core._checked_range_diffs(classified, repo_dir, model_catalog, author_for, options,
                                                            allow_same_family=allow_same_family,
                                                            implementer_runs=range_author_runs,
                                                            retry_for_row=retry_for_row, command_args=a)
            reviews, head, inherited_findings = core._landing_review(
                a, repo_dir, classified, options, allow_empty=(policy.required or preflight.local_tip is not None) and policy.signal == "none",
                local_tip=preflight.local_tip, local_remote=preflight.local_remote,
                target_tip=preflight.target_tip, rebase_errors=rebase_errors,
                repo=repo, fixed_repo=policy.fixed_repo, ref=ref, rebase_author=rebase_author, chain=chain,
                qualify_fix=core._review_deltas._contained_fix_qualifier(
                    core, model_catalog, author_for, allow_same_family, range_author_runs, required=policy.required,
                ),
            )
            accepted, blocked = core._review_ranges._review_decisions(core, reviews, options)
            ready = _budget_ready(core, rows, accepted, cap_recovery)
            if inherited_findings or blocked:
                verified = [row for n, row in enumerate(classified, 1) if n not in rebase_errors]
                return _hold_review_findings(core, a, repo_dir, repo, ref, gate, blocked, inherited_findings, cap_recovery,
                                             (core._opt_str(a, "base"), head), verified)
    except (OSError, UnicodeError):
        return gate.hold("review-ledger", "hold landing; restore access to the review ledger")
    except ValueError as exc:
        if not cap_recovery and (core._opt_bool(a, "plan") or core._preference(policy.assets, "review.chain_plan") == "advisory"):
            core._sibling_module("orch_review_plan").review_advisory(core, gate, preflight.replay, exc)
        _set_review_recovery(a, exc, cap_recovery)
        return gate.hold("review-evidence", f"hold landing; {cap_recovery or exc}")
    if reviews and not ready and not policy.required and policy.signal == "none":
        command = core._review_fix_command(a, repo_dir, repo, ref, core._opt_str(a, "base"), head)
        return gate.hold("review-identity", f"hold landing; obtain an independent review and record it with {command}")
    gate.inputs.update(rows=rows, reviewed_head=head)
    a._landing_ref_keys = (pr_key, ref_key)
    return _LandingReviewEvidence(
        available=available, catalog=catalog, rebase_errors=rebase_errors, rows=rows, head=head, ready=ready, chain=chain,
    )


def _hold_review_findings(core, a, repo_dir, repo, ref, gate, blocked, inherited, cap_recovery, current, verified):
    inherited_ids = {id(row) for row in inherited}
    lines = [f"review findings: {core._shown(row.get('run_id') or 'unrecorded', 100)} "
             f"on {row['base']}..{row['head']}" for row in inherited]
    lines.extend(f"review findings: {core._shown(row.get('run_id') or 'unrecorded', 100)}"
                 for row in blocked if id(row) not in inherited_ids)
    for line in core._capped(lines):
        print(line)
    if cap_recovery:
        return gate.hold("review-findings", f"hold landing; {cap_recovery}")
    fallback = "hold landing; follow review-round for the findings on this range"
    recovery = core._sibling_module("orch_review_containment").recovery_commands
    if blocked:
        action = fallback + "; fix the findings and re-review the delta"
        commands = recovery(core, a, repo_dir, repo, ref, blocked, fix=True)
        if commands:
            action += "; record with " + "; then ".join(commands)
    else:
        commands = recovery(core, a, repo_dir, repo, ref, inherited, current=current, verified=verified)
        action = ("hold landing; verify the listed fixes and record each review with " + "; then ".join(commands)
                  if commands else fallback)
    if commands and (core._opt_bool(a, "plan") or core._preference(gate.assets, "review.chain_plan") == "advisory"):
        planner = core._sibling_module("orch_review_plan")
        planner.review_advisory(core, gate, a, planner.Advice(action, *commands))
    return gate.hold("review-findings", action)


def _landing_review_approval(
    core, a, preflight: _LandingInputs, policy: _LandingPolicy, evidence: _LandingReviewEvidence, cap_recovery=None,
) -> _LandingReviewApproval | int:
    gate, item = preflight.gate, preflight.item
    ap, cpath = preflight.assets_path, preflight.catalog_path
    assets, signal, required = policy.assets, policy.signal, policy.required
    available, catalog, ready = evidence.available, evidence.catalog, evidence.ready
    attested, qualifying = {}, None
    if signal != "none":
        catalog = catalog if catalog is not None else (
            core.load_catalog_with_local(cpath, ap) if os.path.exists(cpath) else {"models": []})
        families = core._review_families(core._exposed_review_models(catalog, assets, available))
        single_family = next(iter(families)) if len(families) == 1 else None
        explicit_cross_family = core._map(policy.parsed.get("Review-options")).get("cross_family_high_risk") is True
        same_family_allowed = not (required and policy.options["scoped_cross_family_requirement"] is True)
        attested = {
            id(row): accepted for row in ready
            if (accepted := _valid_attestation(
                core, a, policy.attestation, signal, policy.parsed, assets, catalog, ap, policy.repo, row,
                evidence.head, item=item, same_family=(row.get("author_family") if same_family_allowed and
                    (not required or not explicit_cross_family or families == {row.get("author_family")}) else None),
            ))
        }
        if not attested:
            if signal.startswith("status:review/cross-family/"):
                return gate.hold("signal-status", core._sibling_module("orch_landing_policy").status_refresh(core, preflight.replay))
            if single_family and not same_family_allowed and any(row.get("author_family") == single_family for row in ready):
                action = cap_recovery or "defer until discovery exposes another family and verify the review attestation"
                return gate.hold("attestation-family", f"hold landing; {action}")
            else:
                description = "cross-family review" if available is None else "independent review"
                scope = "this forge item and exact head" if item is not None else "this exact head"
                return gate.hold("review-attestation", f"hold landing; verify the {description} attestation for {scope}")
        ready = [row for row in ready if id(row) in attested]
    if required or any(row.get("family") for row in ready):
        try:
            catalog = catalog if catalog is not None else core.load_catalog_with_local(cpath, ap)
            approvals = core._preference(policy.approval_assets, "review.authorized_exceptions")
            verified_rows = [row for n, row in enumerate(evidence.rows, 1) if n not in evidence.rebase_errors]
            qualifying = _landing_receipt(
                core, a, policy.repo, policy.ref, policy.ledger_path, policy.aliases, catalog, assets,
                policy.options, verified_rows, ready, evidence.head, required, signal, available,
                explicit_cross_family=core._map(policy.parsed.get("Review-options")).get("cross_family_high_risk") is True,
                approvals=approvals, legacy_item=policy.legacy_item, legacy=item is None, chain=evidence.chain,
                emit=(lambda *args: None) if preflight.clearing else print,
            )
        except (OSError, UnicodeError):
            return gate.hold("implementation-ledger", "hold landing; restore access to the implementation ledger and catalog")
        except ValueError as exc:
            if core._landing_preflight._one_call(a) and not cap_recovery and str(exc).startswith("record scope "):
                scope = core._sibling_module("orch_scope")._committed_scope_command
                review = core._review_fix_command(a, preflight.repo_dir, policy.repo, policy.ref, a.base, a.head)
                a._landing_recovery = scope(core, a, preflight.repo_dir, policy.ref, a.base, a.head) + " && " + review
            gate.hold("review-required")
            core._action(f"hold landing; {cap_recovery or exc}")
            return 3
    return _LandingReviewApproval(catalog=catalog, attested=attested, qualifying=qualifying, ready=ready)


def _qualifying_review(core, rows, ready, catalog, author, author_family, *, same_family_range=None, verified_transitions=False,
                       verified_fixes=()):
    name = author.get("model")
    if not isinstance(name, str) or not (author_model := core.resolve_implementer(catalog, name)):
        return None
    # Findings can establish coverage. _landing_review checks their resolution before a delta is ready.
    reviewed, selected = set(), None
    ready_ids = {id(row) for row in ready}
    for row in rows:
        delta, pointers = row.get("delta_from"), row.get("evidence")
        examined = row.get("base"), row.get("head")
        if verified_transitions and row.get("scope") == "merge-resolution" and row.get("result") == "clean":
            # Range-diff verification uses the author of the merge, who may differ from the delta's author.
            reviewed.add(examined)
        family = core._receipt_family(catalog, row)
        same_family = family == author_family
        reviewer = core.resolve_implementer(catalog, row["model"]) if family else None
        if (not core._sibling_module("orch_review_policy").independent(author_model, reviewer)
                or (same_family and row.get("relation") != "same-family")
                or (same_family and (same_family_range is None or row.get("role") != "reviewer"))
                or row.get("relation") not in (None, core._review_relation(author_family, family))
                or row.get("author_family") != author_family
                or row.get("implementer") != author_model["id"] or row.get("dirty") is not False
                or not isinstance(row.get("run_id"), str) or not core._runs.key(row["run_id"])
                or not isinstance(pointers, list) or not all(core._review_pointer(p) for p in pointers)
                or (row.get("report") is not None and not core._review_report(row["report"]))
                or not (pointers or row.get("report")) or not core._review_row_shape(row) or not row.get("base")
                or (delta is not None and not (verified_transitions and row.get("scope") == "range-diff")
                    and (delta == row["head"] or (id(row) not in verified_fixes and (row["base"], delta) not in reviewed)))):
            continue
        if row.get("result") in core.REVIEW_RESULTS:
            reviewed.add(examined)
        if id(row) in ready_ids and (not same_family or (row["base"], row["head"]) == same_family_range):
            selected = row
    return selected


def _landing_receipt(core, a, repo, ref, path, aliases, catalog, assets, options, rows, ready, head, required, signal,
                     available, *, approvals, legacy_item, legacy, chain=None, explicit_cross_family=False, emit=print):
    base = core._opt_str(a, "base")
    base = base.lower() if base else base
    reviewed = ((chain["review_base"], chain["review_head"])
                if chain and "review_run" in chain else (base, head))
    source = vars(a).get("cap_source")
    ref_key = None if legacy else _github_receipt_key(core, ref)
    if keys := vars(a).get("_landing_ref_keys"):
        ref_key = keys[1] if reviewed == (base, head) else keys[0]
    if source:
        ref_key = core._sibling_module("orch_review_cap").cap_ref_key
    author = core._implementation_receipt(path, repo, ref, aliases, *reviewed, legacy=legacy, ref_key=ref_key)
    if not author and source:
        author = core._implementation_receipt(path, repo, ref, aliases, *source, legacy=legacy, ref_key=ref_key)
    author_family = core._receipt_family(catalog, author)
    if not author_family and isinstance(author.get("model"), str):
        model = core.resolve_implementer(catalog, author["model"])
        if model and not core.review_family(model):
            raise ValueError(f"set a non-empty family for {model['id']} in the catalog and rerun land-check")
    if not author_family or author.get("role") not in ("implementer", "orchestrator"):
        if required or signal.startswith("status:review/cross-family/"):
            raise ValueError(f"record scope --base {reviewed[0]} --ref {ref} "
                             f"--author P:M@E --author-role ROLE at {reviewed[1]}")
        return
    exposed = core._exposed_review_models(catalog, assets, available)
    families = core._review_families(exposed)
    only_author_family = families == {author_family}
    allow_same_family = core._sibling_module("orch_review_policy").same_family_allowed(
        required, options, explicit_cross_family, families, author_family)
    qualifying = _qualifying_review(core, rows, ready, catalog, author, author_family,
                                   same_family_range=reviewed if allow_same_family else None, verified_transitions=True)
    if qualifying:
        relation = core._review_relation(author_family, qualifying["family"])
        label = f"{relation} {author_family} -> {qualifying['family']}" if available is None else relation
        emit(f"review receipt: {label}; "
              f"run {core._shown(qualifying['run_id'], 100)}; author role {author['role']}; head {head}")
        return {"author": author, "review": qualifying}
    if not required and signal == "none":
        independent = core._sibling_module("orch_review_policy").independent
        author_model = core.resolve_implementer(catalog, author["model"])
        identified = [row["model"] for row in ready if isinstance(row.get("model"), str)]
        if identified and not any(independent(author_model, core.resolve_implementer(catalog, name)) for name in identified):
            raise ValueError(f"run select --role reviewer --implementer {author_model['id']} --ref {ref} "
                             f"with the current offers and record an independent review at {head}")
        return None
    allow_exception = signal == "none" and options["allow_authorized_exception"]
    if allow_exception and isinstance(approvals, list):
        approval_refs = {ref, legacy_item["ref"]} if legacy_item else {ref}
        for row in approvals:
            if (_authorized_review_exception(core, row) and
                    core._alias_repo(row["repo"], aliases) == repo and
                    core._refs.shadow_match(row, row["ref"] in approval_refs, "exception", repo, aliases=aliases)
                    and (row["base"], row["head"]) == (base, head)):
                emit(f"review receipt: authorized exception {row['approval']}; head {head}")
                return {"author": author, "exception": row}
    if available is not None:
        exception = " or ask the owner to record an authorized exception for this range" if allow_exception else ""
        if allow_same_family:
            raise ValueError(f"request a fresh-context review of {base}..{head} in this harness{exception}")
        if only_author_family or not families:
            raise ValueError(f"defer this land until discovery exposes another family{exception}")
        raise ValueError(f"select --role reviewer with the current offers and record a cross-family review at {head}{exception}")
    if allow_same_family:
        raise ValueError(f"select --role reviewer --risk high --implementer {author['model']} --ref {ref} "
                         f"with the current offers; record a fresh-context review at {head}")
    raise ValueError(f"select --role reviewer --risk high --implementer {author['model']} --ref {ref} "
                     f"with the current offers; record a review from outside {author_family} at {head}, or rerun on quota recovery")


def _authorized_review_exception(core, row):
    return (isinstance(row, dict) and set(row) == {"repo", "ref", "base", "head", "approval"}
            and all(isinstance(value, str) for value in row.values())
            and core._typed_process_field("Repo-name", row["repo"]) and core._valid_policy_ref(row["ref"])
            and core.COMMIT_SHA.fullmatch(row["base"]) and core.COMMIT_SHA.fullmatch(row["head"])
            and core._review_report(row["approval"]))


def _valid_attestation(core, a, evidence, signal, policy, assets, catalog, ap, repo, review, head, *,
                       item: Optional[ForgeItem] = None, same_family=None):
    if not evidence or not core.COMMIT_SHA.fullmatch(head):
        return None
    aliases = core._repo_aliases(assets)
    ledger_path = core._opt_str(a, "ledger") or core.def_ledger(ap)
    ref = item.ref if item is not None else review["ref"]
    if (item is not None or "target" in evidence) and evidence.get("target") != ref:
        return None
    # Ranged candidates passed exact-range or patch-equivalence validation in _landing_review.
    if ((not review.get("base") and review.get("head") != head) or evidence.get("signal") != signal
            or str(evidence.get("head")).lower() != head
            or not core._runs.same(review.get("run_id"), evidence.get("run_id"))
            or not review.get("provider") or review["provider"] != evidence.get("provider")):
        return None
    try:
        reviewer_attempt = core._ledger_attempt(ledger_path, repo, ref, "reviewer", aliases, strict=True)
        implementer_attempt = core._ledger_attempt(ledger_path, repo, ref, "implementer", aliases, strict=True)
        reviewer = core._review_effective(reviewer_attempt, catalog)
        implementer = core._review_effective(implementer_attempt, catalog)
    except (ValueError, OSError):
        return None
    model = core.resolve_implementer(catalog, evidence["model"]) if isinstance(evidence.get("model"), str) else None
    if (not reviewer or not implementer or not model or model["id"] != review.get("model")
            or not core._sibling_module("orch_review_policy").independent(implementer[1], reviewer[1])
            or reviewer[0] != review["provider"] or reviewer[1]["id"] != model["id"]
            or implementer[1]["id"] != review.get("implementer")
            or core.review_family(reviewer[1]) == core.review_family(implementer[1]) != same_family):
        return None
    if evidence.get("posted_by") == "reviewer":
        valid = core._runs.same(evidence.get("author_run_id"), review["run_id"])
    else:
        author = core._process_choice(policy, "Review-attest", core._preference(assets, "review.attest"), "reviewer")
        valid = (evidence.get("posted_by") == "orchestrator" and author == "orchestrator-with-run-id"
                 and bool(review.get("report")) and evidence.get("report") == review["report"])
    if valid and signal.startswith("status:review/cross-family/"):
        valid = core._sibling_module("orch_landing_policy").valid_status(core, evidence, review, head)
    if valid:
        return {"signal": evidence, "reviewer": reviewer_attempt, "implementer": implementer_attempt}
    return None
