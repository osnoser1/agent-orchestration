"""Review and follow-up decisions for land-check."""

from __future__ import annotations

import argparse
import os
from datetime import datetime
from typing import Any, NamedTuple, Optional, TYPE_CHECKING

if TYPE_CHECKING:
    from orch_core import ForgeItem, LandingPreflight
    from orch_gate_state import _Gate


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
    target_tip: Optional[str]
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
    fixed_repo: bool
    names: set[str]
    trusted_names: set[str]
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
    chain: dict


class _LandingReviewApproval(NamedTuple):
    catalog: Optional[dict]
    attested: dict[int, dict]
    qualifying: Optional[dict]
    ready: list[dict]


def land_check_cmd(core, a):
    if core._opt_bool(a, "plan"):
        return core._sibling_module("orch_review_plan").land_plan_cmd(
            core, a, _landing_inputs, _landing_policy, _review_evidence_with_cap, _landing_review_approval,
        )
    preflight = _landing_inputs(core, a)
    if isinstance(preflight, int):
        return preflight
    policy = _landing_policy(core, a, preflight)
    if isinstance(policy, int):
        return policy
    if (preflight.prepared is not None and a.adapter == "github" and not a.forge_state
            and core._preference(policy.assets, "landing.github_check_evidence", False) is True):
        core._landing_preflight._report_github_landing_ci(core, preflight.replay, preflight.prepared)
    evidence, cap_recovery, cap_final = _review_evidence_with_cap(core, a, preflight, policy)
    if isinstance(evidence, int):
        return evidence
    approval = _landing_review_approval(core, a, preflight, policy, evidence, cap_recovery)
    if isinstance(approval, int):
        return approval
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
            "merge_queue": policy.parsed.get("Merge-queue"), "merged_result_check": policy.parsed.get("Merged-result check"),
            "merged_result_env": policy.parsed.get("Merged-result env", []),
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
        if evidence.chain:
            receipt_evidence["merge_chain"] = evidence.chain
        return core._finish_landing(
            a, prepared, policy.repo, inputs, receipt_evidence, action, policy.adapter_attestation, gate,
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
    if tip is None:
        item = core.ForgeItem.parse(a.ref)
        _, names = core._git(preflight.repo_dir, "remote")
        remote = next(core._checkout_forge_remotes(preflight.repo_dir, item.repo, names), None) if item else (
            "origin" if "origin" in names.splitlines() else None)
        cd = core.shlex.join(("cd", preflight.repo_dir))
        retry = core._land_check_command(preflight.replay, "--repo", preflight.repo_dir, omit=("repo",))
        if remote:
            quoted = core.shlex.quote(remote)
            command = f"{cd} && git fetch {quoted} && git remote set-head {quoted} --auto"
            print("hold landing; determine the target tip by fetching the default branch")
        else:
            print("hold landing; determine the target tip: add a matching remote or use a forge adapter")
            if not item:
                return gate.hold("target-tip-unknown", f"add an origin remote for the target repository and fetch its default branch, then {retry}")
            name = "forge"
            while name in names.splitlines():
                name += "-upstream"
            quoted = core.shlex.quote(name)
            url = core.shlex.quote("https://" + item.repo + ".git")
            command = f"{cd} && git remote add {quoted} {url} && git fetch {quoted} && git remote set-head {quoted} --auto"
        action = f"({command}) && {retry}"
        if len("action: " + action) > 350:
            print(f"setup: ({command})")
            print(f"retry: {retry}")
            action = "run the setup command above, then the retry command above"
        return gate.hold("target-tip-unknown", action)
    if preflight.local_remote and core._git(preflight.repo_dir, "remote", "get-url", "--", preflight.local_remote)[0] == 0:
        remote = core.shlex.quote(preflight.local_remote)
        print(f"advisory: run git fetch {remote} immediately before land-check to verify the current target")
    stale = tip != head and core._git(
        preflight.repo_dir, "--no-replace-objects", "merge-base", "--is-ancestor", tip, head,
    )[0] != 0
    landing_policy = policy.parsed
    if stale and core._opt_str(preflight.replay, "base") is not None:
        loaded = core._load_repo_policy(preflight.repo_dir, check_fs=False, decode_errors="strict", base_tip=tip)
        landing_policy = loaded["parsed"] if not loaded["errors"] else {}
    queue_checks_result = (landing_policy.get("Merge-queue") == "on"
                           and a.adapter != "github" and a.operation != "merge")
    if (stale and not queue_checks_result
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


def _landing_inputs(core, a, *, gate_factory=None) -> _LandingInputs | int:
    core._begin(a)
    replay = argparse.Namespace(**vars(a))
    clearing = core._opt_str(a, "clear_followup") is not None
    ap = core._opt_str(a, "assets") or core.def_assets()
    cpath = core._opt_str(a, "catalog") or core.DEF_CATALOG
    repo_dir = os.path.expanduser(core._opt_str(a, "repo") or core._default_repo_dir())
    gate_id = f"land-check-{a.operation}" if core._opt_str(a, "operation") else "land-check"
    gate = (gate_factory or core._Gate)(a, gate_id, core._opt_str(a, "target") or a.ref, root=repo_dir)
    if core._opt_str(a, "entry") is not None and not clearing:
        return gate.hold("followup-arguments", "hold landing; use --entry with --clear-followup")
    if clearing and core._opt_str(a, "operation"):
        return gate.hold("followup-arguments", "hold landing; clear a stale follow-up during preflight before consuming a receipt")
    blocking_followups = []
    if not os.path.isdir(repo_dir):
        return gate.hold("checkout-unreadable", "hold landing; pass a readable checkout with --repo-dir")
    repo_dir = core._default_repo_dir(repo_dir)
    prepared = None
    receipt_mode = core._uses_landing_forge(a)
    local_tip = local_remote = explicit_tip = None
    try:
        if receipt_mode:
            prepared = core._prepare_landing(a, repo_dir)
            core._landing_preflight._report_landing_forge_ci(core, prepared.state, gate.path)
        elif core._opt_str(a, "base") is None:
            local_tip, local_remote = core._local_landing_range(a, repo_dir)
        else:
            explicit_tip, local_remote = core._landing_preflight._local_landing_range(core, a, repo_dir, optional=True)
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
        local_tip=local_tip, target_tip=base_tip or explicit_tip, local_remote=local_remote, item=item, loaded=loaded,
    )


def _landing_repo_identity(core, preflight: _LandingInputs):
    if core._opt_str(preflight.replay, "base") is not None:
        name = preflight.loaded["parsed"].get("Repo-name")
        return name, "checkout Repo-name"
    name = preflight.loaded["parsed"].get("Repo-name")
    if name and (preflight.item is not None or preflight.local_tip is not None):
        return name, "base-tip Repo-name"
    if preflight.item is not None:
        return preflight.item.repo.rsplit("/", 1)[-1], "forge repository name"
    if preflight.local_tip is not None:
        try:
            name = core._project_options(preflight.repo_dir).get("Repo-name")
        except core._policy_module.PolicyReadError:
            name = None  # Identity falls back like a policy without Repo-name; the landing gates still decide.
    return name, "checkout Repo-name"


def _landing_policy(core, a, preflight: _LandingInputs) -> _LandingPolicy | int:
    gate, item, loaded = preflight.gate, preflight.item, preflight.loaded
    policy = loaded["parsed"]
    raw_assets = core._read_assets(preflight.assets_path)
    assets = core._asset_view(raw_assets)
    gate.assets, gate.root = assets, preflight.repo_dir
    if preflight.receipt_mode and core._has_scoped_legacy_item_refs(raw_assets):
        return gate.hold("association-scope", f"hold landing; {core._LEGACY_REFS_BASE_ONLY}")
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
            attested_state = core._landing_forge_call(a, "read", attestation=adapter_attestation)
            if not core._landing_preflight._same_forge_range(attested_state, preflight.prepared.state):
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
    name, _ = _landing_repo_identity(core, preflight)
    if requested_repo and not name:
        rc, inside = core._git(preflight.repo_dir, "rev-parse", "--is-inside-work-tree")
        if rc != 0 or inside.strip() != "true":
            return gate.hold("checkout-unreadable", "hold landing; pass a git checkout with --repo-dir")
        name = core._log_repo(None, aliases, preflight.repo_dir)
    expected_repo = core._alias_repo(name, aliases)
    base_tip = preflight.prepared.state["base"] if preflight.prepared is not None else preflight.local_tip
    names = core._repo_identity.checkout_identity(core, preflight.repo_dir, base_tip=base_tip, aliases=aliases,
                                                   include_inferred=True)
    names.update([expected_repo] if expected_repo else [])
    path = core._opt_str(a, "ledger") or core.def_ledger(preflight.assets_path)
    try:
        core._repo_identity.ref_rows(core, path, ref, names, preflight.repo_dir,
                                    None, strict=signal != "none" or core._opt_str(a, "base") is not None)
    except (OSError, UnicodeError, ValueError):
        return gate.hold("review-ledger", "hold landing; restore access to the review ledger")
    names.update(core._alias_repo(value, aliases) for value in tuple(names))
    trusted_names = set(names)
    names.update(names.inferred)
    if requested_repo and expected_repo and requested_repo != expected_repo:
        gate.repo, gate.now = expected_repo, now
        return gate.hold("repo-identity", f"ask the owner to decide whether to map {explicit.strip()} to {expected_repo} "
                         "in preferences.ledger.repo_aliases")
    repo = (requested_repo or expected_repo or core._alias_repo(policy.get("Repo-name"), aliases)
            or core._log_repo(None, aliases, preflight.repo_dir))
    names.update([repo] if repo else [])
    trusted_names.update([repo] if repo else [])
    legacy_item = None
    approval_assets = assets
    gate.repo, gate.now = repo, now
    if item is not None:
        approval_assets = raw_assets
        associations = core._preference(raw_assets, "review.legacy_item_refs", {})
        by_label = core._legacy_item_refs(associations)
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
        fixed_repo=expected_repo is not None, names=names, trusted_names=trusted_names, legacy_item=legacy_item,
        approval_assets=approval_assets, by_label=by_label if item is not None else None,
        ledger_path=path, options=options, required=required,
    )


def _review_evidence_with_cap(core, a, preflight, policy):
    protocol = core._sibling_module("orch_protocol_advisories")

    targets = {(policy.repo, core._ledger_ref_key(policy.ref))} if policy.repo else set()
    entries = list(protocol.review_entries(core._ledger.backend(policy.ledger_path).iter_entries()))
    advisories = protocol.review_actions(core, a, entries, targets, policy.assets, policy.options, policy.ledger_path)
    for advisory in core._capped("advisory: " + message for _, state, kind, message in advisories
                                 if (kind, state) != ("review-cap", "land")):
        print(advisory)
    cap = core._sibling_module("orch_review_cap")
    stopped, recovery, final = cap.landing_recovery(core, a, preflight, policy, entries)
    return (stopped or _landing_review_evidence(core, a, preflight, policy, recovery)), recovery, final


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
        hint = core._local_default_branch_hint(repo_dir) if not core._opt_str(a, "base") else None
        gate.hold("missing-range")
        core._action("hold landing; " + (hint or "pass --base and a canonical repo name"))
        return 3
    strict = policy.signal != "none" or core._opt_str(a, "base") is not None
    catalog = None

    author_receipts = None

    def author_for(base, head):
        nonlocal author_receipts
        if author_receipts is None:
            author_receipts = core._sibling_module("orch_scope")._implementation_receipts(
                core, policy.ledger_path, repo, ref, policy.aliases, legacy=preflight.item is None,
            )
        return author_receipts(base, head)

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
        only_author_family = core._review_families(exposed) == {family}
        explicit = core._map(policy.parsed.get("Review-options")).get("cross_family_high_risk") is True
        full_review_allowed = not (policy.required and (options["scoped_cross_family_requirement"] is True
                                                       or (explicit and not only_author_family)))
        return full_review_allowed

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
        def read_rows(names, *, hold_only=False):
            return core._review_rows(
                policy.ledger_path, repo, ref, aliases=policy.aliases, strict=strict,
                validate=policy.required, legacy=preflight.item is None, defer_range_diff_validation=True,
                names=names, row_filter=(lambda row: not hold_only
                    or core._repo_identity.matches_row(core, row, policy.trusted_names, policy.aliases)
                    or core._review_outcome(row, options["max_rounds"], options) not in ("clean", "nonblocking")),
            )

        trusted_rows = read_rows(policy.trusted_names)
        all_rows = read_rows(policy.names, hold_only=True)
        implementer_runs, range_author_runs = set(), set()
        if all_rows:
            implementer_runs = core._review_author_runs(policy.ledger_path, ref, policy.names, policy.aliases, strict=strict)
            range_author_runs = implementer_runs | core._review_author_runs(
                policy.ledger_path, ref, policy.names, policy.aliases, strict=strict, roles=("orchestrator",),
            )
        # Inferred-only rows may add holds; approval state comes from the trusted pass, evaluated last.
        for rows in (all_rows, trusted_rows) if policy.names != policy.trusted_names else (all_rows,):
            classified = core._review_resolution_rows(rows, options, implementer_runs)
            rebase_errors = {}
            if any(core._has_range_diff(row) for row in rows):
                _, rebase_errors = core._checked_range_diffs(classified, repo_dir, model_catalog, author_for, options,
                                                            allow_same_family=allow_same_family,
                                                            implementer_runs=range_author_runs,
                                                            retry_for_row=retry_for_row, command_args=a)
            reviews, head, inherited_findings = core._landing_review(
                a, repo_dir, classified, options, allow_empty=(policy.required or preflight.local_tip is not None) and policy.signal == "none",
                local_tip=preflight.local_tip, local_remote=preflight.local_remote, rebase_errors=rebase_errors,
                repo=repo, fixed_repo=policy.fixed_repo, ref=ref, rebase_author=rebase_author, chain=chain,
                qualify_fix=core._review_deltas._contained_fix_qualifier(
                    core, model_catalog, author_for, allow_same_family, range_author_runs,
                ),
            )
            accepted, blocked = core._review_ranges._review_decisions(core, reviews, options)
            ready = core._review_ranges.ready_reviews(rows, accepted)
            if inherited_findings or blocked:
                return _hold_review_findings(core, a, repo_dir, repo, ref, gate, blocked, inherited_findings, cap_recovery)
    except (OSError, UnicodeError):
        return gate.hold("review-ledger", "hold landing; restore access to the review ledger")
    except ValueError as exc:
        if not cap_recovery and (core._opt_bool(a, "plan") or core._preference(policy.assets, "review.chain_plan") == "advisory"):
            core._sibling_module("orch_review_plan").review_advisory(core, gate, preflight.replay, exc)
        return gate.hold("review-evidence", f"hold landing; {cap_recovery or exc}")
    gate.inputs.update(rows=rows, reviewed_head=head)
    return _LandingReviewEvidence(
        available=available, catalog=catalog, rebase_errors=rebase_errors, rows=rows, head=head, ready=ready, chain=chain,
    )


def _hold_review_findings(core, a, repo_dir, repo, ref, gate, blocked, inherited, cap_recovery=None):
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
    if blocked:
        action = fallback + "; fix the findings and re-review the delta"
        commands = _finding_review_commands(core, a, repo_dir, repo, ref, blocked, fix=True)
        if commands:
            action += "; record with " + "; then ".join(commands)
    else:
        commands = _finding_review_commands(core, a, repo_dir, repo, ref, inherited)
        action = ("hold landing; verify the listed fixes and record each review with " + "; then ".join(commands)
                  if commands else fallback)
    if commands and (core._opt_bool(a, "plan") or core._preference(gate.assets, "review.chain_plan") == "advisory"):
        planner = core._sibling_module("orch_review_plan")
        planner.review_advisory(core, gate, a, planner.Advice(action, *commands))
    return gate.hold("review-findings", action)


def _finding_review_commands(core, a, repo_dir, repo, ref, rows, *, fix=False):
    affected = {}
    for row in rows:
        if row.get("base") and row.get("run_id"):
            affected.setdefault((row["base"], row["head"]), set()).add(row["run_id"])
    return [
        core._review_fix_command(a, repo_dir, repo, ref, base, None if fix else head,
                                 delta=head if fix else None, resolves=sorted(runs))
        for (base, head), runs in affected.items()
    ]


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
            gate.hold("review-required")
            core._action(f"hold landing; {cap_recovery or exc}")
            return 3
    return _LandingReviewApproval(catalog=catalog, attested=attested, qualifying=qualifying, ready=ready)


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


def _qualifying_review(core, rows, ready, catalog, author, author_family, *, same_family_range=None, verified_transitions=False):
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
        if (not family or (same_family and (same_family_range is None or row.get("role") != "reviewer"))
                or row.get("relation") not in (None, core._review_relation(author_family, family))
                or row.get("author_family") != author_family
                or row.get("implementer") != author["model"] or row.get("dirty") is not False
                or not isinstance(row.get("run_id"), str) or not core.RUN_ID.fullmatch(row["run_id"])
                or not isinstance(pointers, list) or not all(core._review_pointer(p) for p in pointers)
                or (row.get("report") is not None and not core._review_report(row["report"]))
                or not (pointers or row.get("report")) or not core._review_row_shape(row) or not row.get("base")
                or (delta is not None and not (verified_transitions and row.get("scope") == "range-diff")
                    and (delta == row["head"] or (row["base"], delta) not in reviewed))):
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
    author = core._implementation_receipt(path, repo, ref, aliases, *reviewed, legacy=legacy)
    author_family = core._receipt_family(catalog, author)
    if not author_family or author.get("role") not in ("implementer", "orchestrator"):
        if required:
            raise ValueError(f"record scope --base {reviewed[0]} --ref {ref} "
                             f"--author P:M@E --author-role ROLE at {reviewed[1]}")
        return
    exposed = core._exposed_review_models(catalog, assets, available)
    families = core._review_families(exposed)
    only_author_family = families == {author_family}
    allow_same_family = not (required and (options["scoped_cross_family_requirement"] is True
                                          or (explicit_cross_family and not only_author_family)))
    qualifying = _qualifying_review(core, rows, ready, catalog, author, author_family,
                                   same_family_range=reviewed if allow_same_family else None, verified_transitions=True)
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
