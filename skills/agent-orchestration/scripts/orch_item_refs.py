"""Forge reconciliation for plan items."""

import json
import os
import re
import subprocess
from contextlib import suppress
from functools import partial


_FORGE_REPO_PATTERN = r"[a-z0-9][a-z0-9-]*/[a-z0-9_.-]+"

_FORGE_REF = re.compile(
    rf"(?<![\w./-])(?:https://github\.com/(?P<url>{_FORGE_REPO_PATTERN})/(?:issues|pull)/|"
    rf"(?:(?P<repo>{_FORGE_REPO_PATTERN})\s*)?#)"
    r"(?P<first>[0-9]+)(?:\s*[-–—]\s*#?(?P<last>[0-9]+))?",
    re.I,
)
_FORGE_MD_LINK = re.compile(
    rf"\[[^\]\n]*\]\((https://github\.com/{_FORGE_REPO_PATTERN}/(?:issues|pull)/[0-9]+[^\s()]*)\)", re.I,
)
_FORGE_CACHE = ".forge-states.json"
_FORGE_STATES = ("open", "closed", "merged")
_WAITING_FOR_REVIEW = re.compile(r"\b(?:awaiting|wait(?:ing)? for) (?:a )?review(?=\s*(?:$|[).,;]))", re.I)
_STATE_BLOCKER = re.compile(r"\b(?:after|awaiting|blocked|depend(?:s|ent)? on|dependency|prerequisite|requires|until|wait(?:ing)? (?:for|on))\b", re.I)
_FORGE_NOTE = "note: forge reconciliation incomplete (unresolved refs or unavailable access)"


def _forge_matches(text):
    # The link target identifies the repo. Its display label may be a bare #N.
    return _FORGE_REF.finditer(_FORGE_MD_LINK.sub(r"\1", text))


def _forge_refs(core, text, default_repo, limit):
    refs, complete = set(), True
    for match in _forge_matches(text):
        repo = core._forge_repo(match["url"] or match["repo"] or default_repo)
        numbers = (match["first"], match["last"] or match["first"])
        if any(len(number) > 10 for number in numbers):
            complete = False
            continue
        first, last = map(int, numbers)
        if not repo or not 0 < first <= last < 2**31 or last - first >= limit:
            complete = False
        else:
            refs.update((repo, n) for n in range(first, last + 1))
    return refs, complete


def _github_graphql(core, repo, query, timeout, *variables, strict=False):
    owner, name = repo.split("/")
    try:
        res = subprocess.run(["gh", "api", "graphql", "--hostname", "github.com", "-f", "query=" + query,
                              "-f", "owner=" + owner, "-f", "name=" + name, *variables],
                             env={**os.environ, "GH_PROMPT_DISABLED": "1"}, timeout=timeout, stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=False)
        payload = core._map(json.loads(res.stdout))
        errors = payload.get("errors")
        search_error = bool(errors and query == _COMBINED_QUERY and isinstance(errors, list)
                            and all(isinstance(error, dict) and isinstance(error.get("path"), list)
                                    and error["path"][:1] == ["search"]
                                    for error in errors))
        if strict and (res.returncode or errors) and not search_error:
            return {}
        data = core._map(payload.get("data"))
        nodes = dict(core._map(data.get("repository")))
        if "search" in data and not search_error:
            nodes["search"] = data["search"]
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return {}
    return nodes


def _github_states(core, repo, numbers, timeout):
    """One GraphQL query per batch. Return known states, even in a partial response."""
    fields = " ".join(f"r{n}: issueOrPullRequest(number:{n}) {{ ... on Issue {{ issueState: state createdAt body }} "
                      "... on PullRequest { pullState: state } }" for n in numbers)
    query = "query($owner:String!,$name:String!) { repository(owner:$owner,name:$name) { " + fields + " } }"
    nodes = _github_graphql(core, repo, query, timeout)
    result = {}
    for n in numbers:
        node = core._map(nodes.get(f"r{n}"))
        state = node.get("pullState") or node.get("issueState")
        if state in ("OPEN", "CLOSED", "MERGED"):
            result[n] = {"state": state.lower()}
            if isinstance(body := node.get("body"), str):
                result[n]["priority_fields"] = core._sibling_module("orch_backlog").issue_fields(body)
            if isinstance(created := node.get("createdAt"), str):
                result[n]["created_at"] = created
    return result


def _fresh_forge_state(core, entry, now, ttl):
    state = entry.get("state")
    when = core._ts(entry, require_offset=True)
    if state in _FORGE_STATES and when and 0 <= (now - when).total_seconds() < ttl:
        return state


def _forge_lookup(core, wanted, options, cache, now, fetch=_github_states):
    """Batch refs by repository. Fetch accepts (repo, numbers, timeout) and returns {number: state}."""
    if fetch is _github_states:
        fetch = partial(fetch, core)
    ttl = options["forge_cache_ttl_seconds"]
    states, updated = {}, dict(cache)
    for repo, numbers in sorted(wanted.items()):
        stored = {n: entry for n, entry in core._map(cache.get(repo)).items() if core._map(entry).get("state") in _FORGE_STATES}
        missing, next_repo = [], {}
        for n in sorted(numbers):
            entry = core._map(stored.get(str(n)))
            if _fresh_forge_state(core, entry, now, ttl):
                next_repo[str(n)] = entry
            else:
                missing.append(n)
        step = options["forge_batch_size"]
        for i in range(0, len(missing), step):
            batch = missing[i:i + step]
            fetched = fetch(repo, batch, options["forge_timeout_seconds"])
            for n in batch:
                value = fetched.get(n)
                observation = value if isinstance(value, dict) else {"state": value}
                if observation.get("state") in _FORGE_STATES:
                    next_repo[str(n)] = {**core._map(stored.get(str(n))), **observation, "ts": now.isoformat()}
        if stored or next_repo:
            updated[repo] = {**stored, **next_repo}
        else:
            updated.pop(repo, None)
        states.update({(repo, int(n)): r["state"] for n, r in next_repo.items()})
    return states, updated


def _forge_cache_path(ap):
    return os.path.join(os.path.dirname(os.path.realpath(ap)), _FORGE_CACHE)


def _read_forge_cache(core, path):
    try:
        return core._map(core._read_json(path))
    except (OSError, ValueError):
        return {}


def _forge_states(core, wanted, options, ap, now):
    if not wanted:
        return {}
    if options["forge_cache_ttl_seconds"]:
        path = _forge_cache_path(ap)
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with core._file_lock(path + ".lock"):
                cache = _read_forge_cache(core, path)
                states, updated = _forge_lookup(core, wanted, options, cache, now)
                if updated != cache:
                    with suppress(OSError):
                        core._atomic_text(path, json.dumps(updated) + "\n")
                return states
        except OSError:  # Use the forge without a cache when the local cache is unwritable.
            pass
    return _forge_lookup(core, wanted, options, {}, now)[0]


_SIGNATURE_MARKER = re.compile(r"<!--\s*orch:friction-signature\s+([^\s]+)\s*-->")
_OPEN_ISSUES_QUERY = """query($owner:String!,$name:String!,$cursor:String) {
  repository(owner:$owner,name:$name) {
    issues(first:100,states:OPEN,after:$cursor) {
      nodes { number issueState:state createdAt body }
      pageInfo { hasNextPage endCursor }
    }
  }
}"""


_SEARCH_FIELD = """search(type:ISSUE,query:$search,first:100,after:$searchCursor) {
    nodes { ... on Issue { number issueState:state createdAt closedAt body } }
    pageInfo { hasNextPage endCursor }
  }"""
_COMBINED_QUERY = (_OPEN_ISSUES_QUERY.replace('$cursor:String)', '$cursor:String,$search:String!,$searchCursor:String)')
                   .rsplit('}', 1)[0] + _SEARCH_FIELD + '\n}')
_SEARCH_QUERY = """query($owner:String!,$name:String!,$search:String!,$searchCursor:String) {
  repository(owner:$owner,name:$name) { __typename }
  """ + _SEARCH_FIELD + "\n}"


def _open_issues(core, repo, timeout, oldest=None):
    """Read open issues and, when needed, recent closed signature issues."""
    marker = core._sibling_module("orch_friction_signal")
    issues, cursors, variables, search_page = {}, set(), [], None
    search = f'repo:{repo} is:issue is:closed in:body "orch:friction-signature" closed:>={oldest}' if oldest else None
    while True:
        query = _COMBINED_QUERY if search and not variables else _OPEN_ISSUES_QUERY
        extra = ["-f", "search=" + search] if query == _COMBINED_QUERY else []
        response = _github_graphql(core, repo, query, timeout, *variables, *extra, strict=True)
        if query == _COMBINED_QUERY:
            search_page = response.get("search")
        page = core._map(response.get("issues"))
        nodes, info = page.get("nodes"), core._map(page.get("pageInfo"))
        if not isinstance(nodes, list) or type(info.get("hasNextPage")) is not bool:
            return None, False
        for node in nodes:
            node = core._map(node)
            number, body = node.get("number"), node.get("body")
            if type(number) is not int or not 0 < number < 2**31 or not isinstance(body, str):
                return None, False
            signatures = sorted({value for value in _SIGNATURE_MARKER.findall(body) if marker.valid_signature(value)})
            issues[str(number)] = {"state": "open", "created_at": node.get("createdAt"), "signatures": signatures,
                                   "priority_fields": core._sibling_module("orch_backlog").issue_fields(body)}
        if not info["hasNextPage"]:
            break
        cursor = info.get("endCursor")
        if not isinstance(cursor, str) or not cursor or cursor in cursors:
            return None, False
        cursors.add(cursor)
        variables = ["-f", "cursor=" + cursor]
    if search:
        cursors, closed_issues = set(), {}
        while True:
            page = core._map(search_page)
            nodes, info = page.get("nodes"), core._map(page.get("pageInfo"))
            if not isinstance(nodes, list) or type(info.get("hasNextPage")) is not bool:
                return issues, False
            for node in nodes:
                node = core._map(node)
                number, body = node.get("number"), node.get("body")
                if type(number) is not int or not 0 < number < 2**31 or not isinstance(body, str) or node.get("issueState") != "CLOSED":
                    return issues, False
                signatures = sorted({value for value in _SIGNATURE_MARKER.findall(body) if marker.valid_signature(value)})
                if signatures and str(number) not in issues:
                    closed_issues[str(number)] = {"state": "closed", "created_at": node.get("createdAt"),
                                                  "closed_at": node.get("closedAt"), "signatures": signatures}
            if not info["hasNextPage"]:
                break
            cursor = info.get("endCursor")
            if not isinstance(cursor, str) or not cursor or cursor in cursors:
                return issues, False
            cursors.add(cursor)
            response = _github_graphql(core, repo, _SEARCH_QUERY, timeout, "-f", "search=" + search,
                                       "-f", "searchCursor=" + cursor, strict=True)
            search_page = response.get("search")
        issues.update(closed_issues)
    return issues, True


def reconcile_issue_signatures(core, ap, options, now, repos, oldest=None):
    incomplete = set()
    path = _forge_cache_path(ap)
    for repo in sorted(repos):
        issues, search_ok = _open_issues(core, repo, options["forge_timeout_seconds"], oldest)
        if issues is None:
            incomplete.add(f"forge reconciliation incomplete for {repo}")
            continue
        if not search_ok:
            incomplete.add(f"closed issue search unavailable for {repo}; run orch.py board --reconcile --forge-repo {repo}")
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with core._file_lock(path + ".lock"):
                cache = _read_forge_cache(core, path)
                existing = dict(core._map(cache.get(repo)))
                if oldest:
                    existing = {number: ({**core._map(entry), "signature_unverified": not search_ok}
                                         if core._map(entry).get("state") == "closed" else entry)
                                for number, entry in existing.items()}
                stamp = now.isoformat()
                newer = {number for number, entry in existing.items()
                         if (observed := core._ts(core._map(entry), require_offset=True)) and observed > now}
                for number, entry in list(existing.items()):
                    if number not in newer and core._map(entry).get("state") == "open" and core._map(entry).get("signatures") and number not in issues:
                        existing[number] = {"state": "closed", "ts": stamp}
                for number, entry in issues.items():
                    if number not in newer and (number in existing or entry["signatures"]):
                        existing[number] = {**entry, "ts": stamp}
                if existing or repo in cache:
                    cache[repo] = existing
                    core._atomic_text(path, json.dumps(cache) + "\n")
        except OSError:
            incomplete.add(f"forge reconciliation incomplete for {repo}")
    return incomplete


def _collect_plan_refs(core, plans, options):
    wanted = {}
    for plan in plans:
        default_repo = core._plan_repo(plan, options) if plan["span"] else None
        for row in core._item_rows(plan):
            kind = core._state_kind(row["state"], options)
            if not row["wide"] or kind in (None, "done", "blocked") or _STATE_BLOCKER.search(
                    _WAITING_FOR_REVIEW.sub("", row["state"])):
                continue
            refs, row["refs_complete"] = _forge_refs(core, row["ref"], default_repo, options["forge_batch_size"])
            row["forge_refs"] = refs
            for repo, n in refs:
                wanted.setdefault(repo, set()).add(n)
    return wanted


def _lagging_rows(core, plan, states):
    lagging, incomplete = [], False
    ids = core._item_index(core._item_rows(plan))
    for row in core._item_rows(plan):
        refs = row.get("forge_refs", ())
        resolved = row.get("refs_complete", True) and all(states.get(ref) is not None for ref in refs)
        incomplete |= not resolved
        if (refs and resolved and all(states[ref] in ("closed", "merged") for ref in refs)
                and core._ITEM_ID.fullmatch(row["id"]) and len(ids[row["id"]]) == 1):
            lagging.append(row)
    return lagging, incomplete


def _print_plan_receipt(core, plan, wanted, states, incomplete):
    observations = [(repo, number, states.get((repo, number)))
                    for repo, numbers in sorted(wanted.items()) for number in sorted(numbers)]
    rows = [{key: row[key] for key in ("id", "state", "ref", "owner", "threads", "thread_harnesses")}
            for row in core._item_rows(plan)]
    receipt = {"plan": os.path.basename(plan["path"]), "items": rows, "observations": observations,
               "incomplete": incomplete}
    receipt["id"] = core._transition_key("plan", receipt)
    print("plan receipt: " + json.dumps(receipt, ensure_ascii=False, separators=(",", ":")))


def _sync_items(core, a, plan, options, ap, now):
    wanted = _collect_plan_refs(core, [plan], options)
    states = _forge_states(core, wanted, options, ap, now)
    lagging, incomplete = _lagging_rows(core, plan, states)
    state = options["state_prefixes"]["done"][0]
    changed = False
    if (a.apply and lagging) or a.receipt:
        observed = {(r["id"], r["state"], r["ref"], frozenset(r["forge_refs"])) for r in lagging}
        # Reconcile again under the Items lock and apply only the observations still current.
        with core._file_lock(plan["path"] + ".items.lock"):
            current = core._read_plan(plan["path"], strict=True)
            if current["closed"]:
                core._action("none; plan closed")
                return
            if a.receipt and current["lines"] != plan["lines"]:
                core._action("rerun item sync for plan changes during reconciliation")
                return
            plan = current
            _collect_plan_refs(core, [plan], options)
            lagging, incomplete = _lagging_rows(core, plan, states)
            lagging = [r for r in lagging if (r["id"], r["state"], r["ref"], frozenset(r["forge_refs"])) in observed]
            changed = len(lagging) < len(observed)
            if a.apply and lagging:
                for row in lagging:
                    row["changes"] = {"state": state}
                core._write_items(plan, core._item_rows(plan), now, options=options)
                core._retire_item_dispatches(plan["path"], {row["id"] for row in lagging})
                if a.receipt:
                    plan = core._read_plan(plan["path"], strict=True)
                    plan["items_written"] = True
            if a.receipt:
                _print_plan_receipt(core, plan, wanted, states, incomplete)
    for line in core._capped(
        f"applied: {row['id']} -> {state}" if a.apply else core._item_action(a, None, plan["path"], row["id"], "--state", state)
        for row in lagging
    ):
        print(line)
    if incomplete:
        print(_FORGE_NOTE)
    if n_owner := sum(row["needs"] is True for row in lagging):
        print(f"note: {n_owner} item(s) still need the owner")
    if changed:
        core._action(core._item_owner_action(a, plan, options, "rerun item sync for rows changed during reconciliation"))
    elif lagging and not a.apply:
        core._action(f"run the listed item commands or rerun item sync with --apply ({len(lagging)} lagging)")
    else:
        decision = core._item_owner_action(a, plan, options)
        core._action(decision if decision != "none" or not lagging else f"none; updated {len(lagging)} lagging item(s)")
