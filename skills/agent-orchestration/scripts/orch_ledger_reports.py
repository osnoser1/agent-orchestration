"""History reports, ledger audits, and archive migration."""

import json
import os
import shlex
import tempfile
from contextlib import ExitStack, suppress, contextmanager
from datetime import timedelta
from decimal import Decimal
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


@contextmanager
def _migrate_ledger_segment(core, path, aliases):
    changed = 0
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".orch-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as out:
            with open(path, encoding="utf-8", newline="") as source:
                for line in source:
                    try:
                        row = core._map(json.loads(line))
                    except ValueError:
                        out.write(line)
                        continue
                    raw = row.get("repo")
                    name = aliases.get(core._repo_key(raw)) if isinstance(raw, str) else None
                    if name and name != raw:
                        row["repo"] = name
                        ending = line[len(line.rstrip("\r\n")):]
                        line = json.dumps(row, separators=(",", ":")) + ending
                        changed += 1
                    out.write(line)
        yield changed, tmp, path
    finally:
        with suppress(FileNotFoundError):
            os.unlink(tmp)


class _MigrationConflict(Exception):
    """An external writer changed a segment even while both ledger locks were held."""


def _migrate_ledger(core, path, aliases):
    path = os.path.realpath(path)
    if not aliases or not os.path.isdir(os.path.dirname(path)):
        return 0
    store = core._ledger.backend(path)
    paths = (path, store.usage)
    attempts = store.settings().optimistic_attempts
    for attempt in range(attempts + 1):
        locked = attempt == attempts
        with ExitStack() as stack:
            if locked:
                stack.enter_context(store.both_locks())
            revision = store.revision(paths)
            try:
                staged = [stack.enter_context(_migrate_ledger_segment(core, name, aliases))
                          for name, stamp in revision if stamp is not None]
            except FileNotFoundError:
                # A rotation can move the active file before staging opens it.
                if store.revision(paths) == revision:
                    raise
                if locked:
                    raise _MigrationConflict from None
                continue
            if not locked:
                stack.enter_context(store.both_locks())
            if store.revision(paths) != revision:
                if locked:
                    raise _MigrationConflict
                continue
            if any((core._ledger._rollup(stream) or {}).get("sources") for stream in paths):
                raise _MigrationConflict
            for changed, tmp, name in staged:
                if changed:
                    os.replace(tmp, name)
            return sum(changed for changed, _, _ in staged)


def _ledger_retry(core, a, path=None, *, repair=False):
    flags = ["--migrate"] if a.migrate else []
    if repair or getattr(a, "repair", False) is True:
        flags.append("--repair")
    if path and not core._opt_str(a, "ledger"):
        flags.extend(("--ledger", path))
    return core._orch_command(a, "ledger-check", *flags,
                              preserve=("assets", "ledger", "repo", "repo_dir", "plans_dir", "now"))


def _migration_error(core, a, exc):
    if isinstance(exc, _MigrationConflict):
        reason = "ledger changed during alias migration"
        fix = "stop external ledger edits"
    elif isinstance(exc, UnicodeError):
        reason = "ledger contains invalid UTF-8"
        fix = "repair the ledger encoding"
    else:
        reason = exc.strerror or "ledger I/O failed"
        fix = "resolve the ledger I/O error"
    print(f"ledger: {reason}")
    print(f"error: 1 problem(s); action: {fix} and rerun {_ledger_retry(core, a)}")
    return 1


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


def ledger_check_cmd(core, a):
    core._begin(a)
    ap = core._opt_str(a, "assets") or core.def_assets()
    path = core._opt_str(a, "ledger") or core.def_ledger(ap)
    assets = core._assets_at(ap)
    aliases = core._repo_aliases(assets)
    repo = core._alias_repo(core._repo_key(a.repo), aliases) if a.repo else None
    store = core._ledger.backend(path)
    settings = store.settings()
    cutoff = None
    try:
        if settings.layout == "split" and settings.retention_enabled and store.ordered():
            cutoff = int(core.get_now(a.now).timestamp() * 1_000_000_000) - settings.retention_days * 86_400_000_000_000
            if store._mode() not in (b"S", b"M"):
                raise ValueError("restore the ledger .order file from the same backup")
        conflicts = core._ledger._repair().check_segments(core._ledger, store, cutoff, requested=getattr(a, "repair", False) is True)
        if conflicts:
            print("\n".join(map(str, conflicts)))
            retry = _ledger_retry(core, a, path, repair=all(c.repairable for c in conflicts))
            action = next((c.action for c in conflicts if c.action), "follow the advice above")
            core._action(f"{action}, then rerun {retry}")
            return 1
    except (OSError, ValueError) as exc:
        reason = str(exc) if isinstance(exc, ValueError) else f"{exc}. Verify ledger access and backup integrity"
        core._action(f"{reason}, then rerun {_ledger_retry(core, a, path)}")
        return 1
    if a.migrate:
        try:
            print(f"migrated: {_migrate_ledger(core, path, aliases)} row(s)")
        except (_MigrationConflict, OSError, UnicodeError) as exc:
            return _migration_error(core, a, exc)
    for stream, limit in ((store.path, settings.rotate_bytes), (store.usage, settings.usage_rotate_bytes)):
        try:
            if limit and core._ledger._rotate_ledger(stream, limit):
                print("rotated: archived the active ledger")
        except OSError:
            print(f"error: 1 problem(s); action: restore ledger access and rerun {_ledger_retry(core, a)}")
            return 1
    gaps = _report_ledger_gaps(core, path, core._plans_dir(a, ap), repo, aliases)
    root = core._default_repo_dir(a.repo_dir)
    policy = core._project_options(root) if a.repo_dir or (repo and core._log_repo(None, aliases, root) == repo) else {}
    drops = _report_ledger_drops(core, path, repo, aliases, core.get_now(core._opt_str(a, "now")), assets, policy)
    try:
        receipts = core._sibling_module("orch_selection_receipts")
        findings = receipts.audit(core, path, repo, aliases, core.get_now(a.now), assets)
    except (OSError, ValueError) as exc:
        core._action(str(exc) if isinstance(exc, ValueError) else f"restore ledger access and rerun {_ledger_retry(core, a)}")
        return 1
    for finding in core._capped(f"row {pos + 1}: {reason}" for pos, reason in findings):
        print(f"ledger: {finding}")
    action = _ledger_audit_action(gaps, drops)
    if findings:
        receipt_action = "inspect the listed ledger rows and rerun select with a fresh --run-id for any pending dispatch"
        action = f"{action}; {receipt_action}" if action else receipt_action
    if gaps is None or drops is None:
        print("error: 1 problem(s); action: " + action)
        return 1
    if action:
        core._action(action)
    else:
        print("ok: no ledger gaps found")
    return 0


def history_line(core, ref, run, followups, role="implementer", has_reviewer=False):
    """One line per ref and role: model, reviewer, outcome, findings, provisional flag, pending follow-up kinds."""
    sel, done = run.get("select") or {}, run.get("complete") or {}
    who = sel or done
    observed = core._parse_pme(who.get("effective"), allow_unknown=True) if role == "orchestrator" else None
    model_label = (f"{observed[0]}:{observed[1]} @ {observed[2]}" if observed else
                   f"{who.get('provider', '?')}:{who.get('model', '?')} @ {who.get('effort', '?')}" if who.get("model") else
                   "no select logged")
    parts = [model_label]
    rev = run.get("reviewer")
    if not rev:
        rev = "unlogged" if role == "implementer" and not has_reviewer and core._is_int(done.get("findings")) and done["findings"] > 0 else "none"
    parts.append(f"reviewer {rev}")
    outcome = done.get("outcome") or "open"
    if done.get("failure_class"):
        outcome += f" ({done['failure_class']})"
    if done.get("handback") is True:
        outcome += ", handback"
    if done.get("findings") is not None:
        outcome += f", {done['findings']} finding(s)"
    parts.append(outcome)
    if sel.get("provisional"):
        parts.append("provisional")
    if sel.get("surface_rule") in core.SURFACE_RULES:
        parts.append(f"surface {core._rule_surface(sel['surface_rule'])} ({sel['surface_rule']})")
    if followups:
        parts.append("pending " + ", ".join(str(fu.get("kind", "review")) for fu in followups))
    if role != "implementer":
        parts.append(f"role {role}")
    if sel.get("mismatch") or done.get("mismatch"):
        parts.append("effective differs")
    return f"{ref}: " + "; ".join(parts)


def _history_active_threads(core, pdir, options):
    active, closed = set(), set()
    with suppress(OSError, ValueError):
        active.update(core._active_worker_ids(pdir, options))
    for _, snapshot in core._snapshots(pdir, None, {}):
        for thread in (snapshot or {}).get("threads", ()):
            (closed if thread["state"] in core._CLOSED_STATES else active).add(thread["id"])
    return active - closed


def _history_tier_actions(core, a, assets_path, ledger, rows):
    with suppress(OSError, ValueError, core._AssetsReadError):
        assets = core._assets_at(assets_path)
        policy = core._project_options()
        if core._flag_unapproved_fast(assets, policy):
            # Avoid loading a catalog for legacy ledgers with no tier observations.
            tiered = [row for row in rows if "service_tier" in row]
            if tiered:
                catalog = core.load_catalog_with_local(core._opt_str(a, "catalog") or core.DEF_CATALOG, assets_path)
                pdir = core._plans_dir(a, assets_path)
                board = core._board_options(assets, policy)
                active = _history_active_threads(core, pdir, board)
                return core._tier_run_actions(tiered, ledger, catalog, assets, core.get_now(core._opt_str(a, "now")),
                                              active=active, plans_dir=pdir, board=board, history=True)
    return []


def _context_history_lines(core, a, assets_path, role, last, module, rows, assets, events, mapping, canonical_repo, ref_repos, event_override):
    try:
        ratio = core._process_option({}, "context_unknown_window_ratio",
                                core._preference(assets, "ledger.context_unknown_window_ratio"),
                                core.CONTEXT_UNKNOWN_WINDOW_RATIO, core._RATIO)
        window = core._process_option({}, "quality_window_minutes", core._preference(assets, "history.quality_window_minutes"),
                                 module.QUALITY_WINDOW_MINUTES, core._POSITIVE_INT)
        minimum = core._process_option({}, "quality_min_turns", core._preference(assets, "history.quality_min_turns"),
                                  module.QUALITY_MIN_TURNS, core._POSITIVE_INT)
        owners = core._quality_item_owners(core._plans_dir(a, assets_path), core._board_options(assets, {}),
                                       canonical_repo, ref_repos) if events else {}
        event_view = core._process_option({}, "quality_events", core._preference(assets, "history.quality_events"), False, core._BOOL)
        if event_override is not None:
            event_view = event_override
        lines, warn, model, missing, unlinked = module.context_report(
            rows, a.hide_amounts, core._capped, core._usage_model_resolver(a, assets_path), ratio,
            events=events, now=core.get_now(a.now), window_minutes=window, minimum=minimum,
            canonical_repo=canonical_repo, ref_repos=ref_repos, owners=owners, enabled=set(mapping.values()),
            event_view=event_view)
    except (OSError, ValueError, core._AssetsReadError):
        core._action("restore access to the catalog, plans and assets, then retry history --context")
        return None
    closing = lines.pop()
    if warn and model:
        local = os.path.join(os.path.dirname(os.path.abspath(assets_path)), "catalog.local.yaml")
        lines.append(f"note: add context_window for {model} in {shlex.quote(local)}")
    if warn and not model:
        lines.append("note: cannot bucket rows without a model or stored window; recapture with the effective model")
    if missing and unlinked == len(rows):
        closing = "action: " + core._quality_recapture(a, rows, lines)
    elif missing:
        names = ", ".join(missing)
        lines.append(f"note: no eligible events for {names}; see preferences.history.quality_signals")
        closing = (f"action: log configured events with review-round, escalate or log, or enable "
                   f"preferences.ledger.usage_enabled for claims; capture {minimum} new eligible turns per bucket")
    elif warn and model:
        event_flags = () if event_override is None else ("--quality-events" if event_override else "--no-quality-events",)
        command = core._orch_command(a, "history", "--role", role, "--context",
                                *(("--hide-amounts",) if a.hide_amounts else ()),
                                *event_flags,
                                *(("--last", last) if last else ()),
                                preserve=("ledger", "assets", "catalog", "ref", "plans_dir"),
                                executable=("python3", os.path.join(core.HERE, "orch.py")))
        lines.append("run: " + command)
        closing = "action: update the local catalog as above, then run the report command"
    elif warn:
        closing = "action: recapture model-less turns with usage --model when the source omits the effective model"
    lines.append(closing)
    return lines


def _usage_history(core, a, ledger, role, last, assets_path):
    if a.context and role != "orchestrator":
        core._action("use history --role orchestrator --context")
        return 1
    if a.by not in (None, "model") or a.context and a.by is not None or last is not None and last < 1:
        core._action("use a positive --last and use --by model only with history --usage")
        return 1
    ref = core._clean_ref(a.ref) if a.ref is not None else None
    event_override = getattr(a, "quality_events", None)
    event_override = event_override if isinstance(event_override, bool) else None
    module = core._usage_module()
    rows, ref_repos, aliases = [], {}, {}

    def canonical_repo(repo):
        canonical = core._alias_repo(repo, aliases)
        return canonical if canonical != "unknown" else None

    def ledger_rows():
        for _, row in core._ledger.backend(ledger).iter_entries(strict=True):
            label = core._ledger_ref_key(row.get("ref"))
            if label is not None and label != row["ref"]:
                row = {**row, "ref": label}
            if a.context and label and (repo := canonical_repo(row.get("repo"))):
                ref_repos.setdefault(label, set()).add(repo)
            if row.get("event") == "usage":
                if (role is None or row.get("role") == role) and (ref is None or label == ref):
                    rows.append(row)
            else:
                yield row

    try:
        if a.context:
            assets = core._assets_at(assets_path)
            aliases = core._repo_aliases(assets)
            mapping = core._process_option({}, "quality_signals", core._preference(assets, "history.quality_signals"),
                                      module.QUALITY_SIGNALS, module.valid_quality_signals)
            events = list(module.quality_events(ledger_rows(), mapping))
        else:
            for _ in ledger_rows():
                pass
    except (OSError, UnicodeError, core._AssetsReadError):
        core._action("restore read access to the ledger and assets and retry history")
        return 1
    rows = rows[-last:] if last else rows
    if a.context and rows:
        lines = _context_history_lines(core, a, assets_path, role, last, module, rows, assets, events,
                                       mapping, canonical_repo, ref_repos, event_override)
        if lines is None:
            return 1
    else:
        lines = module.report(rows, a.hide_amounts, core._capped, by=a.by)
    actions = _history_tier_actions(core, a, assets_path, ledger, rows)
    if actions:
        closing = lines.pop()
        for line in lines:
            print(line)
        core._print_tier_actions(actions, then=closing.removeprefix("action: ") if closing.startswith("action: ") else None)
    else:
        for line in lines:
            print(line)
    return 0


def history_cmd(core, a):
    core._begin(a)
    ap = core._opt_str(a, "assets") or core.def_assets()
    try:
        assets = core._assets_at(ap)
        errors = list(core._provider_choice_errors(ap, assets))
        for error in errors:
            print(f"warning: {error}")
        if errors:
            print(f"note: fix {ap} and rerun")
    except core._harness_config().DuplicateProviderId:
        raise
    except (core._AssetsReadError, ValueError):
        pass
    if core._opt_bool(a, "calibration"):
        return core._sibling_module("orch_calibration_report").calibration_history_report(core, a, ap)
    if core._opt_bool(a, "check"):
        core._action("pass --calibration with --check")
        return 1
    if core._opt_bool(a, "pacing"):
        pacing = core._sibling_module("orch_quota_pacing")
        return pacing.history_report(core, core._assets_at(ap, validate="providers"),
                                               core.get_now(core._opt_str(a, "now")))
    return _history_report(core, a, ap)


def _attempt_history_lines(core, ap, runs, want, last, want_role):
    try:
        assets = core._read_assets(ap)
    except (core._AssetsReadError, OSError, ValueError):
        assets = {}
    pending = {}  # cleaned ref -> that ref's follow-ups still in assets
    for fu in (assets or {}).get("followups") or []:
        if isinstance(fu, dict) and fu.get("ref") is not None:
            pending.setdefault(core._clean_ref(str(fu["ref"])), []).append(fu)
    keys = sorted(runs, key=lambda k: runs[k]["pos"], reverse=True)  # (ref, role), most recent first
    if want_role:
        keys = [k for k in keys if k[1] == want_role]
    if last is not None:  # the N most recent refs, with every role line of each
        keep = set(list(dict.fromkeys(ref for ref, _ in keys))[: max(last, 0)])
        keys = [k for k in keys if k[0] in keep]
    shown = set()  # refs whose pending follow-ups are listed (once, on the ref's most recent line)
    reviewer_refs = {r for r, ro in runs if ro == "reviewer"}
    lines = []
    for ref, role in keys:
        fus = pending.get(ref) if ref not in shown else None
        shown.add(ref)
        lines.append(history_line(core, ref, runs[(ref, role)], fus, role, has_reviewer=ref in reviewer_refs))
    logged = {k[0] for k in runs}
    for ref in sorted(pending):  # follow-ups whose item has no ledger entry
        if ref not in logged and (not want or ref == want) and last is None and not want_role:
            shown.add(ref)
            lines.append(f"{ref}: no ledger entry; pending " + ", ".join(str(fu.get("kind", "review")) for fu in pending[ref]))
    return lines, pending, shown


def _skill_version_history(core, a, path, ref, role):
    if any(core._opt_str(a, name) is not None for name in ("by", "since", "repo", "complexity", "risk")) or (
        core._opt_int(a, "last") is not None or core._opt_bool(a, "hide_amounts")
    ):
        core._action("use history --by-skill-version with optional --ref or --role")
        return 1
    try:
        counts = core._ledger.skill_version_counts(path, ref, role)
    except (OSError, UnicodeError):
        core._action("restore access to the ledger and rerun history --by-skill-version")
        return 1
    versions = sorted(counts, key=lambda v: (v == "unknown", tuple(map(Decimal, v.split("."))) if v != "unknown" else ()))
    for line in core._capped([f"{version}: {counts[version]} event(s)" for version in versions]):
        print(line)
    print(f"ok: {sum(counts.values())} event(s) across {len(counts)} skill version(s)")
    return 0


def _history_report(core, a, ap):
    ledger_path = core._opt_str(a, "ledger") or core.def_ledger(ap)
    want = core._clean_ref(core._opt_str(a, "ref")) if core._opt_str(a, "ref") else None
    last = core._opt_int(a, "last")
    want_role = core._opt_str(a, "role")
    if isinstance(getattr(a, "quality_events", None), bool) and not core._opt_bool(a, "context"):
        core._action("use --quality-events or --no-quality-events with history --context")
        return 1
    if core._opt_bool(a, "by_skill_version"):
        return _skill_version_history(core, a, ledger_path, want, want_role)
    if core._opt_str(a, "compare") is not None:
        if any((want, last is not None, want_role, core._opt_str(a, "by"),
                core._opt_str(a, "repo"), core._opt_bool(a, "hide_amounts"))):
            core._action("use history --compare with optional --since, --complexity or --risk")
            return 1
        assets = core._assets_at(ap)
        catalog = core.load_catalog_with_local(core._opt_str(a, "catalog") or core.DEF_CATALOG, ap)
        return core._sibling_module("orch_outcomes").compare_outcomes(core, a, ledger_path, assets, catalog)
    if core._opt_str(a, "complexity") is not None or core._opt_str(a, "risk") is not None:
        core._action("use --complexity and --risk with history --compare")
        return 1
    if core._opt_bool(a, "gates"):
        if last is not None or want_role or core._opt_bool(a, "hide_amounts") or core._opt_str(a, "by") is not None:
            core._action("use history --gates with optional --since, --repo, or --ref")
            return 1
        return _gate_history(core, a, ledger_path, ap)
    if core._opt_str(a, "since") is not None or core._opt_str(a, "repo") is not None:
        core._action("use --since with history --gates or --compare, and --repo with --gates")
        return 1
    if core._opt_bool(a, "usage") or core._opt_bool(a, "context"):
        return _usage_history(core, a, ledger_path, want_role, last, ap)
    if core._opt_bool(a, "hide_amounts"):
        core._action("use --hide-amounts with history --usage or --context")
        return 1
    if core._opt_str(a, "by") is not None:
        return history_by(core, a, ledger_path, ap, want_role)
    key = core._clean_ref
    if want and (ref := core._review_checkout_ref(".", a.ref)) and core.ForgeItem.parse(ref):
        normalized = core._forge.review_ref_key(core, ref)
        def key(label):
            return want if normalized(label) == ref else None
    runs, unreferenced = core.read_ledger_refs(ledger_path, want=want, ref_key=key)
    lines, pending, shown = _attempt_history_lines(core, ap, runs, want, last, want_role)
    usage_rows = core._usage_rows(ledger_path, want_role, want)
    if want or last is not None:
        usage_rows = list(usage_rows)
    if last is not None:
        usage_rows = usage_rows[-last:] if last > 0 else ()
    actions = _history_tier_actions(core, a, ap, ledger_path, usage_rows)
    if want and not (lines or usage_rows):
        print(f"error: no ledger entry or follow-up for ref {want}")
        print("error: 1 problem(s); action: rerun history without --ref to list the refs")
        return 1
    for line in core._capped(lines):
        print(line)
    n_pending = sum(len(v) for k, v in pending.items() if k in shown)
    tail = f"ok: {len(shown)} ref(s); {n_pending} pending follow-up(s)"  # one line per ref and role
    if unreferenced and not want:
        tail += f"; {unreferenced} ledger entr{'y has' if unreferenced == 1 else 'ies have'} no ref (log with --ref to track them)"
    if actions:
        core._print_tier_actions(actions)
    else:
        print(tail)
    return 0


def history_by(core, a, ledger_path, ap, role):
    """`history --role R --by model,effort`: per provider:model@effort of that role's attempts (a `select` starts one, as in
    read_ledger_refs), the items, rework rate, findings (and unflagged) averages, escalations away from it, and cost class."""
    if core._opt_str(a, "by") != "model,effort" or not role:
        print("error: --by takes model,effort and needs --role" if role else "error: --by needs --role")
        print("error: 1 problem(s); action: rerun history with --role implementer|reviewer|orchestrator --by model,effort")
        return 1
    ignored = [f for f, on in (("--ref", bool(core._opt_str(a, "ref"))), ("--last", core._opt_int(a, "last") is not None)) if on]
    if ignored:
        print(f"note: ignored with --by: {', '.join(ignored)}")
    catalog = core.load_catalog_with_local(core._opt_str(a, "catalog") or core.DEF_CATALOG, ap)

    shown = {}  # group key -> the most recent verbatim spelling
    names = core._catalog_name_map(catalog)

    def combo(e, raw=None):
        if raw is None and role == "orchestrator" and core._parse_pme(e.get("effective"), allow_unknown=True):
            raw = e["effective"]
        raw = raw or f"{e.get('provider') or '?'}:{e.get('model') or '?'}@{e.get('effort') or '?'}"
        k, disp = core._canon_pme(raw, catalog, key=True), core._canon_pme(raw, catalog)
        if not k:
            pair, sep, eff = raw.strip().rpartition("@")
            prov, psep, mid = (pair if sep else raw).partition(":")
            prov, mid = prov.strip() or "?", (mid.strip() if psep else "") or "?"
            eff = (eff.strip().lower() if sep else "") or "?"
            canon_mid = core.norm(names.get(core.norm(mid), mid)) if mid != "?" else "?"
            k = f"{core.norm(prov) if prov != '?' else '?'}:{canon_mid}@{eff}"
            disp = f"{prov}:{canon_mid}@{eff}"
        shown[k] = disp
        return k

    open_by_ref, attempts, escalations = {}, [], {}
    for _, e in core._ledger.backend(ledger_path).iter_entries():
        ref, ev = e.get("ref"), e.get("event")
        if not isinstance(ref, str) or not ref.strip() or core._entry_role(e) != role:
            continue
        if ev == "escalate" and isinstance(e.get("from"), str):
            k = combo(e, e["from"])
            escalations[k] = escalations.get(k, 0) + 1
        elif ev in ("select", "complete"):
            ref = core._clean_ref(ref)
            if ev == "select" or ref not in open_by_ref:
                open_by_ref[ref] = {"ref": ref}
                attempts.append(open_by_ref[ref])
                open_by_ref[ref]["key"] = combo(e)
            open_by_ref[ref][ev] = e
    stats = {}
    new = lambda: {"refs": set(), "done": 0, "rework": 0, "findings": [], "unflagged": []}  # noqa: E731
    for at in attempts:
        st = stats.setdefault(at["key"], new())
        st["refs"].add(at["ref"])
        done = at.get("complete") or {}
        if done.get("outcome") in ("ok", "rework"):  # the rework rate compares finished work only
            st["done"] += 1
            st["rework"] += done["outcome"] == "rework"
        for k in ("findings", "unflagged"):
            if core._is_int(done.get(k)):
                st[k].append(done[k])
    for k in escalations:
        stats.setdefault(k, new())
    avg = lambda xs: f"{sum(xs) / len(xs):.1f}" if xs else "n/a"  # noqa: E731
    lines = []
    for k in sorted(stats, key=lambda k: (-len(stats[k]["refs"]), k)):
        st, m = stats[k], core._rung_model(catalog, k.partition(":")[2].rpartition("@")[0])
        parts = [f"{len(st['refs'])} item(s)", "rework " + (f"{round(100 * st['rework'] / st['done'])}%" if st["done"] else "n/a"),
                 f"findings avg {avg(st['findings'])}"]
        if role == "orchestrator":
            parts.append(f"unflagged avg {avg(st['unflagged'])}")
        parts += [f"escalations {escalations.get(k, 0)}", f"cost {(m or {}).get('cost') or '?'}"]
        lines.append(f"{shown.get(k, k)}: " + "; ".join(parts))
    for line in core._capped(lines):
        print(line)
    if actions := _history_tier_actions(core, a, ap, ledger_path, core._usage_rows(ledger_path, role)):
        core._print_tier_actions(actions)
    else:
        print(f"ok: {len(lines)} combination(s) for role {role}")
    return 0


def _measured_rung(core, resolve, row):
    effective = row.get("effective")
    if effective is not None:
        parsed = core._parse_pme(effective, allow_slash=True) if isinstance(effective, str) else None
        if not parsed:
            return None
        provider, model, effort = parsed
    else:
        provider, model, effort = (row.get(k) for k in ("provider", "model", "effort"))
    if not all(isinstance(v, str) and v for v in (provider, model, effort)):
        return None
    entry, _ = resolve(model)
    return provider, entry["id"] if entry else core.norm(model), effort.lower()


def _measured_finish(core, row, attempt, rung, complexity, now, window_days):
    if not attempt:
        return None
    if "effective" in row:
        attempt["rung"] = rung(row)
    stamp = core._ts(row)
    if (not attempt["rung"] or attempt["complexity"] != complexity or stamp is None
            or not 0 <= (now - stamp).total_seconds() <= window_days * 86400):
        return None
    return attempt["rung"], len(attempt["rounds"]), row["outcome"] == "rework"


def measured_costs(core, rows, catalog, complexity, now, window_days, aliases=None):
    """Aggregate finished implementer attempts and their review work by exact rung."""
    resolve = core._catalog_model_resolver(catalog)
    active, finished, away = {}, {}, {}

    rung = lambda row: _measured_rung(core, resolve, row)  # noqa: E731

    for position, row in rows:
        ref = core._ledger_ref_key(row.get("ref"))
        if not ref:
            continue
        repo = row.get("repo")
        if repo is not None and not isinstance(repo, str):
            continue
        key = (core._alias_repo(repo, aliases or {}), ref)
        event = row.get("event")
        role = core._entry_role(row)
        if event == "select" and role == "implementer":
            active[key] = {"rung": rung(row), "complexity": row.get("complexity"), "rounds": set()}
        elif key in active and event == "review-round":
            run_id = row.get("run_id")
            if not isinstance(run_id, str):
                continue
            active[key]["rounds"].add(run_id or position)
        elif key in active and event == "escalate" and role == "implementer":
            attempt = active[key]
            stamp = core._ts(row)
            source = core._parse_pme(row.get("from"), allow_unknown=True) if isinstance(row.get("from"), str) else None
            source_rung = rung(dict(zip(("provider", "model", "effort"), source))) if source else None
            if (source_rung == attempt["rung"] and source_rung and attempt["complexity"] == complexity and stamp is not None
                    and 0 <= (now - stamp).total_seconds() <= window_days * 86400):
                away.setdefault(key, []).append(source_rung)
        elif event == "complete" and role == "implementer" and row.get("outcome") in core.HANDBACK_OUTCOMES:
            if key in active and "effective" in row:
                active[key]["rung"] = rung(row)
        elif event == "complete" and role == "implementer" and row.get("outcome") in core._ledger.MEASURED_FINISH_OUTCOMES:
            result = _measured_finish(core, row, active.pop(key, None), rung, complexity, now, window_days)
            if result:
                finished[(key, result[0])] = result[1:]
    stats = {}
    for (_, rung_key), (rounds, rework) in finished.items():
        st = stats.setdefault(rung_key, {"items": 0, "rounds": 0, "rework": 0, "escalations": 0})
        st["items"] += 1
        st["rounds"] += rounds
        st["rework"] += rework
    finished_refs = {key for key, _ in finished}
    for key, rungs in away.items():
        if key in finished_refs:
            for rung_key in rungs:
                if rung_key in stats:
                    stats[rung_key]["escalations"] += 1
    return stats
