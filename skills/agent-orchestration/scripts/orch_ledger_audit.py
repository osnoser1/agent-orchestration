"""Ledger audits and gate history."""

from datetime import timedelta
from statistics import median

def _gate_history(core, a, ledger_path, assets_path):
    since = core._ts({"ts": core._opt_str(a, "since")}, require_offset=True)
    if core._opt_str(a, "since") is not None and since is None:
        core._action("pass an ISO timestamp with a UTC offset to --since")
        return 1
    repo = core._opt_str(a, "repo")
    if repo is not None:
        if not core._typed_process_field("Repo-name", repo):
            core._action("pass a canonical repository name or alias to --repo")
            return 1
        repo = core._alias_repo(core._repo_key(repo), core._repo_aliases(core._assets_at(assets_path)))
    try:
        stats = core._gate_stats(ledger_path, since=since, repo=repo, ref=core._opt_str(a, "ref"))
    except (OSError, UnicodeError):
        core._action("restore access to the ledger and rerun history --gates")
        return 1
    for gate, metrics in sorted(stats.items()):
        holds, auto, manual, unclassified, waits = (metrics[k] for k in ("holds", "auto", "manual", "unclassified", "waits"))
        wait = f"{median(waits):g}s" if waits else "n/a"
        unchanged = f" ({metrics['unchanged']} unchanged-input)" if metrics["unchanged"] else ""
        unknown = f", unclassified {unclassified}" if unclassified else ""
        print(f"{gate}: holds {holds}, auto-resolved {auto}, manually cleared {manual}{unchanged}{unknown}, "
              f"open {holds - auto - manual - unclassified}, median wait {wait}")
    print("ok: gate history" if stats else "ok: no gate holds in this window")
    return 0


def _ledger_active_attempts(core, pdir, repo, aliases, last_row, finished_at, selections, note):
    active = {}
    for plan, snap in core._snapshots(pdir, repo, aliases):
        if snap is None:
            note("unreadable thread snapshot(s)", core._shown(plan, 50))
            continue
        name = core._alias_repo(snap["repo"], aliases)
        for thread in snap["threads"]:
            key = (name, core._clean_ref(thread["ref"]), thread["role"])
            if thread["state"] in core._OPEN_STATES:
                active[key] = active.get(key, 0) + 1
            if thread["state"] == "queued":
                continue
            observed = core._ts({"ts": thread.get("progress_at") or snap.get("updated_at")})
            current = thread["state"] in core._OPEN_STATES or last_row < 0 or (observed and finished_at and observed > finished_at)
            if key not in selections and current:
                note("delegation(s) without a select", f"{core._shown(plan, 50)}: {key[1]} ({key[2]})")
    return active


def _ledger_gaps(core, path, pdir, repo, aliases, cutoff=(-1, None), *, entries=None):
    opens, selections, findings = {}, set(), {}
    last_row, finished_at = cutoff

    def note(reason, detail):
        findings.setdefault(reason, []).append(detail)

    for pos, row in (core._ledger.backend(path).iter_entries(strict=True) if entries is None else entries):
        if row.get("event") in core._ledger.REPO_OPTIONAL_EVENTS:
            continue
        name = row.get("repo")
        mapped = core._alias_repo(name, aliases)
        if pos > last_row and core._suspicious_repo(name):
            label = core._shown(name, 50) if isinstance(name, str) and not core._PATHISH.search(name) else "<missing or path>"
            if not repo or mapped == repo:
                note("row(s) with suspicious repo", f"row {pos + 1}: {label}")
            elif core._suspicious_repo(mapped):
                note("row(s) with unaliased suspicious repo", f"row {pos + 1}: {label}")
        if repo and mapped != repo or row.get("event") not in ("select", "complete"):
            continue
        ref = row.get("ref")
        if pos > last_row and row.get("select_missing") is True and row["event"] == "complete":
            note("complete(s) without a select", f"row {pos + 1}: {core._clean_ref(ref) if isinstance(ref, str) else 'unreferenced item'} ({core._entry_role(row)})")
        if not isinstance(ref, str) or not ref.strip():
            if pos > last_row and row["event"] == "select":
                note("select(s) without item ref", f"row {pos + 1}")
            continue
        key = (mapped, core._clean_ref(ref), core._entry_role(row))
        if row["event"] == "select":
            selections.add(key)
            if pos > last_row:
                opens.setdefault(key, []).append(pos)
        elif opens.get(key) and row.get("select_missing") is not True:
            opens[key].pop()
    active = _ledger_active_attempts(core, pdir, repo, aliases, last_row, finished_at, selections, note)
    for (name, ref, role), rows in opens.items():
        orphaned = rows[:max(0, len(rows) - active.get((name, ref, role), 0))]
        label = core._shown(core._repo_key(name), 50) if isinstance(name, str) else "?"
        for pos in orphaned:
            note("select(s) without complete", f"row {pos + 1}: {label}/{ref} ({role})")
    return findings


def _report_ledger_gaps(core, path, pdir, repo, aliases, cutoff=(-1, None), *, entries=None):
    try:
        gaps = _ledger_gaps(core, path, pdir, repo, aliases, cutoff, entries=entries)
    except (OSError, UnicodeError):
        print("ledger: audit unavailable for the ledger or plans folder")
        return None
    for reason, subjects in gaps.items():
        print(f"ledger: {len(subjects)} {reason}")
        for subject in core._capped(subjects, limit=1):
            print(f"  {subject}")
    return sum(len(items) for items in gaps.values())


def _ledger_daily(core, path, repo, aliases, now, assets, project, *, entries=None):
    ratio = core._process_option(project, "daily_min_ratio", core._preference(assets, "ledger.daily_min_ratio"), 0.5, core._RATIO)
    if not ratio:
        return []
    baseline = core._process_option(project, "daily_min_baseline_rows", core._preference(assets, "ledger.daily_min_baseline_rows"), 20)
    zone_name = core._process_option(project, "daily_timezone", core._preference(assets, "ledger.daily_timezone"), "local", core._timezone_valid)
    zone = core._ledger_zone(zone_name)
    today = now.astimezone(zone)
    previous = today.date() - timedelta(days=1)
    counts = {}
    for _, row in (core._ledger.backend(path).iter_entries(strict=True) if entries is None else entries):
        if row.get("event") in core._ledger.REPO_OPTIONAL_EVENTS:
            continue
        stamp = core._ts(row)
        name = core._alias_repo(row.get("repo"), aliases)
        if not stamp or stamp > now or (repo and name != repo):
            continue
        local = stamp.astimezone(zone)
        if local.date() not in (previous, today.date()) or local.time() > today.time():
            continue
        day = int(local.date() == today.date())
        for key in ((repo,) if repo else (None, name) if not core._suspicious_repo(name) else (None,)):
            total, friction = counts.setdefault(key, ([0, 0], [0, 0]))
            total[day] += 1
            if row.get("event") == "friction":
                friction[day] += 1
    return [
        f"daily {kind} drop for {core._shown(name or 'all repos', 80)}: {old} -> {new} at the same cutoff"
        for name, totals in sorted(counts.items(), key=lambda item: item[0] or "")
        for kind, (old, new) in zip(("total", "friction"), totals)
        if old >= baseline and new < old * ratio
    ]


def _report_ledger_drops(core, path, repo, aliases, now, assets, policy, *, entries=None):
    try:
        drops = _ledger_daily(core, path, repo, aliases, now, assets, core._map(policy.get("Ledger")), entries=entries)
    except (OSError, UnicodeError):
        print("ledger: daily counts unavailable")
        return None
    for notice in core._capped(drops):
        print(f"ledger: {notice}")
    return len(drops)


def _ledger_audit_action(gaps, drops):
    if gaps is None or drops is None:
        return "restore access to the ledger and plans folder"
    actions = ([f"backfill {gaps} ledger gap(s) and map suspicious names via preferences.ledger.repo_aliases"] if gaps else [])
    if drops:
        actions.append(f"investigate {drops} daily ledger drop(s)")
    return "; ".join(actions)
