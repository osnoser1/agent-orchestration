"""Observe supervision ticks and rebalance provider instances."""

import json, os, subprocess
import shlex
from contextlib import suppress
from datetime import timedelta, timezone


def _tick_options(core, assets, policy):
    project = core._map(policy.get("Tick"))
    sources = core._map(core._preference(assets, "tick.signals"))
    local_timeout = core._process_option({}, "signal_timeout_seconds", core._preference(assets, "tick.signal_timeout_seconds"), 5)
    bounds = core._preference(assets, "tick.stall_minutes_by_work_type", {})
    return {
        "interval": core._process_option(project, "interval_minutes", core._preference(assets, "tick.interval_minutes"), 30),
        "jitter": core._process_option(project, "jitter_seconds", core._preference(assets, "tick.jitter_seconds"), 5, core._NONNEGATIVE_INT),
        "stall": core._process_option(project, "stall_minutes", core._preference(assets, "tick.stall_minutes"), 60),
        "stall_bounds": {**(bounds if core._stall_bounds(bounds) else {}), **project.get("stall_minutes_by_work_type", {})},
        "quiet": core._process_option(project, "max_quiet_ticks", core._preference(assets, "tick.max_quiet_ticks"), 12),
        "hold": core._process_option(project, "pr_hold_hours", core._preference(assets, "tick.pr_hold_hours"), 24),
        "timeout": min(local_timeout, project.get("signal_timeout_seconds", local_timeout)),
        "signals": sources, "project_signals": project.get("signals", []),
        "review": core._review_options(assets, policy),
    }


def _tick_conditions(core, snapshot, threads, options, now):
    signals = list(dict.fromkeys(snapshot.get("signals", []) + options["project_signals"]))
    conditions = {}
    cap = core._sibling_module("orch_review_cap")
    for t in threads:
        label = core._shown(core._clean_ref(t["id"]), 50)
        if t["state"] == "quota":
            kind = "orchestrator-quota" if t["role"] == "orchestrator" else "quota"
            conditions[f"{kind}:{t['id']}:{t.get('run_id', '')}"] = f"{label}: stopped on quota"
        ref_key = cap.cap_ref_key(core, t["ref"])
        recorded = options["rounds"].get(ref_key, [])
        numbered = list(cap.numbered_rounds((row for _, row in recorded), options["review"]))
        reviews = numbered[-1:]
        rounds = len(recorded)
        if core._is_int(t.get("review_rounds")) and t["review_rounds"] > rounds:
            rounds = t["review_rounds"]
            reviews = [(rounds, {"result": t.get("review_result")})]
        elif recorded and (base := recorded[-1][1].get("base")):
            head = recorded[-1][1].get("head")
            reviews = core._unresolved_reviews([(n, row) for n, row in numbered
                                           if row.get("base") == base and row.get("head") == head])
        ordinary = rounds - len(recorded) + (numbered[-1][0] if numbered else 0)
        if ordinary > options["review"]["max_rounds"]:
            conditions[f"review-overrun:{ref_key}"] = (
                f"{ref_key}: {ordinary} review rounds exceed cap {options['review']['max_rounds']}")
        elif any(core._review_outcome(row, n, options["review"]) == "redesign" for n, row in reviews):
            conditions[f"review:{t['id']}"] = f"{label}: {ordinary} review rounds require redesign (cap {options['review']['max_rounds']})"
        held = core._ts({"ts": t.get("held_at")})
        if held and now - held >= timedelta(hours=options["hold"]):
            conditions[f"hold:{t['id']}"] = f"{label}: PR held for {options['hold']} hours"
    for name in signals:
        cmd = options["signals"].get(name)
        if not core._ARGV(cmd):
            raise ValueError(f"configure signal {core._shown(name, 50)} in preferences.tick.signals")
        try:
            result = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                    timeout=options["timeout"], check=False)
        except (OSError, ValueError, subprocess.TimeoutExpired):
            raise ValueError(f"repair signal {core._shown(name, 50)}") from None
        if result.returncode == 1:
            conditions[f"signal:{name}"] = f"signal {core._shown(name, 50)} tripped"
        elif result.returncode != 0:
            raise ValueError(f"repair signal {core._shown(name, 50)} (exit {result.returncode})")
    return conditions


def _stall_limit(options, work):
    return options["stall_bounds"].get(work, options["stall"])


def _tick_stalls(core, threads, options, now, previous):
    crossings, clocks, labels = {}, {}, {}
    for thread in threads:
        if thread.get("notifies") or thread.get("pending_work") is False:
            continue
        tid = thread["id"]
        run = [thread["ref"], thread.get("run_id")]
        if thread["state"] not in ("running", "waiting", "idle") or thread.get("wait_kind"):
            clocks[tid] = {"run": run, "waiting": True}
            continue
        old = core._map(previous.get(tid))
        past_run = old.get("run")
        if old.get("waiting") and isinstance(past_run, list) and past_run[:1] == run[:1]:
            resumed = now
        else:
            # run-identity-exempt: any change to the snapshot restarts the clock, including unparsable run IDs
            resumed = core._ts(old) if past_run == run else None
        progress = core._ts({"ts": thread.get("progress_at")})
        if resumed and (not progress or resumed > progress):
            clocks[tid] = {"run": run, "ts": resumed.isoformat()}
            since, source = resumed, "runnable since"
        else:
            since, source = progress, "last progress"
        if since is None:
            continue
        work = thread.get("work_type", thread["role"])
        limit = _stall_limit(options, work)
        age = (now - since) // timedelta(minutes=1)
        if age >= limit:
            stamp = since.astimezone(timezone.utc).isoformat(timespec="seconds")
            label = core._shown(core._clean_ref(tid), 50)
            key = json.dumps([tid, *run, since.astimezone(timezone.utc).isoformat()], separators=(",", ":"))
            key = f"stall:{key}"
            crossings[key] = f"{label}: no progress for {age} min ({source} {stamp}; {core._shown(work, 50)} limit {limit} min)"
            labels[key] = core._clean_ref(thread["ref"])
    return crossings, clocks, labels


def _managed_tick(core, snapshot, plan, options):
    if plan["closed"]:
        return None
    receipts = core._dispatch_receipts(plan["path"])
    rows = core._item_rows(plan)
    if not rows:
        raise ValueError("give the managed plan its Items table before supervising")
    rows = [row for row in rows if not core.plan_hold(plan, ref=row["id"])]
    if not rows:
        return None
    assigned = {row["id"]: row for row in rows}
    ready = core._ready_items(plan, options, receipts)
    resumable = {dependency for row in core._unreserved_successors(plan, ready, receipts) for dependency in row["after"]}
    completion, verified = [], []
    for t in snapshot["threads"]:
        if "verified" in t:
            event, key = core._lifecycle_event(core._snapshot_lifecycle_event(t), options)
            if core.plan_hold(plan, ref=event["item"], thread=t["id"]):
                continue
            if not receipts.get(key, {}).get("applied") or (event["kind"] == "terminal" and event["item"] in resumable):
                verified.append(f"verified lifecycle: {core._shown(event['item'], 60)} run {core._shown(event['run_id'], 100)}")
            continue
        if core.plan_hold(plan, ref=t["ref"], thread=t["id"]):
            continue
        row = assigned.get(t["ref"])
        run = t.get("run_id")
        if (t["state"] not in core._CLOSED_STATES or t["role"] == "orchestrator" or not row
                or t["id"] not in row["threads"]):
            continue
        done = core._state_kind(row["state"], options) == "done"
        if not isinstance(run, str) or not core._runs.key(run):
            if done:
                continue
            raise ValueError("refresh the managed snapshot with the closed child's verified run_id")
        record = receipts.get(core._completion_key(row["id"], t["id"], run))
        if (record and not record.get("applied")) or (not record and not done):
            completion.append(f"completion: {core._shown(row['id'], 60)} child {core._shown(t['id'], 100)} run {core._shown(run, 100)}")
    pending = bool(core._pending_dispatch(receipts, plan, options))
    if not completion and not verified and not pending and all(core._state_kind(r["state"], options) == "done" for r in rows):
        return None
    return {"completion": completion, "verified": verified, "pending": pending,
            "ready": sorted(row["id"] for row in ready)}


def _run_tick(core, a, ap, now, options, snapshot_path, state_path):
    os.stat(snapshot_path)  # do not create a lock when there is no plan to supervise
    lock_path = state_path + ".lock"
    with core._file_lock(lock_path):
        snapshot = core._read_snapshot(snapshot_path)
        plan_path = snapshot_path.removesuffix(core._THREAD_SNAPSHOT) + ".md"
        try:
            plan = core._read_plan(plan_path)
        except FileNotFoundError:
            plan = {"span": None, "layout": None}
        holds = core.plan_holds(plan)
        if core.plan_hold(plan):
            return [], "; ".join(holds), set(), snapshot["repo"]
        threads = [t for t in snapshot["threads"] if t["state"] not in core._CLOSED_STATES
                   and not core.plan_hold(plan, ref=t["ref"], thread=t["id"])]
        managed = None
        if core._opt_bool(a, "managed"):
            if not plan["span"]:
                raise ValueError("rebuild the managed plan's Current state before supervising")
            managed = _managed_tick(core, snapshot, plan, options["board"])
            if managed is None:
                threads = []
        if not threads and managed is None:
            if holds:
                return [], "; ".join(holds), set(), snapshot["repo"]
            with suppress(FileNotFoundError):
                os.unlink(state_path)
            # Windows cannot unlink an open lock. Try again after closing the handle.
            with suppress(FileNotFoundError, PermissionError):
                os.unlink(lock_path)
        else:
            crossings, decision = _observe_tick(core, a, ap, now, options, snapshot, threads,
                                                plan_path, state_path, managed=managed, snapshot_path=snapshot_path)
            if holds:
                decision = "; ".join([*holds, *([decision] if decision not in ("none", "stop supervision; quiet tick limit reached") else [])])
            return crossings, decision, {thread["id"] for thread in threads}, snapshot["repo"]
    if os.name == "nt":
        with suppress(FileNotFoundError, PermissionError):
            os.unlink(lock_path)
    return [], "stop supervision; all items closed", set(), snapshot["repo"]


def _persist_tick_quality(core, *, state_path, options, plan, snapshot, crossings, stall_labels, now, day, state, new_state):
    claim_rows = {}
    if quality_ledger := options["quality_ledger"]:
        owner = core._owning_thread(plan, snapshot, options["board"]["thread_id_max_chars"])
        claims = [(key, owner, {"classification": "stalled", "ref": stall_labels[key]})
                  for key in crossings if key in stall_labels]
        if claims:
            claim_rows = core._quality_claim_rows(state_path, "stalled-tick", claims, now, day)
        seen = core._map(state.get("quality_claims")).get(day, ())
        seen = {key for key in seen if isinstance(key, str)} if isinstance(seen, list) else set()
        if seen or claim_rows:
            new_state["quality_claims"] = {day: sorted(seen | claim_rows.keys())}
        claim_rows = {key: row for key, row in claim_rows.items() if key not in seen}
    if new_state != state:
        core._atomic_text(state_path, json.dumps(new_state) + "\n", transient=True)
        if note := core._append_quality_claims(quality_ledger, claim_rows.values()):
            print("note: " + note)


def _tick_review_state(core, a, snapshot, threads, options, entries):
    protocol = core._sibling_module("orch_protocol_advisories")
    path, assets = options["ledger"], options["tier_assets"]
    aliases = core._repo_aliases(assets)
    repo = core._alias_repo(snapshot["repo"], aliases)
    targets = {(repo, core._ledger_ref_key(t["ref"])) for t in threads}
    options["rounds"] = {}
    cap = core._sibling_module("orch_review_cap")
    ref_key = lambda ref: cap.cap_ref_key(core, ref)
    # Advisories also cover inactive refs. Keep one copy per round for
    # thread conditions, validating every update before replacing evidence.
    evidence = {}

    def observe():
        for pos, row in protocol.review_entries(entries):
            if row.get("event") == "review-round" and core._repo_identity.matches_row(core, row, {repo}, aliases):
                core._review_rounds.remember_round(core, evidence, ref_key(row.get("ref")), pos, row)
            yield pos, row

    actions = protocol.review_actions(core, a, observe(), targets, assets, options["review"], path, cap_repos={repo})
    for row in evidence.values():
        ref = ref_key(row.get("ref"))
        recorded = options["rounds"].setdefault(ref, [])
        recorded.append((len(recorded) + 1, row))
    return actions


def _observe_tick(core, a, ap, now, options, snapshot, threads, plan_path, state_path, *, managed=None, snapshot_path=None):
    members = sorted([t["id"], t["ref"]] for t in threads)
    state = core._map(core._read_json(state_path)) if os.path.isfile(state_path) else {}
    unchanged = state.get("members") == members
    quiet = state.get("quiet", 0) if unchanged else 0
    last_at = core._ts(state) if unchanged else None
    entries = options.get("child_health_entries")
    skipped = _tick_review_state(core, a, snapshot, threads, options,
                                 entries if entries is not None else core._ledger.backend(options["ledger"]).iter_entries())
    active = _tick_conditions(core, snapshot, threads, options, now)
    cap = core._sibling_module("orch_review_cap")
    for key, _, kind, message in skipped:
        if kind == "review-overrun":
            active.setdefault(f"review-overrun:{cap.cap_ref_key(core, key[1])}", message)
    stalls, clocks, stall_labels = _tick_stalls(core, threads, options, now, core._map(state.get("stall_clocks")))
    active.update(stalls)
    day = core._nudge_day(now, options["board"])
    try:
        plan = core._read_plan(plan_path)
    except FileNotFoundError:  # Threads-only snapshots are supported.
        plan = {"span": None}
    plan_reason = core._plan_refresh_reason(plan, snapshot, options["board"], ap, now)
    plan_key = f"plan-{plan_reason}:{day}" if plan_reason else None
    stale_reminded = state.get("stale_hint_day") == day
    if plan_key and not (plan_reason == "stale" and stale_reminded):
        active[plan_key] = "plan Items need a refresh"
    ready_key = None
    completions = managed["completion"] if managed else []
    verified = managed["verified"] if managed else []
    reconcile = managed["pending"] if managed else False
    recovering = any(key.startswith("orchestrator-quota:") for key in active)
    if managed and managed["ready"] and not recovering and not (completions or verified):
        workers = sorted((t["id"], t["state"]) for t in threads if t["role"] != "orchestrator")
        ready_key = core._transition_key("ready", managed["ready"], workers)
        active[ready_key] = "ready items changed"
    crossings = {k: v for k, v in active.items() if k not in state.get("active", [])}
    interval = options["interval"] * 60
    quiet_spacing = timedelta(seconds=interval - min(options["jitter"], interval // 2))
    if crossings or completions or verified or reconcile:
        quiet, last_at = 0, now
    elif not last_at or now - last_at >= quiet_spacing:
        quiet, last_at = min(quiet + 1, options["quiet"]), now
    new_state = {"ts": last_at.isoformat(), "members": members, "quiet": quiet, "active": list(active)}
    advisories = {f"{kind}:{key}:{run}": message for key, run, kind, message in skipped if kind != "review-overrun"}
    seen = state.get("protocol_advisories")
    unseen = [key for key in advisories if not isinstance(seen, list) or key not in seen]
    shown = core._capped("advisory: " + advisories[key] for key in unseen)
    if advisories:
        new_state["protocol_advisories"] = list(advisories)
    if clocks:
        new_state["stall_clocks"] = clocks
    if stale_reminded or (plan_reason == "stale" and plan_key in crossings):
        new_state["stale_hint_day"] = day
    _persist_tick_quality(
        core, state_path=state_path, options=options, plan=plan, snapshot=snapshot,
        crossings=crossings, stall_labels=stall_labels, now=now, day=day, state=state, new_state=new_state,
    )
    for advisory in shown:
        print(advisory)
    ready = bool(crossings.pop(ready_key, None))
    plan_hint = "; " + core._plan_refresh_action(a, plan_path, plan_reason) if plan_key in crossings else ""
    actions = []
    if any(key.startswith("orchestrator-quota:") for key in crossings):
        route = " from the allowed unbound route" if managed else ""
        actions.append("recover orchestrator quota with exhaust --self" + route
                       + " (references/orchestrator.md#quota-recovery-from-a-tick)" + plan_hint)
    elif crossings:
        tail = "; check activity and confirm stop before any replacement" if crossings.keys() & stalls.keys() else ""
        actions.append(f"wake orchestrator for {len(crossings)} threshold crossing(s){tail}{plan_hint}")
    if verified and not recovering:
        actions.append("run " + core._item_action(a, "lifecycle", plan_path, None, "--snapshot", core._item_action_path(snapshot_path)))
    if completions and not recovering:
        actions.append("route the listed completions to the same-turn item handler with their run IDs")
    if (ready or reconcile) and not recovering and not (completions or verified):
        actions.append("run " + core._orch_command(a, "item", "ready", plan_path, preserve=("assets", "repo")))
    if actions:
        decision = "; then ".join(actions)
        details = [*crossings.values(), *verified, *completions]
        if len(actions) > 1 and len("action: " + decision) > core.PLAN_LINE_MAX:
            return [*actions, *details], "follow the listed actions in order"
        return details, decision
    return [], "stop supervision; quiet tick limit reached" if quiet >= options["quiet"] else "none"


def _conversation_steps(core, a, pdir, assignments):
    alert = assignments[0]
    kind = alert["classification"]
    if kind == "no-thread":
        command = core._conversation_item_action(a, pdir, alert, None, "--thread=<id>", "--thread-harness=<harness>")
        return ["fill <id> and <harness> from the dispatch", *core._conversation_command("Run: ", command)]
    if kind == "cancelled":
        decision = "whether to keep the worker stopped or authorize a replacement"
        return [f"decide {decision}" if alert["owning_thread"] else f"ask the owning orchestrator {decision}"]
    if kind in ("finished-unreported", "not open"):
        command = core._conversation_item_action(a, pdir, alert, None, "--state", "<state>")
        step = ("confirm the outcome and update the item" if kind == "not open" else
                "collect the worker's result and fill <state> with the resulting plan state")
        return [step, *core._conversation_command("Run: ", command)]
    codex = alert.get("harness") == "codex"
    if kind not in ("quota", "failed"):
        if codex:
            thread = shlex.quote(alert["thread"])
            command = f"""codex exec resume -c 'service_tier="<tier>"' {thread} {core._CONTINUE_WORK}"""
            return ["confirm the turn is idle and resume from its original working directory",
                    "Fill <tier> with the current service_tier from orch.py select.",
                    *core._conversation_command("Run: ", command),
                    "Close stdin with < /dev/null for a headless continuation."]
        return [f"resume the worker with {core._CONTINUE_WORK}"]

    if kind == "quota":
        reset = f" (reset {alert['reset_at']})" if "reset_at" in alert else ""
        steps = [f"confirm the worker is still stopped on quota{reset}. Re-select with the command below"]
    else:
        steps = ["confirm the worker is still stopped. If the failure reports quota, record the limit and prefer an in-place switch"]
    assets = core._opt_str(a, "assets")
    assets_args = ["--assets", os.path.abspath(os.path.expanduser(assets))] if assets else []
    exhaust = "orch.py exhaust " + shlex.join(["<provider>", "<error>", *assets_args])
    steps.append("If the quota stop is unrecorded, fill <provider> with the provider instance and <error> with the run error.")
    steps.append("Run exhaust before selecting, or omit the exhausted pairs from <available>.")
    steps.extend(core._conversation_command("Exhaust: ", exhaust))
    select_args = ["--role", "<role>", "--complexity", "<complexity>", "--risk", "<risk>",
                   "--available", "<available>", "--ref", alert["item"], *assets_args]
    steps.extend(core._conversation_command("Select: ", "orch.py select " + shlex.join(select_args)))
    steps.append("Fill <role>, <complexity>, and <risk> from the dispatch. Fill <available> with discovery's comma-separated "
                 "provider:model pairs or @file. Carry over dispatch-specific flags and follow select's action.")
    if codex:
        steps.append("After an in-place Codex selection, resume the same ID from its original working directory with --model, model_reasoning_effort and service_tier from select.")
        steps.append("Apply the selected option through this harness. If none can continue this session, follow the selection action.")
    elif kind == "quota":
        steps.append(f"If select permits a switch in place, switch the worker to the selected model and send {core._CONTINUE_WORK}")
    else:
        steps.append(f"If the failure reports quota and select permits a switch in place, switch the worker and send {core._CONTINUE_WORK}")
    steps.append("If select permits a launch and a new thread is needed, relaunch the assignment using the handoff below.")
    steps.append("After relaunch, fill <worker-id> from Worker ID and <new-id> and <harness> from the replacement.")
    for assignment in assignments[:None if core._FULL else core.CAP]:
        handoff = core._conversation_item_action(a, pdir, assignment, "handoff", "--only", assignment["item"])
        steps.extend(core._conversation_command("Handoff: ", handoff))
        record = core._conversation_item_action(a, pdir, assignment, None, "--replace-thread=<worker-id>", "--thread=<new-id>",
                                           "--thread-harness=<harness>")
        steps.extend(core._conversation_command("Record: ", record))
    if not core._FULL and len(assignments) > core.CAP:
        steps.append(core._more(len(assignments) - core.CAP))
        steps.extend([
            "Find remaining assignments in data.plans from board --json (16 KB per page by default) and repeat their handoff and replacement.",
            "Use --repo OWNER/REPO to scope the search and --exceptions for exception-only scans.",
            "Keep the same filters and pass --cursor <next_cursor> until next_cursor is null or absent. Restart without --cursor if it is stale.",
        ])
    return steps


def _conversation_groups(alerts, claimed, day):
    groups = {}
    for alert in alerts:
        owner, tid = alert["owning_thread"], alert["thread"]
        recipient = owner or [alert["plan"]]
        if alert["classification"] == "not open":
            key = json.dumps(["not open", alert["plan"], alert["item"]])
        else:
            key = json.dumps([recipient, tid] if tid else [recipient, alert["plan"], alert["item"]])
        if claimed.get(key) != day:
            groups.setdefault(owner, {}).setdefault(key, []).append(alert)
    return groups


def _claim_conversations(core, state_path, alerts, now, day, mine, quality_ledger=None, item_labels=None):
    with core._file_lock(state_path + ".lock"):
        claimed = core._read_nudge_days(state_path)
        eligible = (r for r in alerts if mine is None or r["owning_thread"] == mine)
        groups = _conversation_groups(eligible, claimed, day)
        selected = {}
        limit = None if core._FULL else core.CAP
        for owner, records in list(groups.items())[:limit]:
            selected[owner] = dict(list(records.items())[:limit])
            for key in selected[owner]:
                claimed[key] = day
        state = {"days": {k: d for k, d in claimed.items() if d >= day},
                 "observed_at": now.isoformat(), "alerts": alerts}
        core._atomic_text(state_path, json.dumps(state, ensure_ascii=False) + "\n")
        if quality_ledger:
            claims = [(f"{key}:{alert['plan']}:{alert['item']}", owner,
                       {"classification": "stalled", "ref": item_labels[alert["plan"], alert["item"]]})
                      for owner, records in selected.items() for key, assignments in records.items()
                      for alert in assignments if alert["classification"] == "stalled"]
            if claims:
                rows = core._quality_claim_rows(state_path, "stalled-tick", claims, now, day)
                if note := core._append_quality_claims(quality_ledger, rows.values()):
                    print("note: " + note)
    return groups, selected


def _conversation_refresh(core, unobserved, budget, partial):
    labels = [shlex.quote(tid) for tid in unobserved]
    prefix = "refresh the snapshot to include " if partial else "provide verified observations for "
    suffix = " and rerun tick"
    if core._FULL:
        return prefix + ", ".join(labels) + suffix
    for n in range(min(core.CAP, len(labels)), 0, -1):
        extra = f" ({core._more(len(labels) - n)})" if n < len(labels) else ""
        message = prefix + ", ".join(labels[:n]) + extra + suffix
        if len(message) <= budget:
            return message
    extra = f" ({core._more(len(labels) - 1)})" if len(labels) > 1 else " (rerun with --full for the complete ID)"
    width = max(1, budget - len(prefix + extra + suffix))
    return prefix + core._shown(labels[0], width) + extra + suffix


def _active_worker_ids(core, pdir, options):
    ids = set()
    for _, path, _ in core._board_paths(pdir, os.listdir(pdir)):
        if path:
            with suppress(OSError, ValueError, core.PauseStateError):
                plan = core.read_pause_plan(path)
                items = core._active_conversation_items(core._item_rows(plan), options)
                ids.update(tid for item in items.values() for tid in item["threads"])
    return ids


def _print_conversation_groups(core, a, pdir, groups, selected):
    extra_owners = len(groups) - len(selected)
    remaining = bool(extra_owners)
    for owner, records in selected.items():
        print(f"orchestrator: {owner or 'unassigned'}")
        for assignments in records.values():
            alert = assignments[0]
            location = f"{core._shown(alert['plan'], 60)}/{alert['item']}"
            if len(assignments) > 1:
                location += f" (+{len(assignments) - 1} assignments)"
            evidence = ""
            if alert["classification"] == "stalled":
                evidence = f" (last activity {alert['last_activity_at']}; limit {alert['stall_minutes']} min)"
            first, *steps = _conversation_steps(core, a, pdir, assignments)
            if alert["classification"] == "not open":
                print(f"  {location} | not open: {first}")
            else:
                print(f"  {alert['classification']}{evidence} for {location}: {first}")
            for line in core._capped(f"Worker ID: {tid}" for tid in dict.fromkeys(
                    row["thread"] for row in assignments if row["thread"])):
                print("    " + line)
            for step in steps:
                print("    " + step)
        if overflow := len(groups[owner]) - len(records):
            remaining = True
            print("  " + core._more(overflow))
        print("  action: follow these recovery steps" if a.mine else
              f"  action: send these steps to {shlex.quote(owner)}" if owner else
              "  action: add Owner thread: <id> to each listed plan with its orchestrator's ID and rerun tick")
    if extra_owners:
        print(core._more(extra_owners))
    return remaining


def _batch_tick(core, a, ap, pdir, options):
    now = core.get_now(core._opt_str(a, "now"))
    try:
        max_id_chars = options["board"]["thread_id_max_chars"]
        if a.harness:
            wanted_ids = _active_worker_ids(core, pdir, options["board"]) if a.harness == "codex" else None
            threads, notes, listing = core._adapt_listings(a.harness, a.snapshot, max_id_chars, wanted_ids)
        else:
            data = core._read_json(os.path.expanduser(a.batch_snapshot))
            threads, notes = core._conversation_snapshot(data, max_id_chars)
            listing = core._map(data.get("listing"))
            if notes and listing.get("coverage") == "open":
                listing = {}
    except (ValueError, OSError) as exc:
        decision = str(exc) if type(exc) is ValueError else "provide readable conversation snapshot JSON"
        print("error: 1 problem(s); action: " + decision)
        return 1
    try:
        item_labels = {} if options["quality_ledger"] else None
        paused = {}
        unreadable = []
        observations = list(core._conversation_observations(pdir, threads, options, now, listing, item_labels,
                                                          paused=paused, unreadable=unreadable))
        notes.extend(core._capped(core.pause_read_note(path) for path in unreadable))
        alerts = [row for row in observations if row["classification"] in core._CONVERSATION_ALERTS]
        day = core._nudge_day(now, options["board"])
        groups, selected = _claim_conversations(core, os.path.join(pdir, core._CONVERSATION_STATE), alerts, now, day, a.mine,
                                                 options["quality_ledger"], item_labels)
    except (ValueError, OSError, TypeError):
        print("error: 1 problem(s); action: restore access to valid plan and conversation tick state")
        return 1
    if a.mine is not None:
        observations = [r for r in observations if r["owning_thread"] == a.mine]
    summary = {}
    for row in observations:
        kind = row["classification"]
        summary[kind] = summary.get(kind, 0) + 1
    print("conversations: " + ", ".join(f"{count} {kind}" for kind, count in sorted(summary.items())) if summary else
          "conversations: no in-progress items")
    for note in notes:
        print("note: " + note)
    remaining = _print_conversation_groups(core, a, pdir, groups, selected)
    decisions = list(dict.fromkeys(hold for owner, holds in paused.items() if a.mine is None or a.mine == owner for hold in holds))
    health = core._sibling_module("orch_child_health")
    try:
        summaries = health.tick_batch(core, a, pdir, options, now)
    except (OSError, ValueError, core.PauseStateError):
        summaries = []
        print("note: unable to read child health evidence; restore ledger access and rerun tick")
    for line in health.lines(core, summaries):
        print(line)
    if any(row["alert"] for row in summaries):
        decisions.append(health.ACTION)
    if selected:
        decisions.append("follow the listed recovery steps" if a.mine else "route the listed blocks")
    if remaining:
        decisions.append("rerun with --full to claim the remaining blocks and steps")
    unobserved = list(dict.fromkeys(r["thread"] for r in observations if r["classification"] == "unobserved"))
    if unobserved:
        budget = core.PLAN_LINE_MAX - len("action: " + "; ".join(decisions + [""]))
        partial = listing.get("coverage") == "partial" and any(tid not in threads for tid in unobserved)
        decisions.append(_conversation_refresh(core, unobserved, budget, partial))
    elif listing.get("coverage") == "partial":
        decisions.append("refresh the snapshot with the remaining open listing pages and rerun tick")
    active = {row["thread"] for row in observations if row["thread"] in threads
              and row["classification"] not in ("finished-unreported", "not open", "cancelled")}
    if options.get("worktrees_advisory"):
        decisions.append(options["worktrees_advisory"])
    if tier_actions := core._tick_tier_actions(a, ap, options, now, active):
        core._print_tier_actions(tier_actions, then="; ".join(decisions) or None)
    else:
        core._action("; ".join(decisions) or "none")
    return 0


def tick_cmd(core, a):
    core._begin(a)
    ap = core._opt_str(a, "assets") or core.def_assets()
    assets = core._assets_at(ap)
    policy = core._project_options(core._opt_str(a, "repo"))
    options = _tick_options(core, assets, policy)
    options.update(tier_assets=assets, tier_policy=policy)
    options["board"] = core._board_options(assets, policy)
    options["worktrees_advisory"] = core._sibling_module("orch_worktrees").worktree_advisory(core, core._opt_str(a, "repo"), assets, policy)
    options["ledger"] = core.def_ledger(ap)
    options["quality_ledger"] = core._quality_claim_ledger(ap, assets, core._opt_str(a, "repo"))
    if a.mine is not None and not core._thread_id(a.mine, options["board"]["thread_id_max_chars"]):
        core._action("pass a valid owner conversation ID with --mine")
        return 1
    if core._opt_bool(a, "managed") and (a.harness or a.batch_snapshot or len(a.snapshot) != 1
                                      or not a.snapshot[0].endswith(core._THREAD_SNAPSHOT)):
        core._action("use tick --managed with the single plan's <slug>.threads.json snapshot")
        return 1
    if a.harness or a.batch_snapshot:
        if (a.harness and (a.batch_snapshot or not a.snapshot)) or (a.batch_snapshot and a.snapshot):
            core._action("choose tick --snapshot FILE or tick --from HARNESS LISTING...")
            return 1
        return _batch_tick(core, a, ap, core._plans_dir(a, ap), options)
    if len(a.snapshot) != 1 or a.plans_dir or a.mine is not None:
        core._action("pass tick <snapshot> or tick --plans-dir <dir> --snapshot <file>")
        return 1
    path = os.path.realpath(os.path.expanduser(a.snapshot[0]))
    state = path.removesuffix(core._THREAD_SNAPSHOT) + ".tick.json"
    try:
        now = core.get_now(core._opt_str(a, "now"))
        health = core._sibling_module("orch_child_health")
        try:
            summaries = health.tick_snapshot(core, path, options, now)
        except (OSError, ValueError, core.PauseStateError):
            summaries = []
            print("note: unable to read child health evidence; restore ledger access and rerun tick")
        crossings, decision, active, repo = _run_tick(core, a, ap, now, options, path, state)
        tier_actions = core._tick_tier_actions(a, ap, options, now, active, repo)
    except ValueError as exc:
        print("error: 1 problem(s); action: " + (str(exc) if type(exc) is ValueError else "repair invalid tick or thread JSON"))
        return 1
    except (OSError, TypeError):
        print("error: 1 problem(s); action: restore access to valid tick and thread state files")
        return 1
    for line in health.lines(core, summaries):
        print(line)
    if any(row["alert"] for row in summaries):
        decision = health.ACTION if decision in ("none", "stop supervision; quiet tick limit reached", "stop supervision; all items closed") else decision + "; " + health.ACTION
    for detail in core._capped(crossings):
        print("crossing: " + detail)
    if options["worktrees_advisory"]:
        decision = (decision + "; " if decision != "none" else "") + options["worktrees_advisory"]
    if tier_actions:
        core._print_tier_actions(tier_actions, then=decision if decision != "none" else None)
    else:
        core._action(decision)
    return 0


def _rebalance_ranks(core, ctx, offered, current, floors):
    models_by_effort = {}
    for _, pair, effort in current:
        models_by_effort.setdefault(effort, set()).add(pair.partition(":")[2])
    pairs = offered | {pair for _, pair, _ in current}
    ranks, targets = {}, {}
    for effort, models in models_by_effort.items():
        eligible, _, _ = core.rank_candidates(
            sorted(pair for pair in pairs if pair.partition(":")[2] in models), ctx,
            floor=0, floors=floors, task_floor=floors["T3"], order="provider", fixed_effort=effort,
        )
        for row in eligible:
            ranks[row["pair"], effort] = row["key"]
            if row["pair"] in offered:
                targets.setdefault((row["model"]["id"], effort), row)
    return ranks, targets


def rebalance_cmd(core, a):
    core._begin(a)
    ap = core._opt_str(a, "assets") or core.def_assets()
    assets = core._assets_at(ap, validate="providers")
    policy = core._project_options(core._opt_str(a, "repo"))
    mode = core._process_choice(policy, "Rebalance", core._preference(assets, "rebalance"), "suggest")
    if mode == "off":
        print("ok: rebalancing is off")
        return 0
    try:
        threads = core._read_snapshot(os.path.expanduser(a.snapshot))["threads"]
    except (ValueError, OSError):
        print("error: 1 problem(s); action: provide a readable thread snapshot for rebalance")
        return 1
    catalog = core.load_catalog_with_local(core._opt_str(a, "catalog") or core.DEF_CATALOG, ap)
    available = [pair.strip() for pair in a.available.split(",") if pair.strip()]
    if not available or core.bad_available_entries(available, catalog):
        print("error: 1 problem(s); action: pass valid --available provider:model pairs")
        return 1
    offered = set()
    for pair in available:
        provider, _, model = pair.partition(":")
        if known := core.resolve_implementer(catalog, model):
            offered.add(f"{provider}:{known['id']}")
    current = []
    for thread in threads:
        selection = core._parse_pme(thread.get("current"), allow_slash=True)
        if not selection or thread["state"] not in ("running", "waiting", "idle"):
            continue
        provider, model, effort = selection
        if known := core.resolve_implementer(catalog, model):
            current.append((thread, f"{provider}:{known['id']}", effort))
    overrides = core._preference(assets, "tier_floors")
    overrides = {} if overrides is None else overrides
    if not isinstance(overrides, dict) or any(k not in core.FLOORS or type(v) not in (int, float) or not 0 <= v <= 100 for k, v in overrides.items()):
        print("error: 1 problem(s); action: fix preferences.tier_floors in assets.yaml")
        return 1
    floors = {**core.FLOORS, **overrides}
    # Rebalance compares pools across threads without task context or ledger history.
    ctx = core.RankingContext(catalog, assets, core.get_now(core._opt_str(a, "now")), role=None)
    ranks, targets = _rebalance_ranks(core, ctx, offered, current, floors)
    moves = []
    for thread, pair, effort in current:
        target = targets.get((pair.partition(":")[2], effort))
        key = ranks.get((pair, effort))
        if not target or (key is not None and target["key"] >= key):
            continue
        can_switch = mode == "auto" and thread.get("can_switch") is True
        automatic = can_switch and thread["state"] == "idle"
        change = "move" if automatic else "wait until idle" if can_switch else "suggest"
        move = f"{change}: {core._shown(core._clean_ref(thread['id']), 50)} -> {core._shown(target['pair'], 110)}@{effort}"
        moves.append(({"ref": thread["ref"], "thread": thread["id"]}, (automatic, move)))
    ready, holds = core.partition_paused_work(a, ap, moves)
    moves = [move for _, move in ready]
    if not moves:
        if holds:
            for hold in core._capped(holds[1:]):
                print("note: " + hold)
            core._action(holds[0])
        else:
            print("ok: no better instance for any active thread")
        return 0
    for hold in holds:
        print("note: " + hold)
    for line in core._capped([line for _, line in sorted(moves, key=lambda m: not m[0])]):
        print(line)
    if any(auto for auto, _ in moves):
        core._action("apply the marked moves on idle threads and preserve model and effort")
    else:
        core._action("suggest the listed instance changes; preserve model and effort")
    return 0
