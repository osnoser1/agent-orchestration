"""Review and follow-up decisions for land-check."""

from __future__ import annotations

import argparse
import os
import shlex
from datetime import datetime, timedelta
from typing import Any, NamedTuple, Optional, TYPE_CHECKING

if TYPE_CHECKING:
    from orch_core import ForgeItem, LandingPreflight, _Gate


class _LandingInputs(NamedTuple):
    replay: argparse.Namespace
    clearing: bool
    assets_path: str
    catalog_path: str
    repo_dir: str
    gate: _Gate
    blocking_followups: list[tuple[dict, Optional[str]]]
    prepared: Optional[LandingPreflight]
    receipt_mode: bool
    local_tip: Optional[str]
    local_remote: Optional[str]
    item: Optional[ForgeItem]
    loaded: dict[str, Any]


class _LandingPolicy(NamedTuple):
    parsed: dict[str, Any]
    raw_assets: dict
    assets: dict
    signal: str
    attestation: dict
    adapter_attestation: Optional[dict]
    ref: str
    now: datetime
    aliases: dict[str, str]
    repo: Optional[str]
    legacy_item: Optional[dict[str, str]]
    approval_assets: dict
    by_label: Optional[dict[str, ForgeItem]]
    ledger_path: str
    options: dict
    required: bool


class _LandingReviewEvidence(NamedTuple):
    available: Optional[list[str]]
    catalog: Optional[dict]
    rebase_errors: dict[int, str]
    rows: list[dict]
    head: str
    ready: list[dict]


class _LandingReviewApproval(NamedTuple):
    catalog: Optional[dict]
    attested: dict[int, dict]
    qualifying: Optional[dict]
    ready: list[dict]


def _is_land_followup(fu):
    need = str(fu.get("needs") or "").strip()
    return bool(need) and (fu.get("kind") == "preferred-review" or (fu.get("kind") == "resume" and need.startswith("!")))


def _done_hint(core, a, all_fus, done_refs, lead="then clear it with"):
    """Name the review follow-ups that can be cleared after completion."""
    refs = list(dict.fromkeys(done_refs if isinstance(done_refs, (list, tuple)) else [done_refs]))
    clear, choose, manual = [], [], []
    for ref in refs:
        others = [x for x in all_fus if str(x.get("ref") or "") == ref and not _is_land_followup(x)]
        short = ref if len(ref) <= 40 else ref[:37] + "..."
        if others:
            kinds = ", ".join(dict.fromkeys(str(x.get("kind") or "other") for x in others))
            manual.append(f"{shlex.quote(short)} (also has {kinds})")
        elif len(core._followups_with_ref(all_fus, ref)) > 1:
            choose.append(core._followup_edit_command(a, "--done", ref))
        else:
            clear.append(core._followup_edit_command(a, "--done", ref))
    parts = ([f"{lead} " + "; ".join(clear)] if clear else [])
    if choose:
        parts.append("list the choices with " + "; ".join(choose))
    if manual:
        parts.append("remove only the review entry of " + ", ".join(manual) + " in assets.yaml")
    return "; ".join(parts) if parts else lead.replace(" with", "")


_LEGACY_REFS_BASE_ONLY = "put preferences.review.legacy_item_refs in base assets.yaml"


def _legacy_policy_key(core, ref):
    if url_key := core._legacy_pr_url_key(ref):
        return url_key
    return ref if core._LEGACY_QUALIFIED_REF.fullmatch(ref) else core._land_ref_key(ref)


def _has_scoped_legacy_item_refs(core, assets):
    missing = object()
    return any(core._preference(scope, "review.legacy_item_refs", missing) is not missing
               for scope in core._map(core._map(assets).get("harnesses")).values())


def _legacy_item_refs(core, value):
    if not isinstance(value, dict):
        return None
    by_label, targets = {}, set()
    for target, row in value.items():
        item = core.ForgeItem.parse(target) if isinstance(target, str) else None
        if (item is None or item.policy_key in targets
                or not isinstance(row, dict) or set(row) != {"repo", "ref"}
                or not all(isinstance(field, str) for field in row.values())
                or not core._typed_process_field("Repo-name", row["repo"])
                or not core._valid_policy_ref(row["ref"]) or item.policy_scope(row["ref"]) not in ("possible", "unscoped")):
            return None
        label = _legacy_policy_key(core, row["ref"])
        if not label or label == "current-task" or label in by_label:
            return None
        by_label[label] = item
        targets.add(item.policy_key)
    return by_label


class _UnscopedLandingFollowup:
    def __init__(self, core, a, followups, followup, *, association=None):
        self.ref = str(followup.get("ref") or "")
        self.entries = core._followups_with_ref(followups, self.ref)
        self.target = a.ref if core.ForgeItem.parse(a.ref) else "ITEM"
        self.association = association if len(self.entries) == 1 else None
        self.blockers = []


def _landing_hold_hints(core, a, replay, hold, gate, blockers):
    gate.hold("followup-association", followups=blockers)
    choices = list(core._followup_selectors(hold.entries))
    target = hold.target
    for selector, entry in choices:
        rekey = core._followup_edit_command(a, "--rekey", hold.ref, selector, target=target)
        done = core._followup_edit_command(a, "--done", hold.ref, selector)
        origin = core._followup_origin(entry)
        if len(choices) > 1:
            print(f"followup: {origin}; if this is its item, re-key with {rekey}; if complete, clear it with {done}")
        else:
            if _is_land_followup(entry) and not core._opt_str(a, "operation"):
                command = core._orch_command(replay, "land-check", f"--clear-followup={hold.ref}", "--entry", selector, preserve=(
                    "ref", "risk", "repo", "repo_name", "base", "head", "available", "ledger", "assets", "catalog",
                    "now", "adapter", "forge_state", "target", "write_receipt", "merge_method", "attestation"))
                print(f"if stale, clear and retry: {command}")
            scope = f"re-record the follow-up under its verified item. If this is its item, run {rekey}"
            if hold.association:
                scope += f"; {hold.association}"
            core._action(f"hold landing; associate pending review {core._shown(hold.ref)!r} ({origin}): {scope}; "
                    f"if complete, clear it with {done}")
            return 3
    core._action(f"hold landing; associate pending review {core._shown(hold.ref)!r}; choose one entry using the commands above")
    return 3


def _resolve_landing_hold(core, a, replay, path, now, hold, gate, blockers):
    clear, selector = core._opt_str(a, "clear_followup"), core._opt_str(a, "entry")
    target = core._pick_followup(hold.entries, selector)
    if clear != hold.ref or target is None or not _is_land_followup(target):
        return _landing_hold_hints(core, a, replay, hold, gate, blockers)
    try:
        with core._edit_followups(path, now) as (_, followups):
            entries = core._followups_with_ref(followups, clear)
            if entries != hold.entries:
                raise core._FollowupEditError("the follow-up changed; rerun land-check to inspect it")
            selected = core._pick_followup(entries, selector)
            followups[:] = [entry for entry in followups if entry is not selected]
    except core._FollowupEditError as exc:
        return gate.hold("followup-clear-conflict", f"hold landing; {exc}", followups=blockers)
    except (OSError, TypeError, ValueError):
        return gate.hold("followup-clear-assets", "hold landing; check access and fix invalid YAML in the assets file",
                         followups=blockers)
    core._gate_followups_cleared(a, [selected], now)
    replay.clear_followup = replay.entry = None
    return land_check_cmd(core, replay)


def _forge_landing_followups(core, a, followups, item: ForgeItem, by_label, repo):
    matching, hold = [], None
    for followup in followups:
        if not _is_land_followup(followup):
            continue
        ref = str(followup.get("ref") or "")
        scope = item.policy_scope(ref.strip())
        associated = by_label.get(_legacy_policy_key(core, ref.strip()))
        associated_here = associated is not None and associated.policy_key == item.policy_key
        if scope == "canonical" or (scope != "unrelated" and associated_here):
            matching.append((followup, ref))
        elif scope in ("possible", "unscoped") and associated is None:
            if hold is None:
                association = None
                if (repo and core._valid_policy_ref(ref) and _legacy_policy_key(core, ref) != "current-task"
                        and all(target.policy_key != item.policy_key for target in by_label.values())):
                    entry = core.json.dumps({item.ref: {"repo": repo, "ref": ref}})
                    association = f"if this is its item, add {entry} to preferences.review.legacy_item_refs"
                hold = _UnscopedLandingFollowup(core, a, followups, followup, association=association)
            hold.blockers.append(followup)
    return matching, hold


def land_check_cmd(core, a):
    preflight = _landing_inputs(core, a)
    if isinstance(preflight, int):
        return preflight
    policy = _landing_policy(core, a, preflight)
    if isinstance(policy, int):
        return policy
    evidence = _landing_review_evidence(core, a, preflight, policy)
    if isinstance(evidence, int):
        return evidence
    approval = _landing_review_approval(core, a, preflight, policy, evidence)
    if isinstance(approval, int):
        return approval
    gate, item, prepared = preflight.gate, preflight.item, preflight.prepared
    assets, available, catalog = policy.assets, evidence.available, approval.catalog
    qualifying = approval.qualifying
    check_followups = a.risk == "high" or (prepared is not None and policy.required)

    if qualifying and "exception" in qualifying:
        gate.grants["exception"] = core._landing_fingerprint(qualifying["exception"])

    def approve(action="land now"):
        if preflight.clearing:
            return gate.hold("followup-clear-missing", "hold landing; no unscoped follow-up blocks this decision; "
                             "rerun without --clear-followup")
        if prepared is None:
            gate.passed()
            core._action(action)
            return 0
        selected = qualifying or {"reviews": approval.ready}
        inputs = {
            "signal": policy.signal, "options": policy.options, "independent_review_required": policy.required,
            "legacy_item": policy.legacy_item, "policy_source": preflight.loaded.get("source_rel"),
            "attest": core._process_choice(policy.parsed, "Review-attest", core._preference(assets, "review.attest"), "reviewer"),
            "high_risk": policy.parsed.get("High risk", []), "land": policy.parsed.get("Land"),
            "adapter": (os.path.realpath(os.path.expanduser(a.adapter))
                        if a.adapter and a.adapter != "github" else a.adapter),
            "merge_method": (a.merge_method or core.DEFAULT_GITHUB_MERGE_METHOD) if a.adapter == "github" else None,
            "harness": getattr(assets, "harness", None), "available": available, "catalog": catalog,
            "families": sorted(core._review_families(core._exposed_review_models(catalog, assets, available))) if catalog else [],
        }
        if check_followups:
            inputs.update(hold_hours=hold_hours, followups=[fu for fu, _ in fus], landing_action=action)
        receipt_evidence = {
            "selected": selected, "rounds": evidence.rows,
            "attestations": [approval.attested[id(row)] for row in approval.ready if id(row) in approval.attested],
        }
        return core._finish_landing(
            a, prepared, policy.repo, inputs, receipt_evidence, action, policy.adapter_attestation, gate,
        )

    if not check_followups:
        return approve()
    if catalog is None:
        catalog = (core.load_catalog_with_local(preflight.catalog_path, preflight.assets_path)
                   if os.path.exists(preflight.catalog_path) else {"models": []})
    exposed = core._exposed_review_models(catalog, assets, available)
    raw_hh = core._preference(assets, "land_hold_hours")
    hold_hours = float(raw_hh) if (isinstance(raw_hh, (int, float)) and not isinstance(raw_hh, bool) and raw_hh >= 0) else core.DEFAULT_LAND_HOLD_HOURS
    all_fus = [fu for fu in (assets.get("followups") or []) if isinstance(fu, dict)]
    followup_item = item or core.ForgeItem.parse(a.ref)
    if followup_item is not None:
        associations = policy.by_label if item else _legacy_item_refs(
            core, core._preference(policy.raw_assets, "review.legacy_item_refs", {}),
        )
        fus, hold = _forge_landing_followups(core, a, all_fus, followup_item, associations or {}, policy.repo)
    else:
        target_key = core._land_ref_key(a.ref)
        fus, hold = [], None
        for fu in all_fus:
            if not _is_land_followup(fu):
                continue
            key = core._land_ref_key(fu.get("ref"))
            if key == target_key:
                fus.append((fu, str(fu.get("ref") or "")))
            elif key == "current-task":
                if hold is None:
                    hold = _UnscopedLandingFollowup(core, a, all_fus, fu)
                hold.blockers.append(fu)
    if not fus and hold is None:
        return approve()
    return _landing_followup_decision(
        core, a, preflight.replay, preflight.assets_path, gate, preflight.blocking_followups, assets, policy.now, available, catalog,
        approve, exposed, hold_hours, all_fus, fus, hold,
    )


def _landing_inputs(core, a) -> _LandingInputs | int:
    core._begin(a)
    replay = argparse.Namespace(**vars(a))
    clearing = core._opt_str(a, "clear_followup") is not None
    ap = core._opt_str(a, "assets") or core.def_assets()
    cpath = core._opt_str(a, "catalog") or core.DEF_CATALOG
    repo_dir = os.path.expanduser(core._opt_str(a, "repo") or core._default_repo_dir())
    gate_id = f"land-check-{a.operation}" if core._opt_str(a, "operation") else "land-check"
    gate = core._Gate(a, gate_id, core._opt_str(a, "target") or a.ref, root=repo_dir)
    if core._opt_str(a, "entry") is not None and not clearing:
        return gate.hold("followup-arguments", "hold landing; use --entry with --clear-followup")
    if clearing and core._opt_str(a, "operation"):
        return gate.hold("followup-arguments", "hold landing; clear a stale follow-up during preflight before consuming a receipt")
    blocking_followups = []
    if not os.path.isdir(repo_dir):
        return gate.hold("checkout-unreadable", "hold landing; pass a readable checkout with --repo")
    repo_dir = core._default_repo_dir(repo_dir)
    prepared = None
    receipt_mode = any(core._opt_str(a, option) for option in (
        "adapter", "forge_state", "target", "operation", "receipt", "write_receipt", "merge_method"))
    local_tip = local_remote = None
    try:
        if receipt_mode:
            prepared = core._prepare_landing(a, repo_dir)
        elif core._opt_str(a, "base") is None:
            local_tip, local_remote = core._local_landing_range(a, repo_dir)
        base_tip = prepared.state["base"] if prepared is not None else local_tip
        loaded = core._load_repo_policy(repo_dir, check_fs=False, decode_errors="strict", base_tip=base_tip)
    except ValueError as exc:
        return gate.hold("preflight", f"hold landing; {exc}")
    item = prepared.item if prepared is not None else None
    if base_tip is not None and loaded["errors"]:
        gate.hold("base-policy")
        core._action("hold landing; repair live base policy: " + core._shown(loaded["errors"][0], 180))
        return 3
    if loaded.get("read_error"):
        return gate.hold("policy-unreadable", "hold landing; make repo policy readable")
    invalid = [key for key in core.REVIEW_GATE_FIELDS if key in loaded["invalid_fields"]]
    if invalid:
        return gate.hold("review-policy", f"hold landing; repair {', '.join(invalid)} in repo policy")
    return _LandingInputs(
        replay=replay, clearing=clearing, assets_path=ap, catalog_path=cpath, repo_dir=repo_dir, gate=gate,
        blocking_followups=blocking_followups, prepared=prepared, receipt_mode=receipt_mode,
        local_tip=local_tip, local_remote=local_remote, item=item, loaded=loaded,
    )


def _landing_policy(core, a, preflight: _LandingInputs) -> _LandingPolicy | int:
    gate, item, loaded = preflight.gate, preflight.item, preflight.loaded
    policy = loaded["parsed"]
    raw_assets = core._read_assets(preflight.assets_path)
    assets = core._asset_view(raw_assets)
    gate.assets, gate.root = assets, preflight.repo_dir
    if preflight.receipt_mode and _has_scoped_legacy_item_refs(core, raw_assets):
        return gate.hold("association-scope", f"hold landing; {_LEGACY_REFS_BASE_ONLY}")
    preference_signal = _review_signal(core._preference(assets, "review.signal", "none"))
    if preference_signal is None:
        return gate.hold("signal-policy", "hold landing; repair preferences.review.signal in assets.yaml")
    signal = policy.get("Review-signal", preference_signal)
    adapter = core._opt_str(a, "adapter")
    if adapter == "github" and signal != "none":
        return gate.hold("adapter-signal", "hold landing; use a trusted executable adapter or --forge-state process to verify the live review signal")
    attestation = _read_review_attestation(core, a) if signal != "none" else {}
    adapter_attestation = attestation if adapter and signal != "none" else None
    if adapter_attestation is not None:
        if adapter_attestation.get("signal") != signal:
            return gate.hold("adapter-attestation", "hold landing; supply a current review attestation for the configured signal to the trusted executable adapter")
        try:
            if core._landing_forge_call(a, "read", attestation=adapter_attestation) != preflight.prepared.state:
                raise ValueError("forge range changed while verifying the live review attestation; rerun land-check")
        except ValueError as exc:
            return gate.hold("forge-attestation", f"hold landing; {exc}")
    ref = item.ref if item is not None else core._clean_ref(a.ref)
    now = core.get_now(core._opt_str(a, "now"))
    aliases = core._repo_aliases(assets)
    explicit = core._opt_str(a, "repo_name")
    if explicit is not None and not core._typed_process_field("Repo-name", explicit.strip()):
        return gate.hold("repo-name", "hold landing; pass a canonical repository name or alias with --repo-name")
    requested_repo = core._alias_repo(core._repo_key(explicit), aliases) if explicit else None
    if item is not None:
        repo = core._alias_repo(policy.get("Repo-name") or item.repo.rsplit("/", 1)[-1], aliases)
        if requested_repo and requested_repo != repo:
            return gate.hold("repo-identity", "hold landing; use the trusted base repository identity for the review ledger")
    else:
        repo = requested_repo or core._alias_repo(policy.get("Repo-name"), aliases) or core._log_repo(None, aliases, preflight.repo_dir)
    legacy_item = None
    approval_assets = assets
    gate.repo, gate.now = repo, now
    if item is not None:
        approval_assets = raw_assets
        associations = core._preference(raw_assets, "review.legacy_item_refs", {})
        by_label = _legacy_item_refs(core, associations)
        if by_label is None:
            return gate.hold("association-policy", "hold landing; repair preferences.review.legacy_item_refs in assets.yaml")
        legacy_item = next((associations[owner_item.ref] for owner_item in by_label.values()
                            if owner_item.policy_key == item.policy_key), None)
        if legacy_item and legacy_item["repo"] != repo:
            return gate.hold("association-repo", "hold landing; use the ledger repository in the owner's legacy item association")
        if legacy_item:
            gate.grants["association"] = core._landing_fingerprint(legacy_item)
    path = core._opt_str(a, "ledger") or core.def_ledger(preflight.assets_path)
    options = core._review_options(assets, policy)
    cross_family_pref = core._preference(assets, "review.cross_family_high_risk", False)
    if (not isinstance(cross_family_pref, bool) and options["scoped_cross_family_requirement"] is None
            and "cross_family_high_risk" not in core._map(policy.get("Review-options"))):
        return gate.hold("family-policy", "hold landing; repair preferences.review.cross_family_high_risk in assets.yaml")
    if options["cross_family_high_risk"] and "High risk" in loaded["invalid_fields"]:
        return gate.hold("risk-policy", "hold landing; repair High risk in repo policy")
    try:
        required = options["cross_family_high_risk"] and _landing_high_risk(core, a, preflight.repo_dir, policy)
    except ValueError as exc:
        return gate.hold("risk-evidence", f"hold landing; {exc}")
    return _LandingPolicy(
        parsed=policy, raw_assets=raw_assets, assets=assets, signal=signal, attestation=attestation,
        adapter_attestation=adapter_attestation, ref=ref, now=now, aliases=aliases, repo=repo,
        legacy_item=legacy_item, approval_assets=approval_assets, by_label=by_label if item is not None else None,
        ledger_path=path, options=options, required=required,
    )


def _landing_review_evidence(core, a, preflight: _LandingInputs, policy: _LandingPolicy) -> _LandingReviewEvidence | int:
    gate, prepared, repo_dir = preflight.gate, preflight.prepared, preflight.repo_dir
    repo, ref, options = policy.repo, policy.ref, policy.options
    available = core._review_discovery(a)
    gate.inputs = {
        "operation": core._opt_str(a, "operation"), "risk": a.risk, "required": policy.required,
        "base": core._opt_str(a, "base"), "head": core._opt_str(a, "head"),
        "forge": prepared.state if prepared is not None else None,
        "receipt": prepared.saved if prepared is not None else None,
        "signal": policy.signal, "options": options, "attestation": policy.attestation,
        "available": available, "association": policy.legacy_item,
    }
    if policy.required and (not repo or not core._opt_str(a, "base")):
        hint = core._local_default_branch_hint(repo_dir) if not core._opt_str(a, "base") else None
        gate.hold("missing-range")
        core._action("hold landing; " + (hint or "pass --base and a canonical repo name"))
        return 3
    strict = policy.signal != "none" or core._opt_str(a, "base") is not None
    catalog = None

    def author_for(base, head):
        return core._implementation_receipt(
            policy.ledger_path, repo, ref, policy.aliases, base, head, legacy=preflight.item is None,
        )

    def model_catalog():
        nonlocal catalog
        if catalog is None:
            catalog = core._range_diff_catalog(preflight.catalog_path, preflight.assets_path)
        return catalog

    def rebase_author(old, current, earlier):
        models = model_catalog()
        author, family = core._range_diff_prerequisites(old, current, earlier, repo_dir, models, author_for, options)
        exposed = core._exposed_review_models(models, policy.assets, available)
        if exposed is not None and not (core._review_families(exposed) - {family}):
            raise ValueError("range-diff review needs an available reviewer outside the rebase author's family")
        return author

    rebase_errors = {}
    try:
        rows = core._review_rows(
            policy.ledger_path, repo, ref, aliases=policy.aliases, strict=strict,
            validate=policy.required, legacy=preflight.item is None, defer_range_diff_validation=True,
        ) if repo else []
        if any(core._has_range_diff(row) for row in rows):
            _, rebase_errors = core._checked_range_diffs(rows, repo_dir, model_catalog, author_for, options)
        reviews, head, inherited_findings = core._landing_review(
            a, repo_dir, rows, options, allow_empty=(policy.required or preflight.local_tip is not None) and policy.signal == "none",
            local_tip=preflight.local_tip, local_remote=preflight.local_remote, rebase_errors=rebase_errors,
            repo=repo, ref=ref, rebase_author=rebase_author,
        )
    except (OSError, UnicodeError):
        return gate.hold("review-ledger", "hold landing; restore access to the review ledger")
    except ValueError as exc:
        return gate.hold("review-evidence", f"hold landing; {exc}")
    gate.inputs.update(rows=rows, reviewed_head=head)
    if inherited_findings:
        for line in core._capped([f"review findings: {core._shown(row.get('run_id') or 'unrecorded', 100)} "
                             f"on {row['base']}..{row['head']}" for row in inherited_findings]):
            print(line)
        return gate.hold("review-findings", "hold landing; verify the fixes with a review on each affected range "
                         "or its equivalent patch and record --resolves for the listed findings")
    ready, blocked = [], []
    for n, row in reviews:
        if core._review_outcome(row, n, options) in ("clean", "nonblocking"):
            ready.append(row)
        elif row.get("base"):
            blocked.append(row)
    if blocked:
        for line in core._capped([f"review findings: {core._shown(row.get('run_id') or 'unrecorded', 100)}" for row in blocked]):
            print(line)
        return gate.hold("review-findings", "hold landing; follow review-round for the findings on this range")
    return _LandingReviewEvidence(
        available=available, catalog=catalog, rebase_errors=rebase_errors, rows=rows, head=head, ready=ready,
    )


def _landing_review_approval(
    core, a, preflight: _LandingInputs, policy: _LandingPolicy, evidence: _LandingReviewEvidence,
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
        same_family = None if required and policy.options["scoped_cross_family_requirement"] is True else single_family
        attested = {
            id(row): accepted for row in ready
            if (accepted := _valid_attestation(
                core, a, policy.attestation, signal, policy.parsed, assets, catalog, ap, policy.repo, row,
                evidence.head, item=item, same_family=same_family,
            ))
        }
        if not attested:
            if single_family and same_family is None and any(row.get("author_family") == single_family for row in ready):
                return gate.hold("attestation-family", "hold landing; defer until discovery exposes another family and verify the review attestation")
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
                approvals=approvals, legacy_item=policy.legacy_item, legacy=item is None,
                emit=(lambda *args: None) if preflight.clearing else print,
            )
        except (OSError, UnicodeError):
            return gate.hold("implementation-ledger", "hold landing; restore access to the implementation ledger and catalog")
        except ValueError as exc:
            gate.hold("review-required")
            core._action(f"hold landing; {exc}")
            return 3
    return _LandingReviewApproval(catalog=catalog, attested=attested, qualifying=qualifying, ready=ready)


def _landing_followup_decision(
    core, a, replay, ap, gate, blocking_followups, assets, now, available, catalog,
    approve, exposed, hold_hours, all_fus, fus, hold,
):
    lines, usable_pick, soon_dts, later_picks, all_needs, usable_refs = [], None, [], [], [], []
    cutoff = now + timedelta(hours=hold_hours)
    for fu, stored_ref in fus:
        need, fol = str(fu.get("needs") or "").strip(), fu.get("fail_on_low") is True
        usable = (core.find_usable_in_available(catalog, assets, now, need, available, fail_on_low=fol) if available is not None
                  else core.find_usable_in_assets(catalog, assets, now, need, fail_on_low=fol))
        matched, dt = (True, None) if usable else core._earliest_need_reset(
            catalog, assets, now, need, available=available, fail_on_low=fol)
        if available is not None and not matched:
            continue
        need = core._review_need_label(need, exposed, available)
        all_needs.append(need)
        if usable:
            status = "usable now"
            usable_pick = usable_pick or need
            usable_refs.append(stored_ref)
            blocking_followups.append((fu, None))
        elif dt is not None:
            status = f"renews {dt.isoformat(timespec='seconds')}"
            if dt <= cutoff:
                soon_dts.append(dt)
                blocking_followups.append((fu, dt.isoformat()))
            else:
                later_picks.append((dt, need, stored_ref))
        else:
            status = "renews unknown" if matched else "no matching model offered"
        origin = core._followup_origin(fu)
        done = _done_hint(core, a, all_fus, stored_ref, lead="if complete, clear it with")
        lines.append(f"followup: {fu.get('kind')} {stored_ref.strip()} needs {need} — {status} ({origin}); {done}")
    if hold is not None:
        blocking_followups.extend((entry, None) for entry in hold.blockers)
    if blocking_followups:
        gate.inputs["blocking_followups"] = [(core._gate_followup(fu), reset) for fu, reset in blocking_followups]
    if hold is not None:
        return _resolve_landing_hold(core, a, replay, ap, now, hold, gate, [fu for fu, _ in blocking_followups])
    if not lines:
        return approve()
    counts = {}
    for line in lines:
        counts[line] = counts.get(line, 0) + 1
    details = [f"{line} (×{n})" if n > 1 else line for line, n in counts.items()]
    if usable_pick is not None and not core._FULL and len(details) > 1:
        first = next(line for line in details if " — usable now (" in line)
        details = [f"{first}; {core._more(len(details) - 1)}"]
    if blocking_followups:
        reason = "review-followup-ready" if usable_refs else "review-followup-reset"
        gate.hold(reason, followups=[fu for fu, _ in blocking_followups])
    for line in core._capped(details):
        print(line)
    if usable_pick is not None:
        discovery = core._opt_str(a, "available")
        command = core._orch_command(
            a, "select", "--role", "reviewer", "--ref", a.ref, "--complexity", "<complexity>", "--risk", a.risk,
            "--implementer", "<implementer-model>", "--available", discovery or "<available>",
            preserve=("assets", "catalog"))
        print("run: " + command + ("" if discovery else " # fill <available> with discovered provider:model pairs"))
        core._action(f"hold landing; run the cross-family review, {_done_hint(core, a, all_fus, usable_refs)}")
        return 3
    if soon_dts:
        core._action(f"hold landing until {core._plus_margin(min(soon_dts))}; schedule a wakeup, run the cross-family review, then land; at the wakeup, rerun land-check")
        return 3
    if later_picks:
        dt, need, done_ref = min(later_picks, key=lambda x: x[0])
        return approve(f"land now; schedule a wakeup at {core._plus_margin(dt)} to run the cross-family review (needs {need}), fix forward on its findings, {_done_hint(core, a, all_fus, done_ref, lead='then')}")
    uniq = list(dict.fromkeys(all_needs))
    needs_str = ", ".join(uniq[:3]) + (f" (+{len(uniq) - 3} more)" if len(uniq) > 3 else "")
    return approve(f"land now; the cross-family review stays queued as a post-merge follow-up (needs {needs_str}); the next probe/followups --due shows it as due; run it then and fix forward")


def _landing_high_risk(core, a, root, policy):
    if a.risk == "high":
        return True
    rules = policy.get("High risk", [])
    globs = [rule["value"] for rule in rules if rule["kind"] == "glob"]
    sources = {rule["value"] for rule in rules if rule["kind"] == "source"}
    if not (globs or sources):
        return False
    base = core._review_commit(root, core._opt_str(a, "base"))
    head = core._review_commit(root, core._opt_str(a, "head") or "HEAD")
    if not base or not head:
        raise ValueError("pass the current --base and --head to classify changed paths")
    try:
        rc, changed = core._git(root, "--no-replace-objects", "diff", "--raw", "--no-renames",
                           "--no-ext-diff", "--no-textconv", "--ignore-submodules=none", "-z", base, head, "--")
    except UnicodeDecodeError:
        raise ValueError("review the committed diff with a path that is not valid UTF-8") from None
    if rc:
        raise ValueError("restore access to the committed diff and rerun land-check")
    patterns = [core._glob_re(glob) for glob in globs]
    parts = changed.split("\0")[:-1]
    if len(parts) % 2:
        raise ValueError("restore access to the committed diff and rerun land-check")
    for metadata, path in zip(parts[::2], parts[1::2]):
        if path in sources or any(pattern.fullmatch(path) for pattern in patterns):
            return True
        if "160000" in metadata.removeprefix(":").split()[:2] and _gitlink_is_high_risk(core, path, globs, sources):
            return True
    return False


def _gitlink_is_high_risk(core, path, globs, sources):
    # A gitlink records a whole subtree. Match when the glob can reach the subtree or any ancestor of a match.
    if any(source.startswith(path + "/") for source in sources):
        return True
    for glob in globs:
        if core._glob_re(glob).fullmatch(path + "/"):
            return True
        parts = glob.split("/")
        if any(core._glob_re("/".join(parts[:index]), subtree=False).fullmatch(path)
               for index in range(1, len(parts))):
            return True
        prefix, cross_dirs, _ = glob.partition("**")
        if cross_dirs and core._glob_re(prefix + "**").fullmatch(path + "/"):
            return True
    return False


def _qualifying_review(core, rows, ready, catalog, author, author_family, *, same_family_range=None):
    # Findings can establish coverage. _landing_review checks their resolution before a delta is ready.
    reviewed, selected = set(), None
    ready_ids = {id(row) for row in ready}
    for row in rows:
        delta, pointers = row.get("delta_from"), row.get("evidence")
        examined = row.get("base"), row.get("head")
        family = core._receipt_family(catalog, row)
        same_family = family == author_family
        if (not family or (same_family and (same_family_range is None or row.get("role") != "reviewer"))
                or row.get("relation") not in (None, core._review_relation(author_family, family))
                or row.get("author_family") != author_family
                or row.get("implementer") != author["model"] or row.get("dirty") is not False
                or not isinstance(row.get("run_id"), str) or not core.RUN_ID.fullmatch(row["run_id"])
                or not isinstance(pointers, list) or not all(core._review_pointer(p) for p in pointers)
                or (row.get("report") is not None and not core._review_report(row["report"]))
                or not (pointers or row.get("report")) or not core._review_row_shape(row) or not row.get("base")
                or (delta is not None and (delta == row["head"] or (row["base"], delta) not in reviewed))):
            continue
        if row.get("result") in core.REVIEW_RESULTS:
            reviewed.add(examined)
        if id(row) in ready_ids and (not same_family or (row["base"], row["head"]) == same_family_range):
            selected = row
    return selected


def _landing_receipt(core, a, repo, ref, path, aliases, catalog, assets, options, rows, ready, head, required, signal,
                     available, *, approvals, legacy_item, legacy, emit=print):
    base = core._opt_str(a, "base")
    base = base.lower() if base else base
    author = core._implementation_receipt(path, repo, ref, aliases, base, head, legacy=legacy)
    author_family = core._receipt_family(catalog, author)
    if not author_family or author.get("role") not in ("implementer", "orchestrator"):
        if required:
            raise ValueError(f"record scope --base {base} --ref {ref} --author P:M@E --author-role ROLE at {head}")
        return
    exposed = core._exposed_review_models(catalog, assets, available)
    families = core._review_families(exposed)
    only_author_family = families == {author_family}
    allow_same_family = only_author_family and not (required and options["scoped_cross_family_requirement"] is True)
    qualifying = _qualifying_review(core, rows, ready, catalog, author, author_family,
                                   same_family_range=(base, head) if allow_same_family else None)
    if qualifying:
        relation = core._review_relation(author_family, qualifying["family"])
        label = f"{relation} {author_family} -> {qualifying['family']}" if available is None else relation
        emit(f"review receipt: {label}; "
              f"run {core._shown(qualifying['run_id'], 100)}; author role {author['role']}; head {head}")
        return {"author": author, "review": qualifying}
    if not required and signal == "none":
        if available is None:
            fallback = next((row for row in reversed(ready) if core._receipt_family(catalog, row) == author_family
                             and row.get("implementer") == author["model"]), None)
            if fallback:
                emit(f"review receipt: same-family fallback ({author_family}); run {core._shown(str(fallback.get('run_id')), 100)}; head {head}")
                return {"author": author, "review": fallback}
        return None
    allow_exception = signal == "none" and options["allow_authorized_exception"]
    if allow_exception and isinstance(approvals, list):
        approval_refs = {ref, legacy_item["ref"]} if legacy_item else {ref}
        for row in approvals:
            if (_authorized_review_exception(core, row) and
                    core._alias_repo(row["repo"], aliases) == repo and
                    row["ref"] in approval_refs and (row["base"], row["head"]) == (base, head)):
                emit(f"review receipt: authorized exception {row['approval']}; head {head}")
                return {"author": author, "exception": row}
    if available is not None:
        exception = " or ask the owner to record an authorized exception for this range" if allow_exception else ""
        if allow_same_family:
            raise ValueError(f"request a fresh-context review of {base}..{head} in this harness{exception}")
        if only_author_family or not families:
            raise ValueError(f"defer this land until discovery exposes another family{exception}")
        raise ValueError(f"select --role reviewer with the current offers and record a cross-family review at {head}{exception}")
    raise ValueError(f"select --role reviewer --risk high --implementer {author['model']} --ref {ref} "
                     f"with the current offers; record a review from outside {author_family} at {head}, or rerun on quota recovery")


def _authorized_review_exception(core, row):
    return (isinstance(row, dict) and set(row) == {"repo", "ref", "base", "head", "approval"}
            and all(isinstance(value, str) for value in row.values())
            and core._typed_process_field("Repo-name", row["repo"]) and core._valid_policy_ref(row["ref"])
            and core.COMMIT_SHA.fullmatch(row["base"]) and core.COMMIT_SHA.fullmatch(row["head"])
            and core._review_report(row["approval"]))


def _read_review_attestation(core, a):
    path = core._opt_str(a, "attestation")
    if path:
        try:
            return core._map(core._read_json(os.path.expanduser(path)))
        except (ValueError, OSError):
            pass
    return {}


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
            or not all(review.get(k) and review[k] == evidence.get(k) for k in ("run_id", "provider"))):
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
            or reviewer[0] != review["provider"] or reviewer[1]["id"] != model["id"]
            or implementer[1]["id"] != review.get("implementer")
            or reviewer[1]["family"] == implementer[1]["family"] != same_family):
        return None
    if evidence.get("posted_by") == "reviewer":
        valid = evidence.get("author_run_id") == review["run_id"]
    else:
        author = core._process_choice(policy, "Review-attest", core._preference(assets, "review.attest"), "reviewer")
        valid = (evidence.get("posted_by") == "orchestrator" and author == "orchestrator-with-run-id"
                 and bool(review.get("report")) and evidence.get("report") == review["report"])
    if valid:
        return {"signal": evidence, "reviewer": reviewer_attempt, "implementer": implementer_attempt}
    return None


def _review_signal(value):
    if not isinstance(value, str):
        return None
    kind, _, name = value.partition(":")
    return value if value == "none" or (kind in ("status", "label") and name and name.isprintable() and name == name.strip()) else None
