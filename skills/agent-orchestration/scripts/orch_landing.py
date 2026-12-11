"""GitHub transport for the forge-neutral land-check adapter protocol."""

import json
import os
import re
import subprocess
from urllib.parse import quote


_TARGET = re.compile(r"([a-zA-Z0-9][a-zA-Z0-9.-]*)/([\w.-]+/[\w.-]+)#([1-9][0-9]*)", re.ASCII)


_CHECK_STATUS = {
    "SUCCESS": "passed",
    "NEUTRAL": "skipped",
    "SKIPPED": "skipped",
    "ACTION_REQUIRED": "failed",
    "CANCELLED": "failed",
    "ERROR": "failed",
    "FAILURE": "failed",
    "STALE": "failed",
    "STARTUP_FAILURE": "failed",
    "TIMED_OUT": "failed",
    "EXPECTED": "pending",
    "PENDING": "pending",
    "": "pending",
    None: "pending",
}
_CHECK_PRIORITY = {"passed": 0, "skipped": 1, "pending": 2, "failed": 3}


def _normalize_checks(runs):
    if not isinstance(runs, list):
        raise TypeError("expected a GitHub check list")
    checks = {}
    for run in runs:
        name = run.get("name") or run.get("context")
        if not isinstance(name, str) or not name.strip() or not name.isprintable():
            raise ValueError("invalid check name")
        status = _CHECK_STATUS[run.get("conclusion") if run.get("name") else run.get("state")]
        required = run.get("isRequired")
        check = {"name": name, "status": status}
        if previous := checks.get(name):
            if _CHECK_PRIORITY[previous["status"]] > _CHECK_PRIORITY[status]:
                check["status"] = previous["status"]
            prior_required = previous.get("required")
            required = True if prior_required is True or required is True else (
                False if prior_required is False and required is False else None)
        if isinstance(required, bool):
            check["required"] = required
        checks[name] = check
    return [checks[name] for name in sorted(checks)]


def github_check_evidence(item, head):
    try:
        result = subprocess.run(
            ["gh", "pr", "view", item.item_id, "--repo", item.repo,
             "--json", "headRefOid,statusCheckRollup"],
            capture_output=True, check=True, encoding="utf-8", timeout=15,
            env={**os.environ, "GH_PROMPT_DISABLED": "1"},
        )
        data = json.loads(result.stdout)
        actual = data["headRefOid"]
        if not isinstance(actual, str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", actual):
            return [], "invalid PR head"
        if actual != head:
            return [], f"stale head {actual}"
        return _normalize_checks(data["statusCheckRollup"]), None
    except subprocess.CalledProcessError as exc:
        return [], f"gh exit {exc.returncode}"
    except subprocess.TimeoutExpired as exc:
        return [], f"gh timed out after {exc.timeout} seconds"
    except OSError as exc:
        return [], f"cannot run gh: {exc.strerror}"
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        return [], "invalid gh check response"


def _gh(host, *args):
    result = subprocess.run(["gh", "api", "--hostname", host, *args], encoding="utf-8",
                            capture_output=True, check=True)
    data = json.loads(result.stdout)
    if not isinstance(data, dict):
        raise TypeError("expected a GitHub JSON object")
    return data


def github_landing(request, merge_method):
    operation = request["operation"]
    if operation not in ("read", "merge"):
        raise ValueError("the built-in GitHub adapter supports direct merge only")
    target = request["target"]
    match = _TARGET.fullmatch(target)
    if not match:
        raise ValueError("pass a GitHub target as HOST/OWNER/REPO#NUMBER")
    host, slug, number = match.groups()
    resource = f"repos/{slug}/pulls/{number}"
    try:
        pull = _gh(host, resource)
        base = pull["base"]
        base_repo = base["repo"]["full_name"]
        canonical = f"{host.lower()}/{base_repo}"
        if f"{canonical}#{pull['number']}" != target:
            raise ValueError("use the canonical GitHub repository and pull number returned by the forge")
        if pull["state"] != "open" or pull["draft"]:
            raise ValueError("make the pull request open and ready before landing")
        branch = base["ref"]
        escaped_ref = quote("heads/" + branch, safe="/")
        ref = _gh(host, f"repos/{base_repo}/git/ref/{escaped_ref}")
        if ref["ref"] != "refs/heads/" + branch or ref["object"]["type"] != "commit":
            raise ValueError("read the exact GitHub base branch ref before landing")
        state = {"repo": canonical, "target": target, "base": ref["object"]["sha"],
                 "base_ref": branch, "head": pull["head"]["sha"], "draft": pull["draft"]}
        if operation == "read":
            return state
        if any(state[key] != request[field] for key, field in (
                ("repo", "repo"), ("base", "expected_base"), ("base_ref", "expected_base_ref"),
                ("head", "expected_head"))):
            raise ValueError("forge range changed before execution; rerun land-check --write-receipt")
        result = _gh(host, "-X", "PUT", resource + "/merge", "-f", f"sha={request['expected_head']}",
                     "-f", f"merge_method={merge_method}")
        complete = result.get("merged") is True
    except (OSError, UnicodeError, subprocess.CalledProcessError, json.JSONDecodeError, KeyError, TypeError):
        complete = False
    if not complete:
        raise ValueError(f"check GitHub's {operation} operation before retrying")
    return None
