"""Indefinite owner holds recorded with the plan's Current state."""

import json
import os
import re
import sys


_MARKER = "<!-- orch:paused "
_END = " -->"


class PauseStateError(Exception):
    def __init__(self, path):
        self.path = path


def _records(plan):
    if "pause_records" in plan:
        return plan["pause_records"]
    if not plan.get("span"):
        return None, {}
    start, end = plan["span"]
    markers = [(i, line) for i in range(start + 1, end)
               if (line := plan["plain"][i].rstrip()).startswith(_MARKER)]
    if not markers:
        plan["pause_records"] = None, {}
        return plan["pause_records"]
    try:
        (index, line), = markers
        if not line.endswith(_END):
            raise ValueError
        records = json.loads(line[len(_MARKER):-len(_END)])
        if not isinstance(records, dict) or any(
            (key != "plan" and not key.startswith(("item ", "ref "))) or not isinstance(reason, str)
            for key, reason in records.items()
        ):
            raise ValueError
    except ValueError:
        raise PauseStateError(plan["path"]) from None
    plan["pause_records"] = index, records
    return plan["pause_records"]


def _hold(plan, key):
    slug = os.path.basename(plan["path"]).removesuffix(".md")
    kind, _, value = key.partition(" ")
    scope = f"{kind} {slug}" + (f"/{value}" if value else "")
    return f"hold {scope} until the owner resumes it"


def plan_holds(core, plan):
    _, records = _records(plan)
    return [_hold(plan, key) for key in (("plan",) if "plan" in records else records)]


def _labels(core, row):
    raw = row["ref"].strip()
    refs = {row["id"], raw, *re.split(r"[,\s]+", raw), core._usage_item_label(row)}
    for match in core._forge_matches(raw):
        if not match["last"]:
            number = match["first"]
            repo = match["url"] or match["repo"]
            refs.add(f"#{number}")
            if repo:
                refs.add(f"{repo.lower()}#{number}")
    return refs - {""}


def _ref_key(core, value):
    if not isinstance(value, str):
        return None
    matches = list(core._forge_matches(value))
    if len(matches) == 1 and not matches[0]["last"] and matches[0].span() == (0, len(value)):
        match = matches[0]
        repo = match["url"] or match["repo"] or ""
        return f"{repo.lower()}#{match['first']}"
    return value


def _row_matches(core, row, ref, thread):
    return (ref and _ref_key(core, ref) in _labels(core, row)) or (
        thread and thread in row["threads"])


def pause_scope(core, plan, *, ref=None, thread=None, records=None):
    """Return the matching record, broadest first within the plan."""
    records = _records(plan)[1] if records is None else records
    if not records or "plan" in records:
        return "plan" if records else None
    rows = [row for row in core._item_rows(plan) if _row_matches(core, row, ref, thread)]
    for row in rows:
        if (key := "item " + row["id"]) in records:
            return key
    refs = {_ref_key(core, ref)} if ref else set()
    for row in rows:
        refs.update(_labels(core, row))
    return next((key for key in records if key.startswith("ref ") and key[4:] in refs), None)


def plan_hold(core, plan, **target):
    if key := pause_scope(core, plan, **target):
        return _hold(plan, key)
    return None


def _snapshot(core, path):
    snapshot = path.removesuffix(".md") + core._THREAD_SNAPSHOT
    try:
        return core._read_snapshot(snapshot)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        raise PauseStateError(snapshot) from None


def _matching_scope(core, plan, ref, thread, *, explicit=False, records=None, snapshot=None):
    records = _records(plan)[1] if records is None else records
    if not records:
        return None
    key = pause_scope(core, plan, ref=ref, thread=thread, records=records)
    if key and (key != "plan" or explicit or ref == os.path.basename(plan["path"]).removesuffix(".md")
                or isinstance(thread, str) and thread == core._owning_thread(plan, {}, len(thread))
                or any(_row_matches(core, row, ref, thread) for row in core._item_rows(plan))):
        return key
    if not (ref or thread):
        return None
    snapshot = _snapshot(core, plan["path"]) if snapshot is None else snapshot
    return next((scope for child in snapshot.get("threads", ())
                 if (thread and thread == child["id"] or ref and _ref_key(core, ref) == _ref_key(core, child["ref"]))
                 and (scope := pause_scope(core, plan, ref=child["ref"], thread=child["id"], records=records))), None)


def _paused_plans(core, a, ap):
    pdir = core._plans_dir(a, ap)
    try:
        names = os.listdir(pdir)
    except FileNotFoundError:
        return
    for _, path, _ in core._board_paths(pdir, names):
        if path:
            try:
                plan = core._read_plan(path)
            except FileNotFoundError:
                continue
            if _records(plan)[1]:
                yield plan


def work_hold(core, a, ap, *, ref=None, thread=None, path=None, plans=None):
    if path is None and (value := core._opt_str(a, "plan")):
        path = core._item_path(a, value, ap)
    if path:
        try:
            plan = core._read_plan(path)
        except FileNotFoundError:
            return None
        key = _matching_scope(core, plan, ref, thread, explicit=True)
        return _hold(plan, key) if key else None
    if not (ref or thread):
        return None
    plans = _paused_plans(core, a, ap) if plans is None else plans
    for plan in plans:
        if key := _matching_scope(core, plan, ref, thread):
            return _hold(plan, key)
    return None


def partition_followups(core, a, ap, entries):
    if not entries:
        return [], []
    plans = list(_paused_plans(core, a, ap))
    ready, holds = [], []
    for fu, usable in entries:
        if hold := work_hold(core, a, ap, ref=fu.get("ref"), thread=fu.get("thread"), plans=plans):
            holds.append(hold)
        else:
            ready.append((fu, usable))
    return ready, list(dict.fromkeys(holds))


def _cancel_targets(core, a, ap, plan, key):
    only = {key: ""}
    snapshot = _snapshot(core, plan["path"])
    known = {t["id"]: t for t in snapshot.get("threads", ())}
    owner = core._owning_thread(plan, snapshot, max(map(len, known), default=200))
    children = {}
    for row in core._item_rows(plan):
        if pause_scope(core, plan, ref=row["id"], records=only):
            for thread in row["threads"]:
                children[thread] = row["thread_harnesses"].get(thread)
    for thread, detail in known.items():
        if pause_scope(core, plan, ref=detail["ref"], thread=thread, records=only):
            children.setdefault(thread, detail.get("harness"))
    listed = False
    for thread, harness in children.items():
        detail = known.get(thread, {})
        if thread == owner or detail.get("state") in core._CLOSED_STATES:
            continue
        print(f"child: {core._shown(thread, 100)} ({harness or detail.get('harness') or 'harness unknown'}; {detail.get('state', 'verify status')})")
        listed = True

    assets = core._assets_at(ap)
    if not core._map(assets).get("followups"):
        return listed
    now = core.get_now(a.now)
    catalog = core.load_catalog_with_local(a.catalog or core.DEF_CATALOG, ap)
    if bad := core._expand_available(a):
        raise ValueError(f"unreadable --available file {bad!r}")
    available = core._review_discovery(a)
    if available is not None:
        available = core._harness_offers(assets, available)
    due = (core.due_followups(catalog, assets, now, available=available) if available is not None
           else core.pending_ready_followups(catalog, assets, now))
    for fu, _ in due:
        ref, thread = fu.get("ref"), fu.get("thread")
        if _matching_scope(core, plan, ref, thread, records=only, snapshot=snapshot):
            print(f"followup due: [{fu.get('kind', 'review')}] {core._shown(ref or '', 100)}"
                  + (f" (thread {core._shown(thread, 100)})" if thread else ""))
            listed = True
    return listed


def pause_cmd(core, a):
    core._begin(a)
    ap = a.assets or core.def_assets()
    path = core._item_path(a, a.plan, ap)
    command = core._orch_command(a, a.cmd, *(sys.argv[sys.argv.index(a.cmd) + 1:]))
    try:
        os.stat(path)
        with core._file_lock(path + ".items.lock"):
            plan = core._read_plan(path, strict=True)
            if not plan["span"]:
                raise ValueError(f"plan {a.plan!r} requires a Current state section")
            key = "plan"
            if a.item is not None:
                row = core._item_target(plan, a.item)
                if row is None:
                    raise ValueError(f"unknown item {a.item!r} in plan {a.plan!r}")
                key = "item " + row["id"]
            elif a.ref is not None:
                if not a.ref.strip() or not a.ref.isprintable():
                    raise ValueError(f"invalid ref {a.ref!r}; use a nonempty single-line ref")
                key = "ref " + _ref_key(core, a.ref.strip())
            index, records = _records(plan)
            previous = dict(records)
            if a.cmd == "pause":
                if not a.reason.strip() or not a.reason.isprintable():
                    raise ValueError(f"invalid reason {a.reason!r}; use nonempty single-line text")
                records[key] = a.reason.strip()
            else:
                records.pop(key, None)
            if records != previous:
                lines = plan["lines"].copy()
                position = index if index is not None else plan["span"][0] + 1
                data = json.dumps(records, ensure_ascii=True).replace("--", r"\u002d\u002d")
                eol = "\r\n" if lines[plan["span"][0]].endswith("\r\n") else "\n"
                if lines[position - 1] and not lines[position - 1].endswith(("\n", "\r")):
                    lines[position - 1] += eol
                lines[position:position + int(index is not None)] = [f"{_MARKER}{data}{_END}{eol}"] if records else []
                core._atomic_text(path, "".join(lines), mode=plan["mode"])
    except FileNotFoundError:
        print(f"error: plan {a.plan!r} could not be found at {path!r}")
        core._action(core._orch_command(a, "board", "--full", preserve=("assets", "plans_dir")))
        return 1
    except OSError as exc:
        print(f"error: plan {a.plan!r} could not be updated ({exc.strerror or str(exc)})")
        core._action(command)
        return 1
    except ValueError as exc:
        print(f"error: plan {a.plan!r}, item {a.item!r}, ref {a.ref!r}: {exc}")
        core._action(core._orch_command(a, a.cmd, "--help"))
        return 1
    if a.cmd == "pause":
        print(f"paused: {_hold(plan, key).removeprefix('hold ').removesuffix(' until the owner resumes it')}")
        try:
            listed = _cancel_targets(core, a, ap, plan, key)
        except (OSError, ValueError, core._AssetsReadError) as exc:
            print(f"error: cannot list cancellation targets for {a.plan!r}: {exc}")
            core._action(command)
            return 1
        if listed:
            core._action("cancel the listed active children and due wakeups through their harness or scheduler adapter; confirm they stopped (references/harnesses.md)")
        else:
            core._action(_hold(plan, key))
        return 0
    print(f"{'resumed' if key in previous else 'already resumed'}: {key}")
    if key == "plan":
        core._action("; ".join(_hold(plan, remaining) for remaining in records) or "none")
    else:
        core._action(plan_hold(core, plan, records=records, ref=key.split(" ", 1)[1]) or "none")
    return 0
