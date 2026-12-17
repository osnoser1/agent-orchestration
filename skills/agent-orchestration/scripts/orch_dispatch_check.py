"""Dispatch observations, verification and ledger records."""

import json
import os
import sys


_DISPATCH_FIELDS = ("provider", "model", "effort", "service_tier")


_DISPATCH_VERIFY = ("check", "off")


def _dispatch_expected(core, a, receipt=None):
    value = a.expected
    if receipt is not None:
        selection, tier = receipt["rung"], receipt["service_tier"]
    elif value.startswith("@"):
        try:
            receipt = core._map(core._read_json(os.path.expanduser(value[1:])))
        except (OSError, ValueError, RecursionError):
            raise ValueError("pass a readable JSON select receipt with --expected @FILE") from None
        if receipt.get("event") != "select":
            raise ValueError("pass a select ledger row with --expected @FILE")
        selection = receipt.get("requested")
        if selection is None:
            provider, model, effort = (_dispatch_value(receipt.get(key)) for key in _DISPATCH_FIELDS[:3])
            selection = f"{provider}:{model}@{effort}" if all((provider, model, effort)) else None
        tier = receipt.get("service_tier", "default")
    else:
        selection, _, tier = value.partition(",")
        tier = tier or "default"
    parsed = core._parse_pme(selection, allow_slash=True)
    if not parsed or tier not in core.SERVICE_TIERS:
        raise ValueError("pass --expected P:M@E[,default|fast|ultrafast] or --expected @RECEIPT")
    receipt = receipt or {}
    context = {}
    for field in ("role", "complexity", "risk"):
        supplied, recorded = core._opt_str(a, field), receipt.get(field)
        if supplied is not None and recorded is not None and supplied != recorded:
            raise ValueError(f"match --{field} {supplied!r} to the receipt {field} {recorded!r} or omit --{field}")
        context[field] = recorded if recorded is not None else supplied
    return dict(zip(_DISPATCH_FIELDS, (*parsed, tier))), context


def _dispatch_flags(a):
    return {key: getattr(a, key) for key in (*_DISPATCH_FIELDS, "executed_model") if getattr(a, key) is not None}


def _dispatch_observed(core, a, catalog, assets, harness, *, expected_tier=None):
    flags = _dispatch_flags(a)
    if a.observed is None:
        return flags
    if flags:
        raise ValueError("pass --observed FILE|- or the observed setting flags")
    try:
        data = json.load(sys.stdin) if a.observed == "-" else core._read_json(os.path.expanduser(a.observed))
    except (OSError, ValueError, RecursionError):
        raise ValueError("pass a readable JSON object with --observed FILE or --observed -") from None
    if not isinstance(data, dict):
        raise ValueError("pass one JSON object with the worker's observed settings")
    adapter = getattr(assets, "adapters", {}).get("dispatch", harness)
    return core._harness_config().dispatch_observation(
        adapter, data, lambda provider: core._effort_option_key(assets, provider) if isinstance(provider, str) else None,
        lambda provider: core._provider_quirk(
            catalog=catalog, assets=assets, provider=provider, field="t3_tier_option",
        ) if isinstance(provider, str) else None,
        expected_tier=expected_tier,
    )


def _dispatch_value(raw):
    if isinstance(raw, str) and raw.strip() and raw.isprintable() and raw.strip().casefold() not in ("unknown", "unverified"):
        return raw.strip()
    return None


def _dispatch_model_resolver(core, catalog):
    resolve = core._catalog_model_resolver(catalog)

    def resolve_snapshot(mid, *, allow_prefixes=True):
        model, ambiguous = resolve(mid, allow_prefixes=allow_prefixes)
        if model or ambiguous:
            return model, ambiguous
        base = core._assets.model_snapshot_base(mid)
        return resolve(base, allow_prefixes=allow_prefixes) if base != mid else (None, False)

    return resolve_snapshot


def _dispatch_spend(core, a, catalog, assets, now, selection, expected, resolve):
    provider, mid, effort, tier = (selection[key] for key in _DISPATCH_FIELDS)
    pool = core._provider_config(assets, provider)
    model, _, _ = core._resolve_offer_model(resolve, mid, pool)
    if core.model_policy(pool, mid, model) == "avoid":
        yield "provider_policy"
    if pool.get("pay_per_use") and not (selection == expected and a.pay_per_use_approved
                                       and core._preference(assets, "pay_per_use", "never") == "ask"):
        yield "pay_per_use"
    eligible, gated = core._emergency_access(catalog, assets, model, provider, now)
    if (model is not None and not eligible) or effort in gated:
        yield "approved_emergency"
    if core._is_fast_tier(
        catalog=catalog, assets=assets, provider=provider, tier=tier,
    ) and not core._fast_approved(catalog, assets, provider, now, tier):
        yield "approved_fast"


def _dispatch_reconfigure(core, harness, catalog, assets, raw, target, denied):
    if denied:
        return "rerun select before reconfiguring the same thread; then rerun dispatch-check with fresh evidence"
    command = "reconfigure the same thread using the harness model controls"
    provider, model, effort, tier = (target[key] for key in _DISPATCH_FIELDS)
    thread = raw.get("worker")
    if harness == "t3" and isinstance(thread, str) and len(thread) <= 120 and core._runs.key(thread):
        effort_key = core._effort_option_key(assets, provider)
        options = core._t3_selection_options(
            catalog=catalog, assets=assets, provider=provider, effort_key=effort_key, effort=effort, tier=tier,
        ) if effort_key else []
        if len(options) == 2:
            params = {"threadId": thread, "modelSelection": {"instanceId": provider, "model": model, "options": options}}
            payload = json.dumps(params, separators=(",", ":"))
            if len(payload) <= 240:
                command = "call t3_thread_configure " + payload
    return f"{command}; then rerun dispatch-check with fresh evidence"


def _dispatch_mismatches(core, effective, expected):
    tiers = core.SERVICE_TIERS
    mismatches = [key for key in _DISPATCH_FIELDS if effective[key] != expected[key]]
    if (effective["service_tier"] in tiers
            and tiers.index(effective["service_tier"]) < tiers.index(expected["service_tier"])):
        mismatches.remove("service_tier")
    return mismatches


def _binding_inputs(core, a, receipt, raw, worker, run, executed):
    if receipt is None:
        return {"observed_run": raw.get("run")} if core._opt_bool(a, "final_review") else {}
    return {"binding": {"run": raw.get("run") if raw.get("run") is not None else run, "worker": raw.get("worker") or worker, "executed": executed}}


def _checked_observation(core, a, catalog, assets, harness, worker, run, *, expected_tier=None):
    raw = _dispatch_observed(core, a, catalog, assets, harness, expected_tier=expected_tier)
    if worker and raw.get("worker") and worker != raw["worker"]:
        raise ValueError("use an observation for the recorded worker and run")
    observed = raw.get("run")
    if run and observed and not core._runs.same(run, observed):
        path = core._opt_str(a, "ledger") or core.def_ledger(core._opt_str(a, "assets") or core.def_assets())
        if not core._runs.observed_hint(run, observed, core._ledger.backend(path).iter_decisions()):
            if not core._runs.key(observed):
                core._sibling_module("orch_selection_receipts").require_worker_run(core, observed)
            raise ValueError(f"use an observation for the recorded worker and run or pass --worker-run={observed}")
        a.worker_run = a.adopted_run = observed
    return raw


def _dispatch_off(core, a, assets, harness, receipt, worker, run):
    inputs = None
    if receipt is not None or core._opt_bool(a, "final_review"):
        raw = _checked_observation(core, a, {}, assets, harness, worker, run)
        inputs = _binding_inputs(core, a, receipt, raw, worker, run, _dispatch_value(raw.get("executed_model")))
    return "off", [], [], None, inputs


def _effort_edit(core, *, assets, ap, resolve, expected, reported, mismatches):
    observed_effort = reported["effort"]
    expected_effort = expected["effort"]
    if (mismatches == ["effort"] and observed_effort in core.EFFORT_ORDER
            and expected_effort in core.EFFORT_ORDER
            and core.EFFORT_ORDER[observed_effort] < core.EFFORT_ORDER[expected_effort]):
        pool = core._provider_config(assets, expected["provider"])
        model, _, _ = core._resolve_offer_model(resolve, expected["model"], pool)
        offered = pool.get("efforts")
        available = {e.casefold() for e in offered if isinstance(e, str)} if isinstance(offered, list) else None
        scores = (model or {}).get("scores") or {}
        efforts = [e for e in core.EFFORT_ORDER if core.EFFORT_ORDER[e] <= core.EFFORT_ORDER[observed_effort]
                   and isinstance(scores.get(e), (int, float)) and not isinstance(scores.get(e), bool)
                   and (available is None or e in available)]
        if observed_effort not in efforts:
            efforts.append(observed_effort)
        value = "[" + ", ".join(efforts) + "]"
        return (f"set providers[{expected['provider']}].efforts: {value} in {ap}; "
                                      "adjust the list to what the harness accepts, then rerun select")
    return None


def _check_dispatch(core, *, a, ap, assets, now, harness, worker=None, run=None, receipt=None):
    if harness and harness != core._CURRENT_HARNESS:
        assets = core._harness_config().effective_assets(core._read_assets(ap), harness)
    core._assets.require_model_preferences(assets, ap)
    mode = core._preference(assets, "dispatch.verify", "check")
    if mode == "off" and not core._assets.model_avoid_entries(assets):
        return _dispatch_off(core, a, assets, harness, receipt, worker, run)
    if mode not in _DISPATCH_VERIFY:
        raise ValueError("set preferences.dispatch.verify to check or off")
    expected, context = _dispatch_expected(core, a, receipt)
    assets = core._approval_context(assets, **context)
    try:
        catalog = core.load_catalog_with_local(a.catalog or core.DEF_CATALOG, ap)
    except (OSError, ValueError):
        raise ValueError("restore the selection catalog before checking dispatch") from None
    raw = _checked_observation(core, a, catalog, assets, harness, worker, run, expected_tier=expected["service_tier"])
    reported = {key: _dispatch_value(raw.get(key)) for key in _DISPATCH_FIELDS}
    executed = _dispatch_value(raw.get("executed_model"))
    resolve = _dispatch_model_resolver(core, catalog)
    avoid = core._assets.model_avoid_match(assets, resolve)
    avoid_entries = list(dict.fromkeys(
        entry for mid in (expected["model"], reported["model"], executed) if mid and avoid
        for entry in avoid(mid) or ()
    ))
    if mode == "off" and not avoid_entries:
        inputs = _binding_inputs(core, a, receipt, raw, worker, run, executed) if receipt is not None or core._opt_bool(a, "final_review") else None
        return "off", [], [], None, inputs
    reported["model"] = executed or reported["model"]
    if effort := reported["effort"]:
        reported["effort"] = "xhigh" if core.norm(effort) in ("extra-high", "x-high") else effort.casefold()
    if tier := reported["service_tier"]:
        provider = reported["provider"] or expected["provider"]
        reported["service_tier"] = ("default" if not core._is_fast_tier(
            catalog=catalog, assets=assets, provider=provider, tier=tier,
        )
                                    else "fast" if tier.casefold() in ("priority", "fast") else tier.casefold())
    target = expected.copy()
    expected["provider"] = core._pool_id(assets, expected["provider"])
    if reported["provider"]:
        observed_provider = reported["provider"]
        reported["provider"] = core._pool_id(assets, observed_provider)
        if reported["provider"] == expected["provider"]:
            target["provider"] = observed_provider
    if reported["model"]:
        for selection in (expected, reported):
            model, _ = resolve(selection["model"], allow_prefixes=executed is not None)
            if model:
                selection["model"] = model["id"]
    missing = [key for key in _DISPATCH_FIELDS if reported[key] is None]
    effective = {**expected, **{key: value for key, value in reported.items() if value is not None}}
    mismatches = _dispatch_mismatches(core, effective, expected)
    tiers = core.SERVICE_TIERS
    denied = list(_dispatch_spend(
        core=core, a=a, catalog=catalog, assets=assets, now=now, selection=expected, expected=expected,
        resolve=resolve,
    ))
    if expected["service_tier"] != "default" and "approved_fast" not in denied:
        model, _ = resolve(expected["model"])
        allowed, _ = core._service_tier(catalog, assets, expected["provider"], now, model)
        if tiers.index(expected["service_tier"]) > tiers.index(allowed):
            denied.append("service_tier_policy")
    if mismatches:
        mismatches.extend(reason for reason in _dispatch_spend(
            core=core, a=a, catalog=catalog, assets=assets, now=now, selection=effective, expected=expected,
            resolve=resolve,
        )
                          if reason not in denied)
    if avoid_entries:
        denied.append("model_policy")
    mismatches.extend(denied)
    gate_inputs = {"expected": expected, "reported": reported, "harness": harness,
                   "spend": [core._preference(assets, "approved_fast"), core._preference(assets, "approved_emergency"),
                             core._preference(assets, "pay_per_use")],
                   "metered_approved": core._opt_bool(a, "pay_per_use_approved")}
    gate_inputs.update(_binding_inputs(core, a, receipt, raw, worker, run, executed))
    if avoid_entries:
        gate_inputs["model_avoid_edit"] = (
            f"if the owner lifts the restriction, remove {', '.join(map(repr, avoid_entries))} "
            f"from preferences.models.avoid in {ap}; rerun select"
        )
    if edit := _effort_edit(core, assets=assets, ap=ap, resolve=resolve, expected=expected,
                            reported=reported, mismatches=mismatches):
        gate_inputs["effort_edit"] = edit
    if core._opt_bool(a, "resumed") and mismatches:
        recovery = _dispatch_reconfigure(
            core=core, harness=harness, catalog=catalog, assets=assets, raw=raw, target=target, denied=denied,
        )
        return "mismatch", mismatches, missing, recovery, gate_inputs
    cancel = _dispatch_cancel(core, raw, harness)
    return ("mismatch" if mismatches else "unverified" if missing else "ok"), mismatches, missing, cancel, gate_inputs


def _dispatch_cancel(core, raw, harness):
    task = raw.get("task")
    if harness == "t3" and isinstance(task, str) and len(task) <= 120 and core._runs.key(task):
        return "call task_cancel " + json.dumps({"taskId": task}, separators=(",", ":"))
    if (harness == "t3" and isinstance(thread := raw.get("launch_thread"), str)
            and len(thread) <= 120 and core._runs.key(thread)):
        params = {"threadId": thread, "stop": True}
        if core._runs.key(raw.get("run")):
            params["runId"] = raw["run"]
        return "call t3_thread_interrupt " + json.dumps(params, separators=(",", ":"))
    return None


def _dispatch_observation_advisory(inputs, missing):
    observation = inputs["reported"].copy()
    placeholders = [f"<observed {field}>" for field in missing]
    observation.update(zip(missing, placeholders))
    binding = inputs.get("binding", {})
    metadata = {"childRunId": binding.get("run") or inputs.get("observed_run"),
                "childThreadId": binding.get("worker"), "executed_model": binding.get("executed")}
    observation.update({key: value for key, value in metadata.items() if value is not None})
    print(f"advisory: replace {', '.join(placeholders)} with the actual "
          f"value{'s' if len(missing) > 1 else ''} and rerun with --observed - using this JSON: "
          + json.dumps(observation))


def _dispatch_result(core, *, a, ap, assets, now, check, ref, request=None, repo=None, success=None):
    result, mismatches, missing, recovery, gate_inputs = check
    aliases = core._repo_aliases(assets)
    repo = core._alias_repo(core._repo_key(repo), aliases) if repo else core._log_repo(a, aliases, core._opt_str(a, "repo_dir"))
    gate = core._Gate(a=a, gate="dispatch-check", ref=ref, assets=assets, repo=repo, now=now)
    gate.inputs = gate_inputs
    fields = mismatches or missing
    print(f"dispatch-check: {result}" + (f" ({', '.join(fields)})" if fields else ""))
    if result == "unverified" and gate_inputs["harness"] == "t3":
        _dispatch_observation_advisory(gate_inputs, missing)
    if result == "off":
        gate.passed(manual="override")
        return 0, success or "none; dispatch verification is off"
    if result == "mismatch":
        reason = "settings-mismatch"
        if "model_policy" in mismatches:
            reason = "model-policy"
        elif set(mismatches) & {"approved_fast", "approved_emergency", "pay_per_use"}:
            reason = "spend-approval"
        gate.hold(reason)
    elif result == "ok":
        gate.passed()
    row = {"event": "dispatch-check", "ts": now.isoformat(timespec="seconds"),
           "repo": repo,
           "ref": core._clean_ref(ref), "result": result, "mismatches": mismatches, "missing": missing}
    if request:
        row["request"] = request
    # Managed dispatch provides the actual turn ID. Store settings only for verified observations.
    if result == "ok":
        binding = gate_inputs.get("binding")
        run = binding["run"] if binding else core._opt_str(a, "worker_run")
        if core._runs.key(run):
            row.update(run_id=run, effective="{provider}:{model}@{effort}".format(**gate_inputs["reported"]))
            if not binding or not binding.get("legacy_replay"):
                row["exact_run"] = True
        if binding and binding["executed"] is not None:
            row["executed_model"] = binding["executed"]
    retry = "restore ledger access and rerun the same check"
    recorded = True
    try:
        core._append_ledger(a.ledger or core.def_ledger(ap), row, tuple(key for key in row if key != "ts") if request else ())
    except (OSError, UnicodeError):
        recorded = False
    if result == "mismatch":
        decision = recovery
        if gate_inputs.get("effort_edit") and not core._opt_bool(a, "resumed"):
            stop = recovery or "stop the worker using the harness cancellation control"
            remove = ("remove the stopped assignment from the item (see supervision.md#confirm-stop-before-replacement); "
                      if request else "")
            decision = f"{stop}; confirm it stopped; {remove}{gate_inputs['effort_edit']}"
            return 3, decision if recorded else f"{decision}; {retry}"
        if not core._opt_bool(a, "resumed"):
            stop = recovery or "stop the worker using the harness cancellation control"
            replace = ("remove the stopped assignment from the item (see supervision.md#confirm-stop-before-replacement), "
                       "then rerun select and reserve a new dispatch step" if request else "rerun select and redispatch")
            decision = f"{stop}; confirm it stopped, then {replace}"
        if edit := gate_inputs.get("model_avoid_edit"):
            decision = f"{decision}; {edit}"
        return 3, decision if recorded else f"{decision}; {retry}"
    if not recorded:
        return 1, retry
    if result == "unverified":
        return 0, "record the unverified settings in the report"
    return 0, success or "none; dispatch verified"


def _check_receipt_dispatch(core, *, a, ap, assets, now, path, ref, harness, worker=None, loaded=None):
    receipts = core._sibling_module("orch_selection_receipts")
    receipt, bound = loaded if loaded is not None else receipts.lookup(core, a.selection, assets, path, now)
    bound = bound or {}
    ref_key = core._ledger_ref_key(ref)
    if bound and not core._refs.shadow_match(bound, bound.get("ref") == ref_key, "dispatch", bound.get("repo")):
        raise ValueError("receipt already bound; rerun select with a fresh --run-id for this item")
    if receipt["ref"] and not core._refs.shadow_match(receipt, receipt["ref"] == ref_key, "dispatch", receipt.get("repo")):
        raise ValueError("pass the same --ref used for select")
    run = core._opt_str(a, "worker_run")
    if run is not None:
        receipts.require_worker_run(core, run)
    if worker and bound.get("worker") not in (None, worker):
        raise ValueError("use the worker and turn already bound to this selection receipt")
    check = _check_dispatch(
        core=core, a=a, ap=ap, assets=assets, now=now, harness=harness,
        receipt=receipt, run=run or bound.get("worker_run"), worker=worker or bound.get("worker"),
    )
    turn = check[-1]["binding"]["run"]
    if check[0] != "mismatch":
        receipts.require_worker_run(core, turn)
    if bound and not core._runs.replays(bound, "worker_run", turn, core._ledger.backend(path).iter_decisions()):
        raise ValueError(f"use an observation for the recorded worker and run with --worker-run={bound['worker_run']}")
    if bound and not bound.get("exact_run"):
        check[-1]["binding"]["legacy_replay"] = True
        if not core._runs.same(bound.get("worker_run"), turn):
            a.adopted_run = bound["worker_run"]
    return check, receipt


def dispatch_check_cmd(core, a):
    core._begin(a)
    ap = a.assets or core.def_assets()
    if hold := core.work_hold(a, ap, ref=a.ref):
        core._action(hold)
        return 0
    assets, now = core._assets_at(ap), core.get_now(a.now)
    receipts = core._sibling_module("orch_selection_receipts")
    path = os.path.expanduser(a.ledger or core.def_ledger(ap))
    receipt = None
    try:
        if not a.ref.strip() or not a.ref.isprintable():
            raise ValueError("pass a single-line item label with --ref")
        loaded = receipts.lookup(core, a.selection, assets, path, now) if a.selection is not None else None
        role = loaded[0]["role"] if loaded else a.role or "implementer"
        repo = loaded[0]["repo"] if loaded else None
        if loaded and loaded[0].get("base") and loaded[0].get("head"):
            a.final_review = True
        if a.final_review and (not loaded or (loaded[0].get("base"), loaded[0].get("head")) != (a.base, a.head)):
            core._sibling_module("orch_review_inputs").resolve_dispatch_base(core, a)
        if loaded and (loaded[0].get("base"), loaded[0].get("head")) != (a.base, a.head):
            raise ValueError("run " + receipts.retry_dispatch(core, a, loaded[0]))
        cap = core._sibling_module("orch_review_cap")
        if hold := cap.dispatch_hold(core, a, path, assets, a.ref, role, repo, verifying=a.final_review):
            core._action(hold)
            return 3
        if loaded:
            check, receipt = _check_receipt_dispatch(
                core=core, a=a, ap=ap, assets=assets, now=now, path=path, ref=a.ref,
                harness=core._CURRENT_HARNESS, loaded=loaded,
            )
        else:
            check = _check_dispatch(core=core, a=a, ap=ap, assets=assets, now=now, harness=core._CURRENT_HARNESS,
                                    run=a.worker_run)
        if a.final_review and check[0] != "mismatch":
            inputs = check[-1] or {}
            run = inputs["binding"]["run"] if receipt else a.worker_run or inputs.get("observed_run")
            if run is not None:
                receipts.require_worker_run(core, run)

            def bind(companion):
                if receipt:
                    receipts.bind(core, path, receipt, a.ref, now, check, companion=companion)
                elif companion:
                    core._append_ledger(path, companion)

            if hold := cap.dispatch_hold(core, a, path, assets, a.ref, role, repo, run=run, now=now, bind=bind):
                core._action(hold)
                return 3
        elif receipt:
            with core._file_lock(os.path.realpath(path) + ".reviews.lock"):
                if hold := cap.dispatch_hold(core, a, path, assets, a.ref, role, repo):
                    core._action(hold)
                    return 3
                receipts.bind(core, path, receipt, a.ref, now, check)
    except core._harness_config().ProviderConfigurationError:
        raise
    except (OSError, ValueError) as exc:
        core._action(str(exc) if isinstance(exc, ValueError) else "restore ledger access and rerun dispatch-check")
        return 1
    rc, decision = _dispatch_result(core=core, a=a, ap=ap, assets=assets, now=now, check=check, ref=a.ref,
                                    repo=receipt["repo"] if receipt else None)
    if rc == 0 and (stored := getattr(a, "adopted_run", None)):
        print(f"recorded turn: {stored}; pass this exact spelling to later --run-id and --complete-event flags")
    core._action(decision)
    return rc
