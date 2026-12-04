"""Codex CLI intent validation and native rollout evidence."""

import hashlib
import json
import os
import re
import uuid
from pathlib import Path


_FIELDS = ("provider", "model", "effort", "service_tier")
_SHA = re.compile(r"[0-9a-f]{64}")
_TOKEN = re.compile(r"[A-Za-z0-9_./:+@-]+")
_START = ("task_started", "turn_started")
_END = ("task_complete", "turn_complete", "turn_aborted")


def token(value):
    return isinstance(value, str) and bool(_TOKEN.fullmatch(value)) and not value.startswith("-")


def uuid_string(value):
    try:
        return isinstance(value, str) and str(uuid.UUID(value)) == value
    except ValueError:
        return False


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def read_bytes(path):
    return Path(path).read_bytes()


def _text(value):
    return isinstance(value, str) and bool(value.strip()) and "\0" not in value


def _path(value):
    return _text(value) and os.path.isabs(value)


def _sha(value):
    return isinstance(value, str) and bool(_SHA.fullmatch(value))


def _shape(value, checks):
    return isinstance(value, dict) and value.keys() == checks.keys() and all(
        valid(value[key]) for key, valid in checks.items())


def _optional(valid):
    return lambda value: value is None or valid(value)


def _list(valid):
    return lambda value: isinstance(value, list) and all(valid(item) for item in value)


def _map(value):
    return value if isinstance(value, dict) else {}


def validate_target(target):
    return _shape(target, {
        "provider": token, "pool": token, "catalog_model": token, "model": token, "effort": token,
        "service_tier": lambda v: v in ("default", "fast"), "home": _path, "cwd": _path,
        "configured_pool": lambda v: type(v) is bool,
        "profile": _optional(token), "session": _optional(uuid_string),
    })


def validate_intent(intent):
    source = lambda value: _shape(value, {
        "spec": _path, "assets": _path, "catalog": _path, "base": _path, "ref": _text, "available": _optional(_text),
        "exclude_provider": _list(token), "paths": _list(_text), "no_probe": lambda v: type(v) is bool,
        "plans_dir": _optional(_path),
    })
    decision = lambda value: _shape(value, {
        "kind": lambda v: v in ("dispatch", "dispatch_reviewer", "dispatch_orchestrator"),
        "provisional": lambda v: type(v) is bool, "pref_need": _optional(_text), "resume_iso": _optional(_text),
        "reviewer_stage": _optional(lambda v: type(v) is int),
    })
    scope = lambda value: _shape(value, {"spec": _sha, "files": _list(_path), "config": _optional(_sha)})
    if not _shape(intent, {
        "version": lambda v: type(v) is int and v == 1, "harness": lambda v: v == "codex",
        "id": uuid_string, "operation": lambda v: v in ("launch", "resume", "scheduled-resume"),
        "not_before": _optional(_text),
        "source": source, "target": validate_target, "scope": scope, "decision": decision, "message": _text,
    }) or (intent["operation"] == "launch") != (intent["target"]["session"] is None) or (
            intent["operation"] == "scheduled-resume") != (intent["not_before"] is not None):
        raise ValueError("regenerate the Codex launch payload from a valid launch spec")
    return intent


def output_directory(home):
    return os.path.join(home, ".orch-dispatch-output")


def output_path(home, request):
    return os.path.join(output_directory(home), request + ".jsonl")


def file_id(file):
    stat = os.fstat(file.fileno())
    return [stat.st_dev, stat.st_ino]


def valid_file_id(value):
    return isinstance(value, list) and len(value) == 2 and all(type(part) is int and part >= 0 for part in value)


def started(target, request, identity):
    """Read the owned process stream, keeping an incomplete response indeterminate."""
    session, turn, active, terminal = None, None, False, False
    with open(output_path(target["home"], request), "rb") as file:
        if file_id(file) != identity:
            raise ValueError("restore the original output for this Codex request")
        for line in file:
            if not line.endswith(b"\n"):
                break
            try:
                row = _map(json.loads(line))
            except (UnicodeError, ValueError):
                continue
            if row.get("type") == "thread.started":
                actual = row.get("thread_id")
                if not uuid_string(actual) or (session or target["session"] or actual) != actual:
                    return None
                session = actual
            elif row.get("type") == "turn.started":
                turn = row.get("turn_id")
                if active or session is None or (turn is not None and not token(turn)):
                    return None
                active = True
            elif row.get("type") in ("turn.completed", "turn.failed") and active:
                actual = row.get("turn_id")
                if terminal or (actual is not None and (not token(actual) or turn not in (None, actual))):
                    return None
                turn = turn if actual is None else actual
                terminal = True
    if active and (turn or terminal):
        return {"session": session, "turn": turn, "terminal": terminal}
    return None


def validate_cursor(value):
    return (isinstance(value, list) and len(value) == 4
            and all(type(part) is int and part >= 0 for part in value[:3]) and _sha(value[3]))


def _read_rollout(path, after=None, *, complete=False):
    with open(path, "rb") as file:
        info = os.fstat(file.fileno())
        raw = file.read()
    end = raw.rfind(b"\n") + 1
    if complete and end != len(raw):
        raise ValueError("wait for the Codex rollout writer to finish")
    prefix = raw[:end]
    cursor = [info.st_dev, info.st_ino, end, hashlib.sha256(prefix).hexdigest()]
    if after and (after[:2] != cursor[:2] or after[2] > end
                  or hashlib.sha256(prefix[:after[2]]).hexdigest() != after[3]):
        raise ValueError("restore the original Codex rollout before reconciling the attempt")
    metadata = next((payload for _, kind, payload in _records(prefix) if kind == "session_meta"), {})
    return metadata, _records(prefix[after[2]:] if after else prefix), cursor


def _records(raw):
    offset = 0
    for line in raw.splitlines(keepends=True):
        offset += len(line)
        row = _map(json.loads(line))
        yield offset, row.get("type"), _map(row.get("payload"))


def cursor(path):
    metadata, _, position = _read_rollout(path, complete=True)
    return metadata, position


def _settings(value):
    fields = {
        "provider": value.get("providerInstanceId"), "model": value.get("model"), "effort": value.get("effort"),
        "service_tier": value.get("service_tier"),
    }
    return {name: item for name, item in fields.items() if token(item)}


def observe(path, session, turn, after):
    """Read a complete, exact turn after the pre-send cursor. Ignore settings from other turns."""
    metadata, records, position = _read_rollout(path, after)
    if metadata.get("id") != session:
        raise ValueError("restore the rollout for the dispatched Codex session")
    settings, executed = {}, {}
    active = False
    for _, row_type, payload in records:
        event = payload.get("type") if row_type == "event_msg" else None
        same = payload.get("turn_id") == turn
        if event in _START:
            if active:  # A second start before the terminal makes the turn boundary ambiguous.
                return None
            active = same
        if not active:
            continue
        if row_type == "turn_context" and same:
            settings.update(_settings(payload))
        if event == "thread_settings_applied" and (same or payload.get("turn_id") is None):
            settings.update(_settings(_map(payload.get("thread_settings"))))
        if same:
            for field, key in (("model", "executedModel"), ("service_tier", "effectiveServiceTier")):
                if token(value := payload.get(key)):
                    executed[field] = value
        if event in _END and same:
            settings.update(executed)
            return settings, position
    return None


def configuration(path, session, after):
    """Read fresh session settings for an in-place repair, after the original observation."""
    metadata, records, position = _read_rollout(path, after)
    if metadata.get("id") != session:
        raise ValueError("restore the rollout for the Codex session awaiting correction")
    current = {}
    for _, kind, payload in records:
        if kind == "event_msg" and payload.get("type") == "thread_settings_applied":
            current = _settings(_map(payload.get("thread_settings")))
    return current, position


def validate_settings(settings):
    return (isinstance(settings, dict) and all(key in _FIELDS and token(value)
                                               for key, value in settings.items()))
