"""Read-only recovery actions for review steps missing from the ledger."""

import shlex


def review_actions(core, a, entries, targets, assets, options, ledger):
    blocking_classes = core._review_rounds.REVIEW_BLOCKING_CLASSES

    aliases = core._repo_aliases(assets)
    threshold = core._escalation_prefs(assets)["findings"]
    rounds, selections, escalations, redesigns = {}, {}, {}, set()
    for pos, row in entries:
        repo = core._alias_repo(row.get("repo"), aliases)
        key = repo, core._ledger_ref_key(row.get("ref"))
        if key not in targets:
            continue
        event, run = row.get("event"), row.get("run_id")
        if event == "review-round" and isinstance(run, str) and core.RUN_ID.fullmatch(run):
            recorded = rounds.setdefault(key, {})
            recorded[run] = (recorded.get(run, (pos,))[0], row)
        elif event in ("select", "escalate") and core._entry_role(row) == "implementer":
            if event == "escalate":
                escalations[key] = pos
            else:
                rung = row.get("effective") or row.get("requested")
                if not rung and all(isinstance(row.get(k), str) for k in ("provider", "model", "effort")):
                    rung = f"{row['provider']}:{row['model']}@{row['effort']}"
                if parts := core._parse_pme(rung, allow_slash=True):
                    selections[key, parts[1]] = (row, rung)
                    if isinstance(model := row.get("model"), str):
                        selections[key, model] = (row, rung)
        elif event == "friction":
            note = row.get("note")
            if isinstance(run, str) and isinstance(note, str) and note.startswith("redesign: ") and note[10:].strip():
                redesigns.add((key, run))

    available = core._review_discovery(a)
    actions = []
    for key, recorded in rounds.items():
        repo, _ = key
        totals = {}
        for number, (run, (pos, row)) in enumerate(recorded.items(), 1):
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
