"""Plan discovery, Markdown records and plan commands."""

import hashlib
import json
import os
import re
import shlex
import stat
from contextlib import suppress
from datetime import datetime, timezone


DEFAULT_PLAN_CLOSE_OUTCOME = "done"

# Durable state (references/supervision.md): a plan's "Current state" is rewritten in place; history goes to <slug>.log.md.
PLAN_MAX_LINES = 150  # about 2K tokens: every resume and supervision tick rereads it
PLAN_MAX_KB = 40  # about 10K tokens for the whole plan file

_PLAN_HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")


def _plans_dir(core, a, assets_path):
    return os.path.expanduser(core._opt_str(a, "plans_dir") or os.path.join(os.path.dirname(os.path.abspath(assets_path)), "plans"))


def _state_span(lines):
    """(start, end) of the plan's "Current state" section, heading included and the next same-or-higher heading excluded; or None."""
    for i, ln in enumerate(lines):
        m = _PLAN_HEADING.match(ln)
        if m and re.fullmatch(r"current state(?:\s*\(.*\))?:?", m.group(2).lower()):  # "## Current state (rewrite in place)" too
            level = len(m.group(1))
            end = next((j for j in range(i + 1, len(lines)) if (n := _PLAN_HEADING.match(lines[j])) and len(n.group(1)) <= level), len(lines))
            return i, end
    return None


_ITEM_COLS = (("owner", r"needs owner"), ("id", r"^(?:id|item id)$"), ("item", r"item|program|work"),
              ("what", r"what|change"), ("state", r"state|status"), ("ref", r"pr|issue|ref|link"),
              ("note", r"^notes?$"), ("after", r"^(?:after|depends on)$"), ("updated", r"^(?:updated|updated at)$"),
              ("threads", r"^threads?$"), ("thread_harnesses", r"^thread harnesses$"), ("decisions", r"^decisions$"),
              ("failure_class", r"^failure class$"),
              ("asked_at", r"^asked at$"), ("rejected_decisions", r"^rejected decisions$"))
_THREAD_HARNESS = re.compile(r"[a-z0-9][a-z0-9._-]*")
_ITEM_HEADERS = {"id": "ID", "item": "Item", "state": "State", "ref": "PR / issue", "owner": "Needs owner",
                 "note": "Note", "after": "After", "updated": "Updated"}
_OWNER_RE = re.compile(r"(?i)^(?:(no)|yes\s*:\s*(\S.*))$")
_ITEM_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_GENERATED_ITEM_ID = re.compile(r"i-[0-9a-f]{8}(?:-\d+)?", re.I)
_ITEMS_TABLE_REF = "references/supervision.md#items-table"
_TABLE_SEPARATOR = re.compile(r":?-+:?")


def _cells(line):
    # A pipe is a delimiter after an even number of backslashes.
    parts = re.split(r"(?<!\\)((?:\\\\)*)\|", line.strip())
    cells = [(part + escapes).strip() for part, escapes in zip(parts[::2], parts[1::2] + [""])]
    return cells[1:len(cells) - int(parts[-1] == "")] if parts[0] == "" else cells


def _cell_value(cell):
    return re.sub(r"\\([\\|])", r"\1", cell)


def _item_cell(value):
    return value.replace("\\", "\\\\").replace("|", "\\|")


def _item_id(title, used):
    base = "i-" + hashlib.sha256(title.encode("utf-8")).hexdigest()[:8]
    candidate, suffix = base, 1
    while candidate in used:
        suffix += 1
        candidate = f"{base}-{suffix}"
    return candidate


def _unfenced(lines):
    """`lines` with fenced code blocks blanked (same length), so examples in a plan never read as plan data."""
    out, fence = [], None
    for ln in lines:
        m = re.match(r"^\s{0,3}(`{3,}|~{3,})", ln)
        if fence:
            if m and m.group(1)[0] == fence[0] and len(m.group(1)) >= len(fence) and not ln.strip()[len(m.group(1)):].strip():
                fence = None
            out.append("")
        elif m:
            fence = m.group(1)
            out.append("")
        else:
            out.append(ln)
    return out


def _items_layout(core, lines, start, end):
    for i in range(start, end):
        head = _cells(lines[i]) if lines[i].lstrip().startswith("|") else []
        if "needs owner" not in [c.lower() for c in head]:
            continue
        columns, used = {}, set()
        for key, pattern in _ITEM_COLS:
            index = next((k for k, col in enumerate(head) if k not in used and re.search(rf"\b(?:{pattern})\b", col.lower())), None)
            if index is not None:
                columns[key] = index
                used.add(index)
        rows, j = [], i + 1
        separator = None
        while j < end and lines[j].lstrip().startswith("|"):
            cells = _cells(lines[j])
            if j == i + 1 and cells and all(_TABLE_SEPARATOR.fullmatch(c) for c in cells):
                separator = cells
            else:
                row = {k: _cell_value(cells[n]) if n < len(cells) else "" for k, n in columns.items()}
                for k in _ITEM_HEADERS:
                    row.setdefault(k, "")
                row["threads"] = _after_ids(row.get("threads", ""))
                raw_harnesses = row.get("thread_harnesses")
                row["thread_harnesses"] = {}
                if raw_harnesses:
                    with suppress(ValueError):
                        stored = core._map(json.loads(raw_harnesses))
                        row["thread_harnesses"] = {tid: tag for tid in row["threads"]
                                                   if isinstance(tag := stored.get(tid), str) and _THREAD_HARNESS.fullmatch(tag)}
                wide = len(cells) == len(head)
                owner = _OWNER_RE.fullmatch(row["owner"]) if wide else None
                label = row["item"] or ("" if "id" in columns else _cell_value(cells[0]) if cells else "")
                title = row.get("what") or label or row["id"]
                rows.append({**row, "item": " ".join(filter(None, (label or row["id"], row.get("what")))),
                             "title": title, "legacy_key": label if row.get("what") else "", "after": _after_ids(row["after"]),
                             "line": j, "cells": cells, "wide": wide, "needs": None if not owner else not owner[1],
                             "decision": owner[2] if owner else None,
                             "problem": None if owner else row["owner"] if wide else f"row has {len(cells)} cells, header {len(head)}"})
            j += 1
        _assign_legacy_ids(rows, "id" in columns)
        return {"start": i, "end": j, "head": head, "columns": columns, "separator": separator, "rows": rows}
    return None


def _after_ids(value):
    return [part.strip() for part in value.split(",")] if value else []


def _assign_legacy_ids(rows, explicit):
    if explicit:
        return
    # Keep legacy short codes where they were in a separate column from the title.
    legacy_ids = {r["legacy_key"] for r in rows if _ITEM_ID.fullmatch(r["legacy_key"])}
    used = set(legacy_ids)
    for row in rows:
        key = row["legacy_key"]
        row["id"] = key if key in legacy_ids else _item_id(row["title"], used)
        used.add(row["id"])


def _read_plan(core, path, *, strict=False):
    with open(path, encoding="utf-8", errors="strict" if strict else "replace", newline="") as fh:
        lines = fh.readlines()
        info = os.fstat(fh.fileno())
        updated = datetime.fromtimestamp(info.st_mtime, timezone.utc)
    plain = _unfenced([ln.rstrip("\r\n") for ln in lines])
    span = _state_span(plain)
    closure_markers = [index for index in range(span[0] + 1, span[1])
                       if re.fullmatch(r"<!-- orch:closed [^ ]+ -->", plain[index])] if span else []
    return {"path": path, "lines": lines, "plain": plain, "span": span,
            "closed": bool(closure_markers), "closure_markers": closure_markers,
            "layout": _items_layout(core, plain, *span) if span else None, "updated": updated, "mode": stat.S_IMODE(info.st_mode)}


def _item_rows(plan):
    layout = plan["layout"]
    return layout["rows"] if layout else []


def _state_kind(state, options):
    state = " ".join(state.casefold().split())
    if state == "dropped":
        return "done"
    matches = [(len(p), kind) for kind, prefixes in options["state_prefixes"].items() for prefix in prefixes
               if state.startswith(p := " ".join(prefix.casefold().split()))
               and (len(state) == len(p) or not state[len(p)].isalnum())]
    return max(matches, default=(0, None))[1]


def _item_index(rows):
    ids = {}
    for row in rows:
        ids.setdefault(row["id"], []).append(row)
    return ids


def _depends_on_self(row, ids):
    pending, seen = list(row["after"]), set()
    while pending:
        ref = pending.pop()
        if ref == row["id"]:
            return True
        if ref not in seen and len(ids.get(ref, ())) == 1:
            pending.extend(ids[ref][0]["after"])
        seen.add(ref)
    return False


def _project_items(rows, options):
    ids = _item_index(rows)
    done_candidates = []
    for row in rows:
        kind = _state_kind(row["state"], options)
        effective_kind = _state_kind(row["effective_state"], options) if row.get("lagging") else kind
        group = "needs-owner" if row["needs"] or kind == "needs-owner" else effective_kind
        blockers = []
        if not _ITEM_ID.fullmatch(row["id"]):
            blockers.append("missing or invalid item ID")
        elif len(ids[row["id"]]) > 1:
            blockers.append(f"duplicate item ID {row['id']}")
        if group == "needs-owner":
            blockers.append(row["decision"] or "owner decision")
        elif row["needs"] is None:
            blockers.append("invalid Needs owner cell")
        if kind == "blocked":
            blockers.append(row["state"])
        if not kind:
            blockers.append("unrecognized state")
        if len(set(row["after"])) != len(row["after"]):
            blockers.append("duplicate dependency")
        if _depends_on_self(row, ids):
            blockers.append("dependency cycle")
        if kind == "done" and not blockers:
            done_candidates.append(row)
        row.update(group=group if group in ("needs-owner", "in-progress", "done") else "pending", blockers=blockers,
                   readiness={"done": "finished", "in-progress": "active"}.get(kind, "ready"))

    # Dependencies are satisfied by recorded completion, including each prerequisite's own dependencies.
    finished = set()
    while True:
        complete = {r["id"] for r in done_candidates if finished.issuperset(r["after"])}
        if complete == finished:
            break
        finished = complete
    for row in rows:
        blockers = row["blockers"]
        for dep in dict.fromkeys(row["after"]):
            matches = ids.get(dep, [])
            if not matches or not _ITEM_ID.fullmatch(dep):
                blockers.append(f"missing dependency {dep or '?'}")
            elif len(matches) != 1:
                blockers.append(f"ambiguous dependency {dep}")
            elif dep not in finished:
                blockers.append(f"{dep} ({matches[0]['state'] or 'unfinished'})")
        if blockers:
            row["readiness"] = "blocked"


def _item_path(core, a, value, ap):
    path = os.path.expanduser(value)
    if path and os.path.basename(path) == path and not os.path.exists(path):
        path = os.path.join(_plans_dir(core, a, ap), path if path.endswith(".md") else path + ".md")
    return os.path.realpath(path)


def _item_action_path(value):
    path = os.path.abspath(os.path.expanduser(value))
    try:
        return os.path.relpath(path)
    except ValueError:  # A path on another drive cannot be written relative to the current directory.
        return path


def _item_action(core, a, mode, plan, selector=None, *flags, portable=False):
    ap = core._opt_str(a, "assets") or core.def_assets()
    path_arg = os.path.abspath if portable else _item_action_path
    options = []
    if os.path.realpath(ap) != os.path.realpath(core.def_assets()):
        options.extend(("--assets", path_arg(os.path.expanduser(ap))))
    for name in ("repo",) if portable else ("repo", "plans_dir"):
        if value := core._opt_str(a, name):
            options.extend(("--" + name.replace("_", "-"), path_arg(os.path.expanduser(value))))
    slug = os.path.basename(plan).removesuffix(".md")
    if portable or slug in ("sync", "handoff", "ready", "lifecycle") or slug.startswith("-") or _item_path(core, a, slug, ap) != os.path.realpath(plan):
        target = path_arg(plan)
        if os.path.basename(target) == target or target.startswith("-"):
            target = os.path.join(".", target)
    else:
        target = slug
    if mode:
        args = [mode, target, *flags, *options]
    elif selector.startswith("-"):
        args = [*flags, *options, "--", target, selector]
    else:
        args = [target, selector, *flags, *options]
    return "orch.py item " + shlex.join(args)


def _item_target(core, plan, selector, *, new=False):
    rows = _item_rows(plan)
    matches = [r for r in rows if r["id"] == selector]
    generated = _GENERATED_ITEM_ID.fullmatch(selector)
    if not matches and not generated:
        matches = [r for r in rows if selector in (r["title"], r["item"], r["legacy_key"])]
    if len(matches) > 1 or (matches and len(_item_index(rows)[matches[0]["id"]]) != 1):
        raise ValueError("use a unique item ID")
    if matches:
        return matches[0]
    missing = f"no item {core._shown(selector, 60)} in {core._shown(core._safe_path(plan['path']), 100)}"
    if generated:
        raise ValueError(f"{missing}; use the correct ID or an explicit title for a new item")
    if not new and _ITEM_ID.fullmatch(selector):
        raise ValueError(f"{missing}; pass --new to orch.py item to create it")
    return None


def _item_changes(core, a, max_id_chars):
    values = {"state": a.state, "note": a.note, "ref": a.ref, "after": a.after}
    if a.replace_thread is not None and (not core._thread_id(a.replace_thread, max_id_chars) or not a.thread
                                         or len(a.thread) != 1 or not core._thread_id(a.thread[0], max_id_chars)):
        raise ValueError("pass --replace-thread=<old-id> and one --thread=<new-id>")
    if a.thread_harness is not None:
        if not a.thread or a.thread == [""] or not _THREAD_HARNESS.fullmatch(a.thread_harness):
            raise ValueError("pass --thread-harness with at least one --thread and a lowercase harness ID")
        if a.thread_harness == "codex" and any(not core._codex_session_id(tid) for tid in a.thread):
            raise ValueError("use a canonical Codex session UUID with --thread-harness codex")
    if a.thread is not None:
        if a.thread != [""] and any(not core._thread_id(t, max_id_chars) for t in a.thread):
            raise ValueError(f"give --thread a valid ID (up to {max_id_chars} characters) or pass --thread '' to clear assignments")
        values["threads"] = ", ".join(dict.fromkeys(t for t in a.thread if t))
    if a.needs_owner is not None:
        if not a.needs_owner.strip():
            raise ValueError("give --needs-owner a decision")
        values["owner"] = "yes: " + a.needs_owner.strip()
    elif a.no_needs_owner:
        values["owner"] = "no"
    if any(v and not v.isprintable() for v in values.values()):
        raise ValueError("use single-line item values")
    return {k: v.strip() for k, v in values.items() if v is not None}


def _update_thread_harnesses(row, changes, assigned_ids, harness):
    old = row.get("thread_harnesses", {})
    tags = {tid: old[tid] for tid in _after_ids(changes["threads"]) if tid in old}
    if harness:
        tags.update(dict.fromkeys(assigned_ids, harness))
    if tags != old:
        changes["thread_harnesses"] = json.dumps(tags, ensure_ascii=False) if tags else ""


def _apply_item(core, plan, selector, changes, options, *, new, replace_thread=None, thread_harness=None):
    rows = _item_rows(plan)
    row = _item_target(core, plan, selector, new=new)
    if "state" in changes and not _state_kind(changes["state"], options):
        raise ValueError("use a state from preferences.board.state_prefixes")
    if row is None:
        if replace_thread is not None:
            raise ValueError("use --replace-thread on an existing item")
        ids = _item_index(rows)
        row = {"id": _item_id(selector, ids), "title": selector, "line": None, "cells": [],
               "wide": True, "state": options["state_prefixes"]["pending"][0], "owner": "no", "after": []}
        rows.append(row)
    if not row["wide"] or not _ITEM_ID.fullmatch(row["id"]):
        raise ValueError("repair the item's column count or ID, then rerun item")
    changes = dict(changes)
    assigned_ids = _after_ids(changes.get("threads", ""))
    if replace_thread is not None:
        replacement = changes["threads"]
        existing = row["threads"]
        if replace_thread not in existing and replacement not in existing:
            raise ValueError("the old conversation is no longer assigned. Read the item with --json before updating")
        changes["threads"] = ", ".join(dict.fromkeys(replacement if tid == replace_thread else tid for tid in existing))
    if "threads" in changes:
        _update_thread_harnesses(row, changes, assigned_ids, thread_harness)
    if "after" in changes:
        deps = _after_ids(changes.pop("after"))
        ids = _item_index(rows)
        if len(set(deps)) != len(deps) or any(not _ITEM_ID.fullmatch(dep) or len(ids.get(dep, ())) != 1 for dep in deps):
            raise ValueError("give --after a comma-separated list of distinct existing IDs")
        row["after"] = deps
        if _depends_on_self(row, ids):
            raise ValueError("choose --after IDs that keep the dependency graph acyclic")
        changes["after"] = ", ".join(deps)
    row["changes"] = changes
    return row


def _item_table_columns(rows, head, columns):
    headers = dict(_ITEM_HEADERS)
    for key, label in (("threads", "Threads"), ("thread_harnesses", "Thread harnesses"),
                       ("decisions", "Decisions"), ("failure_class", "Failure class"),
                       ("asked_at", "Asked at"), ("rejected_decisions", "Rejected decisions")):
        if any(key in (r.get("changes") or {}) for r in rows):
            headers[key] = label
    for key, heading in headers.items():
        if key not in columns:
            columns[key] = len(head)
            head.append(heading)
    return head, columns


_UNBLOCK_MARKER = re.compile(r"<!-- orch:unblocked (.+) -->")


def _item_blocked(state, owner, options):
    question = _OWNER_RE.fullmatch(owner)
    return _state_kind(state, options) in ("blocked", "needs-owner") or bool(question and question[2])


def _unblock_times(core, plan):
    start, end = plan["span"]
    if plan["layout"]:
        end = plan["layout"]["start"]
    for index in range(start + 1, end):
        if match := _UNBLOCK_MARKER.fullmatch(plan["plain"][index].rstrip()):
            with suppress(ValueError):
                return index, core._map(json.loads(match[1]))
            return index, {}
    return None, {}


def _record_unblocks(core, plan, rows, options, result, stamp, eol):
    unblocked = []
    for row in rows:
        changes = row.get("changes", {})
        state, owner = row["state"], row["owner"]
        if (_item_blocked(state, owner, options)
                and not _item_blocked(changes.get("state", state), changes.get("owner", owner), options)):
            unblocked.append(row["id"])
    if not unblocked:
        return
    # Keep the cutoff with the plan and commit it in the same atomic write as the state change.
    at, times = _unblock_times(core, plan)
    times.update(dict.fromkeys(unblocked, stamp))
    data = json.dumps(times, separators=(",", ":")).replace("--", r"--")
    marker = f"<!-- orch:unblocked {data} -->{eol}"
    if at is None:
        result.insert(plan["span"][0] + 1, marker)
    else:
        # The marker lives before the table, so rebuilding the table preserves its index.
        result[at] = marker


def _write_items(core, plan, rows, now, *, options=None, close_note=None):
    current = plan
    for attempt in range(2):
        text = _render_items(core, current, rows, now, options, close_note)
        expected = "".join(current["lines"]).encode("utf-8")
        if core._atomic_text(current["path"], text, mode=current["mode"], expected=expected):
            plan["items_written"] = True
            return text
        if attempt:
            break
        current = _read_plan(core, plan["path"], strict=True)
        old, new = plan["layout"], current["layout"]
        if not old or not new or current["closed"] != plan["closed"]:
            break
        # Replay only against an unchanged table. Prose above it may have shifted the rows.
        if plan["lines"][old["start"]:old["end"]] != current["lines"][new["start"]:new["end"]]:
            break
        shift = new["start"] - old["start"]
        rows = [dict(row, line=row["line"] + shift) if row["line"] is not None else row for row in rows]
    raise ValueError("plan changed during update; read the latest plan and retry the command")


def _render_items(core, plan, rows, now, options, close_note):
    layout, lines = plan["layout"], plan["lines"]
    if layout:
        start, end = layout["start"], layout["end"]
        head, columns = list(layout["head"]), dict(layout["columns"])
    else:
        start = end = plan["span"][1]
        head, columns = [], {}
    eol = next((chars for ln in lines if (chars := ln[len(ln.rstrip("\r\n")):])), "\n")
    head, columns = _item_table_columns(rows, head, columns)

    def table_line(cells):
        return "| " + " | ".join(cells) + " |" + eol

    prefix = []
    if not layout:
        if start and not lines[start - 1].endswith(("\n", "\r")):
            prefix.append(eol)
        level = len(_PLAN_HEADING.match(plan["plain"][plan["span"][0]])[1]) + 1
        prefix.append(eol)
        if level <= 6:
            prefix.append("#" * level + " Items" + eol)
    same_header = layout and len(head) == len(layout["head"])
    rendered = prefix + [lines[start] if same_header else table_line(head)]
    separator = layout["separator"] if layout else None
    if separator and len(separator) != len(layout["head"]):
        separator = None
    rendered.append(lines[start + 1] if same_header and separator else
                    table_line((separator or []) + ["---"] * (len(head) - len(separator or []))))
    stamp = now.astimezone(timezone.utc).isoformat(timespec="seconds")
    for row in rows:
        changes = row.get("changes")
        if changes is None and same_header:
            rendered.append(lines[row["line"]])
            continue
        if not row["wide"]:
            # Keep the width mismatch visible to plan-check when unrelated rows gain columns.
            rendered.append(table_line(row["cells"] + [""] * (len(head) - len(layout["head"]))))
            continue
        cells = row["cells"] + [""] * (len(head) - len(row["cells"]))
        if not same_header:
            cells[columns["id"]] = row["id"]
            if layout and "item" not in layout["columns"]:
                cells[columns["item"]] = _item_cell(row["title"])
        if row["line"] is None:
            title_col = columns.get("what", columns["item"])
            cells[title_col] = _item_cell(row["title"])
            cells[columns["id"]] = row["id"]
            cells[columns["state"]] = _item_cell(row["state"])
            cells[columns["owner"]] = "no"
        if changes is not None:
            for key, value in {**changes, "updated": stamp}.items():
                cells[columns[key]] = _item_cell(value)
        rendered.append(table_line(cells))
    if end < len(lines) and not layout:
        rendered.append(eol)
    result = lines[:start] + rendered + lines[end:]
    if options and options["warn_blocked_without_friction"]:
        _record_unblocks(core, plan, rows, options, result, stamp, eol)
    if close_note is not None:
        at = plan["span"][0] + 1
        result[at:at] = [f"<!-- orch:closed {stamp} -->{eol}", f"- Closure note: {close_note}{eol}"]
    # Appending after an old final line without a terminator still needs a table row boundary.
    for i in range(len(result) - 1):
        if not result[i].endswith(("\n", "\r")):
            result[i] += eol
    return "".join(result)


_PLAN_FIELD = re.compile(r"^\s*(?:[-*]\s+)?(?:\*\*)?([a-z][a-z /_-]*?)(?:\*\*)?\s*:\s*(?:\*\*)?(.*)$", re.I)


def _plan_fields(lines, aliases):
    values, section, indent, list_indent = {}, None, -1, None
    for line in lines:
        if heading := _PLAN_HEADING.match(line):
            section, indent, list_indent = aliases.get(heading[2].lower()), -1, None
            continue
        depth = len(line) - len(line.lstrip())
        field = _PLAN_FIELD.match(line)
        if field and (key := aliases.get(field[1].lower())):
            section, indent, list_indent = key, depth, None
            if field[2].strip():
                values.setdefault(section, []).append(field[2].strip())
        elif section and depth > indent and (entry := re.match(r"^\s*[-*]\s+(.+)$", line)):
            list_indent = depth if list_indent is None else list_indent
            if depth == list_indent:
                values.setdefault(section, []).append(entry[1].strip())
        elif line.strip() and depth <= indent:
            section = None
    return values


def _plan_repo(core, plan, options):
    aliases = {"repo": "repo", "forge repo": "repo", "repository": "repo"}
    values = _plan_fields(plan["plain"][:plan["span"][1]], aliases).get("repo", [])
    return (core._forge_repo(values[-1].strip("`")) if values else None) or core._forge_repo(options["default_repo"])


def _plan_owner(core, plan, limit):
    owner = _owning_thread(core, plan, {}, limit)
    if owner is None:
        with suppress(OSError, ValueError):
            snapshot = plan["path"].removesuffix(".md") + core._THREAD_SNAPSHOT
            owner = _owning_thread(core, plan, core._read_snapshot(snapshot), limit)
    return owner


def plan_cmd(core, a):
    core._begin(a)
    ap = core._opt_str(a, "assets") or core.def_assets()
    assets = core._assets_at(ap)
    options = core._board_options(assets, core._project_options(a.repo))
    path = _item_path(core, a, a.plan, ap)
    note = (a.note or "").strip()
    if a.operation == "reopen" and (a.note is not None or a.outcome is not None):
        core._action("pass --note and --outcome only to plan close")
        return 1
    if a.operation == "close" and (not note or not note.isprintable()):
        core._action("give --note a single-line closing reason")
        return 1
    closed_text = None
    try:
        os.stat(path)
        with core._file_lock(path + ".items.lock"):
            plan = _read_plan(core, path, strict=True)
            if a.operation == "reopen":
                if not plan["span"]:
                    raise ValueError("use a plan with a Current state section")
                if plan["closed"]:
                    markers = set(plan["closure_markers"])
                    core._atomic_text(path, "".join(line for index, line in enumerate(plan["lines"]) if index not in markers),
                                 mode=plan["mode"])
                core._action("none; plan open")
                return 0
            rows = _item_rows(plan)
            if not plan["layout"] or any(not row["wide"] for row in rows):
                raise ValueError("repair the Items table before closing this plan")
            if not plan["closed"]:
                for row in rows:
                    if _state_kind(row["state"], options) != "done" or row["owner"] != "no":
                        row["changes"] = {"owner": "no", "note": " | ".join(filter(None, [row["note"], note]))}
                        if _state_kind(row["state"], options) != "done":
                            row["changes"]["state"] = ("dropped" if (a.outcome or DEFAULT_PLAN_CLOSE_OUTCOME) == "dropped" else
                                                       options["state_prefixes"]["done"][0])
                closed_text = _write_items(core, plan, rows, core.get_now(a.now), options=options, close_note=note)
            core._retire_item_dispatches(path, {row["id"] for row in rows})
    except (OSError, UnicodeError):
        core._action("restore read and write access to the plan and its receipts")
        return 1
    except ValueError as exc:
        core._action(str(exc))
        return 1
    if closed_text is not None:
        core._sibling_module("orch_evidence_sink").put_text(
            core, assets, os.path.basename(path), closed_text, ledger_path=core.def_ledger(ap),
            checkout=os.path.expanduser(a.repo or "."),
            repo=_plan_repo(core, plan, options), identity=("plan-close", os.path.realpath(path)))
    core._action("none; plan closed")
    return 0


def _plan_check(core, path, root, *, multi_item=False, max_lines=PLAN_MAX_LINES, max_kb=PLAN_MAX_KB):
    output = []
    try:
        with open(path, "rb") as fh:
            data = fh.read()
    except OSError:
        sp = core._safe_path(path)
        shown = sp if len(sp) <= 120 else "…" + sp[-119:]
        output.append(f"error: plan file {shown} is not readable")
        return output, "rebuild the plan file from the orchestrator's state summary (self-healing rule), then rerun plan-check", 1
    lines = data.decode("utf-8", "replace").splitlines()
    plain = _unfenced(lines)
    span = _state_span(plain)
    section = span[1] - span[0] if span else None
    sizes, cur = {}, "(top)"  # bytes per level-1/2 section, to name the bulk when the whole file is over its bound
    for ln in lines:
        m = _PLAN_HEADING.match(ln)
        if m and len(m.group(1)) <= 2:
            cur = m.group(2)
        sizes[cur] = sizes.get(cur, 0) + len(ln.encode("utf-8")) + 1
    layout = _items_layout(core, plain, *span) if span else None
    items = layout["rows"] if layout else None
    if multi_item:
        if (os.path.dirname(os.path.realpath(path)) != os.path.realpath(root)
                or not any(md for _, md, _ in _board_paths(core, root, [os.path.basename(path)]))):
            return [], "move the plan to the top level of the board plans directory as <slug>.md, then rerun", 1
        if not items:
            return [], 'add an Items table with rows and an explicit ID column under "Current state", then rerun', 1
        if ("id" not in layout["columns"] or any(not _ITEM_ID.fullmatch(r["id"]) for r in items)
                or len(_item_index(items)) != len(items)):
            return [], "give every Items row a unique, explicit, stable ID, then rerun", 1
    kb = (len(data) + 1023) // 1024
    output.append(f"plan: {len(lines)} lines, {kb} KB; current state: " + (f"{section} lines" if section is not None else "missing"))
    bulk = max(sizes, key=lambda k: sizes[k], default=None)
    bulk_is_state = bool(bulk) and bulk.lower().rstrip(":") == "current state"
    name = (bulk[:39] + "…") if bulk and len(bulk) > 40 else bulk  # a heading is free text: keep the line bounded
    log_name = re.sub(r"(\.md)?$", ".log.md", os.path.basename(path), count=1)
    log_name = log_name if len(log_name) <= 60 else "<slug>.log.md"
    warns, fixes = [], []
    if section is None:
        warns.append('no "Current state" section')
        fixes.append(f'add a "## Current state" section (at most {max_lines} lines) rewritten in place')
    elif section > max_lines:
        warns.append(f"current state {section} lines > {max_lines}")
        fixes.append(f'rewrite "Current state" in place (at most {max_lines} lines)')
    if kb > max_kb:
        warns.append(f"file {kb} KB > {max_kb} KB" + (f" (largest section: {name}, {(sizes[bulk] + 1023) // 1024} KB)" if bulk else ""))
    elif fixes:
        fixes.append(f"move history to {log_name}")
    if items is not None:
        shifted = [r["item"] or "?" for r in items if (r["problem"] or "").startswith("row has ")]
        bad = [r["item"] or "?" for r in items if r["needs"] is None and not (r["problem"] or "").startswith("row has ")]
        output.append(f"items: {len(items)} row(s), {sum(1 for r in items if r['needs'])} need the owner")
        if shifted:
            warns.append(f"{len(shifted)} Items row(s) whose cell count differs from the header: " + ", ".join(core._capped(core._shown(b, 40) for b in shifted)))
            fixes.append("give each Items row as many cells as its header (escape a literal | as \\|)")
        if bad:
            warns.append(f'{len(bad)} Items row(s) without "no" or "yes: <decision>" in Needs owner: '
                         + ", ".join(core._capped(core._shown(b, 40) for b in bad)))
            fixes.append('write each Needs owner cell as "no" or "yes: <decision>"')
    for w in warns:
        output.append(f"warn: {w}")
    reference = _ITEMS_TABLE_REF if items is not None and (shifted or bad) else 'references/supervision.md "Durable orchestration state"'

    def decision(nm):
        parts = list(fixes)
        if kb > max_kb:
            parts.append(
                f'bring the file under {max_kb} KB: summarize "Current state" fields and link bulky values from files (history: {log_name})'
                if bulk_is_state
                else f"bring the file under {max_kb} KB: move long briefs or history" + (f" out of {nm}" if nm else "")
                + f" into files linked from the plan (history: {log_name})"
            )
        return "; ".join(parts) + f" ({reference}), then rerun plan-check"

    if fixes or kb > max_kb:
        text = decision(name)
        over = len("action: ") + len(text) - core.PLAN_LINE_MAX
        if over > 0 and name and not bulk_is_state:  # the whole line stays within the output contract
            text = decision(bulk[: max(8, len(name) - over - 1)] + "…")
        return output, text, 2
    return output, f'ok; keep rewriting "Current state" in place and append history to {log_name}', 0


def _check_managed_plan(core, a, path, ap, multi_item, *, stale_payload=None, error_summary=None):
    lines, decision, result = _plan_check(core, path, _plans_dir(core, a, ap), multi_item=multi_item)
    if result:
        core._cleanup_stale_payload(stale_payload)
        if error_summary and not any(line.startswith("error:") for line in lines):
            print("error: " + error_summary)
        for line in lines:
            print(line)
        core._action(decision)
    return not result


def plan_check_cmd(core, a):
    core._begin(a)
    path = os.path.expanduser(a.plan)
    ap = core._opt_str(a, "assets") or core.def_assets()
    multi = core._opt_bool(a, "multi_item")
    lines, decision, result = _plan_check(core, path, _plans_dir(core, a, ap), multi_item=multi,
                                         max_lines=core._opt_int(a, "max_lines", PLAN_MAX_LINES),
                                         max_kb=core._opt_int(a, "max_kb", PLAN_MAX_KB))
    for line in lines:
        print(line)
    core._action(decision)
    return int(result == 1 or (multi and result != 0))


def _owning_thread(core, plan, snapshot, max_id_chars):
    if plan["span"]:
        fields = _plan_fields(plan["plain"][:plan["span"][1]], {"owner thread": "owner"})
        values = [v.strip("`") for v in fields.get("owner", [])]
        if len(values) == 1 and values[0] != "<owning-thread-id>" and core._thread_id(values[0], max_id_chars):
            return values[0]
    threads = [t for t in snapshot.get("threads", [])
               if t["state"] not in core._CLOSED_STATES and core._thread_id(t["id"], max_id_chars)]
    if explicit := snapshot.get("owner_thread"):
        return explicit if any(t["id"] == explicit for t in threads) else None
    owners = [t["id"] for t in threads if t["role"] == "orchestrator"]
    return owners[0] if len(owners) == 1 else None


def _board_paths(core, pdir, names):
    markdown = {n[:-3] for n in names or () if n.endswith(".md") and not n.endswith(".log.md")}
    snapshots = {n[:-len(core._THREAD_SNAPSHOT)] for n in names or () if n.endswith(core._THREAD_SNAPSHOT)}
    for n in sorted(markdown | snapshots):
        yield n, os.path.join(pdir, n + ".md") if n in markdown else None, (
            os.path.join(pdir, n + core._THREAD_SNAPSHOT) if n in snapshots else None)
