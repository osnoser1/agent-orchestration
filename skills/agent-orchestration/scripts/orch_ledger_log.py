"""Event writing for the log command."""

import os
import re
import uuid
from contextlib import nullcontext
from difflib import get_close_matches


FRICTION_ALIASES = {"instructions": "agents-md"}


def _log_attempt_inputs(core, a, event, outcome, root, ap, ledger_path):
    raw_tier = core._opt_str(a, "service_tier")
    if raw_tier is not None and raw_tier not in core.SERVICE_TIERS:
        core._action("rerun log with --service-tier default|fast|ultrafast")
        return None
    if outcome is not None and outcome not in core.VALID_OUTCOMES:
        print(f"error: invalid outcome: {outcome}")
        core._action("rerun log with --outcome " + "|".join(core.VALID_OUTCOMES))
        return None
    raw_surface = core._opt_str(a, "surface")
    surface_rule = core._opt_str(a, "surface_rule")
    if surface_rule:
        decided_surface = core._rule_surface(surface_rule)
        if event != "select" or (raw_surface and raw_surface != decided_surface):
            core._action("use --surface-rule with a matching --surface on log --event select")
            return None
        raw_surface = decided_surface
    if raw_surface is not None and raw_surface not in core.VALID_SURFACES:
        print(f"error: invalid surface: {raw_surface}")
        core._action("rerun log with a valid --surface subagent|conversation")
        return None

    fclass = core._opt_str(a, "failure_class")
    if fclass and fclass not in core.VALID_FAILURE_CLASSES:
        print(f"error: invalid failure class: {fclass}")
        core._action("rerun log with --failure-class " + "|".join(core.VALID_FAILURE_CLASSES))
        return None
    specified_role = core._opt_str(a, "role")
    role = specified_role or "implementer"
    if role not in core.VALID_ROLES:
        print(f"error: invalid role: {role}")
        core._action("rerun log with --role " + "|".join(core.VALID_ROLES))
        return None
    handback = core._opt_bool(a, "handback")
    if handback and (event != "complete" or role != "orchestrator" or not outcome or not core._opt_str(a, "ref")):
        core._action("use --handback with --role orchestrator, --ref and --outcome")
        return None
    rubric_raw = core._opt_str(a, "rubric")
    rubric = None
    if rubric_raw is not None:
        rubric = core._parse_rubric(rubric_raw)
        if rubric is None:
            print(f"error: invalid rubric: {rubric_raw}")
            core._action("rerun log with --rubric size=N,uncertainty=N,deps=N,consequences=N,verification=N,coordination=N (N in 0..2)")
            return None

    ref = core._opt_str(a, "ref")
    try:
        clean_ref = core._review_checkout_ref(root, ref) if ref else None
    except ValueError as exc:
        core._action(str(exc))
        return None
    assets = core._assets_at(ap)
    aliases = _repo_aliases(core, assets)
    repo = _log_repo(core, a, aliases, root)
    if repo is None:
        print("error: cannot derive a repository name from this worktree")
        core._action("set Repo-name in repo policy or pass --repo <canonical name>, then rerun log")
        return None
    attempt = core._ledger_attempt(ledger_path, repo, clean_ref, role, aliases) if clean_ref else {}
    if event == "complete" and clean_ref and ref.strip() != clean_ref and core._opt_str(a, "repo"):
        exact = core._ledger_attempt(ledger_path, repo, ref.strip(), role, aliases)
        if exact.get("select"):
            clean_ref, attempt = ref.strip(), exact
    if event == "complete" and clean_ref and not attempt.get("select"):
        legacy = core._clean_ref(clean_ref)
        if legacy != clean_ref:
            prior = core._ledger_attempt(ledger_path, repo, legacy, role, aliases)
            if prior.get("select") and core._map(prior.get("complete")).get("outcome", "incomplete") in core.HANDBACK_OUTCOMES:
                # Keep the key of the original attempt. This completion cannot confer forge identity.
                clean_ref, attempt = legacy, prior
    prior_select, prior_complete = attempt.get("select"), attempt.get("complete")
    if outcome in core.HANDBACK_OUTCOMES and a.handback_selection and a.handback_selection.get("provider"):
        prior_select = a.handback_selection
    return (raw_tier, raw_surface, surface_rule, fclass, specified_role, role, handback, rubric,
            clean_ref, assets, repo, prior_select, prior_complete)


def _log_attempt_entry(core, a, event, outcome, now, repo, clean_ref, role, specified_role, prior_select, raw_surface, surface_rule, rubric, handback, fclass):
    managed_phase = role == "orchestrator" and re.fullmatch(r"orch-[0-9a-f]{24}", clean_ref or "")
    core_fields = ("complexity", "risk", "provider", "model", "effort")
    inherited = []
    if event == "select":
        missing = [f"--{k}" for k in core_fields if core._opt_str(a, k) is None]
        if missing:
            print(f"error: select requires {', '.join(missing)}")
            core._action(f"rerun log with {', '.join(missing)}")
            return None
        vals = {k: core._opt_str(a, k) for k in core_fields}
        surface = raw_surface or ("conversation" if managed_phase else "subagent")
    else:
        vals = {}
        for k in core_fields:
            v = core._opt_str(a, k)
            if v is not None:
                vals[k] = v
            elif prior_select and prior_select.get(k):
                vals[k] = prior_select[k]
                inherited.append(k)
        if not clean_ref and len(vals) < len(core_fields):
            core._action("pass --ref <item> or all selection flags for an unreferenced complete")
            return None
        if raw_surface is not None:
            surface = raw_surface
        elif prior_select and prior_select.get("surface") in core.VALID_SURFACES:
            surface = prior_select["surface"]
            inherited.append("surface")
        else:
            surface = "subagent"
        if rubric is None and prior_select and isinstance(prior_select.get("rubric"), dict):
            rubric = prior_select["rubric"]
            inherited.append("rubric")

    entry = {
        "ts": now.isoformat(timespec="seconds"),
        "event": event,
        "repo": repo,
        "surface": surface,
        **vals,
        "ui": bool(a.ui),
        "reviewer": core._opt_str(a, "reviewer"),
        "outcome": outcome,
        "findings": core._opt_int(a, "findings"),
    }
    if handback:
        entry["handback"] = True
    if surface_rule:
        entry["surface_rule"] = surface_rule
    if core._opt_bool(a, "provisional"):
        entry["provisional"] = True
    if core._opt_int(a, "unflagged") is not None:  # orchestrator: findings exposing a gap in its brief or plan (references/escalation.md)
        entry["unflagged"] = core._opt_int(a, "unflagged")
    if clean_ref:
        entry["ref"] = clean_ref
    if fclass:
        entry["failure_class"] = fclass
    if event == "complete" and prior_select and prior_select.get("ref"):
        entry["ref_identity"] = core._refs.inherited_ref(core, prior_select)
    if event == "complete" and not prior_select:
        entry["select_missing"] = True
        role = specified_role or "unknown"
    entry["role"] = role
    if rubric is not None:
        entry["rubric"] = rubric
    return entry, role, managed_phase, inherited, vals


def _log_attempt_rungs(core, a, entry, role, event, outcome, prior_select, raw_tier, ap, assets, now, fclass, clean_ref, vals, *, catalog=None):
    if event == "select":
        core._sibling_module("orch_instance_limits").canonicalize_receipt(core, assets, entry)
    requested = core._opt_str(a, "requested")
    effective = core._opt_str(a, "effective")
    cat = catalog
    prior_tier = core._map(prior_select).get("service_tier", "default") if event == "complete" else "default"
    service_tier = raw_tier or prior_tier
    if cat is None and (requested is not None or effective is not None or service_tier == "fast"):
        cat_path = core._opt_str(a, "catalog") or core.DEF_CATALOG
        cat = core.load_catalog_with_local(cat_path, ap) if os.path.exists(cat_path) else {"models": []}
    if requested is not None:
        canon_req = core._canon_pme(requested, cat)
        if not canon_req:
            print(f"error: invalid --requested: {requested} (expected provider:model@effort or provider/model @ effort)")
            core._action("rerun log with --requested provider:model@effort")
            return 1
        entry["requested"] = canon_req
    if effective is not None:
        canon_eff = core._canon_pme(effective, cat, allow_unknown=role == "orchestrator")
        if not canon_eff:
            print(f"error: invalid --effective: {effective} (expected provider:model@effort or provider/model @ effort)")
            core._action("rerun log with --effective provider:model@effort")
            return 1
        entry["effective"] = canon_eff
    elif event == "complete" and (role == "orchestrator" or outcome in core.HANDBACK_OUTCOMES) and core._map(prior_select).get("effective"):
        entry["effective"] = prior_select["effective"]
    run_id = core._opt_str(a, "run_id")
    if outcome in core.HANDBACK_OUTCOMES:
        entry["run_id"] = run_id
    elif event == "select" and run_id and role == "implementer" and core._runs.key(run_id):
        entry["run_id"] = run_id
    elif run_id is not None:
        if not core._runs.key(run_id):
            print(f"error: invalid --run-id {run_id!r}; expected {core._runs.EXPECTED}")
        core._action("use a valid --run-id on an implementer select or a handback")
        return 1
    if raw_tier is None and event == "complete" and "quota_multiplier" in core._map(prior_select):
        multiplier = prior_select["quota_multiplier"]
    elif service_tier == "ultrafast":
        multiplier = None
    elif service_tier == "fast":
        actual_provider = entry.get("effective", "").partition(":")[0] or vals.get("provider")
        multiplier = core._fast_multiplier(cat, assets, actual_provider, now)
    else:
        multiplier = 1
    entry.update(service_tier=service_tier, quota_multiplier=multiplier)


def _anchor_implementer(core, entry, role, root):
    if role == "implementer" and (head := core._sibling_module("orch_review_rounds")._review_commit(core, root, "HEAD")):
        entry["checkout_head"] = head
        if entry.get("event") == "complete" and (anchor := core._repo_identity.repository_anchor(core, root)):
            entry["repository_anchor"] = anchor


def _handback_log_args(core, a, event, root, ap, ledger_path, *, catalog=None):
    handback_module = core._sibling_module("orch_handback")
    assets = core._assets_at(ap)
    aliases = _repo_aliases(core, assets)
    repo = _log_repo(core, a, aliases, root)
    now = core.get_now(core._opt_str(a, "now"))
    _, hours = core._sibling_module("orch_ranking").early_handback_settings(core, assets)
    ref, run, effective, receipt = handback_module.resolve(
        core, a, ledger_path, repo, aliases, root, now=now, hours=hours, catalog=catalog)
    handback_module.report_invalid_values(core, a)
    invalid = [flag for flag, value in (
        ("--event", event if event != "complete" else None),
        ("--role", core._opt_str(a, "role") if core._opt_str(a, "role") != "implementer" else None),
        ("--handback", core._opt_bool(a, "handback")),
        ("--failure-class", core._opt_str(a, "failure_class")),
        ("--ref", core._opt_str(a, "ref") if not ref else None),
        ("--run-id", core._opt_str(a, "run_id") is not None and not run),
        ("--effective", core._opt_str(a, "effective") is not None and not effective),
    ) if value]
    missing_identity = [flag for flag in ("ref", "run_id") if not core._opt_str(a, flag)]
    if invalid or missing_identity or not (repo and ref and run and effective):
        missing = [flag for flag, value in (("--repo", repo), ("--ref", ref), ("--run-id", run),
                                             ("--effective", effective)) if (not value or flag[2:].replace("-", "_") in missing_identity) and flag not in invalid]
        print("error: implementer handback receipt needs corrections to " + ", ".join(invalid + missing))
        core._action(handback_module.log_command(core, a, repo, ref, run, effective, a.outcome))
        return None
    selected = receipt if core._runs.same(receipt.get("worker_run", receipt.get("run_id")), run) else None
    return core.argparse.Namespace(**(vars(a) | {"repo": repo, "ref": ref, "run_id": run, "effective": effective,
                                            "role": "implementer", "handback_selection": selected}))


def _write_attempt(core, a, ledger_path, entry, dedup_keys, messages, *, handback_report):
    event, outcome, repo, role = (entry[key] for key in ("event", "outcome", "repo", "role"))
    clean_ref = entry.get("ref")
    stage = core._opt_str(a, "failure_stage")
    companion = None
    if stage:
        friction = core._sibling_module("orch_friction_signal")
        companion = friction.signal(core, "log", ("failure", stage, entry.get("failure_class")),
                                    entry["ts"], repo=repo, ref=clean_ref, run_id=entry.get("run_id"))
        entry["friction_signature"] = companion["signature"]
    try:
        if outcome in core.HANDBACK_OUTCOMES:
            appended = core._append_ledger(ledger_path, entry, (*dedup_keys, "run_id"), latest_field="outcome")
        elif companion:
            appended = core._append_ledger(ledger_path, entry, dedup_keys, companion=companion)
        else:
            appended = core._append_ledger(ledger_path, entry, dedup_keys)
    except (OSError, UnicodeError):
        if outcome not in core.HANDBACK_OUTCOMES:
            raise
        handback_module = core._sibling_module("orch_handback")
        command = handback_module.log_command(core, a, repo, clean_ref, entry["run_id"], entry["effective"], outcome)
        core._action(f"restore ledger access at {ledger_path!r} and rerun {command}")
        return 1
    if not appended:
        if outcome in core.HANDBACK_OUTCOMES:
            if handback_report:
                print(f"advisory: handback {entry['run_id']} is already logged for {clean_ref}")
            else:
                core._action("this handback is already logged; use a new --run-id for a different turn before rerunning escalate")
        else:
            print(f"ok: {event} already logged for {clean_ref} ({role})")
        return 0
    for line in messages:
        print(line)
    print(f"logged {event} ({repo}) -> {ledger_path}")
    return 0


def _log_event_error(core, a, event):
    if core._opt_str(a, "failure_stage") and (event != "complete" or a.outcome != "failed"):
        return "use --failure-stage with log --outcome failed"
    if event != "revert" and any(core._opt_str(a, k) is not None for k in ("pr_head", "revert_sha")):
        return "use --pr-head and --revert-sha with log --event revert"
    if event != "friction" and (core._opt_str(a, "issue") is not None or core._opt_bool(a, "unlinked")):
        return "use --issue or --unlinked with log --event friction"
    if event != "friction" and core._opt_str(a, "component") is not None:
        return "use --component with log --event friction"
    retro_start = core._opt_str(a, "phase") == "start"
    claim = core._opt_str(a, "claim")
    deferred = core._opt_str(a, "defer_rows")
    if (((retro_start or claim or deferred) and event != "retro") or (retro_start and claim)
            or (core._opt_bool(a, "if_due") and not retro_start) or (deferred and not claim)):
        return "use --phase start [--if-due] or --claim ID with log --event retro"
    if core._opt_list(a, "closed_issue") and not (retro_start and core._opt_bool(a, "if_due")):
        return "use --closed-issue with log --event retro --phase start --if-due"


def log_cmd(core, a, *, handback_report=False, catalog=None):
    core._begin(a)
    now = core.get_now(core._opt_str(a, "now"))
    ap = core._opt_str(a, "assets") or core.def_assets()
    ledger_path = core._opt_str(a, "ledger") or core.def_ledger(ap)

    outcome = core._opt_str(a, "outcome")
    event = core._opt_str(a, "event") or ("complete" if outcome else "select")
    if event not in core.LOG_EVENTS:
        print(f"error: invalid event: {event}")
        core._action(f"rerun log with a valid --event {'|'.join(core.LOG_EVENTS)}")
        return 1
    if error := _log_event_error(core, a, event):
        core._action(error)
        return 1
    repo_dir = core._opt_str(a, "repo_dir")
    missing_checkout = repo_dir is not None and not os.path.isdir(os.path.expanduser(repo_dir))
    if missing_checkout and event != "friction":
        core._action("pass an existing checkout with --repo-dir")
        return 1
    root = None if missing_checkout else core._default_repo_dir(repo_dir)
    if event in ("friction", "retro", "revert"):
        return _log_non_attempt(core, a, event, now, ledger_path, root)
    if outcome in core.HANDBACK_OUTCOMES:
        a = _handback_log_args(core, a, event, root, ap, ledger_path, catalog=catalog)
        if a is None:
            return 1
    inputs = _log_attempt_inputs(core, a, event, outcome, root, ap, ledger_path)
    if inputs is None:
        return 1
    (raw_tier, raw_surface, surface_rule, fclass, specified_role, role, handback, rubric,
     clean_ref, assets, repo, prior_select, prior_complete) = inputs

    attempt = _log_attempt_entry(core, a, event, outcome, now, repo, clean_ref, role, specified_role,
                                 prior_select, raw_surface, surface_rule, rubric, handback, fclass)
    if attempt is None:
        return 1
    entry, role, managed_phase, inherited, vals = attempt
    _anchor_implementer(core, entry, role, root)
    if _log_attempt_rungs(core, a, entry, role, event, outcome, prior_select, raw_tier,
                          ap, assets, now, fclass, clean_ref, vals, catalog=catalog):
        return 1
    warnings, notes = [], []
    if outcome in ("quota", "failed", "stall") and not fclass:
        if outcome == "quota":
            entry["failure_class"] = "quota"
            notes.append("note: inferred --failure-class quota from --outcome quota")
        else:
            warnings.append(f'warning: --outcome {outcome} logged without --failure-class; rerun orch.py failure "<error>" --ref {clean_ref or "<ref>"} --role {role if role in core.VALID_ROLES else "<role>"} --repo <item checkout> for the flags')
    if entry.get("select_missing") and clean_ref:
        warnings.append(f"warning: complete for {clean_ref} ({role}) has no earlier select; run ledger-check")
    if event == "complete" and clean_ref and prior_complete and prior_complete.get("outcome") not in core.HANDBACK_OUTCOMES:
        warnings.append(f"warning: {clean_ref} ({role}) already has a complete for this attempt (outcome {prior_complete.get('outcome')}); "
                        "history keeps the latest — log one complete per attempt, after the review gate")
    if ("requested" in entry and "effective" in entry and entry["effective"] != entry["requested"]
            and (not entry["effective"].endswith("@unknown")
                 or entry["effective"].rpartition("@")[0] != entry["requested"].rpartition("@")[0])):
        entry["mismatch"] = True
        warnings.append(f"warning: effective {entry['effective']} differs from requested {entry['requested']}; check the thread settings")
    if inherited and core._FULL:
        notes.append(f"note: inherited {', '.join(inherited)} from the select of {clean_ref} ({role})")

    # Generated phase refs identify one selection and closure, including replay after a handback.
    keys = ("event", "repo", "ref", "role")
    dedup_keys = keys if managed_phase or outcome in core.HANDBACK_OUTCOMES else ()
    if not core._ledger_writes().may_write(a):
        print(f"ok: skipped {event} write")
        return 0
    return _write_attempt(core, a, ledger_path, entry, dedup_keys, (*warnings, *notes),
                          handback_report=handback_report)


def _repo_aliases(core, assets):
    mapping = core._map(core._preference(assets, "ledger.repo_aliases"))
    return core._repo_identity.alias_closure({core._repo_key(old): core._repo_key(new) for old, new in mapping.items()
                          if core._ledger._valid_repo_alias(old, new)})


def _log_repo(core, a, aliases, root=None):
    if explicit := core._opt_str(a, "repo"):
        return core._alias_repo(core._repo_key(explicit), aliases)
    root = os.path.abspath(root) if root else core._default_repo_dir()
    try:
        named = core._project_options(root).get("Repo-name")
    except core._policy_module.PolicyReadError:
        # Telemetry still needs a repo key when the policy cannot be read; the caller's gate holds.
        named = None
    if named:
        return core._alias_repo(named, aliases)
    rc, remote = core._git(root, "config", "--get", "remote.origin.url")
    if rc == 0:
        from urllib.parse import unquote, urlsplit

        raw = remote.strip()
        try:
            path = urlsplit(raw).path if "://" in raw else re.sub(r"^[^/\\]+?:(?![/\\])", "", raw)
        except ValueError:
            path = ""
        name = core._repo_key(unquote(path)).removesuffix(".git")
        if name in aliases or not core._suspicious_repo(name):
            return aliases.get(name, name)
    rc, common = core._git(root, "rev-parse", "--git-common-dir")
    path = os.path.realpath(os.path.join(root, common.strip())) if rc == 0 else root
    name = core._repo_key(os.path.dirname(path) if rc == 0 and os.path.basename(path).startswith(".") else path).removesuffix(".git")
    if name in aliases or not core._suspicious_repo(name):
        return aliases.get(name, name)
    return None


def _log_non_attempt(core, a, event, now, ledger_path, root):
    need = {"friction": ("ref", "note"), "retro": ("repo",), "revert": ("ref",)}[event]
    missing = [f"--{k}" for k in need if not (core._opt_str(a, k) or "").strip()]
    if missing:
        print(f"error: {event} requires {', '.join(missing)}")
        core._action(f"rerun log --event {event} with {', '.join(missing)}")
        return 1
    assets = core._assets_at(core._opt_str(a, "assets") or core.def_assets())
    aliases = _repo_aliases(core, assets)
    local_repo = _log_repo(core, None, aliases, root) if root else None
    repo = _log_repo(core, a, aliases, root) if core._opt_str(a, "repo") else local_repo
    if not repo:
        repo = "unknown"
        print("note: set Repo-name or pass --repo with the canonical repo name for future rows")
    entry = {"ts": now.isoformat(timespec="seconds"), "event": event, "repo": repo}
    if event == "revert":
        return _log_revert(core, a, ledger_path, entry)
    if event == "retro":
        cfg = core._retro_config(a, assets, repo, aliases)
        if cfg is None:
            return 1
        rows = core._friction_line_ids(core._opt_str(a, "defer_rows"))
        if core._opt_str(a, "defer_rows") and not rows:
            core._action("pass --defer-rows as comma-separated friction line numbers")
            return 1
        upstream = core._sibling_module("orch_retro_upstream")
        approved = upstream.configured_repos(core, assets)
        routes = upstream.component_routes(core, approved, aliases)
        return _log_retro_marker(core, ledger_path, entry, now, core._opt_str(a, "phase") == "start", core._opt_str(a, "claim"),
                                 core._opt_bool(a, "if_due"), cfg, rows, core._closed_issues(a),
                                 write=core._ledger_writes().may_write(a), routes=routes, approved=approved)
    return _log_friction(core, a, assets, now, ledger_path, root, entry, local_repo)


def _log_friction(core, a, assets, now, ledger_path, root, entry, local_repo):
    repo = entry["repo"]
    component = core._opt_str(a, "component")
    if component is None:
        component = "project"
    if not re.fullmatch(r"project|skill:[a-z0-9][a-z0-9._-]{0,79}", component):
        core._action("rerun log with --component project or --component skill:<lowercase-skill-name>")
        return 1
    entry["component"] = component
    try:
        project = core._map(core._project_options(root).get("Ledger")) if repo == local_repo else {}
    except core._policy_module.PolicyReadError:
        project = {}  # Ledger rows are still recorded with the skill's friction defaults.
    default_cat, default_sev = core._friction_defaults(assets, project)
    cat, sev = core._opt_str(a, "category"), core._opt_str(a, "severity")
    defaults = []
    if cat is not None:
        cat = cat.casefold()
        cat = FRICTION_ALIASES.get(cat, cat)
    if cat is not None and cat not in core.RETRO_CATEGORIES:
        print("category: " + ", ".join(core.RETRO_CATEGORIES))
        match = get_close_matches(cat, (*core.RETRO_CATEGORIES, *FRICTION_ALIASES), n=1)
        if match:
            core._action(f"rerun log with --category {FRICTION_ALIASES.get(match[0], match[0])}")
        else:
            core._action("rerun log with one of the listed --category values")
        return 1
    if cat is None:
        cat = default_cat
        defaults.append(f"--category {cat}")
    if sev not in core.SEVERITIES:
        if sev is not None:
            print("invalid --severity; accepted values: P0 through P3; active scale:\n" + core._severity_text(core._opt_str(a, "assets") or core.def_assets()))
        sev = default_sev
        defaults.append(f"--severity {sev}")
    if defaults:
        print("note: used friction defaults for missing or invalid flags: " + ", ".join(defaults))
    note = _redacted_note(core, core._opt_str(a, "note"))
    entry.update(ref=core._clean_ref(core._opt_str(a, "ref")), category=cat, severity=sev, note=note)
    if (raw_issue := core._opt_str(a, "issue")) is not None:
        parsed = core._sibling_module("orch_backlog").issue_ref(core, raw_issue)
        if not parsed:
            core._action("pass #N, owner/repo#N or an issue URL with log --event friction --issue")
            return 1
        issue_repo, number = parsed
        entry["issue"] = f"{issue_repo or ''}#{number}"
    elif core._opt_bool(a, "unlinked"):
        entry["unlinked"] = True
    run_id = core._opt_str(a, "run_id")
    if run_id and core._runs.key(run_id):
        entry["run_id"] = run_id
    return core._ledger_writes().record_note_event(a, ledger_path, entry, core._shown(repo), core._append_ledger)


def _log_revert(core, a, ledger_path, entry):
    entry["ref"] = core._clean_ref(core._opt_str(a, "ref"))
    for key in ("pr_head", "revert_sha"):
        if (value := core._opt_str(a, key)) is not None:
            if not re.fullmatch(r"[0-9a-fA-F]{7,64}", value):
                core._action(f"pass a commit SHA with --{key.replace('_', '-')}")
                return 1
            entry[key] = value.lower()
    if (note := core._opt_str(a, "note")) is not None:
        entry["note"] = _redacted_note(core, note)
    return core._ledger_writes().record_note_event(a, ledger_path, entry, core._shown(entry["repo"]), core._append_ledger)


def _redacted_note(core, text):
    note, changed = core._clean_note(text)
    if changed:
        print("note: --note redacted to one line without paths, secrets, or prompt text; write a one-line summary")
    return note


def _log_retro_marker(core, ledger_path, entry, now, starting, claim, if_due, cfg, deferred, closed, *, write, routes, approved):
    repo = entry["repo"]
    try:
        with core._retro_lock(ledger_path) if write else nullcontext():
            marker, since, rows, _ = core._retro_state(ledger_path, repo, routes)
            if starting:
                if started := core._live_retro_start(marker, now):
                    core._retro_running(started)
                    return 0
                if if_due:
                    events = core._retro_events(ledger_path, repo)
                    occupied = core._retro_linked_rows(events, closed, now)
                    rows = [r for r in rows if r["line"] not in occupied]
                    if not core._retro_due(rows, cfg):
                        print(f"ok: no retro remains due for {core._shown(repo)}")
                        return 0
                    if core._retro_gap(marker, since, rows, now, cfg):
                        return 0
            elif (marker or {}).get("claim") != claim:
                if claim:
                    print("ok: retro claim already closed or replaced")
                    return 0
                core._action("rerun log --event retro with the --claim from this run's start action")
                return 1
            elif claim:
                entry["claim"] = claim
                if deferred:
                    scope = {r["line"] for r in rows if r["line"] < marker["line"]}
                    if not set(deferred) <= scope:
                        core._action("defer only friction rows in the claim's cutoff")
                        return 1
                    entry["deferred"] = deferred
            if not write:
                print("ok: skipped retro write")
                return 0
            if starting:
                entry.update(phase="start", claim=uuid.uuid4().hex)
            routed = (core._sibling_module("orch_retro_upstream").routed_issues(core, ledger_path, repo, claim)
                      if not starting else [])
            core._append_ledger(ledger_path, entry)
    except (OSError, UnicodeError) as exc:
        print(f"error: cannot lock retro ledger ({getattr(exc, 'strerror', None) or exc})")
        print("error: 1 problem(s); action: check ledger access, then retry log --event retro")
        return 1
    if starting:
        core._action(f"run retro for {core._shown(repo)}; finish with --claim {entry['claim']}")
    else:
        if routed or approved:
            print("routed upstream: " + (", ".join(routed) or "none"))
        print(f"ok: logged retro for {core._shown(repo)}")
    return 0
