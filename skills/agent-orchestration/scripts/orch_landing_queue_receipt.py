"""Recover executable queue attempts and record confirmed receipt admission."""

import json
import os
from hashlib import sha256


def _manual_queue_check(a, current):
    return f"check {a.target} at {current['head']} on {current['base_ref']} in the forge's merge queue"


def save_queued_receipt(core, a, decision, enqueued_at=None):
    path = os.path.expanduser(a.receipt)
    queued = dict(decision, decision="queued")
    if enqueued_at:
        queued["enqueued_at"] = enqueued_at
    try:
        core._atomic_text(path, json.dumps(queued, sort_keys=True) + "\n", mode=0o600)
    except OSError:
        print("advisory: queued but receipt update failed; run the status command above before retrying")
        return False
    return True


def queue_with_executable(core, a, current, live, saved, decision, attestation):
    module = core._sibling_module("orch_landing")
    receipt = os.path.realpath(os.path.expanduser(a.receipt))
    identity = sha256(json.dumps([current[key] for key in ("target", "base_ref", "head")]).encode()).hexdigest()
    attempt = f"{receipt}.queue-{identity}"
    status_command = core._landing_preflight._status_command(core, a)
    with core._file_lock(attempt + ".lock"):
        latest = core._read_json(receipt)
        if not isinstance(latest, dict) or dict(latest, base_tip=current["base"]) != saved:
            raise module.LandingRetry("landing receipt changed before execution")
        if os.path.exists(attempt):
            recovery = f"{_manual_queue_check(a, current)}, then restore adapter status and run {status_command}"
            try:
                result = core._landing_forge_call(a, "status", current)
            except ValueError as exc:
                raise ValueError(f"queue outcome unknown; {exc}; {recovery}") from None
            status = result.get("status") if isinstance(result, dict) else None
            if (status not in ("pending", "merged", "not admitted")
                    or any(result.get(key, current[key]) != current[key] for key in ("head", "base_ref"))
                    or (status == "merged" and (not isinstance(result.get("sha"), str)
                                               or not core.COMMIT_SHA.fullmatch(result["sha"])))):
                raise ValueError(f"queue outcome unknown for the reviewed range; {recovery}")
            if status in ("pending", "merged"):
                if save_queued_receipt(core, a, decision):
                    os.unlink(attempt)
                return "merged; run the status command above" if status == "merged" else "queued; run the status command above"
        module.check_adapter_pending(live)
        # Record the attempt before calling an adapter that can write and then lose its response.
        core._atomic_text(attempt, "queue\n", mode=0o600)
        try:
            core._landing_forge_call(a, "queue", current, attestation=attestation, recover_queue=True)
        except module.QueueOutcomeUnknown as exc:
            raise ValueError(f"{exc}; queue outcome unknown; run {status_command}; "
                             f"if adapter status is unavailable, {_manual_queue_check(a, current)}") from None
        except module.LandingRetry:
            os.unlink(attempt)
            raise
        if save_queued_receipt(core, a, decision):
            os.unlink(attempt)
        return "queued; run the status command above"
