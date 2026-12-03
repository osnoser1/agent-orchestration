"""Interpret sanitized harness transcripts for the offline conformance tests."""

from contextlib import closing
import json
import sqlite3


def _harness_evidence_ref(provider, model, effort):
    if all(isinstance(value, str) and value.strip() for value in (provider, model, effort)):
        return f"{provider}:{model}@{effort}"
    return None


def _t3_fixture_evidence(fixture):
    from orch_core import _map, _t3_available_pairs, _t3_child_capability, _t3_discovered_providers

    discovery, dispatch, effective, cancel, stop = (
        _map(fixture.get(key)) for key in ("discovery", "dispatch", "effective", "cancel", "stop"))
    task = dispatch.get("taskId")
    thread = dispatch.get("childThreadId")
    observed = None
    if task and thread and effective.get("taskId") == task and effective.get("childThreadId") == thread:
        effort = next((_map(option).get("value") for option in effective.get("options") or []
                       if _map(option).get("id") in ("effort", "reasoningEffort", "thought_level")), None)
        observed = _harness_evidence_ref(effective.get("providerInstanceId"),
                                        effective.get("executedModel") or effective.get("model"), effort)
    stopped = (bool(task) and cancel.get("taskId") == stop.get("taskId") == task
               and cancel.get("status") in ("cancel_requested", "cancelled", "interrupted")
               and stop.get("status") in ("cancelled", "interrupted") and stop.get("hasPendingChildRuns") is False)
    return {"capability": {pid: _t3_child_capability(provider) for pid, provider in _t3_discovered_providers(discovery)},
            "available": list(_t3_available_pairs(discovery)), "effective": observed, "thread": thread, "stopped": stopped}


def _codex_fixture_evidence(fixture):
    from orch_core import _codex_session_id, _map

    discovery, dispatch, effective, stop = (
        _map(fixture.get(key)) for key in ("discovery", "dispatch", "effective", "stop"))
    provider = fixture.get("provider")
    models = [_map(entry) for entry in _map(discovery.get("result")).get("data") or []]
    available = [f"{provider}:{entry['model']}" for entry in models
                 if provider and entry.get("hidden") is False and isinstance(entry.get("model"), str)]
    settings = _map(effective.get("payload")) if effective.get("type") == "turn_context" else {}
    requested_model, _, requested_effort = fixture.get("requested", "").partition(":")[2].rpartition("@")
    observed = _harness_evidence_ref(provider, settings.get("model"), settings.get("effort"))
    offered = next((entry.get("supportedReasoningEfforts") for entry in models
                    if entry.get("model") and entry["model"] == requested_model), None)
    if isinstance(offered, list):
        efforts = {_map(entry).get("reasoningEffort") for entry in offered}
        capability = "supported" if requested_effort in efforts else "unsupported"
    else:
        capability = "unknown"
    thread = dispatch.get("thread_id") if dispatch.get("type") == "thread.started" else None
    stopped = False
    cancel = _map(fixture.get("cancel"))
    request, response = _map(cancel.get("request")), _map(cancel.get("response"))
    params = _map(request.get("params"))
    acknowledged = (request.get("method") == "turn/interrupt" and request.get("id") is not None
                    and request["id"] == response.get("id") and response.get("result") == {})
    if _codex_session_id(thread):
        for page in fixture.get("pages") or []:
            records = [_map(record) for record in page]
            session = next((_map(record.get("payload")).get("id")
                            for record in records if record.get("type") == "session_meta"), None)
            if session != thread:
                continue
            last_start = next((_map(record.get("payload")).get("turn_id") for record in reversed(records)
                               if record.get("type") == "event_msg"
                               and _map(record.get("payload")).get("type") in ("task_started", "turn_started")), None)
            terminal = _map(stop.get("payload"))
            stopped = (acknowledged and bool(last_start) and params.get("threadId") == thread
                       and params.get("turnId") == terminal.get("turn_id") == last_start
                       and stop.get("type") == "event_msg" and terminal.get("type") == "turn_aborted"
                       and terminal.get("reason") in ("interrupted", "user_interrupted"))
            if last_start != settings.get("turn_id"):
                observed = None
            break
        else:
            observed = None
    else:
        observed = None
    return {"capability": {requested_effort: capability}, "available": available, "effective": observed,
            "thread": thread, "stopped": stopped}


def harness_fixture_evidence(fixture):
    adapters = {"codex": _codex_fixture_evidence, "t3": _t3_fixture_evidence}
    return adapters[fixture["harness"]](fixture)


def t3_projection(path, rows):
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE orchestration_v2_projection_provider_threads (thread_id TEXT, payload_json TEXT)")
        db.executemany("INSERT INTO orchestration_v2_projection_provider_threads VALUES (?, ?)", (
            (thread, json.dumps(payload)) for thread, payload in rows
        ))
