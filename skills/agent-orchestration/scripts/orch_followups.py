"""Follow-up readiness, asset records and command actions."""

import json, os, re
from collections import Counter
from contextlib import contextmanager


def _due_line(fu, usable, need):
    return (
        f"followup due: [{fu.get('kind', 'review')}] {fu.get('ref', '')} "
        f"(needs {need}; usable via {', '.join(usable)})"
    )


def _resume_not_yet(core, fu, now):
    """A `kind: resume` entry waits for its `after` time, unless it waits on an exhausted pool (`on_recovery`).

    Quota waits become due as soon as a matching model is usable again, because pools can renew early;
    deferrals on a renewing (not exhausted) provider keep waiting for `after`.
    """
    if fu.get("kind") != "resume" or not fu.get("after") or fu.get("on_recovery") is True:
        return False
    after = core.parse_time(fu.get("after"), now)
    return bool(after and after > now)


def _followup_date(core, followup):
    dates = [core._ts({"ts": followup.get(key)}) for key in ("recorded_at", "after", "seen_at")]
    return max(filter(None, dates), default=None)


def _expired_followup(core, followup, assets, now):
    days = core._preference(assets, "followups.expire_after_days")
    days = days if core._NONNEGATIVE_INT(days) else 7
    stamp = _followup_date(core, followup)
    return bool(days and stamp and (now - stamp).total_seconds() > days * 86400)


def due_followups(core, catalog, assets, now, available=None):
    if not available:
        return []
    due = []
    for fu in (assets or {}).get("followups") or []:
        if not isinstance(fu, dict) or _expired_followup(core, fu, assets, now) or _resume_not_yet(core, fu, now):
            continue
        usable = core.find_usable_in_available(
            catalog=catalog, assets=assets, now=now, need=fu.get("needs"), available=available, fail_on_low=fu.get("fail_on_low") is True
        )
        if usable:
            due.append((fu, usable))
    return due


def pending_ready_followups(core, catalog, assets, now):
    ready = []
    for fu in (assets or {}).get("followups") or []:
        if not isinstance(fu, dict) or _expired_followup(core, fu, assets, now) or _resume_not_yet(core, fu, now):
            continue
        usable = core.find_usable_in_assets(catalog, assets, now, fu.get("needs"), fail_on_low=fu.get("fail_on_low") is True)
        if usable:
            ready.append((fu, usable))
    return ready


def _due_lines(core, due, catalog, assets, available, *, a=None, ap=None):
    """`followup due:` lines: one per follow-up under --full, else one per (kind, usable pool) listing its refs."""
    if a is not None:
        due, _ = core.partition_paused_work(a, ap, due)
    if core._FULL and due:
        exposed = core._exposed_review_models(catalog, assets, available)
        return [_due_line(fu, usable, core._review_need_label(str(fu.get("needs") or ""), exposed, available))
                for fu, usable in due]
    groups = {}
    for fu, usable in due:
        groups.setdefault((fu.get("kind", "review"), ", ".join(usable)), []).append(str(fu.get("ref", "")))
    return core._capped([f"followup due: [{kind}] via {pool}: " + ", ".join(core._capped(refs)) for (kind, pool), refs in groups.items()])


def _print_due(core, catalog, assets, now, available):
    """Print the due follow-ups (capped); return how many are due."""
    due = due_followups(core, catalog, assets, now, available=available)
    for line in _due_lines(core, due, catalog, assets, available):
        print(line)
    return len(due)


def _pending_line(fu, usable=None, *, need=None):
    head = f"followup pending: needs {need if need is not None else fu.get('needs')} — [{fu.get('kind', 'review')}] {fu.get('ref', '')} "
    if usable:
        return head + f"(usable in assets via {', '.join(usable)}; pass --available to check this harness)"
    return head + f"(after {fu.get('after') or 'next reset'})"


def print_followups_status(core, catalog, assets, now, available=None, due_only=True, *, a=None, ap=None, holds=None):
    """Print follow-up lines (capped); return how many are due for this harness (0 without `available`)."""
    all_fus = [x for x in (assets or {}).get("followups") or []
               if isinstance(x, dict) and not _expired_followup(core, x, assets, now)]
    lines, n_due = [], 0
    ready = (due_followups(core, catalog, assets, now, available=available) if available is not None
             else pending_ready_followups(core, catalog, assets, now))
    if a is not None:
        checked = ready if due_only else [(fu, None) for fu in all_fus]
        eligible, decisions = core.partition_paused_work(a, ap, checked)
        holds.extend(decisions)
        eligible_ids = {id(fu) for fu, _ in eligible}
        ready = [(fu, usable) for fu, usable in ready if id(fu) in eligible_ids]
        all_fus = [fu for fu in all_fus if id(fu) in eligible_ids]
    if available is not None:
        due = ready
        n_due = len(due)
        lines += _due_lines(core, due, catalog, assets, available)
        if not due_only:
            exposed = core._exposed_review_models(catalog, assets, available)
            due_ids = {id(fu) for fu, _ in due}
            for fu in all_fus:
                if id(fu) in due_ids:
                    continue
                need = str(fu.get("needs") or "")
                matched, _ = core._earliest_need_reset(catalog, assets, now, need, available=available,
                                                  fail_on_low=fu.get("fail_on_low") is True)
                if matched:
                    lines.append(_pending_line(fu, need=core._review_need_label(need, exposed, available)))
            if not lines:
                lines.append("no followups")
    else:
        ready_map = {id(fu): usable for fu, usable in ready}
        if due_only:
            lines += [_pending_line(fu, usable) for fu in all_fus for usable in [ready_map.get(id(fu))] if usable]
        else:
            lines += [_pending_line(fu, ready_map.get(id(fu))) for fu in all_fus]
            if not all_fus:
                lines.append("no followups")
    for line in core._capped(lines):
        print(line)
    return n_due


def _plus_margin(core, when):
    """ISO text for `when` (datetime or ISO string) plus the resume margin; None when unknown or unparseable."""
    if isinstance(when, str):
        try:
            when = core.datetime.fromisoformat(when)
        except ValueError:
            return None
    return (when + core.RESUME_MARGIN).isoformat(timespec="seconds") if when else None


def _resume_ref(ref_arg, assets_exists):
    return ref_arg or ("current-task" if assets_exists else None)


def _record_resume_lines(core, ap, ref, needs, after_iso, now, on_recovery=True, fail_on_low=False):
    """Record one `kind: resume` entry per ref; return `(status, line)`."""
    if not ref:
        return False, "[note] no assets file and no --ref; pass --ref to record the resume follow-up"
    entry = {"kind": "resume", "ref": ref, "needs": needs}
    if after_iso:
        entry["after"] = after_iso
    if on_recovery:
        entry["on_recovery"] = True
    if fail_on_low:
        entry["fail_on_low"] = True
    existing = find_existing_followup(core, ap, "resume", ref)
    after_txt = f", after {after_iso}" if after_iso else ""
    if existing and _followup_date(core, existing) and {k: v for k, v in existing.items() if k not in ("recorded_at", "seen_at")} == entry:
        return "in_place", f"followup already scheduled: [resume] {ref} (needs {needs}{after_txt})"
    record_followup(core, ap, entry, now=now)
    if existing:
        return "in_place", f"followup updated: [resume] {ref} (needs {needs}{after_txt}); reschedule its wakeup"
    return "recorded", f"followup recorded: [resume] {ref} (needs {needs}{after_txt})"


def _record_resume(core, ap, ref, needs, after_iso, now, on_recovery=True, fail_on_low=False):
    """Record one `kind: resume` entry per ref; refresh it when its fields changed."""
    status, line = _record_resume_lines(
        core, ap, ref, needs, after_iso, now, on_recovery=on_recovery, fail_on_low=fail_on_low
    )
    print(line)
    return status


def _schedule_resume_line(core, label, earliest_dt):
    """Return `(resume_iso, optional_detail_line)` for SCHEDULE_RESUME."""
    if not earliest_dt:
        return None, (f"SCHEDULE_RESUME: all usable {label} exhausted (reset time unknown)." if core._FULL else None)
    earliest_iso = earliest_dt.isoformat(timespec="seconds")
    resume_iso = (earliest_dt + core.RESUME_MARGIN).isoformat(timespec="seconds")
    line = (
        f"SCHEDULE_RESUME: all usable {label} exhausted (earliest reset: {earliest_iso}; schedule resume at {resume_iso})."
        if core._FULL
        else None
    )
    return resume_iso, line


def _schedule_resume(core, label, earliest_dt):
    """Print the SCHEDULE_RESUME line; return the resume time (earliest reset + margin) or None."""
    resume_iso, line = _schedule_resume_line(core, label, earliest_dt)
    if line:
        print(line)
    return resume_iso


class _FollowupEditError(ValueError):
    pass


def _followup_comments(core, lines, previous, followups, rendered):
    """Keep inline comments with surviving entries and standalone notes in the section."""
    indent = next((re.match(r"^ *", line)[0] for line in lines if core._strip(line).lstrip().startswith("- ")), None)
    inline, notes, row = {}, [], -1
    for line in lines:
        data = core._strip(line)
        if not data:
            if line.lstrip().startswith("#"):
                notes.append(line)
            continue
        if indent is not None and data.startswith(indent + "- "):
            row += 1
        suffix = line[len(data):].rstrip()
        if suffix.lstrip().startswith("#") and 0 <= row < len(previous):
            field = data.lstrip().removeprefix("- ")
            key = "" if field.startswith(("{", "[")) else core._split_kv(field)[0]
            inline.setdefault(id(previous[row]), {})[key] = suffix
    if not rendered and notes:
        rendered = ["followups: []"]
    if rendered:
        rendered[1:1] = notes
    if not inline or not followups:
        return rendered
    original = {_followup_key(entry): entry for entry in previous if isinstance(entry, dict)}
    original_ids = {id(entry) for entry in previous}
    row, comments = -1, {}
    for i, line in enumerate(rendered):
        if line.startswith("  - "):
            row += 1
            entry = followups[row]
            old = original.get(_followup_key(entry)) if isinstance(entry, dict) else None
            if id(entry) in original_ids:
                old = entry
            elif old is None and len(previous) == len(followups) and isinstance(previous[row], dict):
                old = previous[row] if dict(previous[row], ref=entry.get("ref")) == entry else None
            comments = inline.get(id(old), {})
        if row >= 0:
            key = core._split_kv(line.lstrip().removeprefix("- "))[0]
            rendered[i] += comments.get(key, comments.get("", "") if line.startswith("  - ") else "")
    return rendered


@contextmanager
def _edit_followups(core, path, now):
    with core._assets_edit(path, now) as lines:
        assets = core.load_yaml("\n".join(lines))
        followups = assets.get("followups")
        if isinstance(followups, str) and followups.startswith("["):
            raise _FollowupEditError("use a YAML block or one-line flow list for followups; a multi-line flow list is unsupported")
        if followups is not None and not isinstance(followups, list):
            raise _FollowupEditError("repair the followups list in assets.yaml")
        followups = list(followups or [])
        previous = followups.copy()
        yield core._asset_view(assets), followups
        if followups != previous:
            core._update_top_updated(lines, now.isoformat(timespec="seconds"))
            fstart, fend = core._top_section_span(lines, "followups")
            if fstart is None:
                fstart = next((i for i, line in enumerate(lines) if line.startswith("followups:")), None)
                fend = fstart + 1 if fstart is not None else None
            rendered = core._format_yaml_field(0, "followups", followups) if followups else []
            if fstart is not None:
                heading = lines[fstart]
                suffix = heading[len(core._strip(heading)):].rstrip()
                if suffix.lstrip().startswith("#"):
                    if not rendered:
                        rendered = ["followups: []"]
                    rendered[0] += suffix
                lines[fstart:fend] = _followup_comments(core, lines[fstart + 1:fend], previous, followups, rendered)
            elif rendered:
                lines.extend(rendered)


def _stamp_unseen_followups(core, followups, now):
    for index, entry in enumerate(followups):
        if isinstance(entry, dict) and _followup_date(core, entry) is None:
            followups[index] = {**entry, "seen_at": now.isoformat(timespec="seconds")}


def _observe_followups(core, path, assets, now):
    if any(isinstance(entry, dict) and _followup_date(core, entry) is None
           for entry in (assets or {}).get("followups") or []):
        try:
            with _edit_followups(core, path, now) as (_, followups):
                _stamp_unseen_followups(core, followups, now)
        except (OSError, ValueError):
            print("note: follow-up dates could not be saved; check assets access and format")
            return assets
        return core._assets_at(path)
    return assets


def _followup_key(entry):
    return (entry.get("kind"), entry.get("ref"),
            None if entry.get("kind") == "resume" else entry.get("needs"))


def _followup_archive(path):
    directory, name = os.path.split(os.path.realpath(path))
    archive = "followups-archive.jsonl"
    return os.path.join(directory, archive if name == "assets.yaml" else f"{name}.{archive}")


def _read_followup_archive(path):
    try:
        with open(path, encoding="utf-8") as stream:
            rows = [json.loads(line) for line in stream if line.strip()]
    except FileNotFoundError:
        return []
    if any(not isinstance(row, dict) or not isinstance(row.get("followup"), dict) for row in rows):
        raise ValueError("repair the follow-up archive")
    return rows


def _archive_followups(core, path, stale, now):
    if not stale:
        return
    rows = _read_followup_archive(path)
    seen = {json.dumps(row["followup"], sort_keys=True) for row in rows}
    for followup in stale:
        key = json.dumps(followup, sort_keys=True)
        if key not in seen:
            rows.append({"archived_at": now.isoformat(timespec="seconds"), "followup": followup})
            seen.add(key)
    core._atomic_text(path, "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows))


def _restore_followups(path, active, ref, now):
    latest = {_followup_key(entry): entry for row in _read_followup_archive(path)
              if (entry := row["followup"]).get("ref") == ref}
    existing = {_followup_key(entry) for entry in active if isinstance(entry, dict)}
    restored = [{**entry, "recorded_at": now.isoformat(timespec="seconds")}
                for key, entry in latest.items() if key not in existing]
    for entry in restored:
        entry.pop("seen_at", None)
    active.extend(restored)
    return restored, bool(latest)


def _print_followup_entries(core, label, entries):
    def display(value, limit):
        value = "".join(char if char.isprintable() else " " for char in str(value))
        return value if core._FULL else core._shown(value, limit)

    for line in core._capped(f"{label}: [{display(entry.get('kind', '?'), 30)}] "
                        f"{display(entry.get('ref', '?'), 120)}" for entry in entries):
        print(line)


def find_existing_followup(core, path, kind, ref, needs=None):
    if not os.path.exists(path):
        return None
    assets = core._read_assets(path) or {}
    for fu in (assets.get("followups") or []):
        if not isinstance(fu, dict):
            continue
        if kind == "resume":
            if fu.get("kind") == "resume" and str(fu.get("ref") or "") == str(ref or ""):
                return fu
        elif (fu.get("kind"), fu.get("ref"), fu.get("needs")) == (kind, ref, needs):
            return fu
    return None


def record_followup(core, path, item, now=None):
    now = now or core.get_now()
    with _edit_followups(core, path, now) as (assets, followups):
        _stamp_unseen_followups(core, followups, now)
        if item.get("needs"):
            item = {**item, "needs": core._pool_need(assets, item["needs"])}
        stamped = {**item, "recorded_at": now.isoformat(timespec="seconds")}

        for i, existing in enumerate(followups):
            if isinstance(existing, dict) and _followup_key(existing) == _followup_key(item):
                if {k: v for k, v in existing.items() if k not in ("recorded_at", "seen_at")} != item or not existing.get("recorded_at"):
                    followups[i] = stamped
                break
        else:
            followups.append(stamped)
    return followups


def _followups_with_ref(followups, ref):
    return [entry for entry in followups if isinstance(entry, dict) and entry.get("ref") == ref]


def _followup_selectors(core, entries):
    hashes = [core._landing_fingerprint(entry)[:16] for entry in entries]
    totals = Counter(hashes)
    seen = Counter()
    for key, entry in zip(hashes, entries):
        seen[key] += 1
        token = key if totals[key] == 1 else f"{key}-{seen[key]}-of-{totals[key]}"
        yield token, entry


def _pick_followup(core, entries, selector):
    if selector is None and len(entries) < 2:
        return next(iter(entries), None)
    if selector is not None:
        return dict(_followup_selectors(core, entries)).get(selector)
    return None


def _followup_edit_command(core, a, option, ref, selector=None, *, target=None):
    args = [option, ref] if not ref.startswith("-") else [f"{option}={ref}"]
    if target is not None:
        args.extend(("--ref", target))
    command = core._orch_command(a, "followups", *args, preserve=("assets", "ledger"))
    return f"{command} --entry {selector}" if selector else command


def _followup_choices(core, a, entries, option, ref, *, target=None):
    for token, entry in _followup_selectors(core, entries):
        command = _followup_edit_command(core, a, option, ref, token, target=target)
        print(f"followup: {_followup_origin(core, entry)}; {command}")


def _apply_followup_edit(core, a, *, ap, now, done_ref, restore_ref, rekey, target, selector, expire, stale_only):
    affected, found = [], False
    rekeyed = []
    try:
        if os.path.exists(ap) or (restore_ref and os.path.isfile(_followup_archive(ap))):
            with _edit_followups(core, ap, now) as (assets, followups):
                if not (done_ref or rekey):
                    _stamp_unseen_followups(core, followups, now)
                if restore_ref:
                    affected, found = _restore_followups(_followup_archive(ap), followups, restore_ref, now)
                elif done_ref or rekey:
                    source = done_ref or rekey
                    entries = _followups_with_ref(followups, source)
                    entry = _pick_followup(core, entries, selector)
                    if entry is None and (selector is not None or len(entries) > 1):
                        _followup_choices(core, a, entries, "--rekey" if rekey else "--done", source,
                                          target=target if rekey else None)
                        raise _FollowupEditError("choose one follow-up using a listed --entry command" if entries else
                                                 "no follow-up matches this --entry; inspect orch.py followups")
                    affected = [entry] if entry is not None else []
                    if rekey and affected:
                        moved = dict(entry, ref=target)
                        if any(_followup_key(other) == _followup_key(moved)
                               for other in _followups_with_ref(followups, target)):
                            raise _FollowupEditError("clear the conflicting destination follow-up before re-keying")
                        followups[:] = [moved if other is entry else other for other in followups]
                        destination = _followups_with_ref(followups, target)
                        rekeyed = [(token, item) for token, item in _followup_selectors(core, destination)
                                   if item is moved]
                else:
                    affected = [entry for entry in followups if isinstance(entry, dict) and _expired_followup(core, entry, assets, now)]
                    if expire:
                        _archive_followups(core, _followup_archive(ap), affected, now)
                if (done_ref or expire) and affected:
                    removed = {id(entry) for entry in affected}
                    followups[:] = [entry for entry in followups if id(entry) not in removed]
    except _FollowupEditError as exc:
        core._action(str(exc))
        return 1
    except core._harness_config().DuplicateProviderId:
        raise
    except (OSError, TypeError, ValueError):
        core._action("check access and fix invalid YAML in the assets file or follow-up archive, then retry")
        return 1
    if rekey:
        core._gate_followups_cleared(a, affected, now, reason="resolved-association")
        for token, item in rekeyed:
            command = _followup_edit_command(core, a, "--done", target, token)
            print(f"followup: {_followup_origin(core, item)}; entry {token}; if complete, clear it with {command}")
        core._action(f"re-keyed {len(affected)} follow-up(s) from {rekey} to {target}" if affected else
                "no follow-up matches --rekey")
        return 0 if affected else 1
    if restore_ref:
        _print_followup_entries(core, "restored", affected)
        core._action(f"restored {len(affected)} follow-up(s)" if affected else
                "matching follow-ups are already active" if found else "no archived follow-up matches this ref")
        return 0
    if stale_only:
        _print_followup_entries(core, "stale", affected)
        core._action("review the listed follow-ups; run orch.py followups --expire to archive stale entries"
                if affected else "no stale follow-ups")
    elif expire:
        _print_followup_entries(core, "archived", affected)
        core._action(f"archived {len(affected)} follow-up(s); use orch.py followups --restore <ref> to recover an entry"
                if affected else "no stale follow-ups to archive")
    else:
        core._gate_followups_cleared(a, affected, now)
        core._action(f"cleared {len(affected)} followup(s) for {done_ref}")
    return 0


def followups_cmd(core, a):
    core._begin(a)
    now = core.get_now(core._opt_str(a, "now"))
    ap = core._opt_str(a, "assets") or core.def_assets()
    catalog_path = core._opt_str(a, "catalog") or core.DEF_CATALOG
    catalog = core.load_catalog_with_local(catalog_path, ap) if os.path.exists(catalog_path) else {"models": []}
    avail = core._review_discovery(a)

    done_ref, restore_ref = core._opt_str(a, "done"), core._opt_str(a, "restore")
    rekey, target = core._opt_str(a, "rekey"), core._opt_str(a, "ref")
    selector = core._opt_str(a, "entry")
    if selector is not None and not (done_ref or rekey):
        core._action("use --entry with --done or --rekey")
        return 1
    if rekey is not None and (not rekey.strip() or not target or not core._valid_policy_ref(target) or rekey == target):
        core._action("pass --rekey OLD_REF --ref NEW_REF with a distinct valid policy or forge ref")
        return 1
    expire, stale_only = core._opt_bool(a, "expire"), core._opt_bool(a, "stale")
    if done_ref or restore_ref or rekey or expire or stale_only:
        return _apply_followup_edit(
            core, a, ap=ap, now=now, done_ref=done_ref, restore_ref=restore_ref,
            rekey=rekey, target=target, selector=selector, expire=expire, stale_only=stale_only,
        )

    if core._opt_bool(a, "add"):
        kind = core._opt_str(a, "kind") or "ui-review"
        if kind not in core.VALID_FOLLOWUP_KINDS:
            print(f"error: invalid followup kind: {kind} (expected {'|'.join(core.VALID_FOLLOWUP_KINDS)})")
            core._action("rerun followups --add with a valid --kind")
            return 1
        ref_val = core._opt_str(a, "ref")
        needs = core._opt_str(a, "needs") or ("any" if kind == "resume" else "ui-ux-review")
        if not ref_val:
            print("error: followups --add requires --ref")
            core._action("rerun followups --add with --ref <item>")
            return 1
        after = core._opt_str(a, "after")
        if kind == "resume":
            _record_resume(core, ap, ref_val, needs, after, now, on_recovery=core._opt_bool(a, "on_recovery"))
            return 0
        entry = {"kind": kind, "ref": ref_val, "needs": needs}
        if after:
            entry["after"] = after
        if kind == "resume" and core._opt_bool(a, "on_recovery"):
            entry["on_recovery"] = True
        record_followup(core, ap, entry, now=now)
        print(f"followup recorded: [{kind}] {ref_val} (needs {needs})" + (f", after {after}" if after else ""))
        return 0

    assets = _observe_followups(core, ap, core._assets_at(ap), now)
    holds = []
    n_due = print_followups_status(core, catalog, assets, now, available=avail, due_only=core._opt_bool(a, "due"),
                                  a=a, ap=ap, holds=holds)
    if n_due:
        holds.append(f"run the {n_due} due follow-up(s) above, then clear each with followups --done <ref>")
    core._action("; ".join(holds) or "no follow-up is due" + ("; pass --available to check this harness" if avail is None else ""))
    return 0


def _followup_origin(core, followup):
    thread = core._shown(str(followup.get("thread") or "unknown"), 100)
    recorded = core._shown(str(followup.get("recorded_at") or "unknown"), 50)
    return f"thread {thread}, recorded at {recorded}"
