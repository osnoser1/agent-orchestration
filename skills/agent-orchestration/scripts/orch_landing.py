"""GitHub transport for the forge-neutral land-check adapter protocol."""

import json
import os
import re
import subprocess
from urllib.parse import quote


_TARGET = re.compile(r"([a-zA-Z0-9][a-zA-Z0-9.-]*)/([\w.-]+/[\w.-]+)#([1-9][0-9]*)", re.ASCII)


ENQUEUE = ("mutation($id:ID!, $head:GitObjectID!) { "
           "enqueuePullRequest(input:{pullRequestId:$id, expectedHeadOid:$head}) { mergeQueueEntry { id enqueuedAt } } }")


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
    try:
        if operation == "status":
            return _github_status(host, slug, number, request)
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
            raise ValueError("make the pull request open and ready before landing")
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
            reason = "forge range changed before execution"
            raise ValueError(reason if request.get("one_call") else reason + "; rerun land-check --write-receipt")
        if operation == "queue":
            data = _graphql(host, ENQUEUE, id=pull["node_id"], head=request["expected_head"])
            if not data["enqueuePullRequest"]["mergeQueueEntry"]["id"]:
                raise ValueError("GitHub did not confirm admission" if request.get("one_call") else
                                 "verify queue admission with land-check --status")
            return data["enqueuePullRequest"]["mergeQueueEntry"]["enqueuedAt"]
        result = _gh(host, "-X", "PUT", resource + "/merge", "-f", f"sha={request['expected_head']}",
                     "-f", f"merge_method={merge_method}")
        complete = result.get("merged") is True
    except (OSError, UnicodeError, subprocess.CalledProcessError, json.JSONDecodeError, KeyError, TypeError):
        complete = False
    if not complete and operation == "queue":
        raise ValueError("GitHub did not confirm admission" if request.get("one_call") else
                         "verify admission with the status command above before retrying")
    if not complete:
        raise ValueError(f"check GitHub's {operation} operation before retrying")
    return None


def _graphql(host, query, **variables):
    args = ["graphql", "-f", "query=" + query]
    for key, value in variables.items():
        args.extend(("-F" if isinstance(value, int) else "-f", f"{key}={value}"))
    response = _gh(host, *args)
    if response.get("errors"):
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


def _github_status(host, slug, number, request):
    owner, name = slug.split("/")
    data = _graphql(host, """
        query($owner:String!, $name:String!, $number:Int!) {
          repository(owner:$owner, name:$name) {
            pullRequest(number:$number) {
              headRefOid baseRefName merged mergeCommit { oid } mergeQueueEntry { id }
              timelineItems(last:1, itemTypes:[REMOVED_FROM_MERGE_QUEUE_EVENT]) {
                nodes { ... on RemovedFromMergeQueueEvent { createdAt reason } }
              }
            }
          }
        }""", owner=owner, name=name, number=int(number))
    pull = data["repository"]["pullRequest"]
    if pull["headRefOid"] != request["expected_head"] or pull["baseRefName"] != request["expected_base_ref"]:
        if not request["admitted"]:
            return {"status": "not admitted"}
        return {"status": "removed", "reason": "PR head or target changed"}
    if pull["merged"]:
        return {"status": "merged", "sha": pull["mergeCommit"]["oid"]}
    if pull["mergeQueueEntry"]:
        return {"status": "pending"}
    if not request["admitted"]:
        return {"status": "not admitted"}
    events = pull["timelineItems"]["nodes"]
    admitted = request.get("enqueued_at")
    reason = None
    if events and isinstance(admitted, str) and events[-1]["createdAt"] > admitted:
        reason = events[-1]["reason"]
    return {"status": "removed", "reason": reason or "no queue entry and GitHub supplied no reason"}
