"""Indefinite owner holds recorded with the plan's Current state."""

import json
import os
import re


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


def _display_key(core, key):
    if key.startswith("ref "):
        try:
            return "ref " + core._refs.strip_url_credentials(key[4:])
        except ValueError:
            return "ref <invalid URL>"
    return key


def _hold(core, plan, key):
    slug = os.path.basename(plan["path"]).removesuffix(".md")
    kind, _, value = _display_key(core, key).partition(" ")
    scope = f"{kind} {slug}" + (f"/{value}" if value else "")
    return f"hold {scope} until the owner resumes it"


def plan_holds(core, plan):
    _, records = _records(plan)
    return [_hold(core, plan, key) for key in (("plan",) if "plan" in records else records)]


def read_pause_plan(core, path):
    plan = core._read_plan(path, strict=True)
    _records(plan)
    return plan


def _pause_repo(core, plan):
    if "pause_repo" not in plan:
        plan["pause_repo"] = core._plan_repo(plan, {"default_repo": None}) if plan.get("span") else None
    return plan["pause_repo"]


def _ref_key(core, value, repo):
    if not isinstance(value, str):
        return ""
    value = value.strip()
    try:
        value = core._refs.strip_url_credentials(value)
    except ValueError:
        return value  # Preserve the key of an invalid URL written by an earlier version.
    matches = list(core._forge_matches(value))
    if len(matches) == 1 and not matches[0]["last"] and matches[0].span() == (0, len(value)):
        match = matches[0]
        owner_repo = match["url"] or match["repo"] or repo or ""
        return f"{owner_repo.lower()}#{match['first']}"
    return value


def _same_ref(core, left, right):
    if left == right:
        return True
    short, long = (left, right) if left.startswith("#") else (right, left)
    repo, sep, number = long.partition("#")
    return short == sep + number and number.isascii() and number.isdecimal() and bool(core._forge_repo(repo))


def _labels(core, row, repo):
    raw = row["ref"].strip()
    refs = {_ref_key(core, label, repo) for label in (raw, *re.split(r"[,\s]+", raw)) if label}
    for match in core._forge_matches(raw):
        if not match["last"]:
            owner_repo = match["url"] or match["repo"] or repo or ""
            refs.add(f"{owner_repo.lower()}#{match['first']}")
    return {row["id"], *refs}


def _row_matches(core, row, ref, thread, repo):
    return (thread and thread in row["threads"]) or (
        ref and any(_same_ref(core, ref, label) for label in _labels(core, row, repo)))


def pause_scope(core, plan, *, ref=None, thread=None, records=None):
    """Return the matching record, broadest first within the plan."""
    records = _records(plan)[1] if records is None else records
    if not records or "plan" in records:
        return "plan" if records else None
    repo = _pause_repo(core, plan)
    ref = _ref_key(core, ref, repo)
    rows = [row for row in core._item_rows(plan) if _row_matches(core, row, ref, thread, repo)]
    for row in rows:
        if (key := "item " + row["id"]) in records:
            return key
    refs = {ref} if ref else set()
    for row in rows:
        refs.update(_labels(core, row, repo))
    return next((key for key in records if key.startswith("ref ")
                 and any(_same_ref(core, _ref_key(core, key[4:], repo), label) for label in refs)), None)


def plan_hold(core, plan, **target):
    if key := pause_scope(core, plan, **target):
        return _hold(core, plan, key)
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
    repo = _pause_repo(core, plan)
    ref_key = _ref_key(core, ref, repo)
    key = pause_scope(core, plan, ref=ref_key, thread=thread, records=records)
    if key and (key != "plan" or explicit or ref == os.path.basename(plan["path"]).removesuffix(".md")
                or isinstance(thread, str) and thread == core._owning_thread(plan, {}, len(thread))
                or any(_row_matches(core, row, ref_key, thread, repo) for row in core._item_rows(plan))):
        return key
    if not (ref or thread):
        return None
    snapshot = _snapshot(core, plan["path"]) if snapshot is None else snapshot
    return next((scope for child in snapshot.get("threads", ())
                 if (thread and thread == child["id"] or ref_key and _same_ref(core, ref_key, _ref_key(core, child["ref"], repo)))
                 and (scope := pause_scope(core, plan, ref=child["ref"], thread=child["id"], records=records))), None)


def _paused_plans(core, a, ap, unreadable):
    pdir = core._plans_dir(a, ap)
    try:
        names = os.listdir(pdir)
    except FileNotFoundError:
        return
    except OSError:
        unreadable.add(pdir)
        return
    for _, path, _ in core._board_paths(pdir, names):
        if path:
            try:
                plan = read_pause_plan(core, path)
            except FileNotFoundError:
                continue
            except (OSError, ValueError, PauseStateError):
                unreadable.add(path)
                continue
            if _records(plan)[1]:
                yield plan


def pause_read_note(core, path):
    file = core._shown(core._safe_path(path), 100)
    return f"unreadable pause state in {file}; restore file access or repair its pause record"


def _scan_hold(core, plans, ref, thread, unreadable):
    for plan in plans:
        try:
            key = _matching_scope(core, plan, ref, thread)
        except PauseStateError as exc:
            unreadable.add(exc.path)
            continue
        if key:
            return _hold(core, plan, key)
    return None


def work_hold(core, a, ap, *, ref=None, thread=None, path=None):
    if path is None and (value := core._opt_str(a, "plan")):
        path = core._item_path(a, value, ap)
    if path:
        try:
            plan = read_pause_plan(core, path)
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            raise PauseStateError(path) from None
        key = _matching_scope(core, plan, ref, thread, explicit=True)
        return _hold(core, plan, key) if key else None
    if not (ref or thread):
        return None
    unreadable = set()
    plans = list(_paused_plans(core, a, ap, unreadable))
    hold = _scan_hold(core, plans, ref, thread, unreadable)
    _print_unreadable(core, unreadable)
    return hold


def _print_unreadable(core, paths):
    for line in core._capped(pause_read_note(core, path) for path in sorted(paths)):
        print("note: " + line)


def partition_paused_work(core, a, ap, entries):
    if not entries:
        return [], []
    unreadable = set()
    plans = list(_paused_plans(core, a, ap, unreadable))
    ready, holds = [], []
    for fu, usable in entries:
        if hold := _scan_hold(core, plans, fu.get("ref"), fu.get("thread"), unreadable):
            holds.append(hold)
        else:
            ready.append((fu, usable))
    _print_unreadable(core, unreadable)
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
    targets = [
        f"child: {core._shown(thread, 100)} ({harness or detail.get('harness') or 'harness unknown'}; {detail.get('state', 'verify status')})"
        for thread, harness in children.items()
        if thread != owner and (detail := known.get(thread, {})).get("state") not in core._CLOSED_STATES
    ]

    assets = core._assets_at(ap)
    if not core._map(assets).get("followups"):
        return targets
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
            targets.append(f"followup due: [{fu.get('kind', 'review')}] {core._shown(ref or '', 100)}"
                           + (f" (thread {core._shown(thread, 100)})" if thread else ""))
    return targets


def _requested_pause_key(core, a, plan, records):
    if a.item is not None:
        key = "item " + a.item
        if a.cmd == "resume" and key in records:
            return key
        try:
            row = core._item_target(plan, a.item)
        except ValueError:
            if a.cmd != "resume":
                raise
            row = None
        if row is None:
            if a.cmd == "resume":
                return key
            raise ValueError(f"unknown item {a.item!r} in plan {a.plan!r}")
        return "item " + row["id"]
    if a.ref is not None:
        if not a.ref.strip() or not a.ref.isprintable():
            raise ValueError(f"invalid ref {a.ref!r}; use a nonempty single-line ref")
        return "ref " + _ref_key(core, a.ref.strip(), _pause_repo(core, plan))
    return "plan"


def _matching_keys(core, plan, key, records):
    if key in records:
        return [key]
    if not key.startswith("ref "):
        return []
    repo = _pause_repo(core, plan)
    return [existing for existing in records if existing.startswith("ref ")
            and _same_ref(core, key[4:], _ref_key(core, existing[4:], repo))]


def _unmatched_resume(core, a, path, key, records):
    print(f"error: {a.plan!r} has no unique active pause matching {a.ref or a.item or key!r}")
    board = core._orch_command(a, "board", "--full", "--plans-dir", os.path.dirname(path), preserve=("assets",))
    if not records:
        core._action(board)
        return 1
    commands = []
    for scope in records:
        kind, _, value = _display_key(core, scope).partition(" ")
        flags = [f"--{kind}={value}"] if value else []
        commands.append(core._orch_command(a, "resume", "--plan", a.plan, *flags, preserve=("assets", "plans_dir")))
    decision = "confirm the intended scope with the owner, then run " + " or ".join(commands)
    if not core._FULL and len("action: " + decision) > core.PLAN_LINE_MAX:
        keys = core._shown(", ".join(_display_key(core, scope) for scope in records), 100)
        decision = f"review the active scopes ({keys}) with " + board
    core._action(decision)
    return 1


def pause_cmd(core, a):
    core._begin(a)
    ap = a.assets or core.def_assets()
    path = core._item_path(a, a.plan, ap)
    command = core._orch_command(a, a.cmd, *a._retry_args)
    try:
        os.stat(path)
        with core._file_lock(path + ".items.lock"):
            plan = core._read_plan(path, strict=True)
            if not plan["span"]:
                raise ValueError(f"plan {a.plan!r} requires a Current state section")
            index, records = _records(plan)
            key = _requested_pause_key(core, a, plan, records)
            matches = _matching_keys(core, plan, key, records)
            previous = dict(records)
            if a.cmd == "pause":
                if not a.reason.strip() or not a.reason.isprintable():
                    raise ValueError(f"invalid reason {a.reason!r}; use nonempty single-line text")
                if len(matches) > 1:
                    raise ValueError(f"ambiguous ref {a.ref!r}; use a repository-qualified ref")
                key = matches[0] if matches else key
                records[key] = a.reason.strip()
            else:
                if len(matches) != 1:
                    return _unmatched_resume(core, a, path, key, records)
                key = matches[0]
                del records[key]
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
        print(f"paused: {_hold(core, plan, key).removeprefix('hold ').removesuffix(' until the owner resumes it')}")
        try:
            targets = _cancel_targets(core, a, ap, plan, key)
        except (OSError, ValueError, core._AssetsReadError) as exc:
            print(f"error: cannot list cancellation targets for {a.plan!r}: {exc}")
            core._action(command)
            return 1
        for line in core._capped(targets):
            print(line)
        if targets:
            decision = "cancel the listed active children and due wakeups through their harness or scheduler adapter; confirm they stopped (references/harnesses.md)"
            if not core._FULL and len(targets) > core.CAP:
                decision = "rerun with --full, then " + decision
            core._action(decision)
        else:
            core._action(_hold(core, plan, key))
        return 0
    print(f"resumed: {_display_key(core, key)}")
    if key == "plan":
        core._action("; ".join(_hold(core, plan, remaining) for remaining in records) or "none")
    else:
        core._action(plan_hold(core, plan, records=records, ref=key.split(" ", 1)[1]) or "none")
    return 0
