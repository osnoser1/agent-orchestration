"""Run and report one-call landing through the preflight adapter."""

import json


class _LandingSettled(Exception):
    """The forge already reports a terminal outcome for this invocation."""


def _github_landing_state(core, a):
    admission = None
    if not getattr(a, "retry_removed", False):
        try:
            cached = core._read_json(a._admission_path)
            if isinstance(cached, dict) and isinstance(cached.get("enqueued_at"), str):
                admission = cached
        except (OSError, ValueError):
            pass
    head, branch, status, issues = core._sibling_module("orch_landing").github_landing_state(a.target, admission)
    if status in ("queued", "merged"):
        raise _LandingSettled(status)
    if status == "removed":
        _removed_from_queue(core, a, issues)
    if status == "closed":
        raise ValueError("the pull request is closed; reopen it before landing")
    return head, branch, issues


def _removed_from_queue(core, a, reason):
    a._landing_recovery = core._land_check_command(a, "--retry-removed", omit=("head", "base"))
    raise ValueError("removed from the merge queue: " + reason)


def _adapter_admission(core, a, state):
    result = core._landing_preflight._landing_forge_call(core, a, "status", dict(state, decision="land"))
    status = result.get("status") if isinstance(result, dict) else None
    if status in ("pending", "merged"):
        raise _LandingSettled("queued" if status == "pending" else status)
    if status == "removed" and isinstance(result.get("reason"), str) and result["reason"].strip():
        if getattr(a, "retry_removed", False):
            return
        _removed_from_queue(core, a, result["reason"])
    if status != "not admitted":
        raise ValueError("check the adapter status operation for this target; it must report not admitted, pending, merged or removed")


def _execute_one_call(core, a, current, use_queue, attestation, gate):
    try:
        is_status = attestation and attestation.get("signal", "").startswith("status:review/cross-family/")
        if a.adapter == "github" and a._linked_issues:
            head, branch, issues = _github_landing_state(core, a)
            if (head, branch, issues) != (current["head"], current["base_ref"], a._linked_issues):
                raise ValueError("forge range or linked issues changed before execution")
        live = core._landing_preflight._landing_forge_call(core, a, "read", attestation=None if is_status else attestation)
        if (not core._landing_preflight._same_forge_range(live, current)
                or any(live.get(key) != current.get(key) for key in ("merge_queue", "linked_issues"))):
            raise ValueError("forge range or linked issues changed before execution")
        operation = "queue" if use_queue else "merge"
        enqueued_at = core._landing_preflight._landing_forge_call(core, a, operation, current, attestation=attestation)
    except ValueError as exc:
        try:
            if a.adapter == "github":
                _github_landing_state(core, a)
            else:
                _adapter_admission(core, a, current)
        except ValueError:
            pass
        gate.inputs = None
        return gate.hold("receipt-or-forge", f"hold landing; {exc}")
    if use_queue and a.adapter == "github" and isinstance(enqueued_at, str):
        admission = {"head": current["head"], "base_ref": current["base_ref"], "enqueued_at": enqueued_at}
        try:
            core._atomic_text(a._admission_path, json.dumps(admission) + "\n", mode=0o600)
        except OSError:
            print("advisory: restore ledger write access to track later queue removal")
    gate.passed()
    print("queued" if use_queue else "merged")
    return 0
