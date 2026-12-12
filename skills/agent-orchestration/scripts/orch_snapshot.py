"""Adapt workspace and harness listings to thread snapshots."""

import fnmatch, json, os, re, sys
import shlex
import uuid
from contextlib import suppress
from datetime import timedelta


_THREAD_SNAPSHOT = ".threads.json"
_CONVERSATION_STATE = ".conversations.tick.json"
_OPEN_STATES = {"queued", "running", "waiting", "idle", "held", "quota"}
_CLOSED_STATES = {"closed", "complete", "completed", "done", "landed", "merged", "cancelled", "canceled", "aborted"}
_STALL_WAIT_KINDS = ("command", "approval", "provider-reset")


def _thread_id(value, max_chars):
    return (isinstance(value, str) and 0 < len(value) <= max_chars and value.isprintable()
            and not any(c.isspace() or c in ",|" for c in value))


def _read_json(path):
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def _read_snapshot(core, path):
    return _snapshot_data(core, core._map(_read_json(path)))


def _snapshot_thread(core, t):
    return (isinstance(t, dict)
            and all(isinstance(t.get(k), str) and t[k].strip() for k in ("id", "ref", "state"))
            and t["state"] in _OPEN_STATES | _CLOSED_STATES and t.get("role") in core.VALID_ROLES
            and ("work_type" not in t or (isinstance(t["work_type"], str) and core._WORK_TYPE.fullmatch(t["work_type"])))
            and ("wait_kind" not in t or t["wait_kind"] in _STALL_WAIT_KINDS)
            and all(core._BOOL(t[key]) for key in ("notifies", "pending_work") if key in t))


def _snapshot_data(core, data):
    threads = data.get("threads")
    if (not isinstance(data.get("repo"), str) or core._suspicious_repo(data["repo"]) or not isinstance(threads, list)
            or not all(_snapshot_thread(core, t) for t in threads)
            or len({t["id"] for t in threads}) != len(threads)
            or ("owner_thread" in data and data["owner_thread"] not in {t["id"] for t in threads})
            or ("signals" in data and not core._NAMES(data["signals"]))):
        raise ValueError("repair invalid thread snapshot")
    return data


def _snapshots(core, pdir, repo, aliases):
    try:
        names = sorted(os.listdir(pdir))
    except FileNotFoundError:
        return
    for name in names:
        if not name.endswith(_THREAD_SNAPSHOT):
            continue
        plan = name[:-len(_THREAD_SNAPSHOT)]
        try:
            data = core._map(_read_json(os.path.join(pdir, name)))
        except (OSError, ValueError):
            if not repo:  # a scoped audit can only attribute errors from a readable repo field
                yield plan, None
            continue
        if not repo or core._alias_repo(data.get("repo"), aliases) == repo:
            try:
                data = _snapshot_data(core, data)
            except ValueError:
                data = None
            yield plan, data


_CONVERSATION_STATUSES = ("queued", "running", "waiting", "idle", "unknown")
_CONVERSATION_OUTCOMES = ("unknown", "completed", "failed", "interrupted", "cancelled", "quota")
_CONVERSATION_ALERTS = ("stalled", "failed", "interrupted", "cancelled", "quota", "finished-unreported", "no-thread", "not open")
_CONTINUE_WORK = '"Continue the assigned work and report the outcome."'


_CODEX_QUOTA_ERRORS = {
    "usage_limit_exceeded", "rate_limit_exceeded", "api_key_spend_limit_exceeded",
    "project_spend_limit_exceeded", "organization_spend_limit_exceeded",
}
_CODEX_ZONED_RESET = re.compile(r"\b\d{4}-\d{2}-\d{2}[T ]\d{1,2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:?\d{2})\b")
_CODEX_QUOTA_MESSAGE = re.compile(r"\b(?:usage limit|rate limit|quota)\s+(?:reached|exceeded)\b|\b(?:hit|exceeded) your usage limit\b", re.I)


def _codex_run_error(core, error, timestamp):
    code = error.get("codex_error_info")
    if isinstance(code, dict):
        code = next(iter(code), None)
    if code in ("thread_rollback_failed", "active_turn_not_steerable"):
        return None, None
    message = error.get("message")
    message = message if isinstance(message, str) else ""
    if not (isinstance(code, str) and code in _CODEX_QUOTA_ERRORS or _CODEX_QUOTA_MESSAGE.search(message)):
        return "failed", None
    reset = core._ts({"ts": error.get("reset_at")}, require_offset=True)
    if reset is None and timestamp is not None:
        with suppress(ValueError, OverflowError):
            # Codex can localize absolute reset text without including its time zone.
            reset = core._relative_reset(message, timestamp)
            if reset is None and (explicit := _CODEX_ZONED_RESET.search(message)):
                reset = core._absolute_reset(explicit.group(), timestamp)
    return "quota", reset.isoformat() if reset else None


def _codex_session_id(value):
    try:
        return isinstance(value, str) and str(uuid.UUID(value)) == value
    except ValueError:
        return False


def _codex_rollout(core, path):
    thread_id, turn_id, activity, reset = None, None, None, None
    status, outcome, turn_outcome = "unknown", "unknown", None
    with open(path, "rb") as rollout:
        for line in rollout:
            try:
                record = core._map(json.loads(line))
            except (UnicodeDecodeError, json.JSONDecodeError):
                if not line.endswith(b"\n"):
                    break  # Open writers may leave a partial final record.
                raise
            payload = core._map(record.get("payload"))
            stamp = core._ts({"ts": record.get("timestamp")}, require_offset=True)
            if stamp is not None and (activity is None or stamp > activity):
                activity = stamp
            if record.get("type") == "session_meta" and thread_id is None:
                thread_id = payload.get("id")
            if record.get("type") != "event_msg":
                continue
            kind, event_turn = payload.get("type"), payload.get("turn_id")
            if kind in ("task_started", "turn_started"):
                turn_id, status, turn_outcome = event_turn, "running", None
                continue
            if turn_id and event_turn and event_turn != turn_id:
                continue
            if kind == "error":
                if status != "running":
                    continue
                result, new_reset = _codex_run_error(core, payload, stamp)
            elif kind in ("task_complete", "turn_complete", "turn_aborted"):
                if error := core._map(payload.get("error")):
                    result, new_reset = _codex_run_error(core, error, stamp)
                elif turn_outcome is not None:
                    continue  # A trailing completion must preserve the prior error or abort.
                else:
                    interrupted = kind == "turn_aborted" and payload.get("reason") not in ("replaced", "review_ended")
                    result, new_reset = ("interrupted" if interrupted else "completed"), None
            else:
                continue
            if result is not None:
                status, outcome, turn_outcome, reset = "idle", result, result, new_reset
    if not _codex_session_id(thread_id):
        raise ValueError("missing canonical Codex session ID")
    row = {"id": thread_id, "harness": "codex", "status": status, "last_run_outcome": outcome,
           "last_activity_at": activity.isoformat() if activity else None}
    if reset is not None:
        row["reset_at"] = reset
    return row


def _codex_listing_rows(core, paths, _max_id_chars, wanted_ids=None):
    files = {}
    directory = False
    unreadable = []

    for arg in paths:
        path = os.path.realpath(os.path.expanduser(arg))
        if os.path.isdir(path):
            directory = True
            for folder, dirs, names in os.walk(path, onerror=unreadable.append):
                dirs.sort()
                for name in sorted(fnmatch.filter(names, "rollout-*.jsonl")):
                    # The canonical basename starts with rollout-<19-character timestamp>-.
                    thread_id = name.removeprefix("rollout-")[20:].removesuffix(".jsonl").partition("_")[0]
                    if wanted_ids is None or thread_id in wanted_ids:
                        files[os.path.realpath(os.path.join(folder, name))] = None
        elif os.path.isfile(path):
            files[path] = None
        else:
            raise ValueError("pass readable Codex rollout JSONL files or a sessions directory")
    rows, skipped = [], 0
    for path in files:
        try:
            rows.append(_codex_rollout(core, path))
        except (ValueError, OSError):
            skipped += 1
    if not rows and (files or unreadable or not directory):
        raise ValueError("provide readable Codex rollouts with session metadata, or use App Server status in tick --snapshot")
    notes = [f"skipped {skipped} unreadable or invalid Codex rollout(s)"] if skipped else []
    if unreadable:
        notes.append(f"skipped {len(unreadable)} unreadable Codex session directories")
    return rows, notes, "open" if directory else None


_T3_LISTING = {
    "rows": "threads", "id": "threadId", "activity": "updatedAt", "status": "status",
    "blocked": "blockedOnThreadWait", "tasks": "pendingBackgroundTasks", "awaited": "awaited",
    "statuses": {"preparing": "queued", "starting": "queued", "queued": "queued",
                 "running": "running", "waiting": "waiting", "idle": "idle"},
    "outcomes": {"completed": "completed", "failed": "failed", "interrupted": "interrupted",
                 "cancelled": "cancelled", "rolled_back": "interrupted"},
}


def _adapt_listing_row(core, thread, adapter):
    status = thread.get(adapter["status"])
    if not isinstance(status, str):
        status = "unknown"
    outcome = adapter["outcomes"].get(status, "unknown")
    tasks = thread.get(adapter["tasks"])
    waiting = thread.get(adapter["blocked"]) is True or (
        isinstance(tasks, list) and any(core._map(task).get(adapter["awaited"]) is True for task in tasks))
    row = {"id": thread.get(adapter["id"]),
           "status": "waiting" if waiting else adapter["statuses"].get(status, "idle" if outcome != "unknown" else "unknown"),
           "last_activity_at": thread.get(adapter["activity"]), "last_run_outcome": outcome}
    if isinstance(tasks, list):
        row["pending_background_work"] = bool(tasks)
    return row


def _t3_listing_coverage(pages):
    edges = {}
    for data, listing in pages:
        if "nextCursor" not in listing:
            return "partial"
        cursor = data.get("cursor")
        if "cursor" not in data:
            if len(pages) != 1 or type(listing.get("total")) is not int or listing["total"] != len(listing["threads"]):
                return "partial"
            cursor = 0
        next_cursor = listing["nextCursor"]
        if (type(cursor) is not int or cursor < 0 or cursor in edges
                or (next_cursor is not None and (type(next_cursor) is not int or next_cursor <= cursor))):
            return "partial"
        edges[cursor] = next_cursor
    cursor = 0
    while cursor in edges:
        cursor = edges.pop(cursor)
    return "open" if cursor is None and not edges else "partial"


def _t3_listing_rows(core, paths, max_id_chars, _wanted_ids=None):
    adapter = _T3_LISTING
    observations, invalid_ids, pages = {}, [], []
    for path in paths:
        data = core._map(_read_json(os.path.expanduser(path)))
        listing = core._map(data.get("structuredContent", data))
        page = listing.get(adapter["rows"])
        if not isinstance(page, list):
            raise ValueError(f"provide t3 listing JSON with a {adapter['rows']} array")
        pages.append((data, listing))
        for thread in page:
            row = _adapt_listing_row(core, core._map(thread), adapter)
            row["harness"] = "t3"
            tid = row["id"]
            if not _thread_id(tid, max_id_chars):
                invalid_ids.append(row)
                continue
            activity = row["last_activity_at"]
            stamp = core._ts({"ts": activity}, require_offset=True)
            order = (stamp is not None, stamp, activity is None)
            if tid not in observations or order > observations[tid][0]:
                observations[tid] = (order, row)
    rows = [row for _, row in observations.values()]
    return rows + invalid_ids, [], _t3_listing_coverage(pages)


def _adapt_listings(core, harness, paths, max_id_chars, wanted_ids=None):
    rows, notes, coverage = core._LISTING_ADAPTERS[harness](paths, max_id_chars, wanted_ids)
    threads, validation_notes = _conversation_snapshot(core, {"threads": rows}, max_id_chars)
    notes += validation_notes
    listing = {"harness": harness, "coverage": coverage} if coverage and (coverage != "open" or not notes) else {}
    return threads, notes, listing


def snapshot_cmd(core, a):
    core._begin(a)
    assets = core._assets_at(core._opt_str(a, "assets") or core.def_assets())
    options = core._board_options(assets, core._project_options(a.repo))
    adapter = a.harness or getattr(assets, "adapters", {}).get("snapshot")
    if adapter not in core._LISTING_ADAPTERS:
        core._action("pass --from for a supported snapshot adapter")
        return 1
    try:
        threads, notes, listing = _adapt_listings(core, adapter, a.listings, options["thread_id_max_chars"])
        data = {"threads": list(threads.values())}
        if listing:
            data["listing"] = listing
        payload = json.dumps(data, ensure_ascii=False) + "\n"
        if a.out:
            core._atomic_text(os.path.expanduser(a.out), payload)
        else:
            print(payload, end="", flush=True)
    except (ValueError, OSError) as exc:
        decision = str(exc) if type(exc) is ValueError else "provide readable harness input and a writable --out file"
        print("error: 1 problem(s); action: " + decision)
        return 1
    diagnostics = sys.stdout if a.out else sys.stderr
    for note in notes:
        print("note: " + note, file=diagnostics)
    print("action: run tick --snapshot with the saved snapshot" if a.out
          else "action: use the normalized JSON with tick --snapshot", file=diagnostics)
    return 0


def _conversation_snapshot(core, data, max_id_chars):
    rows = core._map(data).get("threads")
    if not isinstance(rows, list):
        raise ValueError("repair invalid conversation snapshot; provide a threads array")
    threads, seen, duplicates = {}, set(), set()
    invalid = 0
    for row in rows:
        t = core._map(row)
        tid = t.get("id")
        if not _thread_id(tid, max_id_chars) or (t.get("harness") == "codex" and not _codex_session_id(tid)):
            invalid += 1
            continue
        if tid in seen:
            duplicates.add(tid)
            threads.pop(tid, None)
            continue
        seen.add(tid)
        if (t.get("status") not in _CONVERSATION_STATUSES or t.get("last_run_outcome") not in _CONVERSATION_OUTCOMES
                or "last_activity_at" not in t
                or any(t.get(k) is not None and not core._ts({"ts": t[k]}, require_offset=True)
                       for k in ("last_activity_at", "reset_at"))
                or t.get("wait_kind") not in (None, *_STALL_WAIT_KINDS)
                or ("pending_background_work" in t and not core._BOOL(t["pending_background_work"]))
                or ("work_type" in t and (not isinstance(t["work_type"], str) or not core._WORK_TYPE.fullmatch(t["work_type"])))):
            invalid += 1
            continue
        threads[tid] = t
    notes = []
    if invalid:
        notes.append(f"skipped {invalid} invalid snapshot row(s); check IDs, status, outcome, and timestamps")
    if duplicates:
        notes.append(f"ignored rows for {len(duplicates)} duplicate conversation ID(s); keep one observation per ID")
    return threads, notes


def _conversation_classification(core, thread, options, now):
    status, outcome = thread["status"], thread["last_run_outcome"]
    activity = core._ts({"ts": thread["last_activity_at"]})
    limit = core._stall_limit(options, thread.get("work_type", "implementer"))
    overdue = activity is not None and now - activity >= timedelta(minutes=limit)
    if thread.get("wait_kind") or status in ("waiting", "queued"):
        return "healthy"
    if status == "unknown":
        return "unobserved"
    if status == "running":
        return "slow" if overdue else "healthy"
    if outcome == "cancelled":
        return outcome
    if not thread.get("pending_background_work"):
        if outcome in ("failed", "interrupted", "quota"):
            return outcome
        if outcome == "completed":
            return "finished-unreported"
    if activity is None:
        return "unobserved"
    return "stalled" if overdue else "healthy"


def _active_conversation_items(core, rows, options):
    index = core._item_index(rows)
    return {r["id"]: r for r in rows if r["needs"] is False and core._ITEM_ID.fullmatch(r["id"])
            and len(index[r["id"]]) == 1 and core._state_kind(r["state"], options) == "in-progress"}


def _conversation_observations(core, pdir, threads, options, now, listing, item_labels=None, *, paused, unreadable):
    complete = listing.get("coverage") == "open"
    harness = listing.get("harness")
    for slug, path, legacy_path in core._board_paths(pdir, os.listdir(pdir)):
        if not path:
            continue
        source = path
        try:
            plan = core.read_pause_plan(path)
            items = _active_conversation_items(core, core._item_rows(plan), options["board"])
            holds = core.plan_holds(plan)
            if not (items or holds):
                continue
            max_id_chars = options["board"]["thread_id_max_chars"]
            owner = core._owning_thread(plan, {}, max_id_chars)
            if owner is None and legacy_path:
                source = legacy_path
                owner = core._owning_thread(plan, _read_snapshot(core, legacy_path), max_id_chars)
        except (OSError, ValueError, core.PauseStateError):
            unreadable.append(source)
            continue
        if holds:
            paused.setdefault(owner, []).extend(holds)
        for item, row in items.items():
            if core.plan_hold(plan, ref=item):
                continue
            if item_labels is not None:
                item_labels[slug, item] = core._clean_ref(core._usage_item_label(row))
            for tid in dict.fromkeys(row["threads"] or [None]):
                assignment_harness = row["thread_harnesses"].get(tid)
                thread = threads.get(tid)
                observed_harness = (thread or {}).get("harness", harness)
                if assignment_harness and observed_harness and assignment_harness != observed_harness:
                    thread = None
                if thread is not None:
                    kind = _conversation_classification(core, thread, options, now)
                elif tid is None:
                    kind = "no-thread"
                elif complete and harness and assignment_harness == harness:
                    kind = "not open"
                else:
                    kind = "unobserved"
                record = {"plan": slug, "item": item, "thread": tid, "owning_thread": owner, "classification": kind}
                if assignment_harness or (thread and observed_harness):
                    record["harness"] = assignment_harness or observed_harness
                if thread:
                    record["last_activity_at"] = thread["last_activity_at"]
                    if kind == "quota" and (reset := core._ts({"ts": thread.get("reset_at")})):
                        record["reset_at"] = reset.isoformat()
                    if kind == "stalled":
                        record["stall_minutes"] = core._stall_limit(options, thread.get("work_type", "implementer"))
                yield record


def _conversation_item_action(core, a, pdir, alert, mode, *flags):
    plan = os.path.join(pdir, alert["plan"] + ".md")
    return core._item_action(a, mode, plan, alert["item"], *flags, portable=True)


def _conversation_command(core, label, command):
    # Keep portable paths intact. Break long commands between shell arguments so they can still be copied.
    width = core.PLAN_LINE_MAX - 4
    if core._FULL or len(label + command) <= width:
        return [label + command]
    lines = []
    line = label.rstrip()
    for arg in shlex.split(command):
        word = shlex.quote(arg)
        if len(line) + len(word) + 3 > width:
            lines.append(line + " \\")
            line = "  " + word
        else:
            line += " " + word
    return lines + [line]
