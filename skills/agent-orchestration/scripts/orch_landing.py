"""GitHub transport for the forge-neutral land-check adapter protocol."""

import json
import re
import subprocess
from urllib.parse import quote


_TARGET = re.compile(r"([a-zA-Z0-9][a-zA-Z0-9.-]*)/([\w.-]+/[\w.-]+)#([1-9][0-9]*)", re.ASCII)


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
