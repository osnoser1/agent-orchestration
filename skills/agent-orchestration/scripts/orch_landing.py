"""GitHub transport for the forge-neutral land-check adapter protocol."""

import json
import os
import re
import shlex
import subprocess
from urllib.parse import quote


_TARGET = re.compile(r"([a-zA-Z0-9][a-zA-Z0-9.-]*)/([\w.-]+/[\w.-]+)#([1-9][0-9]*)", re.ASCII)


ENQUEUE = ("mutation($id:ID!, $head:GitObjectID!) { "
           "enqueuePullRequest(input:{pullRequestId:$id, expectedHeadOid:$head}) { mergeQueueEntry { id enqueuedAt } } }")


class LandingRetry(ValueError):
    """Retry with the same landing inputs after resolving the reported cause."""


class QueueOutcomeUnknown(ValueError):
    """An executable adapter may have committed its queue operation."""


class UnknownRequiredChecks(ValueError):
    """GitHub's rollup did not identify the current head."""

    def __init__(self, message, command=None):
        super().__init__(message)
        self.command = command


def _manual_check_route(host, slug, number, head):
    command = shlex.join(("gh", "pr", "checks", number, "--repo", f"{host}/{slug}", "--web"))
    return command, f"verify required checks on {head} with {command}, then use the repository's Land process"


class PendingRequiredChecks(LandingRetry):
    def __init__(self, head, names):
        super().__init__(f"wait for required checks on {head}, then rerun this command (pending: {', '.join(names)})")


def check_adapter_pending(current):
    checks = current.get("checks")
    if not isinstance(checks, list):
        return
    names = set()
    for check in checks:
        if isinstance(check, dict) and check.get("required") is True:
            name, status = check.get("name"), check.get("status")
            status = status.casefold() if isinstance(status, str) else None
            if (status == "pending"
                    and isinstance(name, str) and name.strip() and name.isprintable()):
                names.add(name)
    if names:
        raise PendingRequiredChecks(current["head"], sorted(names))


def _forge_message(message, *, redact=None):
    message = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", message or "")
    message = "".join(char if char.isprintable() else " " for char in message)
    message = " ".join(message.split())
    return (redact(message) if redact else message)[:400]


def _command_error(exc, program="gh", *, redact=None):
    if isinstance(exc, subprocess.CalledProcessError):
        return _forge_message(exc.stderr, redact=redact) or f"{program} exited {exc.returncode}"
    if isinstance(exc, subprocess.TimeoutExpired):
        return f"{program} timed out after {exc.timeout} seconds"
    if isinstance(exc, OSError):
        return f"cannot run {program}: {_forge_message(exc.strerror, redact=redact)}"
    if isinstance(exc, ValueError) and not isinstance(exc, (UnicodeError, json.JSONDecodeError)):
        return _forge_message(str(exc), redact=redact)
    return f"invalid {program} response"


def adapter_queue_rejected(exc):
    if isinstance(exc, OSError):
        return True  # The adapter could not be started.
    if not isinstance(exc, subprocess.CalledProcessError):
        return False
    codes = re.findall(r"\bHTTP(?:/\d+(?:\.\d+)?)?\s+([45]\d\d)\b", exc.stderr or "", re.I)
    if codes:
        return all(code.startswith("4") and code != "408" for code in codes)
    for stream in (exc.stdout, exc.stderr):
        try:
            response = json.loads(stream or "")
        except ValueError:
            continue
        if not isinstance(response, dict):
            continue
        data = response.get("data")
        if data is not None and (not isinstance(data, dict) or any(value is not None for value in data.values())):
            return False
        errors = response.get("errors")
        if isinstance(errors, list) and any(
                isinstance(error, dict) and isinstance(error.get("message"), str) and error["message"].strip()
                for error in errors):
            return True
    return bool(re.search(r"^(?:gh: )?GraphQL: [^\n]+\(enqueuePullRequest\)\s*$", exc.stderr or "", re.M))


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
    if operation not in ("read", "merge", "queue", "status"):
        raise ValueError("use read, merge, queue or status")
    target = request["target"]
    match = _TARGET.fullmatch(target)
    if not match:
        raise ValueError("pass a GitHub target as HOST/OWNER/REPO#NUMBER")
    host, slug, number = match.groups()
    resource = f"repos/{slug}/pulls/{number}"
    step = "read the pull request"
    try:
        if operation == "status":
            return _github_status(host, slug, number, request, allow_status_fallback=True)
        pull = _gh(host, resource)
        base = pull["base"]
        base_repo = base["repo"]["full_name"]
        canonical = f"{host.lower()}/{base_repo}"
        if f"{canonical}#{pull['number']}" != target:
            raise ValueError("use the canonical GitHub repository and pull number returned by the forge")
        branch = base["ref"]
        if operation == "read" and request.get("merged"):
            if pull.get("merged") is not True:
                raise ValueError("GitHub no longer reports the pull request as merged")
            return {"repo": canonical, "target": target, "base": base["sha"],
                    "base_ref": branch, "head": pull["head"]["sha"]}
        if pull["state"] != "open" or pull["draft"]:
            reason = "PR is closed" if pull["state"] != "open" else "PR is a draft"
            raise LandingRetry(f"GitHub pre-check failed ({reason}); make the PR open and ready")
        escaped_ref = quote("heads/" + branch, safe="/")
        step = "read the target branch tip"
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
            reason = "forge range changed before execution"
            raise ValueError(reason if request.get("one_call") else reason + "; rerun land-check --write-receipt")
        if operation == "queue":
            step = "read the PR node ID"
            return _enqueue(host, slug, number, request, pull["node_id"])
        result = _gh(host, "-X", "PUT", resource + "/merge", "-f", f"sha={request['expected_head']}",
                     "-f", f"merge_method={merge_method}")
        complete = result.get("merged") is True
    except (OSError, UnicodeError, subprocess.CalledProcessError, json.JSONDecodeError, KeyError, TypeError, AttributeError) as exc:
        if operation == "queue":
            raise LandingRetry(f"GitHub enqueue pre-check failed ({step}): {_command_error(exc)}") from None
        if operation == "status":
            raise ValueError(f"GitHub queue status failed: {_command_error(exc)}") from None
        if operation == "read":
            raise LandingRetry(f"GitHub pre-check failed ({step}): {_command_error(exc)}") from None
        complete = False
    if not complete:
        raise ValueError(f"check GitHub's {operation} operation before retrying")
    return None


def _enqueue(host, slug, number, request, node_id):
    try:
        status = _github_status(host, slug, number, dict(request, admitted=False))
    except UnknownRequiredChecks as exc:
        command, guidance = _manual_check_route(host, slug, number, request["expected_head"])
        raise UnknownRequiredChecks(f"{exc}; {guidance}", command) from None
    except (ValueError, OSError, subprocess.SubprocessError, KeyError, TypeError, AttributeError) as exc:
        raise LandingRetry(f"GitHub enqueue pre-check failed (read required checks): {_command_error(exc)}") from None
    if status.get("range_changed"):
        raise LandingRetry("forge range changed before execution")
    if status["status"] == "pending":
        return status.get("enqueued_at")
    if status["status"] == "merged":
        raise LandingRetry("GitHub already reports the PR merged")
    head = request["expected_head"]
    if pending := status.get("pending_checks"):
        raise PendingRequiredChecks(head, pending)
    try:
        data = _graphql(host, ENQUEUE, expose_errors=True, id=node_id, head=head)
        entry = data["enqueuePullRequest"]["mergeQueueEntry"]
    except (ValueError, OSError, subprocess.SubprocessError, KeyError, TypeError) as exc:
        raise LandingRetry(f"GitHub enqueuePullRequest failed: {_command_error(exc)}") from None
    if not isinstance(entry, dict) or not entry.get("id"):
        raise LandingRetry("GitHub enqueuePullRequest returned no queue entry")
    return entry.get("enqueuedAt")


def _graphql(host, query, *, expose_errors=False, **variables):
    args = ["graphql", "-f", "query=" + query]
    for key, value in variables.items():
        args.extend(("-F" if isinstance(value, int) else "-f", f"{key}={value}"))
    response = _gh(host, *args)
    if response.get("errors"):
        if expose_errors:
            errors = response["errors"]
            messages = [_forge_message(error.get("message")) for error in errors
                        if isinstance(error, dict) and isinstance(error.get("message"), str)]
            raise ValueError(_forge_message("; ".join(filter(None, messages))) or "GitHub returned GraphQL errors")
        raise ValueError("check GitHub GraphQL access and rerun land-check")
    return response["data"]


def github_landing_state(target, *, retry_removed=None):
    """Read current admission and forge-confirmed closing references together."""
    match = _TARGET.fullmatch(target)
    if not match:
        raise ValueError("pass a GitHub target as HOST/OWNER/REPO#NUMBER")
    host, slug, number = match.groups()
    owner, name = slug.split("/")
    query = """
        query($owner:String!, $name:String!, $number:Int!, $cursor:String) {
          repository(owner:$owner, name:$name) {
            pullRequest(number:$number) {
              headRefOid baseRefName merged closed mergeQueueEntry { id }
              timelineItems(last:1, itemTypes:[ADDED_TO_MERGE_QUEUE_EVENT, REMOVED_FROM_MERGE_QUEUE_EVENT,
                                              BASE_REF_CHANGED_EVENT, HEAD_REF_FORCE_PUSHED_EVENT, PULL_REQUEST_COMMIT]) {
                nodes { __typename ... on RemovedFromMergeQueueEvent { id reason } }
              }
              closingIssuesReferences(first:100, after:$cursor) {
                nodes { number repository { nameWithOwner } }
                pageInfo { endCursor hasNextPage }
              }
            }
          }
        }"""
    issues, cursors = [], set()
    cursor = None
    try:
        while True:
            pull = _graphql(host, query, owner=owner, name=name, number=int(number),
                            **({"cursor": cursor} if cursor else {}))["repository"]["pullRequest"]
            status = ("merged" if pull["merged"] else "queued" if pull["mergeQueueEntry"]
                      else "closed" if pull["closed"] else "open")
            snapshot = (pull["headRefOid"], pull["baseRefName"], status)
            if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", snapshot[0]) or not snapshot[1]:
                raise ValueError("GitHub supplied an invalid pull request head or target")
            if cursor is None:
                first = snapshot
            if status == "closed":
                return (*snapshot, ())
            if snapshot != first:
                raise ValueError("PR range changed while reading linked issues")
            events = pull["timelineItems"]["nodes"]
            if status == "open" and events and (event := events[-1]).get("__typename") == "RemovedFromMergeQueueEvent":
                if not retry_removed or event.get("id") != retry_removed:
                    return (snapshot[0], snapshot[1], "removed", event)
            links = pull["closingIssuesReferences"]
            issues.extend(f"{host}/{node['repository']['nameWithOwner']}#{node['number']}" for node in links["nodes"])
            if not links["pageInfo"]["hasNextPage"]:
                return (*snapshot, tuple(sorted(set(issues))))
            cursor = links["pageInfo"]["endCursor"]
            if not cursor or cursor in cursors:
                raise ValueError("GitHub returned an invalid closing reference cursor")
            cursors.add(cursor)
    except (OSError, subprocess.CalledProcessError, KeyError, TypeError, AttributeError, json.JSONDecodeError):
        raise ValueError("check GitHub access to PR status and closing references") from None


GITHUB_QUEUE_QUERY = ("query($owner:String!, $name:String!, $branch:String!) { "
                      "repository(owner:$owner, name:$name) { mergeQueue(branch:$branch) { id } } }")


def github_queue(item, branch):
    """Read the effective branch queue, including rulesets and classic protection."""
    host, owner, name = item.repo.split("/")
    try:
        result = _graphql(host, GITHUB_QUEUE_QUERY, owner=owner, name=name, branch=branch)
        queue = result["repository"]["mergeQueue"]
        if queue is None:
            return False
        if isinstance(queue["id"], str) and queue["id"]:
            return True
    except (OSError, ValueError, subprocess.CalledProcessError, KeyError, TypeError):
        pass
    return None


def _status_snapshot(host, slug, number, cursor=None, *, include_checks=True):
    owner, name = slug.split("/")
    cursor_parameter = ", $cursor:String" if include_checks else ""
    rollup = """
              commits(last:1) { nodes { commit { oid statusCheckRollup {
                contexts(first:100, after:$cursor) { pageInfo { endCursor hasNextPage } nodes {
                  ... on CheckRun { name conclusion isRequired(pullRequestNumber:$number) }
                  ... on StatusContext { context state isRequired(pullRequestNumber:$number) }
                } }
              } } } }""" if include_checks else ""
    query = """
        query($owner:String!, $name:String!, $number:Int!%s) {
          repository(owner:$owner, name:$name) {
            pullRequest(number:$number) {
              headRefOid baseRefName merged mergeCommit { oid } mergeQueueEntry { id enqueuedAt } mergeStateStatus
              %s
              timelineItems(last:1, itemTypes:[REMOVED_FROM_MERGE_QUEUE_EVENT]) {
                nodes { ... on RemovedFromMergeQueueEvent { createdAt reason } }
              }
            }
          }
        }""" % (cursor_parameter, rollup)
    data = _graphql(host, query, expose_errors=True, owner=owner, name=name, number=int(number),
                    **({"cursor": cursor} if cursor else {}))
    return data["repository"]["pullRequest"]


def _check_contexts(pull):
    commits = pull.get("commits", {}).get("nodes", [])
    commit = commits[-1]["commit"] if commits else None
    if commit is not None and commit.get("oid") != pull["headRefOid"]:
        raise UnknownRequiredChecks("GitHub required checks are unknown: check-rollup commit differs from the PR head")
    rollup = commit["statusCheckRollup"] if commit else None
    return rollup["contexts"] if rollup else {"nodes": []}


def _github_status(host, slug, number, request, *, allow_status_fallback=False):
    def snapshot(cursor=None):
        return _status_snapshot(host, slug, number, cursor)

    try:
        return _queue_status(snapshot(), request, snapshot)
    except (ValueError, subprocess.CalledProcessError) as exc:
        if not allow_status_fallback:
            raise
        pull = _status_snapshot(host, slug, number, include_checks=False)
        result = _queue_status(pull, request, snapshot)
        result["checks_error"] = _command_error(exc)
        if isinstance(exc, UnknownRequiredChecks):
            _, result["checks_guidance"] = _manual_check_route(host, slug, number, request["expected_head"])
        return result


def _queue_status(pull, request, next_page):
    if pull["headRefOid"] != request["expected_head"] or pull["baseRefName"] != request["expected_base_ref"]:
        if not request["admitted"]:
            return {"status": "not admitted", "reason": "PR head or target changed", "range_changed": True}
        return {"status": "removed", "reason": "PR head or target changed"}
    if pull["merged"]:
        return {"status": "merged", "sha": pull["mergeCommit"]["oid"]}
    if pull["mergeQueueEntry"]:
        return {"status": "pending", "enqueued_at": pull["mergeQueueEntry"].get("enqueuedAt")}
    if not request["admitted"]:
        nodes, cursors = [], set()
        contexts = _check_contexts(pull)
        while True:
            nodes.extend(contexts["nodes"])
            page = contexts.get("pageInfo", {})
            if not page.get("hasNextPage"):
                break
            cursor = page["endCursor"]
            if not cursor or cursor in cursors:
                raise ValueError("GitHub returned an invalid required check cursor")
            cursors.add(cursor)
            other = next_page(cursor)
            if (other["headRefOid"], other["baseRefName"]) != (pull["headRefOid"], pull["baseRefName"]):
                return {"status": "not admitted", "reason": "PR head or target changed", "range_changed": True}
            if other["merged"] or other["mergeQueueEntry"]:
                return _queue_status(other, request, next_page)
            contexts = _check_contexts(other)
        pending = [check["name"] for check in _normalize_checks(nodes)
                   if check.get("required") and check["status"] == "pending"]
        state = _forge_message(pull.get("mergeStateStatus")) or "unknown"
        return {"status": "not admitted", "reason": f"no queue entry (merge state {state})",
                "pending_checks": pending}
    events = pull["timelineItems"]["nodes"]
    admitted = request.get("enqueued_at")
    reason = None
    if events and isinstance(admitted, str) and events[-1]["createdAt"] > admitted:
        reason = events[-1]["reason"]
    return {"status": "removed", "reason": reason or "no queue entry and GitHub supplied no reason"}
