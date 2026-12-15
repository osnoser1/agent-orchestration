"""Write-once change facts and observational comparisons for admission readers."""

import os
import re
from contextlib import contextmanager
from contextvars import ContextVar
from functools import cached_property
from urllib.parse import urlsplit


_current = ContextVar("change_input", default=None)
_ITEM = re.compile(r"([A-Za-z0-9][A-Za-z0-9_.:-]*)")
_SHORT = re.compile(r"(?:pr[-_ #]+|#)?([0-9]+)", re.I)
_ROUTE = re.compile(r"/(.+)/(pull|issues|merge_requests)/([1-9][0-9]*)(?:/[^?#]*)?", re.I)
_REPO = re.compile(r"[a-z0-9][a-z0-9.-]*(?::[0-9]+)?/(?:[A-Za-z0-9_.~-]+/)*[A-Za-z0-9_.~-]+")


def _repository(repo):
    if not repo or not _REPO.fullmatch(repo) or any(p in (".", "..") for p in repo.split("/")):
        return None
    port = repo.partition("/")[0].partition(":")[2]
    if port and (len(port) > 5 or not 0 < int(port) <= 65535):
        return None
    return repo.lower() if repo.startswith("github.com/") else repo


def _claim(core, value):
    """Return repository spelling, kind and item. Never clean a URL into a local ID."""
    if "://" in value:
        try:
            url = urlsplit(value)
            route = _ROUTE.fullmatch(url.path)
            if url.scheme in ("http", "https") and route:
                path = route[1].removesuffix("/-")
                repo = core._landing_remote_repo(f"{url.scheme}://{url.netloc}/{path}")
                if repo := _repository(repo):
                    return repo, "issue" if route[2].lower() == "issues" else "pr", route[3]
        except ValueError:
            pass
        return "", "unverified", ""
    if short := _SHORT.fullmatch(value):
        return "", "pr", short[1]
    repo, sep, item = value.rpartition("#")
    if sep and repo and _ITEM.fullmatch(item):
        return repo.removesuffix(".git"), "pr", item
    if "#" in value or re.match(r"https?:-", value, re.I):
        return "", "unverified", ""
    return None


def _forge(repo, kind, item, proof):
    host, path = repo.split("/", 1)
    return dict(version=1, authority=host, repo_path=path, kind=kind, item_id=item, proof=proof)


def _qualified(name):
    host, _, path = name.partition("/")
    if "/" in path and ("." in host or ":" in host or host == "localhost"):
        return _repository(host.lower() + "/" + path)
    return None


def _local_identity(repo, value):
    if re.match(r"(?:[/~\\]|\.\.?/|[A-Za-z]:[\\/])", value):
        value = re.split(r"[/\\]", value.rstrip("/\\"))[-1]
    return dict(version=1, kind="local", namespace=repo, local_id=value)


def _unverified(value, item):
    return dict(version=1, kind="unverified", item_id=item, claim=value)


def resolve_ref(core, value, namespace, remotes):
    return _resolve_input(value, _claim(core, value), namespace, remotes)


def _resolve_input(value, claim, namespace, remotes):
    if not claim:
        return _local_identity(namespace, value)
    name, kind, item = claim
    full = name if "://" in value else _qualified(name)
    candidates = set()
    if not remotes and re.fullmatch(r"PR-[1-9][0-9]*", value, re.I):
        return dict(_local_identity(namespace, value), external="unverified")
    for repo in remotes:
        if not (repo := _repository(repo)):
            continue
        path = repo.split("/", 1)[1]
        label = name.lower() if repo.startswith("github.com/") else name
        if full == repo or (not full and label in (repo, path, path.split("/")[-1], "")):
            candidates.add(repo)
    if kind != "unverified" and not value.isdecimal() and len(candidates) == 1:
        repo = candidates.pop()
        return _forge(repo, kind, item, {"fetch": repo})
    return _unverified(name if _REPO.fullmatch(name) else "", item)


def _decode(core, row):
    if "ref_identity" in row:
        fact = row["ref_identity"]
        if not isinstance(fact, dict) or type(fact.get("version")) is not int or fact["version"] != 1:
            return None
        if fact.get("kind") == "local":
            if (not fact.keys() - {"version", "kind", "namespace", "local_id", "external"}
                    and fact.get("external") in (None, "unverified")
                    and all(isinstance(fact.get(k), str) and fact[k] for k in ("namespace", "local_id"))):
                kind = "claim" if fact.get("external") else "local"
                return kind, fact["namespace"], fact["local_id"]
            return None
        if (fact.get("kind") not in ("pr", "issue")
                or set(fact) != {"version", "kind", "authority", "repo_path", "item_id", "proof"}):
            return None
        if not all(isinstance(fact.get(k), str) and fact[k] for k in ("authority", "repo_path", "item_id")):
            return None
        repo = fact["authority"] + "/" + fact["repo_path"]
        if ("/" in fact["authority"] or _repository(repo) != repo or not _ITEM.fullmatch(fact["item_id"])
                or fact.get("proof") != {"fetch": repo}):
            return None
        return fact["kind"], repo, fact["item_id"]
    value, namespace = row.get("ref"), row.get("repo")
    if not isinstance(value, str) or not value:
        return None
    if claim := _claim(core, value):
        name, kind, item = claim
        if repo := (name if "://" in value else _qualified(name)):
            return kind, repo, item
        return None
    if len(value) == 64:
        return None
    if isinstance(namespace, str) and namespace:
        return "local", namespace, value
    return None


def classify_refs(core, left, right):
    """Compare whole rows, independently of the checkout and of today's aliases."""
    first, second = _decode(core, left), _decode(core, right)
    if first is None or second is None:
        return "unresolved"
    if first != second and "claim" in (first[0], second[0]):
        return "unresolved"
    return "same" if first == second else "distinct"


def inherited_ref(core, row):
    """A legacy amendment must not acquire proof from the current checkout."""
    if "ref_identity" in row:
        return row["ref_identity"]
    value = row.get("ref")
    if not isinstance(value, str) or not value:
        return _unverified("", "")
    if _claim(core, value) or len(value) == 64:
        return _unverified("", "")
    return _local_identity(row.get("repo"), value)


class Change:
    def __init__(self, core, args):
        self.core = core
        self.raw = (core._opt_str(args, "target") if args.cmd == "land-check" else None) or core._opt_str(args, "ref")
        root = core._opt_str(args, "repo") if args.cmd in ("scope", "land-check", "failure") else None
        self.root = os.path.expanduser(core._opt_str(args, "repo_dir") or root or ".")
        self.differences = []
        self.admission = args.cmd in ("review-round", "scope", "land-check", "dispatch-check", "select", "escalate", "launch")
        self.claim = _claim(core, self.raw.strip()) if self.raw else None

    @cached_property
    def remotes(self):
        try:
            return {repo for _, repo in self.core._forge.fetch_repositories(self.core, self.root)}
        except (OSError, ValueError):
            return set()

    @cached_property
    def fact(self):
        if not self.raw:
            return None
        return _resolve_input(self.raw.strip(), self.claim, None, self.remotes if self.claim else ())

    def identity(self, namespace):
        if self.fact and self.fact["kind"] == "local":
            return dict(self.fact, namespace=namespace)
        return self.fact

    def decorate(self, entry):
        label = entry.get("ref")
        if not isinstance(label, str) or not label:
            return entry
        repo = entry.get("repo")
        row = dict(entry)
        telemetry = entry.get("event") == "gate" or entry.get("component") == self.core._ledger.SKILL_COMPONENT
        if not telemetry and repo and "ref_identity" not in row:
            row["ref_identity"] = self.identity(repo) or resolve_ref(self.core, label, repo, ())
        if self.differences:
            row["ref_shadow"] = list(self.differences)
        return row


@contextmanager
def change_input(core, args):
    token = _current.set(Change(core, args))
    try:
        yield
    finally:
        _current.reset(token)


def input_remote(core, root, repo):
    """Share the write-time snapshot only with the historical label formatter."""
    change = _current.get()
    if change and root and os.path.abspath(root) == os.path.abspath(change.root):
        return repo in change.remotes
    return core._checkout_has_forge_repo(root, repo)


def decorate(entry):
    change = _current.get()
    return change.decorate(entry) if change and entry else entry


def _possible_item(core, row, target):
    """Limit uncertain non-matches to candidates. Never use a label to repair a fact."""
    def number(entry):
        if "ref_identity" in entry:
            fact = entry["ref_identity"]
            if not isinstance(fact, dict):
                return None
            if fact.get("external") != "unverified":
                return fact.get("item_id")
            label = fact.get("local_id")
        else:
            label = entry.get("ref")
        claim = _claim(core, label) if isinstance(label, str) else None
        return claim[2] if claim else None

    item = number(target)
    return bool(item and item == number(row))


def shadow_match(row, admitted, reader, namespace, *, target=None):
    """Return exactly the original predicate, even for malformed or ambiguous history."""
    change = _current.get()
    if not change or not change.raw or not change.admission:
        return admitted
    if (not row.get("ref") and "ref_identity" not in row) or row.get("event") == "gate":
        return admitted
    if row.get("component") == change.core._ledger.SKILL_COMPONENT:
        return admitted
    target = target or {"ref_identity": change.identity(namespace)}
    answer = classify_refs(change.core, row, target)
    old = "same" if admitted else "distinct"
    if answer == "unresolved" and not admitted and not _possible_item(change.core, row, target):
        return admitted
    if answer != old:
        diff = {"reader": reader, "current": old, "shadow": answer}
        if diff not in change.differences:
            if not change.differences:
                label = change.core._clean_ref(change.raw)
                if "://" in change.raw:
                    name, kind, item = change.claim
                    label = f"{name}#{item}" if name else kind
                print(f"advisory: {change.core._shown(label, 160)} ({reader}) current={old} shadow={answer}")
            change.differences.append(diff)
    return admitted
