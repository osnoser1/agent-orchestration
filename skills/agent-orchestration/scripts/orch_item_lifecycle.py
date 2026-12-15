"""Worker lifecycle milestones for plan items."""

import json
import os
import re


_LIFECYCLE_FIELDS = ("state", "owner", "ref", "note")


def _lifecycle_inputs(core, a):
    if a.event_file:
        return [json.load(core.sys.stdin) if a.event_file == "-" else core._read_json(os.path.expanduser(a.event_file))]
    snapshot = core._read_snapshot(os.path.expanduser(a.snapshot))
    return [_snapshot_lifecycle_event(core, thread) for thread in snapshot["threads"] if "verified" in thread]


def _snapshot_lifecycle_event(core, thread):
    verified = thread["verified"]
    if not isinstance(verified, dict) or verified.keys() - {*_LIFECYCLE_FIELDS, "event_id", "request_id"}:
        raise ValueError("give each verified snapshot row its observed lifecycle fields")
    return {**verified, "item": thread["ref"], "worker": thread["id"], "harness": thread.get("harness"),
            "run_id": thread.get("run_id"), "kind": "terminal" if thread["state"] in core._CLOSED_STATES else "milestone"}


def _lifecycle_event(core, raw, options):
    identity = {"item", "worker", "harness", "run_id", "kind"}
    if (not isinstance(raw, dict) or not identity <= raw.keys()
            or raw.keys() - identity - {*_LIFECYCLE_FIELDS, "event_id", "request_id"}
            or any(not isinstance(v, str) or (v and not v.isprintable()) for v in raw.values())):
        raise ValueError("give the verified lifecycle event its item, worker, harness, run_id and kind")
    item, worker, harness, run = (raw[k] for k in ("item", "worker", "harness", "run_id"))
    if (not core._ITEM_ID.fullmatch(item) or not core._thread_id(worker, options["thread_id_max_chars"])
            or not core._THREAD_HARNESS.fullmatch(harness) or not core._runs.key(run)
            or (harness == "codex" and not core._codex_session_id(worker))):
        raise ValueError("use verified item, worker, harness and run IDs")
    changes = {key: raw[key].strip() for key in _LIFECYCLE_FIELDS if key in raw}
    state = core._state_kind(changes.get("state", ""), options)
    if ("state" in changes and not state) or ("owner" in changes and not core._OWNER_RE.fullmatch(changes["owner"])):
        raise ValueError("use a configured state and a valid Needs owner cell")
    event = {**raw, **changes}
    event_id, request = raw.get("event_id", ""), raw.get("request_id", "")
    if raw["kind"] == "terminal" and state and changes.keys() == {"state"} and "request_id" not in raw:
        if "event_id" not in raw or core.RUN_ID.fullmatch(event_id):
            return event, core._completion_key(item, worker, run)
    elif (raw["kind"] == "milestone" and state != "done" and core.RUN_ID.fullmatch(event_id)
            and ("request_id" not in raw or re.fullmatch(r"launch-[0-9a-f]{32}", request))
            and (changes or request)):
        return event, core._transition_key("milestone", item, worker, harness, run, event_id)
    raise ValueError("give a terminal event its verified state or a milestone its event_id and fields or request_id")


def _lifecycle_worker(core, event, row, receipts):
    worker, harness, run = (event[k] for k in ("worker", "harness", "run_id"))
    request = event.get("request_id")
    record = receipts.get(request, {})
    current = _current_dispatch_worker(row, worker, receipts)
    if request and record.get("item") == row["id"] and core._unsettled_dispatch(record):
        return request
    if (current and (not request or record is current) and worker in row["threads"]
            and row["thread_harnesses"].get(worker) == harness and current["harness"] == harness
            and core._runs.same(current["run"], run)):
        return None
    raise ValueError("match the recorded worker, harness and run; to bind a verified run use "
                     "item PLAN ID --dispatch STEP --thread ID --thread-harness HARNESS --worker-run RUN")


def _current_dispatch_worker(row, worker, receipts):
    return next((receipts[key] for key in reversed(receipts) if key.startswith("launch-")
                 and receipts[key]["item"] == row["id"] and receipts[key].get("thread") == worker
                 and "run" in receipts[key]), None)


def _lifecycle_row_fields(row):
    return {**{key: row[key] for key in _LIFECYCLE_FIELDS}, "threads": ", ".join(row["threads"]),
            "thread_harnesses": json.dumps(row["thread_harnesses"], ensure_ascii=False) if row["thread_harnesses"] else ""}


def _lifecycle_milestone(core, plan, row, event, key, request, receipts, options, progress, now):
    path, item, worker = plan["path"], row["id"], event["worker"]
    current = _lifecycle_row_fields(row)
    if record := receipts.get(key):
        if record["event"] != event:
            raise ValueError("reuse the fields already recorded for this milestone")
        if record.get("applied"):
            return record["report"]
    else:
        changes = {field: event[field] for field in _LIFECYCLE_FIELDS if field in event}
        if core._state_kind(row["state"], options) == "done" and changes.get("state", row["state"]) != row["state"]:
            raise ValueError("reopen the item before applying a new milestone state")
        if request:
            changes = {**core._dispatch_assignment(row, receipts[request], worker, event["harness"], changes, options),
                       **changes}
        new_state = changes.get("state", row["state"])
        report = progress == "always" or core._relay_state(new_state, core._state_kind(new_state, options) == "blocked") != core._relay_state(row["state"], core._state_kind(row["state"], options) == "blocked")
        report |= core._state_kind(changes.get("state", row["state"]), options) != core._state_kind(row["state"], options)
        report |= changes.get("owner", row["owner"]) != row["owner"]
        record = receipts[key] = {"item": item, "thread": worker, "step": event["event_id"], "state": row["state"],
                                  "event": event, "before": current, "changes": changes, "report": report}
        core._write_dispatch_receipts(path, receipts)
    return _finish_milestone(core, plan, row, record, request, receipts, options, now)


class _MilestoneConflict(ValueError):
    pass


def _finish_milestone(core, plan, row, record, request, receipts, options, now):
    event = record["event"]
    current = _lifecycle_row_fields(row)
    changes = {field: target for field, target in record["changes"].items() if current[field] != target}
    conflicts = [field for field in changes if current[field] != record["before"][field]]
    if conflicts:
        fields = ", ".join(conflicts)
        raise _MilestoneConflict(f"reconcile milestone on {row['id']} (changed fields: {fields}); "
                                 "keep the current fields until the conflict is resolved")
    if changes:
        written = core._apply_item(plan, row["id"], changes, options, new=False)
        if changes.get("owner", "").startswith("yes:") and (row["owner"] != changes["owner"] or not row.get("asked_at")):
            written["changes"].update(asked_at=now.isoformat(timespec="microseconds"), rejected_decisions="")
        core._write_items(plan, core._item_rows(plan), now, options=options)
    if request:
        core._record_dispatch_worker(receipts, request, event["worker"], event["harness"], event["run_id"])
    record["applied"] = True
    core._write_dispatch_receipts(plan["path"], receipts)
    return record["report"]


def _progress_mode(core, assets, policy):
    return core._process_option(core._map(policy.get("Supervision")), "report_progress",
                           core._preference(assets, "supervision.report_progress"), "on-state-change",
                           core._PROCESS_MAPS["Supervision"]["report_progress"])


def _print_lifecycle_report(core, a, key):
    print("report: " + core._orch_command(a, "report", "--event", key, "--kind", "update", preserve=("assets", "repo")))


def _apply_lifecycle(core, a, path, options, assets, policy, now):
    events = [_lifecycle_event(core, raw, options) for raw in _lifecycle_inputs(core, a)]
    progress = _progress_mode(core, assets, policy)
    os.stat(path)
    reports, completed, conflicts = {}, set(), []
    retro_transition = None
    with core._file_lock(path + ".items.lock"):
        plan = core._read_plan(path, strict=True)
        if not plan["span"]:
            raise ValueError("use a plan with a Current state section")
        if plan["closed"]:
            core._action("none; plan closed")
            return 0
        receipts = core._dispatch_receipts(path)
        written = False
        for event, key in events:
            row = core._item_target(plan, event["item"])
            if not row or row["id"] != event["item"] or not row["wide"]:
                raise ValueError("apply lifecycle events using an existing item ID")
            request = _lifecycle_worker(core, event, row, receipts)
            gate = core._plan_gate(a, "item-lifecycle", path, row["id"], transition=key,
                              assets=assets, repo=core._plan_repo(plan, options), now=now)
            gate.inputs = {"event": event, "fields": _lifecycle_row_fields(row), "receipt": receipts.get(key)}
            if event["kind"] == "terminal":
                transition = core.argparse.Namespace(thread=[event["worker"]], complete_event=event["run_id"])
                plan, receipts = core._item_completion(transition, plan, row, event["state"], options, now, emit=False)
                if (plan.get("items_written") and core._state_kind(event["state"], options) == "done"
                        and core._state_kind(row["state"], options) != "done"):
                    retro_transition = (row, {"state": event["state"]})
                completed.add(event["item"])
                report = True
            else:
                try:
                    report = _lifecycle_milestone(core, plan, row, event, key, request, receipts, options, progress, now)
                except _MilestoneConflict as exc:
                    gate.hold("milestone-conflict")
                    conflicts.append(str(exc))
                    continue
            gate.passed()
            if plan.get("items_written"):
                written = True
                plan = core._read_plan(path, strict=True)
            reports[key] = report
        plan["items_written"] = written
    if retro_transition:
        row, changes = retro_transition
        retro = core._sibling_module("orch_item")._item_retro_advisory(
            core, a, changes, options, row, assets, plan, policy, core._opt_str(a, "assets") or core.def_assets(), now, None)
        if retro:
            print("advisory: " + retro)
    for conflict in core._capped(conflicts):
        print("conflict: " + conflict)
    for key, report in reports.items():
        print(f"event: {key}")
        if report:
            _print_lifecycle_report(core, a, key)
    report = any(reports.values())
    if completed:
        core._advance_items(plan, options, receipts, a=a, completed=completed, report=report, conflicts=bool(conflicts))
    else:
        decisions = ["run the listed report commands"] if report else []
        if conflicts:
            decisions.append("reconcile the listed milestone conflicts and replay those events")
        decision = "; then ".join(decisions) or ("silent" if reports else "none")
        core._action(core._item_owner_action(a, plan, options, decision))
    return int(bool(conflicts))
