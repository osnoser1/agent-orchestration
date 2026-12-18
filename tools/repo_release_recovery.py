"""Detect and coordinate recovery for a closed or behind-default release pull request."""

import json


def manually_closed_release(pr, active):
    return pr["state"] == "CLOSED" and not active.get("recut")


def closed_release_message(url, resume, *, replaced):
    """Action line when a human closed a release PR that this invocation created or already saw open."""
    if replaced:
        return f"ok: release PR {url} was closed again; action: rerun {resume} to open another replacement"
    return f"ok: release PR {url} was closed; action: rerun {resume} to open a replacement"


def required_checks_failed(root, run, url):
    """True when a required check on the release PR failed; unreadable output counts as not failed."""
    _, text = run(["gh", "pr", "checks", url, "--required", "--json", "bucket"], root)
    try:
        checks = json.loads(text)
        return isinstance(checks, list) and any(check["bucket"] in {"fail", "cancel"} for check in checks)
    except (ValueError, TypeError, KeyError):
        return False


def can_check_failed_behind(pr, active, recut_reason):
    """True when an open, non-queued release PR may be evaluated for behind-default replacement."""
    return (
        pr["state"] == "OPEN"
        and not pr["mergeQueueEntry"]
        and not active.get("enqueued_at")
        and not recut_reason
        and not active.get("recut")
    )


def failed_behind_default(root, run, pr, active, base, recut_reason, url, *, checks_failed=None):
    """An open release PR outside the queue whose required check failed after the default branch moved past its base.

    The check events keep the PR's old base sha, so retriggering cannot clear them; a replacement PR can.
    A base already replaced once is left to the human: the failure is then not explained by the base moving.
    """
    if not can_check_failed_behind(pr, active, recut_reason):
        return False
    if active.get("restacked") == base or (pr["mergeStateStatus"] != "BEHIND" and active["cut"] == base):
        return False
    return required_checks_failed(root, run, url) if checks_failed is None else checks_failed


def refresh_release_base(root, run, branch, pr, active, base, recut_reason, url, fetch_base):
    """Refresh `base` before deciding competing release, recut, or behind-default replacement."""
    reconsider = bool(active.get("recut") or recut_reason or pr["state"] == "CLOSED" or pr["mergeStateStatus"] == "DIRTY")
    checks_failed = can_check_failed_behind(pr, active, recut_reason) and required_checks_failed(root, run, url)
    if (reconsider or pr["mergeStateStatus"] == "BEHIND" or checks_failed) and not pr["mergeQueueEntry"]:
        base = fetch_base(root, run, branch)
    return base, reconsider, checks_failed


def release_replacement_needed(root, run, pr, active, base, recut_reason, reconsider, checks_failed, url, needs_recut):
    """Return `(replace, recut)` for a non-merged release PR after `base` has been refreshed."""
    closed = pr["state"] == "CLOSED"
    recut = bool(reconsider and not pr["mergeQueueEntry"] and (
        active.get("recut") or needs_recut(root, run, pr, active, base, recut_reason)
    ))
    stale = not (recut or closed) and failed_behind_default(
        root, run, pr, active, base, recut_reason, url, checks_failed=checks_failed
    )
    if stale:
        recut = bool(needs_recut(root, run, pr, active, base, "FAILED_CHECKS"))
    return bool(recut or closed or stale), recut
