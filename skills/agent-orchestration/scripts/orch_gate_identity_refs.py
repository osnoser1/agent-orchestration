"""Write-once change facts and observational comparisons for admission readers."""

import os
import re
from contextlib import contextmanager
from contextvars import ContextVar
from functools import cached_property
from urllib.parse import unquote_plus, urlsplit


_current = ContextVar("change_input", default=None)
_ITEM = re.compile(r"([A-Za-z0-9][A-Za-z0-9_.:-]*)")
_SHORT = re.compile(r"(?:pr[-_ #]+|#)?([0-9]+)", re.I)
_ROUTE = re.compile(r"/(.+)/(pulls?|pull-requests|issues|merge_requests)/([1-9][0-9]*)(?:/[^?#]*)?", re.I)
_REPO = re.compile(r"[a-z0-9][a-z0-9.-]*(?::[0-9]+)?/(?:[A-Za-z0-9_.~-]+/)*[A-Za-z0-9_.~-]+")
_URL_PREFIX = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://")
_QUERY_SEPARATOR = re.compile(r"(&|;(?=[^;&=]+=))")
_REF_URL = re.compile(
    rf"(?<=\(){_URL_PREFIX.pattern}(?:\([^()\s]*\)|[^()\s])+?(?=\))"
    rf"|{_URL_PREFIX.pattern}[^\s,;<>]+"
)
_CREDENTIAL_QUERY_KEYS = frozenset((
    "access_token", "private_token", "x-amz-signature", "x-amz-credential", "x-amz-security-token",
))
_FORGE_TOKEN_HOSTS = frozenset(("github.com", "gitlab.com"))


def _public_query(marker, query, host):
    parts = _QUERY_SEPARATOR.split(query)
    kept = []
    for index in range(0, len(parts), 2):
        field = parts[index]
        key, equals, _ = field.partition("=")
        key = unquote_plus(key).casefold()
        if equals and (key in _CREDENTIAL_QUERY_KEYS or key == "token" and host in _FORGE_TOKEN_HOSTS):
            continue
        if kept:
            kept.append(parts[index - 1])
        kept.append(field)
    return marker + "".join(kept) if kept else ""


def _url_route(url):
    return _ROUTE.fullmatch(url.path) if url.scheme in ("http", "https") else None


def strip_url_credentials(ref):
    """Keep URL identity while excluding credentials and forge navigation."""
    value = ref.strip()
    if not (prefix := _URL_PREFIX.match(value)):
        return ref
    url = urlsplit(value)
    host = url.netloc.rpartition("@")[2]
    before_fragment, fragment_mark, fragment = value.partition("#")
    _, query_mark, query = before_fragment.partition("?")
    suffix = ""
    if not _url_route(url):
        suffix = _public_query(query_mark, query, url.hostname) + fragment_mark + fragment
    if host == url.netloc and suffix == f"{query_mark}{query}{fragment_mark}{fragment}":
        return ref
    return f"{prefix[0]}{host}{url.path}{suffix}"


def strip_ref_list_credentials(refs):
    """Retain separators, labels and Markdown around the URLs in a Ref cell."""
    def strip_token(match):
        value = match[0]
        end = len(value)
        extra_closers = value.count(")") - value.count("(")
        while end and (value[end - 1] == "." or value[end - 1] == ")" and extra_closers > 0):
            extra_closers -= value[end - 1] == ")"
            end -= 1
        return strip_url_credentials(value[:end]) + value[end:]

    return _REF_URL.sub(strip_token, refs)


def _repository(repo):
    if not repo or not _REPO.fullmatch(repo) or any(p in (".", "..") for p in repo.split("/")):
        return None
    port = repo.partition("/")[0].partition(":")[2]
    if port and (len(port) > 5 or not 0 < int(port) <= 65535):
        return None
    return repo.lower() if repo.startswith("github.com/") else repo


def _claim(core, value):
    """Return repository spelling, kind and item. Never clean a URL into a local ID.

    The kind is None unless the input states it (a URL route or a `pr N` spelling).
    """
    if "://" in value:
        try:
            url = urlsplit(value)
            if route := _url_route(url):
                path = route[1].removesuffix("/-")
                repo = core._landing_remote_repo(f"{url.scheme}://{url.netloc}/{path}")
                if repo := _repository(repo):
                    return repo, "issue" if route[2].lower() == "issues" else "pr", route[3]
        except ValueError:
            pass
        return "", None, ""
    if short := _SHORT.fullmatch(value):
        return "", "pr" if value[:2].lower() == "pr" else None, short[1]
    repo, sep, item = value.rpartition("#")
    if sep and repo and _ITEM.fullmatch(item):
        return repo.removesuffix(".git"), None, item
    if "#" in value or re.match(r"https?:-", value, re.I):
        return "", None, ""
    return None


def shared_numbers(repo):
    return repo.startswith("github.com/")


def uncertain_key(key):
    return not key or key[0] in ("claim", "unknown")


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


def _unverified(value, item, kind="unknown"):
    return dict(version=1, kind="unverified", item_kind=kind, item_id=item, claim=value)


def resolve_ref(core, value, namespace, remotes):
    return _resolve_input(value, _claim(core, value), namespace, remotes)


def _resolve_input(value, claim, namespace, remotes):
    if not claim:
        return _local_identity(namespace, value)
    name, kind, item = claim
    full = name if "://" in value else _qualified(name)
    candidates = set()
    if re.fullmatch(r"PR-[1-9][0-9]*", value, re.I):
        return dict(_local_identity(namespace, value), external="unverified")
    if "/" not in name:
        return _unverified(name if re.fullmatch(r"[A-Za-z0-9_.~-]+", name) else "", item, kind or "unknown")
    for repo in remotes:
        if not (repo := _repository(repo)):
            continue
        path = repo.split("/", 1)[1]
        label = name.lower() if repo.startswith("github.com/") else name
        if full == repo or (not full and label in (repo, path)):
            candidates.add(repo)
    if len(candidates) == 1:
        repo = candidates.pop()
        proof = {"fetch": repo}
        if kind:
            proof["route"] = _url_route(urlsplit(value))[2].lower()
        return _forge(repo, kind or ("pr" if shared_numbers(repo) else "unknown"), item, proof)
    return _unverified(name if _REPO.fullmatch(name) else "", item, kind or "unknown")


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
        if (fact.get("kind") not in ("pr", "issue", "unknown")
                or set(fact) != {"version", "kind", "authority", "repo_path", "item_id", "proof"}):
            return None
        if not all(isinstance(fact.get(k), str) and fact[k] for k in ("authority", "repo_path", "item_id")):
            return None
        repo = fact["authority"] + "/" + fact["repo_path"]
        item, kind, proof = fact["item_id"], fact["kind"], fact["proof"]
        if "/" in fact["authority"] or _repository(repo) != repo or not _ITEM.fullmatch(item):
            return None
        if (proof == {"adapter": "github", "target": f"{repo}#{item}"} and kind == "pr"
                and repo.count("/") == 2 and re.fullmatch("[1-9][0-9]*", item)):
            return "github", repo, item
        if proof == {"fetch": repo}:
            if kind == "pr" and not shared_numbers(repo):
                kind = "unknown"
        elif isinstance(proof, dict) and set(proof) == {"fetch", "route"} and proof["fetch"] == repo:
            routes = ("issues",) if kind == "issue" else ("pull", "pulls", "pull-requests", "merge_requests")
            if kind == "unknown" or proof["route"] not in routes or not re.fullmatch("[1-9][0-9]*", item):
                return None
        else:
            return None
        return kind, repo, item
    value, namespace = row.get("ref"), row.get("repo")
    if not isinstance(value, str) or not value:
        return None
    if claim := _claim(core, value):
        name, kind, item = claim
        if repo := (name if "://" in value else _qualified(name)):
            return kind or ("pr" if shared_numbers(repo) else "unknown"), repo, item
        return None
    if len(value) == 64:
        return None
    if isinstance(namespace, str) and namespace:
        return "legacy", namespace, value
    return None


def _corrected(core, row, key, corrections):
    if corrections and uncertain_key(key):
        return core._sibling_module("orch_identity_corrections").corrected(row, key, corrections)
    return key


def classify_refs(core, left, right, *, aliases=None, corrections=None):
    """Compare stored facts without resolving historical rows against current remotes."""
    first = _corrected(core, left, _decode(core, left), corrections)
    second = _corrected(core, right, _decode(core, right), corrections)
    return _compare_refs(core, first, second, aliases)


def _compare_refs(core, first, second, aliases):
    if first is None or second is None or "claim" in (first[0], second[0]):
        return "unresolved"
    if first[1:] == second[1:] and all(k[0] in ("pr", "issue", "unknown", "github") for k in (first, second)):
        if shared_numbers(first[1]) or "github" in (first[0], second[0]):
            return "same"
        if "unknown" in (first[0], second[0]):
            return "unresolved"
    if first == second:
        return "same"
    if first[0] in ("local", "legacy") and second[0] in ("local", "legacy"):
        if aliases and aliases.get(first[1], first[1]) == aliases.get(second[1], second[1]):
            second = second[0], first[1], second[2]
        if first == second:
            return "same"
        if first[1] == second[1] and first[2] != second[2] and core._clean_ref(first[2]) == core._clean_ref(second[2]):
            return "unresolved"
        if first[1] == second[1] and {first[0], second[0]} == {"local", "legacy"}:
            legacy, local = (first, second) if first[0] == "legacy" else (second, first)
            if legacy[2] == local[2]:
                return "same"
            if legacy[2] == core._clean_ref(local[2]):
                return "unresolved"
    return "distinct"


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


def project_name(core, args):
    """Return the project named by any CLI option: --repo-name, or --repo where it is not the checkout."""
    names = [core._opt_str(args, "repo_name")]
    if not getattr(args, "_checkout_option", False):
        names.append(core._opt_str(args, "repo"))
    return next((name for name in names if name), None)


class Change:
    def __init__(self, core, args):
        self.core = core
        self.args = args
        self.input_hold = None
        self.raw = (core._opt_str(args, "target") if args.cmd == "land-check" else None) or core._opt_str(args, "ref")
        # The parser marks a command whose --repo is the checkout (metavar DIR). Elsewhere --repo
        # names the project, even when a directory of that name exists.
        checkout = getattr(args, "_checkout_option", False)
        root = core._opt_str(args, "repo_dir") or (core._opt_str(args, "repo") if checkout else None)
        # The current directory is the checkout when no project is named, and for a command whose
        # checkout option defaults to it: such a command holds before writing when --repo-name differs.
        self.explicit = bool(root) or checkout or not project_name(core, args)
        self.root = os.path.expanduser(root or ".")
        self.checkout_names = set()
        self.differences = []
        self.source_observations = set()
        self.source_requests = {}
        self.source_history = {}
        self.reported = False
        self._target = None
        self.admission = args.cmd in ("review-round", "scope", "land-check", "dispatch-check", "select", "escalate", "launch")
        self.claim = _claim(core, self.raw.strip()) if self.raw else None

    @cached_property
    def remotes(self):
        if not self.root:
            return set()
        try:
            return {repo for _, repo in self.core._forge.fetch_repositories(self.core, self.root)}
        except (OSError, ValueError):
            return set()

    @cached_property
    def fact(self):
        if not self.raw:
            return None
        named = self.claim and "/" in self.claim[0]
        remotes = self.remotes if named and (self.explicit or "://" in self.raw or _qualified(self.claim[0])) else ()
        return _resolve_input(self.raw.strip(), self.claim, None, remotes)

    def github_pull(self, target):
        """Called only after the live GitHub adapter reads this pull request."""
        if self.raw == target and (item := self.core.ForgeItem.parse(target)):
            if (repo := _repository(item.repo)) and (not shared_numbers(repo) or not self.fact.get("proof")):
                self.fact = _forge(repo, "pr", item.item_id, {"adapter": "github", "target": target})
                self.source_requests.clear()
                self._target = None
                self.input_hold = None

    def target(self, namespace):
        if self._target is None:
            if self.fact and self.fact["kind"] == "local" and not namespace:
                return None, None
            key = _decode(self.core, {"ref_identity": self.identity(namespace)})
            self._target = key, self.claim[2] if self.claim else None
        key, item = self._target
        if key and key[0] in ("local", "claim") and key[1] != namespace:
            return (key[0], namespace, key[2]), item
        return self._target

    def identity(self, namespace):
        if self.fact and self.fact["kind"] == "local":
            return dict(self.fact, namespace=namespace)
        return self.fact

    @cached_property
    def corrections(self):
        assets_path = self.core._opt_str(self.args, "assets") or self.core.def_assets()
        path = self.core._opt_str(self.args, "ledger") or self.core.def_ledger(assets_path)
        try:
            aliases = self.core._repo_aliases(self.core._assets_at(assets_path))
            return self.core._sibling_module("orch_identity_corrections").load_bindings(
                self.core, path, aliases=aliases)
        except (OSError, ValueError, RecursionError):
            return {}

    def historical_key(self, row, *, observation=None):
        decoded_row = []

        def decode():
            if not decoded_row:
                decoded_row.append(_decode(self.core, row))
            return decoded_row[0]

        if observation is not None:
            namespace, reader, decoded = observation
            try:
                _observe_sources(self, namespace, row, reader, decoded, decode)
            except (TypeError, ValueError, RecursionError):
                self.source_observations.add((reader, "malformed", False))
        key = decode()
        if not uncertain_key(key):
            return key
        return _corrected(self.core, row, key, self.corrections)

    def decorate(self, entry):
        label = entry.get("ref")
        if not isinstance(label, str) or not label:
            return entry
        repo = entry.get("repo")
        row = dict(entry)
        telemetry = entry.get("event") == "gate" or entry.get("component") == self.core._ledger.SKILL_COMPONENT
        if not telemetry and repo and "ref_identity" not in row:
            row["ref_identity"] = self.identity(repo) or resolve_ref(self.core, label, repo, ())
        # Advisory until A1b-3: compute the retry only when --full prints it.
        if (not telemetry and self.raw and self.input_hold is None and getattr(self.args, "full", False)
                and (self.admission or entry.get("event") in ("complete", "select"))):
            key, _ = self.target(repo)
            self.input_hold = ""
            if uncertain_key(key):
                self.input_hold = self.core._sibling_module("orch_identity_corrections").retry(self, repo)
                print("advisory: unresolved input; " + self.input_hold)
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


def current_change():
    return _current.get()


def checkout_names(names):
    """Keep local project continuity established by policy history and commit evidence."""
    if change := _current.get():
        change.checkout_names.update(names)


def input_remote(core, root, repo):
    """Share the write-time snapshot only with the historical label formatter."""
    change = _current.get()
    if change and change.root and root and os.path.abspath(root) == os.path.abspath(change.root):
        return repo in change.remotes
    return core._checkout_has_forge_repo(root, repo)


def decorate(entry):
    change = _current.get()
    return change.decorate(entry) if change and entry else entry


def _candidate_number(core, row):
    """Limit uncertain non-matches to candidates. Never use a label to repair a fact."""
    if "ref_identity" in row:
        fact = row["ref_identity"]
        if not isinstance(fact, dict):
            return None
        if fact.get("external") != "unverified":
            return fact.get("item_id")
        label = fact.get("local_id")
    else:
        label = row.get("ref")
    claim = _claim(core, label) if isinstance(label, str) else None
    return claim[2] if claim else None


def comparison_target(core, row):
    change = _current.get()
    key = change.historical_key(row) if change else _decode(core, row)
    return key, _candidate_number(core, row)


def source_row(core, row, *, raw=None, position=None, digest=None, decode=None):
    """Extract witnesses independently of the existing proof decoder."""
    sources = core._sibling_module("orch_gate_identity_sources")
    contract = core._sibling_module("orch_gate_contract")
    if raw is None and digest is None:
        digest = core._sibling_module("orch_identity_corrections").digest(row)
    return sources.derive(contract, row, decode or (lambda: _decode(core, row)), core._clean_ref,
                          raw=raw, position=position, digest=digest)


def _observe_sources(change, namespace, row, reader, decoded, decode):
    core = change.core
    sources = core._sibling_module("orch_gate_identity_sources")
    contract = core._sibling_module("orch_gate_contract")
    if namespace not in change.source_requests:
        request = {"repo": namespace, "ref_identity": change.identity(namespace)}
        change.source_requests[namespace] = source_row(core, request, raw=change.raw, decode=lambda: decoded)
    request = change.source_requests[namespace]
    digest = core._sibling_module("orch_identity_corrections").digest(row)
    if digest not in change.source_history:
        change.source_history[digest] = source_row(core, row, digest=digest, decode=decode)
    candidate = change.source_history[digest]
    relation = sources.compare_sources(contract, request, candidate)
    change.source_observations.add((reader, relation.value, bool(set(request.keys).intersection(candidate.keys))))


def shadow_match(row, admitted, reader, namespace, *, aliases=None, target=None):
    """Return exactly the original predicate, even for malformed or ambiguous history."""
    change = _current.get()
    if not change or not change.raw or not change.admission:
        return admitted
    if (not row.get("ref") and "ref_identity" not in row) or row.get("event") == "gate":
        return admitted
    if row.get("component") == change.core._ledger.SKILL_COMPONENT:
        return admitted
    decoded, item = target or change.target(namespace)
    observation = (namespace, reader, decoded) if target is None else None
    prior = change.historical_key(row, observation=observation)
    if prior and decoded and prior[1] in change.checkout_names and decoded[1] in change.checkout_names:
        aliases = {**(aliases or {}), prior[1]: decoded[1], decoded[1]: decoded[1]}
    answer = _compare_refs(change.core, prior, decoded, aliases)
    old = "same" if admitted else "distinct"
    if answer == "unresolved" and not admitted:
        if not item or item != _candidate_number(change.core, row):
            return admitted
    if answer != old:
        diff = {"reader": reader, "current": old, "shadow": answer}
        if diff not in change.differences:
            # A repeated short claim adds no actionable information to compact output.
            repeated = prior and prior[0] == "claim" and prior == decoded
            if not change.reported and not repeated:
                change.reported = True
                label = change.raw.strip()
                if not label.isprintable() or "@" in label or re.match(r"(?:[/~\\]|\.\.?/|[A-Za-z]:[\\/])", label):
                    label = "item"
                if "://" in change.raw:
                    name, _, item = change.claim
                    label = f"{name}#{item}" if name else "unverified"
                print(f"advisory: {change.core._shown(label, 160)} ({reader}) current={old} shadow={answer}")
            change.differences.append(diff)
    return admitted
