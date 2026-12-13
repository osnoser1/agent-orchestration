"""Schema-1 envelopes and byte-budgeted board pages."""

import argparse
import hashlib
import json
import re

DEFAULT_LIMIT = 16_384
MIN_LIMIT = 2048


def parse_limit(value):
    try:
        limit = int(value)
    except ValueError:
        limit = 0
    if limit < MIN_LIMIT:
        raise argparse.ArgumentTypeError(f"use a byte budget of at least {MIN_LIMIT}")
    return limit


def parse_fields(value):
    fields = tuple(dict.fromkeys(value.split(",")))
    if not all(re.fullmatch(r"[a-z][a-z0-9_]*", field) for field in fields):
        raise argparse.ArgumentTypeError("pass comma-separated data field names")
    return fields


def parse_cursor(value):
    match = re.fullmatch(r"p([1-9][0-9]{0,8})-([a-f0-9]{16})", value)
    if not match:
        raise argparse.ArgumentTypeError("restart board pagination without --cursor")
    return int(match[1]), match[2]


def encode(data):
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n"


def _size(text):
    return len(text.encode("utf-8"))


def envelope(data, *, status=0, line="", warnings=()):
    kind, sep, detail = line.partition(": ")
    if not sep or kind not in ("action", "ok", "error"):
        kind, detail = ("error" if status else "ok"), line
    next_step = detail if kind == "action" else detail.partition("; action: ")[2] if kind == "error" else None
    return {
        "schema": 1,
        "ok": status == 0,
        "decision": {"kind": kind, "code": status, "summary": detail, "next": next_step or None},
        "warnings": list(warnings),
        "data": data,
        "truncated": False,
        "next_cursor": None,
    }


def _project(data, args, warnings):
    fields = getattr(args, "fields", None)
    if not isinstance(fields, tuple):
        return data
    optional = {"board": {"backlog", "close_due"}, "item": {"thread_harnesses", "decisions", "advisory"}}
    unknown = set(fields) - data.keys() - optional.get(args.cmd, set())
    if unknown:
        warnings.append("remove unknown --fields names: " + ", ".join(sorted(unknown)))
    return {key: value for key, value in data.items() if key in fields}


def _limit(args):
    value = getattr(args, "limit", None)
    return value if type(value) is int else DEFAULT_LIMIT


def command_output(args, status, stdout):
    try:
        data = json.loads(stdout) if status == 0 else None
    except ValueError:
        data = None
    if isinstance(data, dict) and data.get("schema") == 1:
        return stdout
    lines = stdout.splitlines()
    decision = next((line for line in reversed(lines) if line.startswith(("action: ", "error: ", "ok: "))), "")
    notes = [line for line in lines if line != decision] if data is None else []
    if isinstance(data, dict):
        decision = data.pop("decision", decision)
        data = _project(data, args, notes)
    else:
        data = {}
    result = envelope(data, status=status, line=decision, warnings=notes)
    if _size(encode(result)) > _limit(args):
        result = _omit_data({}, status=status, decision=decision, budget=_limit(args))
    return encode(result)


def _omit_data(data, *, status, decision, budget):
    hint = "rerun with --fields or a larger --limit for omitted data"
    result = envelope(data, status=status, line=decision, warnings=[hint])
    if _size(encode(result)) > budget:
        result = envelope(data, status=status, line="action: " + hint)
    result["truncated"] = True
    return result


def board_output(args, data):
    data = dict(data)
    decision = data.pop("decision")
    notes = data.pop("notes")
    data = _project(data, args, notes)
    plans = data.pop("plans", None)
    if plans is not None:
        data["plans"] = []
    limit = _limit(args)
    offset = getattr(args, "cursor", None)
    offset, expected = offset if isinstance(offset, tuple) else (0, None)
    signature = hashlib.blake2b(encode([plan["plan"] for plan in plans or ()]).encode("utf-8"),
                               digest_size=8).hexdigest()
    if expected is not None and (expected != signature or offset >= len(plans or ())):
        raise ValueError("the board cursor is stale; restart board pagination without --cursor")
    page = envelope(data, line=decision, warnings=notes)
    # Leave room for at least one plan identifier and a continuation cursor.
    metadata_budget = limit // 2 if plans else limit
    if _size(encode(page)) > metadata_budget:
        page = _omit_data({"plans": []} if plans is not None else {}, status=0,
                          decision=decision, budget=metadata_budget)
    if not plans:
        return encode(page)
    return _plan_page(page, plans, offset, limit, signature)


def _plan_page(page, plans, offset, limit, signature):
    rows = page["data"]["plans"]
    metadata_omitted = page["truncated"]
    page.update(truncated=True, next_cursor=f"p{len(plans)}-{signature}")
    size = _size(encode(page))
    for index in range(offset, len(plans)):
        plan = plans[index]
        row_size = _size(encode(plan)) - 1 + bool(rows)
        if size + row_size > limit:
            if rows:
                break
            plan = {"plan": plan["plan"], "omitted": True}
            row_size = _size(encode(plan)) - 1
            metadata_omitted = True
        if size + row_size > limit:
            raise ValueError("use a larger board --limit to fit the plan identifier")
        rows.append(plan)
        size += row_size
    end = offset + len(rows)
    page.update(truncated=metadata_omitted or end < len(plans), next_cursor=f"p{end}-{signature}" if end < len(plans) else None)
    return encode(page)
