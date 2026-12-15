"""Forge item identity, legacy references, and checkout matching."""

import hashlib
import json
import re
from functools import partial
from typing import Literal, NamedTuple, Optional, TypedDict


_ledger = None


def _land_ref_key(core, ref):
    s = str(ref or "").strip()
    return re.sub(r"[^a-z0-9]+", "-", core._clean_ref(s).lower()).strip("-") if s else ""


_LANDING_PATH_PART = r"[A-Za-z0-9_.~-]+"
_LANDING_PATH = rf"{_LANDING_PATH_PART}(?:/{_LANDING_PATH_PART})*"
_LANDING_REPO = rf"[A-Za-z0-9][A-Za-z0-9.-]*(?::[0-9]+)?/{_LANDING_PATH}"
_LANDING_ID = r"[A-Za-z0-9][A-Za-z0-9_.:-]*"
_LANDING_ITEM = re.compile(rf"(?P<repo>{_LANDING_REPO})#(?P<item>{_LANDING_ID})")
_LEGACY_QUALIFIED_REF = re.compile(rf"(?P<path>{_LANDING_PATH_PART}/{_LANDING_PATH})#(?P<item>{_LANDING_ID})")
_LEGACY_PR_URL = re.compile(
    rf"(?P<scheme>https?)://(?P<repo>{_LANDING_REPO})/pull/(?P<item>[1-9][0-9]*)"
    r"(?:/(?:files|commits|checks|conversation|changes))?/?(?:[?#]\S*)?", re.I)


def _forge_repo_identity(repo):
    return repo.lower() if repo.startswith("github.com/") else repo


def _policy_forge_repo(repo, default_port=None):
    host, _, path = repo.partition("/")
    name, separator, port = host.lower().partition(":")
    if default_port and port.lstrip("0") == default_port:
        separator, port = "", ""
    if name == "github.com" and not separator:
        path = path.lower()
    return f"{name}{separator}{port}/{path.removesuffix('.git')}"


def _legacy_pr_url_key(ref):
    if url := _LEGACY_PR_URL.fullmatch(ref):
        default_port = "443" if url["scheme"].lower() == "https" else "80"
        return _policy_forge_repo(url["repo"], default_port), url["item"]
    return None


class ForgeItem(NamedTuple):
    repo: str
    item_id: str

    @classmethod
    def parse(cls, ref: str) -> Optional["ForgeItem"]:
        match = _LANDING_ITEM.fullmatch(ref)
        return cls(match["repo"], match["item"]) if match else None

    @property
    def ref(self) -> str:
        return f"{self.repo}#{self.item_id}"

    @property
    def policy_key(self) -> tuple[str, str]:
        return _policy_forge_repo(self.repo, "443"), self.item_id

    def policy_scope(self, ref: str) -> Literal["canonical", "possible", "unrelated", "unscoped"]:
        def possible(key):
            return "possible" if tuple(part.casefold() for part in key) == folded else "unrelated"

        folded = tuple(part.casefold() for part in self.policy_key)
        if ref == self.ref:
            return "canonical"
        if url_key := _legacy_pr_url_key(ref):
            return possible(url_key)
        first, _, rest = ref.partition("/")
        host = self.repo.partition("/")[0]
        if first.casefold() == host.casefold() and (hosted := self.parse(f"{host}/{rest}")):
            return possible(hosted.policy_key)
        if qualified := _LEGACY_QUALIFIED_REF.fullmatch(ref):
            # A path without a host can still refer to this forge, but needs an owner association.
            repo = _policy_forge_repo(f"{host}/{qualified['path']}", "443")
            return possible((repo, qualified["item"]))
        if canonical := self.parse(ref):
            return possible(canonical.policy_key)
        short = re.fullmatch(r"(?:#|pr[-_ #]+)([1-9][0-9]*)", ref, re.I)
        if short:
            return "unrelated" if self.item_id.isdecimal() and short[1] != self.item_id else "possible"
        if ref and _ledger._ledger_ref_key(ref) == _ledger._ledger_ref_key(self.ref):
            return "possible"
        return "unscoped"


def github_receipt_key(core, ref):
    """Match GitHub owner changes within a ledger repo, including historical slugs."""
    item = core.ForgeItem.parse(ref.lower()) if ref else None
    if (not item or not item.repo.startswith("github.com/") or item.repo.count("/") != 2
            or not re.fullmatch(r"[1-9][0-9]*", item.item_id)):
        return None
    name = re.escape(item.repo.rsplit("/", 1)[-1])
    pattern = re.compile(rf"github\.com(?:/[a-z0-9_.-]+/|-[a-z0-9_.-]+-){name}#{item.item_id}", re.ASCII | re.I)

    def key(core, label):
        if isinstance(label, str) and pattern.fullmatch(label):
            return item.ref
        return None

    return key if key(core, ref) else None


def landing_ref_key(core, ref, *, issues=(), owner_transfer=True):
    """Use review-round keys only after checking the qualified repository."""
    target = core.ForgeItem.parse(ref)
    cap_key = core._sibling_module("orch_review_cap").cap_ref_key
    items = [ForgeItem(*item.policy_key) for label in (ref, *issues) if (item := ForgeItem.parse(label))]
    aliases = {}
    for item in items:
        if item.policy_key[0] == target.policy_key[0]:
            aliases[cap_key(core, item.ref)] = ref
        for route in ("pull", "issues"):
            url = f"https://{item.repo}/{route}/{item.item_id}"
            flat = core._ledger_ref_key(url)
            if flat.endswith("-" + item.item_id):
                aliases[flat.casefold()] = ref
    keys = {item.ref: review_ref_key(core, item.ref) for item in items}
    historic = github_receipt_key(core, ref) if owner_transfer else None

    def key(label):
        if not isinstance(label, str):
            return None
        value = label.strip()
        if any(match(value) == item_ref for item_ref, match in keys.items()):
            return ref
        if historic and historic(core, value):
            return ref
        if re.fullmatch(r"(?:pr-|#)?[0-9]+", value, re.I):
            if value.isdecimal():
                value = "PR-" + value
            return aliases.get(cap_key(core, value), value)
        return aliases.get(value.casefold(), value)

    return key


def _landing_remote_repo(url):
    from urllib.parse import urlsplit

    try:
        if "://" in url:
            parsed = urlsplit(url)
            ports = {"http": 80, "https": 443, "git": 9418, "ssh": 22, "git+ssh": 22, "ssh+git": 22}
            if parsed.scheme not in ports or parsed.query or parsed.fragment:
                return None
            host = parsed.hostname or ""
            if host == "ssh.github.com" and parsed.scheme in ("ssh", "git+ssh", "ssh+git") and parsed.port == 443:
                host = "github.com"
            elif parsed.port and parsed.port != ports[parsed.scheme]:
                host += f":{parsed.port}"
            path = parsed.path.strip("/")
        else:
            match = re.fullmatch(r"(?:[^@/]+@)?([^:/]+):/?(.+)", url)
            if not match:
                return None
            host, path = match.groups()
        return f"{host.lower()}/{path.rstrip('/').removesuffix('.git')}"
    except ValueError:
        return None


def _checkout_forge_remotes(core, root, repo, names=None):
    # Git resolves insteadOf and selects the first fetch URL. A matching upstream is enough for a fork.
    rc, names = core._git(root, "remote") if names is None else (0, names)
    if rc == 0:
        for name in names.splitlines():
            status, url = core._git(root, "remote", "get-url", "--", name)
            if status:
                continue
            actual = _landing_remote_repo(url.strip())
            if actual and (repo is None or _forge_repo_identity(actual) == _forge_repo_identity(repo)):
                yield name


def _checkout_has_forge_repo(core, root, repo):
    return next(core._checkout_forge_remotes(root, repo), None) is not None


def canonical_review_ref(core, ref, repo=None):
    """Normalize an item ref. Flattened aliases need a known repository because they lack separators."""
    if not isinstance(ref, str) or not (label := ref.strip()):
        return None
    if url_key := _legacy_pr_url_key(label):
        return ForgeItem(*url_key).ref
    repo = _policy_forge_repo(repo, "443") if repo else None
    slug, hash_mark, number = label.rpartition("#")
    host, _, path = repo.partition("/") if repo else ("", "", "")
    if repo and (pr_number := _flattened_pr_number(label, host, path)):
        return ForgeItem(repo, pr_number).ref
    if repo and hash_mark and "/" not in slug and re.fullmatch(_LANDING_ID, number):
        host_pattern = re.escape(host) + (r"(?::0*443)?" if ":" not in host else "")
        flat_path = re.sub(rf"^{host_pattern}-", "", slug, count=1, flags=re.I)
        if path.replace("/", "-").casefold() == flat_path.casefold().removesuffix(".git"):
            return ForgeItem(repo, number).ref
        if number.isdecimal() and slug.casefold() == path.rsplit("/", 1)[-1].casefold():
            return ForgeItem(repo, number).ref
    first = slug.split("/", 1)[0]
    if host and _LEGACY_QUALIFIED_REF.fullmatch(label) and (qualified := ForgeItem.parse(f"{host}/{label}")):
        if qualified.policy_key[0] == repo or (slug.count("/") == 1 and "." not in first and first.lower() != host):
            return ForgeItem(*qualified.policy_key).ref
    if (item := ForgeItem.parse(label)) and (slug.count("/") >= 2 or "." in first or ":" in first or first.lower() == host):
        return ForgeItem(*item.policy_key).ref
    return core._clean_ref(label)


def _flattened_pr_number(label, host, path):
    if not label.lower().startswith(("https:-", "http:-")):
        return None
    scheme, _, rest = label.partition(":-")
    default = "443" if scheme.lower() == "https" else "80"
    host_pattern = re.escape(host) + (rf"(?::0*{default})?" if ":" not in host else "")
    path_pattern = re.escape(path.replace("/", "-"))
    match = re.fullmatch(rf"{host_pattern}-{path_pattern}(?:\.git)?-pull-([1-9][0-9]*)(?:-(?:files|commits|checks|conversation|changes))?", rest, re.I)
    return match[1] if match else None


def review_ref_key(core, ref, *, legacy=False):
    """Match ref aliases without flattening qualified repositories in ledger joins."""
    item = ForgeItem.parse(ref) if isinstance(ref, str) else None
    if item:
        return partial(canonical_review_ref, core, repo=item.repo)
    return core._ledger_ref_key if legacy else lambda label: label


def origin_forge_repo(core, root):
    status, url = core._git(root, "remote", "get-url", "--", "origin")
    return _landing_remote_repo(url.strip()) if status == 0 else None


def _review_checkout_ref(core, root, ref, *, repo=None):
    if repo is None and ("#" in ref or ref.lower().startswith(("https:-", "http:-"))):
        repo = origin_forge_repo(core, root)
    return canonical_review_ref(core, ref, repo)


class ForgeRange(TypedDict):
    repo: str
    target: str
    base: str
    base_ref: str
    head: str


class _QueueDecision(TypedDict, total=False):
    queue: bool
    enqueued_at: str


class LandingDecision(_QueueDecision):
    version: Literal[1]
    decision: Literal["land", "queued"]
    repo: str
    target: str
    base_tip: str
    base_ref: str
    base: str
    head: str
    ledger_repo: str
    ref: str
    risk: Literal["low", "medium", "high"]
    policy: str
    evidence: str


class LandingPreflight(NamedTuple):
    item: ForgeItem
    state: ForgeRange
    coordinates: dict[str, str]
    saved: Optional[LandingDecision]


def _is_qualified_policy_ref(ref):
    return bool(_LEGACY_QUALIFIED_REF.fullmatch(ref) or _LEGACY_PR_URL.fullmatch(ref))


def _valid_policy_ref(core, ref):
    return ref == core._clean_ref(ref) or core._is_qualified_policy_ref(ref) or ForgeItem.parse(ref) is not None


def _landing_fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
