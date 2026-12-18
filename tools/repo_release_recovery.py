"""Detect a release pull request that main left behind after a required check failed."""

import json


def required_checks_failed(root, run, url):
    """True when a required check on the release PR failed; unreadable output counts as not failed."""
    _, text = run(["gh", "pr", "checks", url, "--required", "--json", "bucket"], root)
    try:
        return any(check["bucket"] in {"fail", "cancel"} for check in json.loads(text))
    except (ValueError, TypeError, KeyError):
        return False


def failed_behind_default(root, run, pr, active, base, recut_reason, url):
    """An open release PR outside the queue whose required check failed after the default branch moved past its base.

    The check events keep the PR's old base sha, so retriggering cannot clear them; a replacement PR can.
    A base already replaced once is left to the human: the failure is then not explained by the base moving.
    """
    return (pr["state"] == "OPEN" and not pr["mergeQueueEntry"] and not recut_reason and not active.get("recut")
            and active.get("restacked") != base and (pr["mergeStateStatus"] == "BEHIND" or active["cut"] != base)
            and required_checks_failed(root, run, url))
