"""Run and report one-call landing through the preflight adapter."""

import json


class _LandingSettled(Exception):
    """The forge already reports a terminal outcome for this invocation."""


def receipt_preflight(core, a, *options):
    if not a.target:
        return core._land_check_command(a, "--plan", omit=("operation", "adapter", "forge_state", "merge_method"))
    return core._land_check_command(a, *options, "--ref", a.target, "--write-receipt",
                                   a._admission_path.removesuffix(".json") + ".receipt.json",
                                   omit=("operation", "ref", "head", "base"))


def missing_target(core, a, root):
    number = core._sibling_module("orch_review_cap").cap_ref_key(core, a.ref)
    _, names = core._git(root, "remote")
    repos = set()
    if isinstance(number, str) and number.startswith("PR-") and number[3:].isdigit():
        for remote in names.splitlines():
            rc, url = core._git(root, "remote", "get-url", "--", remote)
            if rc == 0 and (repo := core._landing_remote_repo(url.strip())):
                repos.add(repo)
    if len(repos) == 1:
        a._landing_recovery = core._land_check_command(a, "--target", f"{repos.pop()}#{number[3:]}")
    else:
        a._landing_recovery = core.shlex.join(("git", "-C", root, "remote", "-v"))


def _read_admission(core, a):
    try:
        cached = core._read_json(a._admission_path)
    except (OSError, ValueError, RecursionError):
        return {}
    return cached if isinstance(cached, dict) else {}


def _confirm_admission(core, a, status, head, branch, reviewed=None):
    admitted = reviewed or _read_admission(core, a)
    requested = core._opt_str(a, "head")
    if not requested or head == requested.lower():
        if (head, branch) == (admitted.get("head"), admitted.get("base_ref")):
            if reviewed:
                _save_admission(core, a, reviewed)
            raise _LandingSettled(status)
        if reviewed is None:
            a._observed_landing = (status, head)
            return
    root = core._default_repo_dir(a.repo or ".")
    a._landing_recovery = core._review_fix_command(a, root, a.repo_name, a.target, head=head)
    raise ValueError(f"{status} head {head} on {branch} does not match the admitted reviewed range")


def _github_landing_state(core, a, *, reviewed=None):
    head, branch, status, issues = core._sibling_module("orch_landing").github_landing_state(
        a.target, retry_removed=vars(a).get("retry_removed"),
    )
    if change := core._refs.current_change():
        change.github_pull(a.target)
    if status in ("queued", "merged"):
        if reviewed is not None and issues != a._linked_issues:
            raise ValueError("forge linked issues changed while checking the reviewed range")
        _confirm_admission(core, a, status, head, branch, reviewed)
    if status == "removed":
        _removed_from_queue(core, a, issues.get("reason") or "GitHub supplied no reason", issues.get("id"))
    if status == "closed":
        raise ValueError("the pull request is closed; reopen it before landing")
    return head, branch, issues


def _removed_from_queue(core, a, reason, event_id):
    if isinstance(event_id, str) and event_id and event_id.isprintable() and not event_id.startswith("-"):
        a._landing_recovery = core._land_check_command(a, "--retry-removed", event_id, omit=("head", "base"))
    elif a.adapter != "github":
        a._landing_recovery = '"${EDITOR:-vi}" ' + core.shlex.quote(a.adapter)
        reason += "; make the adapter report a stable removal_id before retrying"
    raise ValueError("removed from the merge queue: " + reason)


def _adapter_admission(core, a, state, *, reviewed=None):
    try:
        result = core._landing_preflight._landing_forge_call(core, a, "status", state)
    except ValueError:
        a._landing_recovery = receipt_preflight(core, a)
        raise
    status = result.get("status") if isinstance(result, dict) else None
    if status in ("pending", "merged"):
        head, branch = result.get("head"), result.get("base_ref")
        if (not isinstance(head, str) or not core.COMMIT_SHA.fullmatch(head)
                or not isinstance(branch, str) or not branch.strip()):
            a._landing_recovery = receipt_preflight(core, a, "--plan")
            raise ValueError("make the forge adapter report the queued or merged head and base_ref in status")
        if (head, branch) != (state["head"], state["base_ref"]):
            root = core._default_repo_dir(a.repo or ".")
            a._landing_recovery = core._review_fix_command(a, root, a.repo_name, a.target, head=state["head"])
            raise ValueError(f"forge status head {head} on {branch} differs from the live PR range")
        return _confirm_admission(core, a, "queued" if status == "pending" else status, head, branch, reviewed)
    if status == "removed" and isinstance(result.get("reason"), str) and result["reason"].strip():
        event_id = result.get("removal_id")
        if event_id and event_id == vars(a).get("retry_removed"):
            return
        _removed_from_queue(core, a, result["reason"], event_id)
    if status != "not admitted":
        a._landing_recovery = receipt_preflight(core, a)
        raise ValueError("check the adapter status operation for this target; it must report not admitted, pending, merged or removed")


def confirm_reviewed_status(core, a, preflight, policy, approval):
    current = preflight.prepared.state
    rows = ([approval.qualifying.get("review", {})] if policy.required and approval.qualifying
            else [] if policy.required else approval.ready)
    if not any((row.get("base"), row.get("head")) == (a.base, a.head) for row in rows):
        a._landing_recovery = core._review_fix_command(a, preflight.repo_dir, policy.repo, policy.ref, a.base, a.head)
        return preflight.gate.hold("review-evidence", "hold landing; record a clean review for the observed range")
    try:
        if a.adapter == "github":
            _github_landing_state(core, a, reviewed=current)
        else:
            _adapter_admission(core, a, current, reviewed=current)
    except ValueError as exc:
        return preflight.gate.hold("receipt-or-forge", f"hold landing; {exc}")
    return preflight.gate.hold("receipt-or-forge", "hold landing; forge status changed while checking the reviewed range")


def _execute_one_call(core, a, current, use_queue, attestation, gate):
    module = core._sibling_module("orch_landing")
    attempted = False
    try:
        is_status = attestation and attestation.get("signal", "").startswith("status:review/cross-family/")
        if a.adapter == "github":
            head, branch, issues = _github_landing_state(core, a, reviewed=current)
            if (head, branch, issues) != (current["head"], current["base_ref"], a._linked_issues):
                raise module.LandingRetry("forge range or linked issues changed before execution")
        live = core._landing_preflight._landing_forge_call(core, a, "read", attestation=None if is_status else attestation)
        if (not core._landing_preflight._same_forge_range(live, current)
                or any(live.get(key) != current.get(key) for key in ("merge_queue", "linked_issues"))):
            raise module.LandingRetry("forge range or linked issues changed before execution")
        if a.adapter != "github":
            _adapter_admission(core, a, live, reviewed=current)
        operation = "queue" if use_queue else "merge"
        if use_queue:
            module.check_adapter_pending(live)
        attempted = True
        core._landing_preflight._landing_forge_call(core, a, operation, current, attestation=attestation)
    except ValueError as exc:
        detail = str(exc)
        pending = isinstance(exc, module.PendingRequiredChecks)
        if isinstance(exc, module.UnknownRequiredChecks):
            a._landing_recovery = exc.command
        if attempted and not pending:
            try:
                if a.adapter == "github":
                    _github_landing_state(core, a, reviewed=current)
                else:
                    _adapter_admission(core, a, current, reviewed=current)
            except ValueError as status_error:
                if vars(a).get("_landing_recovery"):
                    detail += f"; status check: {status_error}"
        if not vars(a).get("_landing_recovery"):
            a._landing_recovery = core._landing_preflight._landing_retry(core, a, exc)
        gate.inputs = None
        return gate.hold("checks-pending" if pending else "receipt-or-forge", f"hold landing; {detail}")
    _save_admission(core, a, current)
    gate.passed()
    if not use_queue:
        advice = core._sibling_module("orch_worktrees").landing_advice(core, a, current["head"])
        if advice:
            print("advisory: " + advice.removeprefix("; "))
    print("queued" if use_queue else "merged")
    return 0


def _save_admission(core, a, current):
    admission = {key: current[key] for key in ("head", "base_ref")}
    try:
        core._atomic_text(a._admission_path, json.dumps(admission) + "\n", mode=0o600)
    except OSError:
        print("advisory: restore ledger write access to remember the admitted reviewed head")
