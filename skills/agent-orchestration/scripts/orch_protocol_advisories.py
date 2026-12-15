"""Read-only recovery actions for review steps missing from the ledger."""

import shlex


def review_entries(entries):
    """Preserve physical positions for cap history, recovery actions and board selections."""
    for pos, row in entries:
        if row.get("event") in ("review-round", "review-cap", "select", "escalate", "friction"):
            yield pos, row


def _canonical_runs(core, row):
    return {key: core._legacy_run_id(value) if key in ("run_id", "worker_run") else value
            for key, value in row.items()}


def review_actions(core, a, entries, targets, assets, options, ledger, *, cap_repos=()):
    blocking_classes = core._review_rounds.REVIEW_BLOCKING_CLASSES

    aliases = core._repo_aliases(assets)
    cap = core._sibling_module("orch_review_cap")
    targets = {(repo, cap.cap_ref_key(core, ref)) for repo, ref in targets}
    threshold = core._escalation_prefs(assets)["findings"]
    rounds, selections, escalations, redesigns, decisions = {}, {}, {}, set(), {}
    for pos, row in entries:
        repo = core._alias_repo(row.get("repo"), aliases)
        key = repo, cap.cap_ref_key(core, row.get("ref"))
        row = _canonical_runs(core, row)
        event, run = row.get("event"), row.get("run_id")
        if key not in targets and not _cap_row(cap_repos, key, event):
            continue
        if event == "review-round":
            recorded = rounds.setdefault(key, {})
            identity = _round_identity(core, run, pos)
            recorded[identity] = (recorded.get(identity, (pos,))[0], row)
        elif event == "review-cap":
            decisions[key] = row
        elif event in ("select", "escalate") and core._entry_role(row) == "implementer":
            if event == "escalate":
                escalations[key] = pos
            else:
                _remember_review_selection(core, selections, key, row)
        elif event == "friction":
            note = row.get("note")
            if isinstance(run, str) and isinstance(note, str) and note.startswith("redesign: ") and note[10:].strip():
                redesigns.add((key, run))

    available = core._review_discovery(a)
    actions = []
    for key in dict.fromkeys((*rounds, *decisions)):
        repo, ref = key
        recorded = rounds.get(key, {})
        cap_steps, governed = _review_cap_actions(core, a, key, recorded, decisions.get(key, {}), options, ledger)
        actions.extend(cap_steps)
        if governed or key not in targets:
            continue
        totals = {}
        for run, (number, row) in zip(recorded, cap.numbered_rounds((r for _, r in recorded.values()), options)):
            pos = recorded[run][0]
            if isinstance(run, int):
                continue
            ref = row["ref"]
            if core._review_outcome(row, number, options) == "redesign" and (key, run) not in redesigns:
                command = core._orch_command(
                    a, "log", "--event", "friction", "--ref", ref, "--run-id", run, "--repo", repo, "--ledger", ledger,
                    preserve=("assets",),
                )
                note = shlex.quote("redesign: ") + '"${REDESIGN_REF_OR_SCOPE_CUT:?set the issue ref or scope cut}"'
                actions.append((key, run, "redesign", f"redesign {run}: record the issue ref or scope cut; run: {command} --note {note}"))
            implementer = row.get("implementer")
            if pos <= escalations.get(key, -1) or not isinstance(implementer, str) or not implementer:
                continue
            counts = core._map(row.get("finding_classes"))
            count = sum(counts[k] for k in blocking_classes if core._is_int(counts.get(k)) and counts[k] > 0)
            if count:
                total = totals.get(implementer, (0, None, None))[0] + count
                totals[implementer] = total, run, ref
        for implementer, (total, run, ref) in totals.items():
            if total < threshold:
                continue
            selected, rung = selections.get((key, implementer), ({}, None))
            command = core._orch_command(
                a, "escalate", "--role", "implementer", "--ref", ref, "--current", rung or "$CURRENT_RUNG",
                "--cause", "findings", "--findings", total, "--complexity", selected.get("complexity") or "$TASK_COMPLEXITY",
                "--risk", selected.get("risk") or core._opt_str(a, "risk") or "$TASK_RISK",
                "--available", ",".join(available or []) or "$AVAILABLE_MODELS",
                "--repo-name", repo, "--ledger", ledger, preserve=("assets", "catalog"),
            )
            missing = {"CURRENT_RUNG": "provider:model@effort for the implementer",
                       "TASK_COMPLEXITY": "task complexity", "TASK_RISK": "task risk",
                       "AVAILABLE_MODELS": "current provider:model discovery"}
            for name, hint in missing.items():
                command = command.replace(shlex.quote("$" + name), '"${' + name + ':?set ' + hint + '}"')
            actions.append((key, run, "escalate", f"{run} for {ref}; run: {command}"))
    return actions


def _review_cap_actions(core, a, key, recorded, decision, options, ledger):
    cap = core._sibling_module("orch_review_cap")
    actions = []
    repo, ref = key
    maximum = options["max_rounds"]
    final = recorded.get(decision.get("worker_run"), (None, {}))[1]
    outcome = final.get("cap_decision") or decision.get("decision")
    ordinary = cap.ordinary_rounds((row for _, row in recorded.values()), options)
    if ordinary > maximum:
        message = f"{ref}: {ordinary} review rounds exceed cap {maximum}"
        actions.append((key, str(ordinary), "review-overrun", message))
    latest = next(reversed(recorded.values()), (None, {}))[1]
    if outcome or (ordinary >= maximum and core._review_outcome(latest, ordinary, options)
                   not in ("clean", "nonblocking")):
        status = outcome or "decision needed"
        command = cap.cap_command(core, a, latest.get("ref", ref), repo, core._opt_str(a, "repo"), "--ledger", ledger)
        actions.append((key, status, "review-cap", f"{ref}: review cap {status}; run {command}"))
    return actions, bool(outcome) or ordinary >= maximum


def _remember_review_selection(core, selections, key, row):
    rung = row.get("effective") or row.get("requested")
    if not rung and all(isinstance(row.get(k), str) for k in ("provider", "model", "effort")):
        rung = f"{row['provider']}:{row['model']}@{row['effort']}"
    if parts := core._parse_pme(rung, allow_slash=True):
        selections[key, parts[1]] = (row, rung)
        if isinstance(model := row.get("model"), str):
            selections[key, model] = (row, rung)


def _cap_row(repos, key, event):
    repo, ref = key
    return ref and repo in repos and event in ("review-round", "review-cap")


def _round_identity(core, run, position):
    return run if isinstance(run, str) and core.RUN_ID.fullmatch(run) else position
