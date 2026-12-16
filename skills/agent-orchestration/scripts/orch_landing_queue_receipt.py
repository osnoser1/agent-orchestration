"""Recover executable queue attempts and record confirmed receipt admission."""

import json
import os
from hashlib import sha256


def _forge_queue_check(a, current):
    return f"check {a.target} at {current['head']} on {current['base_ref']} in the forge's merge queue"


def _manual_queue_check(core, a, current):
    head = current["head"]
    pending, retry = (
        core._land_check_command(a, "--queue-confirmation", outcome, "--head", head, "--operation", "merge",
                                 omit=("base", "head", "operation"))
        for outcome in ("pending", "not-admitted")
    )
    return (f"{_forge_queue_check(a, current)}; "
            f"if pending, run {pending}; if absent after resolving any removal reason, run {retry}")


def save_queued_receipt(core, a, decision, enqueued_at=None):
    path = os.path.expanduser(a.receipt)
    queued = dict(decision, decision="queued")
    if enqueued_at:
        queued["enqueued_at"] = enqueued_at
    try:
        core._atomic_text(path, json.dumps(queued, sort_keys=True) + "\n", mode=0o600, transient=True)
    except OSError:
        print("advisory: queued but receipt update failed; run the status command above before retrying")
        return False
    return True


def queue_with_github(core, a, current, live, decision, attestation, land):
    module = core._sibling_module("orch_landing")
    module.check_adapter_pending(live)
    try:
        enqueued_at = core._landing_forge_call(a, "queue", current, attestation=attestation)
    except module.UnknownRequiredChecks:
        core._landing_preflight.manual_queue(core, a.ref, current["head"], {"Land": land})
        raise
    save_queued_receipt(core, a, decision, enqueued_at)


def _attempt_path(a, current):
    receipt = os.path.realpath(os.path.expanduser(a.receipt))
    identity = sha256(json.dumps([current[key] for key in ("target", "base_ref", "head")]).encode()).hexdigest()
    return f"{receipt}.queue-{identity}"


def _reported_queue_status(core, current, result):
    if not isinstance(result, dict) or any(result.get(key, current[key]) != current[key] for key in ("head", "base_ref")):
        return None
    status = result.get("status")
    if status in ("pending", "not admitted"):
        return status
    if status == "removed" and isinstance(result.get("reason"), str) and result["reason"].strip():
        return status
    if status == "merged" and isinstance(result.get("sha"), str) and core.COMMIT_SHA.fullmatch(result["sha"]):
        return status
    return None


def _recover_queue_status(core, a, current, confirmation):
    try:
        result = core._landing_forge_call(a, "status", current)
    except ValueError:
        result = None
    if status := _reported_queue_status(core, current, result):
        return status, False
    if confirmation:
        return confirmation.replace("-", " "), True
    raise ValueError(f"queue outcome unknown for the reviewed range; {_manual_queue_check(core, a, current)}")


def queue_with_executable(core, a, current, live, saved, decision, attestation):
    module = core._sibling_module("orch_landing")
    receipt = os.path.realpath(os.path.expanduser(a.receipt))
    attempt = _attempt_path(a, current)
    status_command = core._landing_preflight._status_command(core, a)
    confirmation = core._opt_str(a, "queue_confirmation")
    followup = "run the status command above"
    with core._file_lock(attempt + ".lock"):
        latest = core._read_json(receipt)
        if not isinstance(latest, dict) or dict(latest, base_tip=current["base"]) != saved:
            raise module.LandingRetry("landing receipt changed before execution")
        if os.path.exists(attempt):
            status, manual = _recover_queue_status(core, a, current, confirmation)
            if manual:
                followup = _forge_queue_check(a, current)
            if status in ("pending", "merged"):
                if save_queued_receipt(core, a, decision):
                    os.unlink(attempt)
                return f"{'merged' if status == 'merged' else 'queued'}; {followup}"
            if status == "removed":
                os.unlink(attempt)
        elif confirmation:
            raise module.LandingRetry("no unresolved queue attempt for this receipt and head")
        module.check_adapter_pending(live)
        # Record the attempt before calling an adapter that can write and then lose its response.
        core._atomic_text(attempt, "queue\n", mode=0o600, transient=True)
        try:
            core._landing_forge_call(a, "queue", current, attestation=attestation, recover_queue=True)
        except module.QueueOutcomeUnknown as exc:
            raise ValueError(f"{exc}; queue outcome unknown; run {status_command}; "
                             f"if adapter status is unavailable, {_manual_queue_check(core, a, current)}") from None
        except module.LandingRetry:
            os.unlink(attempt)
            raise
        if save_queued_receipt(core, a, decision):
            os.unlink(attempt)
        return f"queued; {followup}"


def queue_status(core, a):
    core._begin(a)
    state = None
    outstanding = False
    try:
        item = core.ForgeItem.parse(a.ref)
        if (not a.adapter or not item or a.target != item.ref or not a.receipt or a.operation
                or a.plan or a.clear_followup):
            raise ValueError("use --status --adapter ADAPTER --target ITEM --ref ITEM --risk LEVEL --receipt FILE alone")
        root = core._default_repo_dir(os.path.expanduser(a.repo or "."))
        core._landing_preflight._validate_adapter(a, root)
        core._landing_preflight._landing_checkout(core, root, item.repo)
        saved = core._read_json(os.path.expanduser(a.receipt))
        if (not isinstance(saved, dict) or saved.get("version") != 1 or saved.get("risk") != a.risk
                or saved.get("target") != item.ref or saved.get("repo") != item.repo
                or saved.get("queue") is not True or saved.get("decision") not in ("queued", "land")
                or not isinstance(saved.get("base_ref"), str)
                or not all(isinstance(saved.get(key), str) and core.COMMIT_SHA.fullmatch(saved[key])
                           for key in ("head", "base_tip"))):
            raise ValueError("pass the queue receipt for this item with --receipt FILE")
        state = dict(saved, base=saved["base_tip"])
        outstanding = a.adapter != "github" and os.path.exists(_attempt_path(a, state))
        result = core._landing_forge_call(a, "status", state)
        status = result.get("status") if isinstance(result, dict) else None
        if outstanding and not _reported_queue_status(core, state, result):
            raise ValueError("queue outcome unknown for the reviewed range")
        checks_error = result.get("checks_error") if a.adapter == "github" else None
        if checks_error:
            print(f"note: GitHub checks unreadable: {checks_error}")
        if status == "merged" and isinstance(result.get("sha"), str) and core.COMMIT_SHA.fullmatch(result["sha"]):
            sha = result["sha"]
            command = core.shlex.join(("git", "-C", root, "fetch", "--all"))
            advice = core._sibling_module("orch_worktrees").landing_advice(core, a, state["head"])
            core._action(f"merged at {sha}; {command}" + advice)
        elif status == "not admitted":
            module = core._sibling_module("orch_landing")
            reason = module._forge_message(result.get("reason")) if isinstance(result.get("reason"), str) else ""
            if a.adapter == "github" and (pending := result.get("pending_checks")):
                reason = f"required checks pending on {state['head']} ({', '.join(pending)})"
            if checks_error:
                recovery = result.get("checks_guidance") or (
                    "grant the token read access to check runs and commit statuses, then recheck with " + core._landing_preflight._status_command(core, a))
            elif saved["decision"] == "queued" or (a.adapter == "github" and result.get("range_changed") is True):
                recovery = "run " + core._land_check_command(a, "--write-receipt", a.receipt, omit=("receipt", "head", "base"))
            else:
                recovery = "run " + core._land_check_command(a, "--operation", "merge", omit=("head", "base"))
            core._action(f"not admitted; {reason or 'the adapter reports no queue entry'}; {recovery}")
        elif status == "pending":
            if outstanding and saved["decision"] == "land":
                record = core._land_check_command(a, "--operation", "merge", omit=("head", "base"))
                core._action("pending; record confirmed admission with " + record)
            else:
                core._action("pending; recheck with " + core._landing_preflight._status_command(core, a))
        elif status == "removed" and isinstance(result.get("reason"), str) and result["reason"].strip():
            print("removed: " + core._shown(" ".join(result["reason"].split()), 200))
            retry = core._land_check_command(a, "--write-receipt", a.receipt, omit=("receipt", "head", "base"))
            core._action("resolve the removal reason, then run " + retry)
        else:
            raise ValueError("make the adapter return pending, merged with sha, or removed with reason")
    except (ValueError, OSError, KeyError) as exc:
        if outstanding:
            recovery = _manual_queue_check(core, a, state)
        elif a.adapter != "github" and state is not None:
            recovery = _forge_queue_check(a, state)
        else:
            recovery = f"retry with {core._landing_preflight._status_command(core, a)}"
        core._action(f"hold landing; {exc}; {recovery}")
        return 3
    return 0
