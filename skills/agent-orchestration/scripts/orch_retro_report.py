"""Read-only retrospective report over one ledger snapshot."""

_COMMON = ("event", "repo", "ts")
_ITEM = ("ref", "issue", "severity", "risk", "effort", "thread")
_OCCURRENCE = (*_ITEM, "category", "component", "unlinked")
_DISPATCH = (*_ITEM, "needs_owner", "hold_dedupe_minutes")
_FIELDS = {
    "select": (*_ITEM, "role"),
    "complete": (*_OCCURRENCE, "role", "select_missing", "outcome", "failure_class"),
    "friction": _OCCURRENCE,
    "failure": _OCCURRENCE,
    "filing": (*_ITEM, "rows", "released", "cap_exempt"),
    "retro": ("phase", "claim", "deferred"),
    "retro-upstream": _ITEM,
    "review-round": (*_ITEM, "run_id", "delta_from"),
    "escalate": _ITEM,
    "gate": (*_ITEM, "gate", "reason", "component"),
    "dispatch": _DISPATCH,
    "dispatch-hold": _DISPATCH,
    "dispatch-exempt": _DISPATCH,
}


def _report_entries(core, path, *, full):
    for pos, row in core._ledger.backend(path).iter_entries(strict=True):
        event = row.get("event")
        # Keep gates for the retro gate-friction report.
        if (event != "gate" and event in core._ledger.REPO_OPTIONAL_EVENTS
                or event == "friction" and row.get("signature")):
            continue
        fields = _FIELDS.get(event, ()) if isinstance(event, str) else ()
        if full and event == "friction":
            fields += ("note", "error_excerpt")
        yield pos, {key: row[key] for key in (*_COMMON, *fields) if key in row}


def _retro_print_friction(core, rows, name, since, backlog=""):
    linked = sum(bool(row.get("issue")) for row in rows)
    print(f"friction: {len(rows)} new row(s) for {name} since "
          + (f"the retro of {since}" if since else "the first row (no retro logged)")
          + (f" | {linked} already linked" if linked else "")
          + (f" | {backlog}" if backlog else ""))
    sev = {s: sum(1 for r in rows if r.get("severity") == s) for s in core.SEVERITIES}
    cats = {}
    for r in rows:
        cats[str(r.get("category"))] = cats.get(str(r.get("category")), 0) + 1
    if rows:
        print("severity: " + ", ".join(f"{s} {n}" for s, n in sev.items() if n))
        print("category: " + ", ".join(core._capped(f"{c} {n}" for c, n in sorted(cats.items(), key=lambda kv: (-kv[1], kv[0])))))
    if unknown := cats.get("unknown", 0):
        print(f"unknown: {unknown}/{len(rows)} ({unknown / len(rows):.0%})")
    if core._FULL:
        for r in rows:
            excerpt = f" — {r['error_excerpt']}" if r.get("error_excerpt") else ""
            linked_note = " (already linked)" if r.get("issue") else ""
            print(f"  row {r['line']}: {r.get('ts')} {r.get('severity')} {r.get('category')} {r.get('ref')}: "
                  f"{r.get('note')}{excerpt}{linked_note}")
    return unknown


def show(core, a, assets, ap, ledger_path, repo, now, cfg, *, policy, aliases, routes, claim, archive):
    try:
        entries = list(_report_entries(core, ledger_path, full=core._FULL))
    except (OSError, UnicodeError):
        core._action("restore access to the retro ledger and rerun retro-check")
        return 1
    retro = core._sibling_module("orch_retro")
    events = core._retro_events(ledger_path, repo, entries=entries)
    name = core._shown(repo)
    marker, since, rows, cutoff = candidate_rows(core, a, ledger_path, repo, now, routes, entries, events, claim)
    gate_friction = core._report_gate_friction(ledger_path, repo, core._ts({"ts": since}), cfg, routes=routes, entries=entries)
    started = core._live_retro_start(marker, now)
    if claim and (not started or marker.get("claim") != claim):
        core._action("pass the active retro's --claim or start a fresh retro")
        return 1
    if not claim and _report_retro_progress(core, retro, events, now, started):
        return 0
    gaps = core._report_ledger_gaps(ledger_path, core._plans_dir(a, ap), repo, aliases, cutoff, entries=entries)
    drops = core._report_ledger_drops(ledger_path, repo, aliases, now, assets, policy, entries=entries)
    audit = core._ledger_audit_action(gaps, drops)
    tail = "; follow ledger-check for the reported audit findings" if audit else ""
    backlog = (core._sibling_module("orch_backlog").retro_advice(core, a, assets, ap, now, repo, entries, rows)
               if rows or events else "")
    if _retro_print_friction(core, rows, name, since, backlog):
        tail += "; classify unknown friction when grouping evidence for filing"
    if gate_friction:
        tail += "; review gate clears in the next retro (history --gates)"
    if claim:
        return _archive_retro_action(core, archive, claim,
                                     "inspect this claim's unlinked friction and reserve each verified group before filing" + tail)
    urgent = retro._urgent_rows(core, rows, cfg)
    bands = "/".join(core.SEVERITIES[:retro.RETRO_BYPASS[cfg["urgent"]]])
    if core._retro_due(rows, cfg):
        if core._retro_gap(marker, since, rows, now, cfg, tail):
            return 0
        why = f"{len(rows)} new friction row(s)" + (f", {urgent} {bands}" if urgent else "")
        return _archive_retro_action(
            core, archive, since,
            f"run retro for {name} ({why}) in a fresh session on a clean worktree at origin/main (T3 Code: run_scheduled_task_now "
            f"on the repo's retro task), scoped to threads and ledger rows since {since or 'the first row'} (references/improvement.md){tail}")

    levels = f", no {bands}; a retro starts at {retro.RETRO_MIN_ROWS} or any {bands}" if bands else f"; a retro starts at {retro.RETRO_MIN_ROWS} rows"
    status = f"no retro for {name} yet ({len(rows)} new friction row(s){levels})"
    if audit or gate_friction:
        core._action((f"{audit}; " if audit else "") + status + (
            "; review gate clears in the next retro (history --gates)" if gate_friction else ""))
    else:
        print(f"ok: {status}")
    return 0


def _archive_retro_action(core, archive, ref, decision):
    if archive is not None:
        archive(decision, ref)
    core._action(decision)
    return 0


def _report_retro_progress(core, retro, events, now, started):
    exempt = {row["ref"] for row in retro._recent_retro_dispatches(core, events, now) if row["event"] == "dispatch-exempt"}
    if exempt:
        print(f"exempt dispatches: {len(exempt)} in the last 24 h")
    if started:
        core._retro_running(started)
    return bool(started)


def candidate_rows(core, a, ledger_path, repo, now, routes, entries, events, claim=None):
    marker, since, rows, cutoff = core._retro_state(ledger_path, repo, routes, entries=entries)
    occupied = core._retro_linked_rows(events, core._closed_issues(a), now)
    rows = [row for row in rows if row["line"] not in occupied
            and (not claim or not marker or row["line"] < marker["line"])]
    return marker, since, rows, cutoff
