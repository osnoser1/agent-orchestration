"""File or record an upstream issue for a linked retro tracking issue."""

import json
import re
import secrets
import subprocess
from pathlib import Path


_ISSUE = re.compile(r"https://(?:redirect\.)?github\.com/([^/]+/[^/]+)/issues/([1-9][0-9]*)", re.I)
_TEMPLATE = ".github/ISSUE_TEMPLATE/retro-finding.md"


def approved_repos(core, value):
    """Return normalized opt-in targets, or None for a malformed preference."""
    if not isinstance(value, list):
        return None
    repos = {core._forge_repo(repo) for repo in value}
    return repos if None not in repos else None


def configured_repos(core, assets):
    return approved_repos(core, core._preference(assets, "retro.upstream_auto", []))


def component_routes(core, approved, aliases):
    names = {core._repo_key(repo) for repo in approved or ()}
    canonical = {name.casefold(): alias for name, alias in aliases.items()}
    return {f"skill:{name}": canonical.get(name, name) for name in names}


def _issue(core, value):
    match = _ISSUE.fullmatch(value or "")
    if match and (repo := core._forge_repo(match[1])):
        return repo, match[2]
    raise ValueError("pass a full GitHub issue URL")


def _issue_url(repo, number):
    return f"https://github.com/{repo}/issues/{number}"


def _safe_url(url):
    return url.replace("https://github.com/", "https://redirect.github.com/", 1)


def _upstream_github(*args, body=None, raw=False):
    options = ["--input", "-"] if body is not None else []
    result = subprocess.run(["gh", "api", "--hostname", "github.com", *args, *options],
                            input=json.dumps(body) if body is not None else None,
                            capture_output=True, encoding="utf-8", check=True, timeout=60)
    return result.stdout if raw else json.loads(result.stdout)


def _pages(resource):
    pages = _upstream_github("--paginate", "--slurp", resource)
    if not isinstance(pages, list) or any(
            not isinstance(page, list) or any(not isinstance(row, dict) for row in page) for page in pages):
        raise ValueError("check GitHub pagination and rerun the same retro-check command")
    return (row for page in pages for row in page)


def _upstream_draft(target, file):
    if not file:
        raise ValueError("pass --issue-body FILE with a title and the upstream retro-finding template")
    try:
        draft = Path(file).read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError):
        raise ValueError("restore read access to --issue-body and rerun the same retro-check command") from None
    title_line, _, body = draft.strip().partition("\n")
    title = title_line.removeprefix("# ")
    if not re.fullmatch(r"retro: \S.{0,247}", title) or not title.isprintable():
        raise ValueError("start --issue-body with a title like '# retro: <short summary>'")
    if _upstream_github(f"repos/{target}").get("full_name", "").casefold() != target:
        raise ValueError("update preferences.retro.upstream_auto and --target-repo to the current repository name")
    template = _upstream_github("-H", "Accept: application/vnd.github.raw+json", f"repos/{target}/contents/{_TEMPLATE}", raw=True)
    headings = set(re.findall(r"^## (.+)$", template, re.M))
    if not headings or not headings <= set(re.findall(r"^## (.+)$", body, re.M)):
        raise ValueError(f"fill in the upstream repository's {_TEMPLATE} in --issue-body")
    return title, body.strip()


def _check_private_terms(core, title, body):
    matcher = core._sibling_module("orch_private_terms")
    try:
        terms = matcher.load_terms()
    except FileNotFoundError:
        return
    except (OSError, UnicodeError):
        raise ValueError("restore read access to the private-terms list (AO_PRIVATE_TERMS), "
                         "then retry the same retro-check command") from None
    for field, value in (("title", title), ("body", body)):
        if matcher.contains_term(value, terms):
            raise ValueError(f"remove the private term from the upstream issue {field} in --issue-body, "
                             "then retry the same retro-check command")


def _check_consumer_refs(core, path, tracking, target, title, body, aliases):
    consumers = {tracking.casefold(): tracking}
    names = {}
    for _, row in core._ledger.backend(path).iter_entries(strict=True):
        if isinstance(repo := row.get("repo"), str) and repo.strip():
            names[core._repo_key(repo).casefold()] = repo
            if full := core._forge_repo(repo):
                consumers[full] = repo
        if row.get("event") == "retro-upstream" and isinstance(value := row.get("ref"), str):
            match = _ISSUE.fullmatch(value)
            if match and (repo := core._forge_repo(match[1])):
                consumers[repo] = repo
    alias_map = {core._repo_key(key).casefold(): core._repo_key(value).casefold()
                 for key, value in aliases.items() if key.strip() and value.strip()}
    while True:
        before = len(names)
        for old, new in alias_map.items():
            if old in names:
                names.setdefault(new, names[old])
            if new in names:
                names.setdefault(old, names[new])
        if len(names) == before:
            break
    target = target.casefold()
    target_name = core._repo_key(target).casefold()
    owner = r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?"
    prefix = r"(?<![A-Za-z0-9_-])_*"
    suffix = r"(?:\.wiki)?(?:\.git)?(?:_+(?![A-Za-z0-9_-]))?(?![A-Za-z0-9-]|_[A-Za-z0-9_-]|\.[A-Za-z0-9])"
    url = r"(?:github\.com/|www\.github\.com/|redirect\.github\.com/|api\.github\.com/repos/|raw\.githubusercontent\.com/|git@github\.com:)"
    patterns = [(re.compile(prefix + re.escape(repo) + suffix, re.I), entry)
                for repo, entry in sorted(consumers.items()) if repo != target]
    for name, entry in sorted(names.items()):
        if name == target_name:
            continue
        repo = owner + r"/" + re.escape(name)
        patterns.append((re.compile(prefix + r"(?:" + url + repo + suffix + r"|" + repo
                                    + suffix + r"(?=[#@][A-Za-z0-9]))", re.I), entry))
    for field, text in (("title", title), ("body", body)):
        for pattern, entry in patterns:
            for match in pattern.finditer(text):
                token = re.search(r"\S+", text[match.start():]).group()
                start = match.start()
                while start and not text[start - 1].isspace():
                    start -= 1
                token = text[start:match.start()] + token
                token = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]|[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]", "", token)
                raise ValueError(f"remove {token} (ledger entry: {entry}) from the upstream issue {field} in --issue-body, "
                                 "then retry the same retro-check command")


def _find_or_create(core, target, title, body, marker):
    source = f"<!-- retro-tracking: {marker} -->"
    resource = f"repos/{target}/issues"
    candidate = None
    for issue in _pages(resource + "?state=open&per_page=100"):
        if "pull_request" in issue:
            continue
        if source in (issue.get("body") or ""):
            return issue["number"]
        if (issue.get("title") or "").strip().casefold() == title.casefold():
            candidate = issue["number"]
    if candidate is not None:
        return candidate
    content = f"{body}\n\n{source}"
    _check_private_terms(core, title, content)
    return _upstream_github("-X", "POST", resource, body={"title": title, "body": content, "labels": ["retro-finding"]})["number"]


def _link_tracking(tracking, number, upstream_url):
    path = f"repos/{tracking}/issues/{number}/comments"
    legacy = f"Upstream retro finding: {upstream_url}"
    old_comment = f"Upstream retro finding: `{upstream_url}`"
    comment = f"Upstream retro finding: {_safe_url(upstream_url)}"
    if not any(row.get("body") in (comment, old_comment, legacy) for row in _pages(path + "?per_page=100")):
        _upstream_github("-X", "POST", path, body={"body": comment})


def routed_issues(core, path, repo, claim):
    return sorted({_safe_url(row["issue"]) for _, row in core._ledger.backend(path).iter_entries()
                   if row.get("event") == "retro-upstream" and row.get("repo") == repo
                   and row.get("claim") == claim and isinstance(row.get("issue"), str)})


def _tracking_bound(core, repo, aliases, events, claim, tracking, number, tracking_url):
    tracking_repo = core._repo_key(tracking)
    canonical = {name.casefold(): alias for name, alias in aliases.items()}
    if canonical.get(tracking_repo, tracking_repo).casefold() != repo.casefold():
        return False
    refs = {core._clean_ref(value) for value in (tracking_url, f"{tracking}#{number}", f"#{number}")}
    filings = {row["ref"]: row for row in events if row["event"] == "filing"}
    return any(row.get("claim") == claim and not row.get("released")
               and isinstance(issue := row.get("issue"), str) and issue.casefold() in refs for row in filings.values())


def _recorded_issue(core, path, tracking_url, target):
    prefix = _issue_url(target, "")
    return next((row["issue"] for _, row in core._ledger.backend(path).iter_entries(strict=True)
                 if row.get("event") == "retro-upstream" and row.get("ref") == tracking_url
                 and isinstance(row.get("issue"), str) and row["issue"].startswith(prefix)), None)


def _tracking_marker(core, path, row, target):
    # The caller holds the retro ledger lock across the lookup, append and tracker calls.
    for _, pending in core._ledger.backend(path).iter_entries(strict=True):
        if (pending.get("event") == "retro-upstream" and pending.get("ref") == row["ref"]
                and pending.get("target") == target and isinstance(marker := pending.get("marker"), str)
                and re.fullmatch(r"[0-9a-f]{32}", marker)):
            return marker
    marker = secrets.token_hex(16)
    core._append_ledger(path, {**row, "target": target, "marker": marker})
    return marker


def route(core, a, repo, path, now, approved, aliases, events, marker):
    try:
        target = core._forge_repo(a.target_repo)
        if not target:
            raise ValueError("pass the skill's GitHub owner/repo with --target-repo")
        tracking, number = _issue(core, a.upstream)
        tracking_url = _issue_url(tracking, number)
        if not _tracking_bound(core, repo, aliases, events, marker["claim"], tracking, number, tracking_url):
            raise ValueError("link the local tracking issue to a reserved group in this retro claim first")
        if tracking == target:
            raise ValueError("pass an upstream repository distinct from the tracking repository")
        if recorded := _recorded_issue(core, path, tracking_url, target):
            print(f"ok: routed {tracking_url} upstream to {_safe_url(recorded)}")
            return 0
        if approved is None:
            raise ValueError("fix preferences.retro.upstream_auto and run orch.py check")
        if not a.upstream_issue and target not in approved:
            core._action(f"obtain owner approval on {tracking_url} before filing to {target}; "
                         "then rerun with --upstream-issue URL")
            return 0
        if not core._ledger_writes().may_write(a):
            core._action("pass --ledger or --assets before routing an upstream issue")
            return 1
        tracking_issue = _upstream_github(f"repos/{tracking}/issues/{number}")
        if "pull_request" in tracking_issue or not any(
                label.get("name") == "retro:upstream" for label in tracking_issue.get("labels", [])):
            raise ValueError("apply the retro:upstream label to the local tracking issue")
        row = {"event": "retro-upstream", "ts": now.isoformat(timespec="seconds"), "repo": repo,
               "claim": marker["claim"], "ref": tracking_url}
        if a.upstream_issue:
            issue_repo, issue_number = _issue(core, a.upstream_issue)
            if issue_repo != target or "pull_request" in _upstream_github(f"repos/{target}/issues/{issue_number}"):
                raise ValueError("pass an upstream issue URL in --target-repo")
        else:
            title, body = _upstream_draft(target, a.issue_body)
            _check_consumer_refs(core, path, tracking, target, title, body, aliases)
            issue_number = _find_or_create(core, target, title, body, _tracking_marker(core, path, row, target))
        upstream_url = _issue_url(target, issue_number)
        _link_tracking(tracking, number, upstream_url)
        core._append_ledger(path, {**row, "issue": upstream_url}, dedup_keys=("event", "repo", "claim", "ref", "issue"))
    except (OSError, subprocess.SubprocessError, KeyError, AttributeError, TypeError, UnicodeError, json.JSONDecodeError):
        core._action("check GitHub authentication, issue and comment permissions, and ledger access; retry the same retro-check command")
        return 1
    except ValueError as exc:
        core._action(str(exc))
        return 1
    print(f"ok: routed {tracking_url} upstream to {_safe_url(upstream_url)}")
    return 0
