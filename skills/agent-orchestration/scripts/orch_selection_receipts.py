"""Provisional selection receipts and their verified worker bindings."""

import shlex
from uuid import uuid4


def _valid_id(core, value):
    return core._runs.key(value) is not None


_SELECTION_EVENTS = ("select", "select-receipt", "dispatch-check")
_ID_IN_USE = "pass a fresh --run-id (or --run-id auto); this ID already exists in the ledger"


def selection_inputs(core, a, path, *, default_id=None):
    raw_id = core._opt_str(a, "run_id", default_id)
    run_id = uuid4().hex if raw_id == "auto" else raw_id
    if run_id is not None:
        if not _valid_id(core, run_id):
            raise ValueError("pass a fresh --run-id ID using letters, numbers, or ._:/- (up to 200 characters)")
        if any(row.get("event") in _SELECTION_EVENTS for row in _rows(core, path, run_id)):
            raise ValueError(_ID_IN_USE)
    raw_rubric = core._opt_str(a, "rubric")
    rubric = core._parse_rubric(raw_rubric)
    if raw_rubric is not None and rubric is None:
        raise ValueError("pass all six classify scores as --rubric size=N,uncertainty=N,deps=N,consequences=N,verification=N,coordination=N")
    return run_id, rubric


def _receipt_rung(core, candidate):
    return f"{candidate['provider']}:{core._harness_mid(candidate)}@{candidate['effort']}"


def _candidate_details(core, result, role):
    chosen = result["candidate"]
    candidates = result.get("candidates", result.get("same_rungs", ()))
    scores = {}
    replay = {}
    ranking = core._sibling_module("orch_ranking")
    if role == "implementer" and candidates and all("base_pacing" in row for row in candidates):
        ranked = sorted(candidates, key=lambda row: row["key"][ranking._POLICY_PREFIX + 1:])
        replay = {id(row): i for i, row in enumerate(ranked)}
    for row in (chosen, *candidates, result.get("switch_rung")):
        if row is not None:
            detail = {"capability": row["score"]}
            if "measured_cost" in row:
                detail["measured_cost"] = list(row["measured_cost"])
            if id(row) in replay:
                detail["calibration_replay"] = {
                    "hard": [int(row.get("handback_demoted", False)), *row["key"][:ranking._POLICY_PREFIX]],
                    "tail": replay[id(row)],
                    "pacing": row["base_pacing"],
                    "emergency": row["emergency"],
                }
            scores.setdefault(_receipt_rung(core, row), detail)
    return list(scores), scores


def record(core, a, gate, result, run_id, rubric):
    repo = core._log_repo(a, core._repo_aliases(gate.assets), gate.root)
    if repo is None:
        raise ValueError("rerun select with --repo <canonical name> or set Repo-name in the repository policy")
    row = receipt_row(core, a, gate.assets, gate.now, repo, result, run_id, rubric)
    append(core, gate.path, row)
    action = result["action"].replace("; mark it provisional (log --provisional)", "")
    separator = "=" if run_id.startswith("-") else " "
    command = f"orch.py dispatch-check --selection{separator}{shlex.quote(run_id)}"
    if core._opt_bool(a, "final_review"):
        command = core._orch_command(a, "dispatch-check", "--final-review", "--ref", a.ref,
                                     "--selection=" + run_id, preserve=("repo_dir", "assets", "catalog", "ledger", "base", "head"))
        if row.get("base") and run_id.removeprefix("review-" + row["head"] + "-").isdecimal():
            return f"{action}; bind its run with {command} --observed {shlex.quote(run_id + '.json')}"
        return f'{action}; bind its run with {command} --observed "$DISPATCH_OBSERVATION"'
    return f"{action}; bind its run with {command} ..."


def receipt_row(core, a, assets, now, repo, result, run_id, rubric):
    candidate = result["candidate"]
    rung = _receipt_rung(core, candidate)
    role = core._opt_str(a, "role") or ("reviewer" if core._opt_str(a, "implementer") else core.DEFAULT_SELECT_ROLE)
    candidates, scores = _candidate_details(core, result, role)
    row = {
        "event": "select-receipt", "ts": now.isoformat(timespec="seconds"),
        "repo": repo, "ref": core._ledger_ref_key(core._opt_str(a, "ref")), "run_id": run_id,
        "role": role, "complexity": core._opt_str(a, "complexity"), "risk": core._opt_str(a, "risk"), "rubric": rubric,
        "rung": rung, "service_tier": candidate["service_tier"], "candidates": candidates,
        "provider_instance": core._pool_id(assets, candidate["provider"]),
        "score_breakdown": scores, "provisional": result["provisional"],
    }
    if core._opt_bool(a, "final_review") and core._opt_str(a, "base") and core._opt_str(a, "head"):
        row.update(base=a.base, head=a.head, review_families=getattr(a, "review_families", []))
        if hasattr(a, "usable_review_families"):
            row["usable_review_families"] = a.usable_review_families
        if cycle := core._opt_str(a, "review_cycle"):
            row["cycle"] = cycle
    if surface_rule := core._opt_str(a, "surface_rule"):
        row["surface_rule"] = surface_rule
    return row


def append(core, path, row, *, companion=None):
    if not core._append_ledger(path, row, ("run_id",), dedup_events=_SELECTION_EVENTS, companion=companion):
        raise ValueError(_ID_IN_USE)


def _ttl(core, assets):
    hours = core._preference(assets, "selection.receipt_ttl_hours", 24)
    if not core._POSITIVE_INT(hours):
        raise ValueError("set preferences.selection.receipt_ttl_hours to a positive integer")
    return hours


def _stale(core, receipt, now, hours):
    stamp = core._ts(receipt)
    return not stamp or now < stamp or (now - stamp).total_seconds() >= hours * 3600


def _rows(core, path, run_id):
    return [row for _, row in core._ledger.backend(path).iter_entries(strict=True) if core._runs.same(row.get("run_id"), run_id)]


def lookup(core, selection, assets, path, now):
    if not _valid_id(core, selection):
        raise ValueError("pass the run ID printed by select with --selection")
    rows = _rows(core, path, selection)
    receipts = [row for row in rows if row.get("event") == "select-receipt"]
    if len(receipts) != 1:
        raise ValueError("run orch.py ledger-check for missing or duplicate receipts, then rerun select with a fresh --run-id")
    receipt = receipts[0]
    if not _valid_receipt(core, receipt):
        raise ValueError("run orch.py ledger-check to inspect the invalid receipt; rerun select with a fresh --run-id")
    bound = next((row for row in rows if row.get("event") == "select" and "worker_run" in row), None)
    if not bound and _stale(core, receipt, now, _ttl(core, assets)):
        raise ValueError("receipt expired or dated in the future; rerun select with a fresh --run-id")
    return receipt, bound


def retry_args(core, a, receipt, *fields):
    args = []
    for field in fields:
        value = receipt.get(field) or core._opt_str(a, field)
        if value is not None:
            args.extend(("--" + field, value))
    return args


def retry_dispatch(core, a, receipt):
    selection = receipt["run_id"]
    args = retry_args(core, a, receipt, "ref")
    if receipt.get("base"):
        args.extend(("--final-review", *retry_args(core, a, receipt, "base", "head")))
    return core._orch_command(a, "dispatch-check", *args, "--selection=" + selection,
                              "--observed", core._opt_str(a, "observed") or selection + ".json",
                              preserve=("repo_dir", "assets", "catalog", "ledger"))


def fresh_reviewer(core, a, receipt, bound):
    implementer = core._opt_str(a, "implementer")
    if not implementer and receipt["role"] == "implementer":
        implementer = (bound or {}).get("model") or core._parse_pme(receipt["rung"], allow_slash=True)[1]
    offers = core._opt_str(a, "available")
    command = core._orch_command(
        a, "select", "--role", "reviewer", "--run-id", "auto", "--repo", receipt["repo"],
        *retry_args(core, a, {}, "ref", "base", "head"),
        "--complexity", receipt.get("complexity") or "hard", "--risk", receipt.get("risk") or "high",
        "--available", offers or "@available-models.txt", preserve=("repo_dir", "assets", "catalog", "ledger"),
    )
    setup = "" if offers else "save current provider:model offers in available-models.txt; "
    author = shlex.quote(implementer) if implementer else '"$IMPLEMENTER"'
    return f"{setup}run {command} --implementer {author}"


def require_worker_run(core, run):
    if run is None:
        raise ValueError("pass the worker turn ID in --observed or with --worker-run")
    try:
        core._runs.parse(run)
    except ValueError as exc:
        raise ValueError(f"{exc}; pass the exact turn in --observed or with --worker-run") from None


def bind(core, path, receipt, ref, now, check, *, companion=None):
    result, _, _, _, inputs = check
    if result == "mismatch":
        return
    run, worker, executed = (inputs["binding"][field] for field in ("run", "worker", "executed"))
    verified = result == "ok"
    if verified:
        observed = inputs["reported"]
        provider, model, effort = (observed[field] for field in ("provider", "model", "effort"))
    else:
        provider, model, effort = core._parse_pme(receipt["rung"], allow_slash=True)
    row = {
        **{k: v for k, v in receipt.items() if k != "idempotency_key"}, "event": "select", "ts": now.isoformat(timespec="seconds"),
        "ref": core._clean_ref(ref), "worker_run": run, "exact_run": True, "requested": receipt["rung"],
        "provider": provider, "model": model, "effort": effort, "verified": verified,
        "provider_instance": provider if verified else receipt.get("provider_instance", provider),
    }
    if receipt.get("ref"):
        row["ref_identity"] = core._refs.inherited_ref(core, receipt)
    if verified:
        row.update(effective=f"{provider}:{model}@{effort}", effective_service_tier=observed["service_tier"])
    if _valid_id(core, worker):
        row["worker"] = worker
    if executed is not None:
        row["executed_model"] = executed
    if core._append_ledger(path, row, ("event", "run_id"), companion=companion):
        return
    prior = next((item for item in _rows(core, path, row["run_id"]) if item.get("event") == "select"), {})
    if (companion or not core._runs.replays(prior, "worker_run", run, core._ledger.backend(path).iter_decisions())
            or prior.get("ref") != row.get("ref")
            or prior.get("worker") and row.get("worker") and prior["worker"] != row["worker"]):
        raise ValueError("receipt already bound; rerun select with a fresh --run-id for a different worker turn")


def _valid_receipt(core, row):
    def valid_rung(value):
        return isinstance(value, str) and core._parse_pme(value, allow_slash=True) is not None

    rubric, candidates, scores = (row.get(key) for key in ("rubric", "candidates", "score_breakdown"))
    rubric_keys = core._sibling_module("orch_dispatch_orchestrator").RUBRIC_KEYS
    optional_context = (None,) if row.get("role") == "orchestrator" else ()
    return (
        _valid_id(core, row.get("run_id")) and core._ts(row) is not None
        and isinstance(row.get("repo"), str) and "ref" in row and (row["ref"] is None or isinstance(row["ref"], str))
        and row.get("role") in core.VALID_ROLES
        and "complexity" in row and row["complexity"] in (*core.TIER, *optional_context)
        and "risk" in row and row["risk"] in ("low", "medium", "high", *optional_context)
        and isinstance(row.get("provisional"), bool)
        and row.get("service_tier") in core.SERVICE_TIERS
        and "rubric" in row and (rubric is None or isinstance(rubric, dict) and set(rubric) == set(rubric_keys)
                                 and all(type(v) is int and 0 <= v <= 2 for v in rubric.values()))
        and valid_rung(row.get("rung")) and isinstance(candidates, list) and all(map(valid_rung, candidates))
        and candidates and candidates[0] == row["rung"] and len(set(candidates)) == len(candidates)
        and isinstance(scores, dict) and set(scores) == set(candidates)
        and all(isinstance(value, dict) and "capability" in value
                and (type(value["capability"]) in (int, float)
                     or row.get("escalation") is True and value["capability"] is None)
                and ("measured_cost" not in value or isinstance(value["measured_cost"], list)
                     and all(type(m) in (int, float) for m in value["measured_cost"])) for value in scores.values())
    )


def audit(core, path, repo, aliases, now, assets):
    receipts, bindings, findings = {}, set(), []
    hours = _ttl(core, assets)
    for pos, row in core._ledger.backend(path).iter_entries(strict=True):
        if repo and core._alias_repo(row.get("repo"), aliases) != repo:
            continue
        event, run_id = row.get("event"), row.get("run_id")
        if event == "select-receipt":
            if not _valid_receipt(core, row):
                findings.append((pos, "invalid selection receipt"))
            elif core._runs.key(run_id) in receipts:
                findings.append((pos, "duplicate selection receipt"))
            else:
                receipts[run_id] = pos, row
        elif event == "select" and "worker_run" in row:
            prior = receipts.get(run_id) if _valid_id(core, run_id) else None
            if not prior or not _valid_binding(core, row, prior[1]):
                findings.append((pos, "invalid selection binding or receipt ordering"))
            elif core._runs.key(run_id) in bindings:
                findings.append((pos, "duplicate selection binding"))
            else:
                bindings.add(run_id)
    for run_id, (pos, row) in receipts.items():
        if core._runs.key(run_id) not in bindings and _stale(core, row, now, hours):
            findings.append((pos, "orphan selection receipt"))
    return sorted(findings)


def _valid_binding(core, row, receipt):
    stamp = core._ts(row)
    return (stamp is not None and stamp >= core._ts(receipt)
            and _valid_id(core, row.get("worker_run"))
            and ("verified" not in row or isinstance(row["verified"], bool))
            and all(row.get(key) == receipt[key] for key in ("repo", "role", "complexity", "risk", "rung", "service_tier"))
            and (receipt["ref"] is None or row.get("ref") == receipt["ref"])
            and ("worker" not in row or _valid_id(core, row["worker"]))
            and ("executed_model" not in row or isinstance(row["executed_model"], str)
                 and row["executed_model"].isprintable()))
