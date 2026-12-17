"""Plan board rows, status, nudges and publication."""

import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import sys
from contextlib import contextmanager, nullcontext, suppress
from datetime import datetime, timezone
from typing import NamedTuple

_NUDGE_STATE = ".board-nudges.json"
_BOARD_FILTERS = ("mine", "plans_dir", "assets", "repo", "available", "now", "ledger", "forge_repo")

def _plan_close_due(core, plan, rows, options, now):
    if not rows or not all(row["needs"] is False and core._state_kind(row["state"], options) == "done" for row in rows):
        return False
    finished = max(core._ts({"ts": row["updated"]}) or plan["updated"] for row in rows)
    return (now - finished).total_seconds() >= options["close_after_days"] * 86400


def _plan_status(core, plan, snapshot, options, now, states):
    rows = core._item_rows(plan)
    threads = [t for t in snapshot.get("threads", []) if t["state"] not in core._CLOSED_STATES]
    updated = plan["updated"] if plan["span"] else core._ts({"ts": snapshot.get("updated_at")}) or plan["updated"]
    age = max(0, (now - updated).total_seconds())
    lagging, incomplete = core._lagging_rows(plan, states)
    for row in rows:
        if hold := core.plan_hold(plan, ref=row["id"]):
            row["hold"] = hold
    active = any(not core.plan_hold(plan, ref=t["ref"], thread=t["id"]) for t in threads) or (
        plan["span"] and not core.plan_hold(plan) and (not rows or any(
            "hold" not in row and (row["needs"] or core._state_kind(row["state"], options) != "done") for row in rows)))
    lag_ids = {row["id"] for row in lagging if "hold" not in row}
    for row in rows:
        row["lagging"] = row["id"] in lag_ids
        row["effective_state"] = options["state_prefixes"]["done"][0] if row["lagging"] else row["state"]
    core._project_items(rows, options)
    for row in rows:
        if "hold" in row:
            row["readiness"] = "blocked"
    return {"rows": rows, "threads": threads, "last_updated_at": updated.isoformat(timespec="seconds"),
            "age_hours": round(age / 3600, 2), "stale": bool(active) and age >= options["stale_hours"] * 3600,
            "lag_count": len(lag_ids), "holds": core.plan_holds(plan), "forge_incomplete": incomplete, "owning_thread": core._owning_thread(plan, snapshot, options["thread_id_max_chars"])}


def _plan_refresh_reason(core, plan, snapshot, options, ap, now):
    if plan["span"]:
        states = core._forge_states(core._collect_plan_refs([plan], options), options, ap, now) if options["reconcile"] else {}
        status = _plan_status(core, plan, snapshot, options, now, states)
        return "lag" if status["lag_count"] else "stale" if status["stale"] else None
    return None


def _plan_refresh_action(core, a, path, reason):
    if reason == "lag":
        return "run " + core._item_action(a, "sync", path)
    command = core._orch_command(a, "item", path, "<item-id>", "--state", "<current-state>", preserve=("assets", "repo"))
    return "record the current state: fill <item-id> and <current-state>, then run " + command


def _report_item_hint(core, a, ap, assets, policy, now):
    selector, state, plan_arg = core._opt_str(a, "item"), core._opt_str(a, "state"), core._opt_str(a, "plan")
    if (selector is not None or state is not None) and not (selector and state and plan_arg):
        raise ValueError("pass --plan, --item and --state together for an item update")
    if plan_arg is None:
        return None, None
    if a.kind != "update":
        raise ValueError("use --plan with a reporting update")
    path = core._item_path(a, plan_arg, ap)
    plan = core._read_plan(path)
    if not plan["span"]:
        raise ValueError("use a reporting plan with a Current state section")
    options = core._board_options(assets, policy)
    if selector:
        if not selector.isprintable() or not state.isprintable() or not core._state_kind(state, options):
            raise ValueError("pass a single-line item and a valid configured state")
        row = core._item_target(plan, selector)
        if not row or row["state"] != state:
            return "run " + core._item_action(a, None, path, row["id"] if row else selector, "--state", state), None
    if reason := _plan_refresh_reason(core, plan, {}, options, ap, now):
        key = None
        if reason == "stale":
            key = hashlib.sha256(os.fsencode(path)).hexdigest()[:16] + ":" + _nudge_day(core, now, options)
        return _plan_refresh_action(core, a, path, reason), key
    return None, None


def _nudge_day(core, now, options):
    return now.astimezone(core._ledger_zone(options["nudge_timezone"])).date().isoformat()


def _nudge_candidates(core, a, pdir, plans, day):
    nudges = {}
    for name, plan in plans.items():
        if (plan["stale"] or plan["lag_count"]) and plan["owning_thread"]:
            thread = core._shown(plan["owning_thread"], 90)
            slug = core._shown(name, 70)
            reason = f"{plan['lag_count']} lagging item(s)" if plan["lag_count"] else "stale plan"
            key = f"plan-{hashlib.sha256(name.encode('utf-8')).hexdigest()[:12]}-{day}"
            reason_key = "lag" if plan["lag_count"] else "stale"
            next_step = _plan_refresh_action(core, a, os.path.join(pdir, name + ".md"), reason_key)
            nudges[name] = {"key": key, "thread": plan["owning_thread"],
                            "action": f"action: nudge {thread} for {slug} ({reason}); {next_step}"}
    return nudges


_BOARD_NUDGE_NOTE = "board nudge state unreadable; repair it before claiming nudges"


def _read_board_state(core, path):
    try:
        state = core._read_json(path)
    except FileNotFoundError:
        return {"days": {}}
    except json.JSONDecodeError as exc:
        raise ValueError(f"repair invalid JSON in {path}: {exc}") from exc
    days = state.get("days") if isinstance(state, dict) else None
    if not isinstance(days, dict) or any(not isinstance(day, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", day)
                                         for day in days.values()):
        raise ValueError(f"repair invalid days value {days!r} in {path}")
    return state


def _read_nudge_days(core, path):
    return _read_board_state(core, path)["days"]


def _board_nudges(core, nudges, day, pdir, claim, line_limit, quality_ledger=None, now=None, plans=None):
    if not nudges:
        return {}, 0, None
    path = os.path.join(pdir, _NUDGE_STATE)

    def unclaimed(days):
        available = {name: nudge for name, nudge in nudges.items() if days.get(name) != day}
        emitted = dict(list(available.items())[:line_limit]) if line_limit is not None else available
        return emitted, len(available) - len(emitted)

    if not claim:
        note = None
        try:
            days = _read_nudge_days(core, path)
        except (OSError, ValueError):
            days, note = {}, _BOARD_NUDGE_NOTE
        return (*unclaimed(days), note)
    with core._file_lock(path + ".lock"):
        state = _read_board_state(core, path)
        days = state["days"]
        emitted, extra = unclaimed(days)
        note = None
        if emitted:
            days.update(dict.fromkeys(emitted, day))
            core._atomic_text(path, json.dumps(state) + "\n")
            if quality_ledger:
                claims = [(name, plans[name]["owning_thread"], {"reason": "lag" if plans[name]["lag_count"] else "stale"})
                          for name in emitted]
                rows = core._quality_claim_rows(path, "board-nudge", claims, now, day)
                note = core._append_quality_claims(quality_ledger, rows.values())
        return emitted, extra, note


@contextmanager
def _deliver_owner_questions(core, a, pdir, view, now, hours, *, complete, limit):
    pending = [(name, row) for name, row in view.rows
               if row["group"] == "needs-owner" and (name, row["id"]) not in view.answers]
    path = os.path.join(pdir, _NUDGE_STATE)
    with core._file_lock(path + ".lock"):
        state = _read_board_state(core, path)
        deliveries = state.get("owner_questions", {})
        if not isinstance(deliveries, dict):
            raise ValueError(f"repair invalid owner_questions value {deliveries!r} in {path}")
        previous = deliveries.get(a.mine, {})
        if not isinstance(previous, dict):
            raise ValueError(f"repair invalid owner_questions entry {previous!r} for {a.mine!r} in {path}")
        current = {} if complete else previous.copy()
        due, unchanged = [], 0
        for name, row in pending:
            key = json.dumps([name, row["id"]])
            if "hold" in row:
                if key in previous:
                    current[key] = previous[key]
                continue
            question = [row["decision"], row["state"]]
            if row.get("asked_at") or row.get("decisions"):
                question.extend((row.get("asked_at"), row.get("decisions")))
            fingerprint = hashlib.sha256(json.dumps(question).encode()).hexdigest()
            entry = previous.get(key)
            stamp = core._ts({"ts": entry.get("ts")}, require_offset=True) if isinstance(entry, dict) else None
            if key in previous and (not stamp or not re.fullmatch(r"[0-9a-f]{64}", str(entry.get("fingerprint")))):
                raise ValueError(f"repair invalid delivery value {entry!r} for {key} in {path}")
            if stamp and entry["fingerprint"] == fingerprint and 0 <= (now - stamp).total_seconds() / 3600 < hours:
                row["owner_question_reported"] = True
                unchanged += 1
                current[key] = entry
            else:
                row["owner_question_due"] = True
                due.append((key, fingerprint))
                if key in previous:
                    current[key] = entry
        # Questions are printed first. A compact board can only deliver the ones it shows.
        for key, fingerprint in due[:limit]:
            current[key] = {"fingerprint": fingerprint, "ts": now.isoformat()}
        def record_delivery():
            if current == previous:
                return
            if current:
                deliveries[a.mine] = current
            else:
                deliveries.pop(a.mine)
            state["owner_questions"] = deliveries
            core._atomic_text(path, json.dumps(state) + "\n")

        yield len(due), unchanged, record_delivery


def _board_conversations(core, pdir, plans, notes, options):
    try:
        state = core._read_json(os.path.join(pdir, core._CONVERSATION_STATE))
        alerts = core._map(state).get("alerts")
        stamp = core._ts({"ts": core._map(state).get("observed_at")}, require_offset=True)
        if not isinstance(alerts, list) or not stamp:
            raise ValueError("invalid conversation state")
        active = {name: core._active_conversation_items(plan["rows"], options) for name, plan in plans.items()}
        records = []
        for alert in alerts:
            plan, item, tid, kind = (alert[k] for k in ("plan", "item", "thread", "classification"))
            if kind not in core._CONVERSATION_ALERTS:
                raise ValueError("invalid conversation classification")
            row = active.get(plan, {}).get(item)
            if row is not None and "hold" not in row and tid in (row["threads"] or [None]):
                assigned = row["thread_harnesses"].get(tid)
                if (kind == "not open" and assigned != alert.get("harness")) or (
                        assigned and alert.get("harness") and assigned != alert["harness"]):
                    continue
                records.append({**alert, "owning_thread": plans[plan]["owning_thread"], "observed_at": stamp.isoformat()})
        return records
    except FileNotFoundError:
        return []
    except (OSError, ValueError, TypeError, KeyError):
        notes.append("conversation state unreadable; restore it and rerun tick --snapshot")
        return []


def _board_item_json(core, row, keys, path):
    data = {**{k: row[k] for k in keys}, "needs_owner": row["needs"], "updated_at": row["updated"] or None}
    if row["thread_harnesses"]:
        data["thread_harnesses"] = row["thread_harnesses"]
    if "hold" in row:
        data["hold"] = row["hold"]
    if row["group"] == "needs-owner" and "hold" not in row:
        data["plan_path"] = path
        data["decision_plans"] = row["decision_plans"]
        if "reuse_decision" in row:
            data.update(needs_owner=False, reuse_decision=row["reuse_decision"])
        if "earlier_decision" in row:
            data["earlier_decision"] = row["earlier_decision"]
    with suppress(ValueError):
        if decisions := core._item_decisions(row):
            data["decisions"] = decisions
    return data


def _board_json(core, pdir, plans, nudges, skipped, unreadable, n_owner, options, decision, notes):
    item_keys = ("item", "title", "id", "state", "ref", "decision", "note", "after", "effective_state",
                 "group", "lagging", "readiness", "blockers", "threads")
    plan_keys = ("plan", "has_items", "last_updated_at", "age_hours", "stale", "lag_count", "owning_thread", "forge_incomplete")
    return {
        "plans_dir": core._safe_path(pdir), "skipped": skipped, "unreadable": list(unreadable), "needs_owner": n_owner,
        "stale_plans": [p["plan"] for p in plans.values() if p["stale"]],
        "language": options["language"], "decision": decision,
        "notes": notes,
        "plans": [
            {**{k: p[k] for k in plan_keys}, "nudge": nudges.get(p["plan"]),
             **({"holds": p["holds"]} if p["holds"] else {}),
             "items": [_board_item_json(core, row, item_keys, p["path"]) for row in p["rows"]],
             "threads": [{k: t[k] for k in ("id", "ref", "role", "state", "surface", "surface_rule") if k in t}
                         for t in p["threads"]]}
            for p in plans.values()
        ],
    }


def _board_record_repo(core, record, options):
    plan, snapshot = record
    return (core._plan_repo(plan, options) if plan["span"] else None) or core._forge_repo(snapshot.get("repo"))


def _board_exception(plan, view):
    return (plan["stale"] or plan["lag_count"] or plan["forge_incomplete"] or plan.get("holds")
            or plan["plan"] in view.no_table or plan["plan"] in view.close_due
            or any(item["readiness"] == "blocked" for item in plan["items"]))


def _board_model_labels(core, a, ap, assets):
    discovery = core._opt_str(a, "available")
    if discovery is None:
        return None
    catalog = core.load_catalog_with_local(core.DEF_CATALOG, ap)
    resolve = core._catalog_model_resolver(catalog)
    visible, allowed = set(), set()
    for pair in discovery.split(","):
        pid, _, mid = pair.partition(":")
        if not mid:
            continue
        model, _, _ = core._resolve_offer_model(resolve, mid, core._provider_config(assets, pid))
        allowed.add(mid.casefold())
        if model:
            visible.add(model["id"])
    hidden = set()
    for model in catalog.get("models", []):
        labels = {str(model[key]).casefold() for key in ("id", "name", "family") if model.get(key)}
        labels.update(label.casefold() for label in model.get("aliases") or [])
        (allowed if model["id"] in visible else hidden).update(labels)
    patterns = sorted(hidden - allowed, key=lambda label: (-len(label), label))
    return re.compile(r"(?<![\w.-])(?:" + "|".join(map(re.escape, patterns)) + r")(?![\w-]|\.\w)", re.I) if patterns else None


def release_notification_threads(core, root):
    ap = core.def_assets()
    assets = core._assets_at(ap)
    policy = core._project_options(os.fspath(root))
    mode = core._process_option(core._map(policy.get("Release")), "notify", core._preference(assets, "release.notify"),
                           "active-only", core._PROCESS_MAPS["Release"]["notify"])
    if mode == "none":
        return []
    pdir = core._plans_dir(None, ap)
    options = core._board_options(assets, policy)
    recipients = set()
    try:
        names = os.listdir(pdir)
    except FileNotFoundError:
        return []
    for _, path, snapshot_path in core._board_paths(pdir, names):
        if not path and mode != "all":
            continue
        plan = core._read_plan(path) if path else {"span": None}
        if not plan["span"] and not snapshot_path:
            continue
        if mode == "active-only" and (plan["closed"] or not any(
                core._state_kind(row["state"], options) == "in-progress" for row in core._item_rows(plan))):
            continue
        if owner := core._plan_owner(plan, options["thread_id_max_chars"]) if path else core._owning_thread(
                plan, core._read_snapshot(snapshot_path), options["thread_id_max_chars"]):
            recipients.add(owner)
    return sorted(recipients)


def _version_tuple(value):
    if isinstance(value, str) and re.fullmatch(r"\d+\.\d+\.\d+", value):
        return tuple(map(int, value.split(".")))
    return ()


def _skill_version_notes(core, a, pdir, tracked):
    if not a.mine or not os.path.isdir(pdir):
        return [], None
    skill = os.path.dirname(core.HERE)
    with open(os.path.join(skill, "SKILL.md"), encoding="utf-8") as fh:
        match = re.search(r'^  version:\s*"(\d+\.\d+\.\d+)"$', fh.read(), re.M)
    if not match:
        raise ValueError("restore the installed version in SKILL.md")
    version = match[1]
    entries = {}
    references = Path(skill, "references")
    for path in (references / "changelog.md", *references.glob("changelog-archive-*.md")):
        for line in path.read_text(encoding="utf-8").splitlines():
            if heading := re.fullmatch(r"## (\d+\.\d+\.\d+)\s*", line):
                entries[heading[1]] = []
            elif entries and line.startswith("- "):
                entries[next(reversed(entries))].append(line[2:].strip())
    baseline = max((entry for entry in entries if _version_tuple(entry) < _version_tuple(version)),
                   key=_version_tuple, default=version) if tracked else version
    state = os.path.join(pdir, ".skill-versions.json")
    with core._file_lock(state + ".lock"):
        try:
            versions = core._read_json(state)
        except FileNotFoundError:
            versions = {}
        if not isinstance(versions, dict):
            raise ValueError("invalid skill versions")
        previous = versions.get(a.mine)
        if previous is not None and not _version_tuple(previous):
            raise ValueError(f"repair invalid version acknowledgement {previous!r} for {a.mine!r}")
        if a.ack_version and a.ack_version != version:
            raise ValueError(f"cannot acknowledge {a.ack_version!r}; acknowledge installed version {version}")
        if a.ack_version or previous is None:
            previous = version if a.ack_version else baseline
        updates = [entries[entry] for entry in sorted(entries, key=_version_tuple, reverse=True)
                   if _version_tuple(previous) < _version_tuple(entry) <= _version_tuple(version)]
        quiet = "No orchestrator-facing changes."
        if version in entries and updates and all(notes == [quiet] for notes in updates):
            previous = version
        if versions.get(a.mine) != previous:
            versions[a.mine] = previous
            core._atomic_text(state, json.dumps(versions, sort_keys=True) + "\n")
    if a.ack_version or _version_tuple(previous) >= _version_tuple(version) or not previous:
        return [], None
    notes = [f"skill updated v{previous}→v{version}; re-read SKILL.md and the listed references"]
    notes.extend(note for update in updates for note in update if note != quiet)
    cmd = core._orch_command(a, "board", "--ack-version", version, preserve=("mine", "plans_dir", "assets"))
    return notes, cmd


def _board_records(core, a, pdir, options):
    try:
        names = os.listdir(pdir)
    except OSError:
        names = None
    records, all_plans, skipped, unreadable = {}, {}, 0, {}
    for n, path, snapshot_path in core._board_paths(pdir, names):
        source = path or snapshot_path
        try:
            plan = core.read_pause_plan(path) if path else None
            if plan and plan["span"]:
                all_plans[n] = plan
            if plan and plan["closed"]:
                continue
            source = snapshot_path or path
            snapshot = core._read_snapshot(snapshot_path) if snapshot_path else {}
            if not plan or not plan["span"]:
                if not snapshot_path:  # Briefs and notes share the folder.
                    skipped += 1
                    continue
                plan = {"layout": None, "span": None,
                        "updated": datetime.fromtimestamp(os.path.getmtime(snapshot_path), timezone.utc)}
        except (OSError, ValueError, core.PauseStateError):
            unreadable[n] = source
            continue
        if a.mine is None or core._owning_thread(plan, snapshot, options["thread_id_max_chars"]) == a.mine:
            records[n] = plan, snapshot
    return names, records, all_plans, skipped, unreadable


class _BoardProjection(NamedTuple):
    plans: dict
    rows: list
    answers: dict
    earlier_answers: dict
    close_due: list
    no_table: list
    n_owner: int
    parts: list
    backlog: tuple = ()
    proposal: tuple[str, str] | None = None
    entries: tuple = ()


def _project_board(core, a, pdir, *, records, options, ap, now, unreadable):
    states = {}
    if a.reconcile or options["reconcile"]:
        wanted = core._collect_plan_refs((p for p, _ in records.values()), options)
        states = core._forge_states(wanted, options, ap, now)
    plans = {n: {"plan": n, "path": os.path.abspath(plan["path"]) if "path" in plan else None,
                 "has_items": plan["layout"] is not None,
                 "needs_table": bool(plan["span"] and plan["layout"] is None),
                 **_plan_status(core, plan, snapshot, options, now, states)} for n, (plan, snapshot) in records.items()}
    rows = [(n, row) for n, plan in plans.items() for row in plan["rows"]]
    pending = [(name, row) for name, row in rows if row["group"] == "needs-owner" and "hold" not in row]
    answers, earlier_answers = {}, {}
    if pending:
        index = core._decision_rows(pdir, options, *(p for p, _ in records.values() if p.get("path")))
        for name, row in pending:
            plan = records[name][0]
            matches = core._decision_matches(index, plan, row, options)
            row["decision_plans"] = [{"plan": os.path.basename(other["path"]).removesuffix(".md"),
                                      "item": candidate["id"],
                                      **({"owner": thread} if (thread := core._decision_owner(other, options)) else {})}
                                     for other, candidate in [(plan, row), *matches] if not other["closed"]]
            answer, earlier = core._known_answer(plan, row, matches)
            if answer:
                text, _, _, key = answer
                row["reuse_decision"] = text
                answers[name, row["id"]] = core._decide_action(a, plan, row, text, reuse=key)
            elif earlier:
                row["earlier_decision"] = earlier.date().isoformat()
                earlier_answers.setdefault(earlier.date(), []).append((name, row["id"]))
    close_due = [name for name, plan in plans.items()
                 if not plan["holds"] and _plan_close_due(core, records[name][0], plan["rows"], options, now)]
    no_table = [p["plan"] for p in plans.values() if p["needs_table"] and not p["holds"]]
    n_bad = sum(1 for _, row in rows if row["needs"] is None)
    fixes = ([f"add an Items table to {len(no_table)} plan(s)"] if no_table else []) + ([f"fix {n_bad} Needs owner cell(s)"] if n_bad else [])
    n_owner = len(pending) - len(answers)
    parts = (["reuse decision(s) via the listed decide commands before asking the owner"] if answers else []) + (
        [f"restore read access to {len(unreadable)} plan file(s) (the board is partial), then rerun board"] if unreadable else []) + (
        [f"{' and '.join(fixes)} ({core._ITEMS_TABLE_REF})"] if fixes else [])
    if close_due:
        parts.append(f"review {len(close_due)} finished plan(s) and run orch.py plan close <plan> --note TEXT")
    return _BoardProjection(plans=plans, rows=rows, answers=answers, earlier_answers=earlier_answers,
                            close_due=close_due, no_table=no_table, n_owner=n_owner, parts=parts)


def _export_board(core, a, pdir, *, view, records, assets, ap, nudges, skipped, unreadable, options,
                  decision, notes, alerts, publish, names):
    aliases = core._repo_aliases(assets)
    threads = {}
    for name, plan in view.plans.items():
        repo = core._alias_repo(records[name][1].get("repo"), aliases)
        for thread in plan["threads"]:
            if core.plan_hold(records[name][0], ref=thread["ref"], thread=thread["id"]):
                continue
            key = repo, core._clean_ref(thread["ref"]), thread["role"]
            threads.setdefault(key, []).append(thread)
    repos = {core._alias_repo(records[name][1].get("repo"), aliases) for name in view.plans}
    if repos:
        selections = {}
        protocol = core._sibling_module("orch_protocol_advisories")
        ledger = core._opt_str(a, "ledger") or core.def_ledger(ap)
        entries = list(protocol.review_entries(view.entries))
        for _, _, _, action in protocol.review_actions(core, a, entries, {key[:2] for key in threads}, assets,
                                             core._review_options(assets, core._project_options(a.repo)), ledger, cap_repos=repos):
            notes.append("advisory: " + action)
        for _, entry in entries:
            key = core._alias_repo(entry.get("repo"), aliases), core._ledger_ref_key(entry.get("ref")), core._entry_role(entry)
            if key in threads and entry.get("event") == "select":
                selections[key] = entry.get("surface_rule")
        for key, rule in selections.items():
            if rule in core.SURFACE_RULES:
                for thread in threads[key]:
                    thread.update(surface=core._rule_surface(rule), surface_rule=rule)
    data = _board_json(core, pdir, view.plans, nudges, skipped, unreadable, view.n_owner, options, decision, notes)
    data["stalled_conversations"] = alerts
    if view.backlog:
        data["backlog"] = list(view.backlog)
    if view.close_due:
        data["close_due"] = view.close_due
    if publish:
        try:
            if names is None or unreadable:
                raise OSError("incomplete data")
            target = os.path.abspath(os.path.expanduser(publish))
            local = os.path.join(os.path.realpath(os.path.dirname(target)), os.path.basename(target))
            protected = (".md", core._THREAD_SNAPSHOT, ".tick.json", ".tick.json.lock", ".items.lock", ".dispatch.json", _NUDGE_STATE, _NUDGE_STATE + ".lock", ".skill-versions.json", ".skill-versions.json.lock")
            if any(os.path.dirname(path) == os.path.realpath(pdir) and path.endswith(protected)
                   or os.path.basename(path) in (core._FORGE_CACHE, core._FORGE_CACHE + ".lock")
                   for path in (local, os.path.realpath(target))):
                raise OSError("target overlaps plan state")
            core._atomic_text(target, json.dumps(data, ensure_ascii=False, indent=1) + "\n")
        except OSError:
            print("error: 1 problem(s); action: restore plan access and pass a writable board --publish file"
                  f" (got {core._shown(publish, 120)!r})")
            return 1
    if a.json:
        if getattr(a, "exceptions", False) is True:
            data["plans"] = [plan for plan in data["plans"] if _board_exception(plan, view)]
        try:
            print(core._sibling_module("orch_json").board_output(a, data), end="")
        except ValueError as exc:
            core._action(str(exc))
            return 1
        return 0


def _board_row_lines(core, view, cell, unreadable):
    def owner(row):
        if "reuse_decision" in row:
            return "answer available, " + cell(row["reuse_decision"])
        if row.get("owner_question_reported"):
            return "yes, already reported" + (f": {cell(row['decision'])}" if core._FULL else "")
        if row["needs"]:
            return "yes, " + cell(row["decision"])
        return "no" if row["needs"] is False else f"? ({cell(row['problem'])})"
    lines = []
    for pl, r in sorted(view.rows, key=lambda item: (
        not item[1].get("owner_question_due"), item[1]["group"] != "needs-owner",
    )):
        line = (f"{cell(pl)}: {cell(r['item'])} | {cell(r['state'])} | {cell(r['ref'])} | needs owner: {owner(r)}"
                f" | {cell(r['id'])}: {r['group']}, {r['readiness']}"
                + (" (forge done)" if r["lagging"] else "")
                + (f" ({cell(r['blockers'][0])})" if r["blockers"] and r["group"] != "needs-owner" else ""))
        if "hold" in r:
            line += " | paused"
        elif r["group"] == "needs-owner":
            route = f" | plan {shlex.quote(view.plans[pl]['path'])} | item {r['id']}"
            if not core._FULL and len(line + route) > core.PLAN_LINE_MAX:
                if len(route) > core.PLAN_LINE_MAX - 80:
                    route = " | rerun board with --full or --json for the plan path and item ID"
                line = core._shown(line, core.PLAN_LINE_MAX - len(route))
            line += route
            if "earlier_decision" in r:
                line += " | earlier decision: " + r["earlier_decision"]
            peers = r["decision_plans"]
            summary = " | owner: " + cell(peers[0]["owner"]) if peers[0].get("owner") else ""
            if len(peers) > 1:
                labels = [f"{cell(peer['plan'])}/{cell(peer['item'])}"
                          + (f" ({cell(peer['owner'])})" if peer.get("owner") else "") for peer in peers[1:]]
                summary += " | also: " + ", ".join(core._capped(labels))
            if core._FULL or len(line + summary) <= core.PLAN_LINE_MAX:
                line += summary
            else:
                line = core._shown(line, core.PLAN_LINE_MAX - len(" | see --full for owner and related plans")) + " | see --full for owner and related plans"
        with suppress(ValueError):
            if r["group"] != "needs-owner" and (decisions := core._item_decisions(r)):
                answer = f" | owner decision: {cell(decisions[-1]['text'])}"
                if not core._FULL and len(line + answer) > core.PLAN_LINE_MAX:
                    line = core._shown(line, core.PLAN_LINE_MAX - len(answer))
                line += answer
        lines.append(line)
    lines += [f"{cell(pl)}: unreadable plan file ({cell(core._safe_path(path))})" for pl, path in unreadable.items()]
    lines += [f"{cell(pl)}: no Items table in Current state" for pl in view.no_table]
    lines += [f"{cell(p['plan'])}: {cell(t['id'])} | {t['role']} | {cell(t['state'])} | {cell(t['ref'])}"
              for p in view.plans.values() for t in p["threads"]]
    return lines


def _print_board(core, a, pdir, *, view, unreadable, version_notes, version_ack, alerts, now, notes,
                 nudges, extra, decision):
    cell = (lambda t: t or "-") if core._FULL else (lambda t: core._shown(t, 50) if t else "-")
    n_threads = sum(len(p["threads"]) for p in view.plans.values())
    print(f"board: {len(view.plans)} plan(s), {len(view.rows)} item(s), {view.n_owner} need the owner"
          + (f"; {n_threads} open thread(s)" if n_threads else "")
          + (f"; {len(unreadable)} unreadable" if unreadable else ""))
    for note in core._capped(version_notes):
        print("note: " + note)
    if version_ack:
        if not core._FULL and len(version_ack) + len("acknowledge: ") > core.PLAN_LINE_MAX:
            version_ack = "rerun board with --full to show the acknowledgement command"
        print("acknowledge: " + version_ack)
    for name in core._capped(view.close_due):
        print(f"close due: {cell(name)}")
    for cmd in core._capped(view.answers.values()):
        print(core._decision_command_line("apply: ", cmd))
    earlier_lines = []
    for day, items in view.earlier_answers.items():
        note = f"{core._earlier_decision_note(day)} ({len(items)} item(s))"
        earlier_lines.append(note)
    for note in core._capped(earlier_lines):
        print(note)
    for line in core._sibling_module("orch_board_display")._board_conversation_lines(core, a, pdir, alerts, now):
        print(line)
    lines = _board_row_lines(core, view, cell, unreadable)
    for line in core._capped(lines):
        print(line)
    for line in core._capped(
        f"{'stale' if p['stale'] else 'plan'}: {cell(p['plan'])} | updated {p['age_hours']:g}h ago"
        f" | {p['lag_count']} lagging | owner: {cell(p['owning_thread'])}" for p in view.plans.values()
        if core._FULL or p["stale"] or p["lag_count"]
    ):
        print(line)
    for line in view.backlog:
        print(line)
    for note in notes:
        print("note: " + note)
    for line in core._capped("  " + nudge["action"] for nudge in nudges.values()):
        print(line)
    if extra:
        print(core._more(extra))
    print(decision)
    return 0


def _board_decision(core, pdir, view, names, *, acknowledged, due, unchanged):
    if names is None and not (view.parts or view.proposal):
        return f"ok: no plans folder at {core._shown(core._safe_path(pdir), 120)}; pass --plans-dir"
    if due:
        view.parts.insert(bool(view.answers),
                          f"bring the {due} owner decision(s) to the owner, one line each (SKILL.md Step 7)")
    view.parts[:0] = list(dict.fromkeys(hold for plan in view.plans.values() for hold in plan["holds"]))
    if view.proposal:
        friction = core._sibling_module("orch_friction_signal")
        used = len("action: ") + sum(len(part) + len("; ") for part in view.parts)
        if proposal := friction.filing_proposal(core, view.proposal, core.PLAN_LINE_MAX - used):
            view.parts.append(proposal)
    if view.parts:
        return "action: " + "; ".join(view.parts)
    if acknowledged:
        return f"action: none; version acknowledged, {unchanged} unchanged owner decision(s) already reported"
    if unchanged:
        return f"ok: {unchanged} unchanged owner decision(s) already reported"
    return f"ok: {len(view.rows)} item(s) across {len(view.plans)} plan(s); none needs the owner"


def board_cmd(core, a):
    core._begin(a)
    ap = core._opt_str(a, "assets") or core.def_assets()
    pdir = core._plans_dir(a, ap)
    now = core.get_now(core._opt_str(a, "now"))
    assets = core._assets_at(ap)
    policy = core._project_options(a.repo)
    options = core._board_options(assets, policy)
    if getattr(a, "_read_only_query", False) is True:
        options["reconcile"] = False
    if a.mine is not None and not core._thread_id(a.mine, options["thread_id_max_chars"]):
        core._action("pass a valid owner conversation ID with --mine")
        return 1
    forge_repo = core._opt_str(a, "forge_repo")
    if forge_repo and not core._forge_repo(forge_repo):
        core._action("pass --forge-repo OWNER/REPO with a valid repository name")
        return 1
    publish = core._opt_str(a, "publish")
    if a.ack_version and (not a.mine or not os.path.isdir(pdir)):
        core._action("pass --mine and an existing plans directory with --ack-version")
        return 1
    if a.nudge and publish:
        print("error: 1 problem(s); action: run --nudge separately from --publish")
        return 1
    names, records, all_plans, skipped, unreadable = _board_records(core, a, pdir, options)
    if repo := core._opt_str(a, "board_repo"):
        records = {name: record for name, record in records.items()
                   if _board_record_repo(core, record, options) == core._forge_repo(repo)}
    view = _project_board(core, a, pdir, records=records, options=options, ap=ap, now=now, unreadable=unreadable)
    try:
        version_notes, version_ack = _skill_version_notes(core, a, pdir, bool(view.plans)) if not (a.json or publish) or a.ack_version else ([], None)
    except (OSError, ValueError) as exc:
        core._action(str(exc) if isinstance(exc, ValueError) else "restore access to the skill and version acknowledgements")
        return 1
    if version_ack:
        view.parts.append("read the skill update and follow the acknowledgement above")
    day = _nudge_day(core, now, options)
    try:
        candidates = _nudge_candidates(core, a, pdir, view.plans, day)
        limit = None if (core._FULL or a.json or publish) else core.CAP
        nudges, extra, nudge_note = _board_nudges(core, candidates, day, pdir, a.nudge, limit,
                                                 core._quality_claim_ledger(ap, assets, a.repo) if a.nudge else None, now, view.plans)
    except (OSError, ValueError):
        print("error: 1 problem(s); action: restore access to valid board nudge state")
        return 1
    board_flags = ["--reconcile"] if a.reconcile else []
    if repo or getattr(a, "exceptions", False) is True:
        board_flags += ["--json", *(["--repo", repo] if repo else []), *(["--exceptions"] if a.exceptions else [])]
    if nudges and nudge_note != _BOARD_NUDGE_NOTE:
        claim = core._orch_command(a, "board", "--nudge", *board_flags, *(["--full"] if core._FULL else []),
                              preserve=_BOARD_FILTERS)
        view.parts.append("send the listed daily nudges" if a.nudge else "claim nudges with " + claim)
    notes = [core._FORGE_NOTE.removeprefix("note: ")] if any(p["forge_incomplete"] for p in view.plans.values()) else []
    notes.extend([nudge_note] if nudge_note else [])
    backlog = core._sibling_module("orch_backlog_board")
    try:
        lines, ranking_notes, proposal, entries = backlog.board_ranking(core, a, assets, ap, now, options, records)
        view = view._replace(backlog=tuple(lines), proposal=proposal, entries=tuple(entries))
        notes.extend(ranking_notes)
        health = core._sibling_module("orch_child_health")
        health_lines, alert = health.board(core, a, pdir, assets, options, now, policy, entries, all_plans)
        view = view._replace(backlog=(*view.backlog, *health_lines))
        if alert:
            view.parts.append(health.ACTION)
    except (OSError, ValueError, core.PauseStateError):
        notes.append("unable to read backlog evidence; restore ledger access and rerun board")
    try:
        evidence = core._sibling_module("orch_runtime_evidence")
        ledger_path = core.def_ledger(ap)
        rows = [row for _, row in core._ledger.backend(ledger_path).iter_entries() if row.get("event") == "runtime-evidence"]
        if evidence.signals(rows, now):
            notes.append("runtime evidence needs review; run " + core._orch_command(a, "runtime-evidence", preserve=("assets",)))
    except (OSError, ValueError):
        notes.append("runtime evidence unavailable; restore ledger access and run orch.py runtime-evidence")
    worktrees = core._sibling_module("orch_worktrees").worktree_advisory(core, a.repo, assets, policy, ap)
    if worktrees:
        notes.append(worktrees)
    alerts = _board_conversations(core, pdir, view.plans, notes, options) if names is not None else []
    if alerts:
        recover = core._orch_command(a, "board", "--full", *board_flags, preserve=_BOARD_FILTERS)
        view.parts.append("confirm current worker status and follow the listed recovery steps" if core._FULL and not a.json
                     else "show the recovery steps with " + recover)
    return _output_board(
        core, a, pdir, view=view, names=names, unreadable=unreadable, now=now, options=options, limit=limit,
        publish=publish, ap=ap, assets=assets, records=records, nudges=nudges, skipped=skipped,
        notes=notes, alerts=alerts, extra=extra, version_notes=version_notes, version_ack=version_ack)


def _output_board(core, a, pdir, *, view, names, unreadable, now, options, limit, publish, ap, assets,
                  records, nudges, skipped, notes, alerts, extra, version_notes, version_ack):
    deliveries = nullcontext((view.n_owner, 0, None))
    if a.mine and names is not None and (a.ack_version or not (a.json or publish)):
        deliveries = _deliver_owner_questions(
            core, a, pdir, view, now, options["owner_question_reminder_hours"], complete=not unreadable, limit=limit)
    try:
        with deliveries as (due, unchanged, record_delivery):
            decision = _board_decision(core, pdir, view, names, acknowledged=a.ack_version,
                                       due=due, unchanged=unchanged)
            if hidden := _board_model_labels(core, a, ap, assets):
                for _, row in view.rows:
                    for key in ("item", "title", "state", "effective_state", "note", "decision", "problem"):
                        if isinstance(row.get(key), str):
                            row[key] = hidden.sub("[unavailable in this harness]", row[key])
            result = None
            if a.json or publish:
                result = _export_board(
                    core, a, pdir, view=view, records=records, assets=assets, ap=ap, nudges=nudges,
                    skipped=skipped, unreadable=unreadable, options=options, decision=decision,
                    notes=notes, alerts=alerts, publish=publish, names=names)
            if result is None:
                result = _print_board(
                    core, a, pdir, view=view, unreadable=unreadable, version_notes=version_notes,
                    version_ack=version_ack, alerts=alerts, now=now, notes=notes, nudges=nudges,
                    extra=extra, decision=decision)
            if result == 0 and record_delivery:
                sys.stdout.flush()
                try:
                    record_delivery()
                except OSError as exc:
                    print(f"error: could not record owner question delivery: {exc}", file=sys.stderr)
                    return 1
            return result
    except (OSError, ValueError) as exc:
        core._action(str(exc) if isinstance(exc, ValueError) else f"restore access to {exc.filename or pdir!r}")
        return 1
