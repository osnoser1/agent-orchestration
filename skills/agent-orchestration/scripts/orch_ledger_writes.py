"""Write policy and transactions for replayable ledger commands."""

import os
from contextlib import contextmanager


def _skip_reason(args):
    if getattr(args, "dry_run", False) is True:
        return "--dry-run; remove it to record the event"
    if getattr(args, "now", None) and not (
        getattr(args, "ledger", None) or getattr(args, "assets", None) or os.environ.get("AGENT_ORCHESTRATION_ASSETS")
    ):
        return "--now and no explicit ledger location; to record it, rerun with --ledger <ledger.jsonl>"
    return None


def may_write(args):
    if reason := _skip_reason(args):
        if not getattr(args, "dry_run", False):
            print(f"note: ledger write skipped with {reason}")
        return False
    return True


@contextmanager
def write_lock(path, suffix, enabled, lock):
    if enabled:
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        with lock(os.path.realpath(path) + suffix):
            yield
    else:
        yield


def record_report(path, entry, item_hint, refresh_key, enabled, *, lock, entries, append):
    with write_lock(path, ".reports.lock", enabled, lock):
        seen = refreshed = False
        for _, row in entries(path, strict=True):
            if row.get("event") != "report":
                continue
            seen |= row.get("repo") == entry["repo"] and row.get("ref") == entry["ref"]
            refreshed |= bool(refresh_key and row.get("plan_refresh") == refresh_key)
            if seen and (not refresh_key or refreshed):
                break
        if refresh_key and (seen or refreshed):
            item_hint = None
        if enabled and not seen:
            if item_hint and refresh_key:
                entry["plan_refresh"] = refresh_key
            append(path, entry)
        return seen, item_hint


def record_note_event(args, path, entry, repo_label, append):
    event = entry["event"]
    if event == "friction" and (reason := _skip_reason(args)):
        print(f"ok: skipped friction write with {reason}")
    elif not may_write(args):
        print(f"ok: skipped {event} write")
    else:
        append(path, entry)
        print(f"ok: logged {event} for {repo_label}")
    return 0
