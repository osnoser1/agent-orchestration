"""Change identity for external refs (#908): resolve a typed ref once and match ledger rows through one key.

A ref becomes a canonical forge item only when a checkout fetch remote (any name; `origin` is not
privileged) or an explicit repository transfer verifies its repository. Hostless and flattened legacy
spellings resolve only when they name exactly one such repository. Anything else stays a cleaned local
label, compared exactly as before.
"""

import json
import re
from typing import NamedTuple, Optional


_NUMBER = r"[1-9][0-9]*"
_SHORT = re.compile(r"(?:#|pr-)?([0-9]+)", re.I)
_FLAT_URL = re.compile(r"https?:-(?P<slug>.+)-pull-(?P<n>[1-9][0-9]*)(?:-(?:files|commits|checks|conversation|changes))?",
                       re.I)
_CAP_NUMBER = re.compile(r"(?:pr-|.*#)([0-9]+)", re.I)
TRANSFERS = "review.repo_transfers"
TRANSFERS_BASE_ONLY = "put preferences.review.repo_transfers in base assets.yaml"


class Resolution(NamedTuple):
    """key is the canonical HOST/REPO-PATH#N with its ForgeItem, or the cleaned local label with item None.

    candidates lists the competing forge items when the spelling is ambiguous.
    """

    typed: str
    key: str
    item: Optional[tuple]
    candidates: tuple = ()


class AmbiguousRef(ValueError):
    def __init__(self, resolution, command):
        self.resolution = resolution
        listed = ", ".join(resolution.candidates)
        super().__init__(f"ref {resolution.typed!r} names {listed}; set FULL_REF to the reviewed item "
                         f"and run {command}")


def _repo(core, repo):
    return core._policy_forge_repo(repo, "443")


def forge_repos(core, root):
    """Normalized repositories of every checkout fetch remote, read with one `git remote -v` (insteadOf applied)."""
    rc, listing = core._git(root, "remote", "-v") if root else (1, "")
    urls = {}
    for line in listing.splitlines() if rc == 0 else ():
        name, _, rest = line.partition("\t")
        if rest.endswith(" (fetch)"):
            urls.setdefault(name, rest.removesuffix(" (fetch)"))
    repos = (core._landing_remote_repo(url.strip()) for url in urls.values())
    return tuple(dict.fromkeys(_repo(core, repo) for repo in repos if repo))


def transfers(core, assets):
    """Validated old -> new repository map from base assets, or None when malformed."""
    return parse_transfers(core, core._preference(assets, "review.repo_transfers", {}))


def parse_transfers(core, value):
    if not isinstance(value, dict):
        return None
    mapping = {}
    for old, new in value.items():
        item_old, item_new = (core.ForgeItem.parse(f"{repo}#1") if isinstance(repo, str) else None for repo in (old, new))
        if not item_old or not item_new:
            return None
        old, new = _repo(core, item_old.repo), _repo(core, item_new.repo)
        if old == new or old.partition("/")[0] != new.partition("/")[0] or "/" not in old.partition("/")[2]:
            return None
        mapping[old] = new
    return None if set(mapping) & set(mapping.values()) else mapping


def has_scoped_transfers(core, raw_assets):
    missing = object()
    return any(core._preference(scope, "review.repo_transfers", missing) is not missing
               for scope in core._map(core._map(raw_assets).get("harnesses")).values())


def _explicit(core, text):
    if url := core._legacy_pr_url_key(text):
        return url
    host, sep, rest = text.partition("/")
    item = core.ForgeItem.parse(host.lower() + sep + rest) if sep else None
    return item.policy_key if item else None


def _named(label, repos):
    """Repositories a hostless, flattened, basename or flattened-URL spelling can name."""
    if url := _FLAT_URL.fullmatch(label):
        slug, number, forms = url["slug"], url["n"], ("full",)
    else:
        slug, mark, number = label.rpartition("#")
        if not mark or not re.fullmatch(_NUMBER, number):
            return ()
        forms = ("path", "full", "flat", "base")
    slug = slug.removesuffix(".git")
    found = []
    for repo in repos:
        host, _, path = repo.partition("/")
        names = {"path": path, "full": f"{host}-{path.replace('/', '-')}", "flat": path.replace("/", "-"),
                 "base": path.rsplit("/", 1)[-1]}
        fold = str.casefold if host == "github.com" else str
        if any(fold(slug) == fold(names[form]) for form in forms):
            found.append(f"{repo}#{number}")
    return found


def resolve_ref(core, label, repos, moved=None):
    """Resolve one spelling against verified repositories; ambiguity keeps every candidate."""
    text = label.strip() if isinstance(label, str) else ""
    if not text:
        return Resolution(text, "", None)
    explicit = _explicit(core, text)
    known = (*repos, *(moved or {}))
    found = [f"{explicit[0]}#{explicit[1]}"] if explicit and explicit[0] in known else _named(text, known)
    found = list(dict.fromkeys(re.sub(r"^[^#]+", lambda m: (moved or {}).get(m[0], m[0]), ref) for ref in found))
    if len(found) == 1:
        return Resolution(text, found[0], core.ForgeItem.parse(found[0]))
    return Resolution(text, core._clean_ref(text), None, tuple(sorted(found)) if found else ())


def cap_key(core, label):
    """Fail-closed cap grouping: one key per item number inside the ledger repository."""
    key = core._ledger_ref_key(label)
    if not key:
        return key
    text = label.strip()
    if url := core._legacy_pr_url_key(text):
        return "PR-" + url[1]
    if url := _FLAT_URL.fullmatch(text):
        return "PR-" + url["n"]
    if match := _CAP_NUMBER.fullmatch(text):
        return "PR-" + (match[1].lstrip("0") or "0")
    return key


class Matcher:
    """Keys for ledger rows of one change: exact for evidence, loose (fail-closed) for caps and authorship.

    target is the resolved key for matching and printed commands. label is the spelling written to new rows:
    the typed ref when it names a checkout remote, else its cleaned form, as before #908, so readers that still
    compare stored spellings keep finding rows written for the same input.
    """

    def __init__(self, core, resolution, repos=(), moved=None, *, short=False, issues=()):
        self.core, self.resolution, self.moved = core, resolution, moved or {}
        self.target, self.item = resolution.key, resolution.item
        linked = [item for item in map(core.ForgeItem.parse, issues) if item]
        self.repos = tuple(dict.fromkeys((*repos, *(_repo(core, item.repo) for item in (self.item, *linked) if item))))
        typed = core.ForgeItem.parse(resolution.typed) if resolution.typed else None
        self.label = resolution.typed if typed and _repo(core, typed.repo) in self.repos else core._clean_ref(resolution.typed)
        self._cache = {}
        self.issues = {self._resolve(issue).key for issue in issues} - {self.target}
        same_repo = [item.item_id for item in (self.item, *linked)
                     if short and item and self.item and _repo(core, item.repo) == _repo(core, self.item.repo)]
        self.numbers = {number for number in same_repo if number.isdecimal()}

    def _resolve(self, label):
        if label not in self._cache:
            self._cache[label] = resolve_ref(self.core, label, self.repos, self.moved)
        return self._cache[label]

    def key(self, label):
        if not isinstance(label, str) or not label.strip():
            return None
        resolution = self._resolve(label)
        if resolution.key in self.issues:
            return self.target
        if self.numbers and resolution.item is None:
            short = _SHORT.fullmatch(label.strip())
            if short and (short[1].lstrip("0") or "0") in self.numbers:
                return self.target
        return resolution.key

    def same(self, label):
        return self.key(label) == self.target

    def loose(self, label):
        key = self.key(label)
        return self.target if key is not None and cap_key(self.core, label) == cap_key(self.core, self.target) else key

    def other_owner(self, label):
        """The same host, repository name and number under an unproven owner: an unresolved transfer."""
        if not self.item or not isinstance(label, str) or not self.item.item_id.isdecimal():
            return None
        host, _, path = _repo(self.core, self.item.repo).partition("/")
        owner, _, name = path.rpartition("/")
        text, fold = label.strip(), (str.casefold if host == "github.com" else str)
        found = _explicit(self.core, text)
        if not found:
            flat = re.fullmatch(rf"(?:https?:-)?{re.escape(host)}-(?P<owner>.+)-{re.escape(name)}(?:\.git)?"
                                rf"(?:#(?P<n>{_NUMBER})|-pull-(?P<p>{_NUMBER}))", text, re.I if host == "github.com" else 0)
            found = flat and (f"{host}/{flat['owner']}/{name}", flat["n"] or flat["p"])
        if not found or not owner:
            return None
        repo, number = found
        other_host, _, other_path = repo.partition("/")
        other_owner, _, other_name = other_path.rpartition("/")
        if (number != self.item.item_id or other_host != host or fold(other_name) != fold(name)
                or other_path.count("/") != path.count("/") or fold(other_owner) == fold(owner) or self.same(label)):
            return None
        return f"{repo}#{number}"


def matcher(core, root, ref, assets=None, *, short=False, issues=(), target=None):
    """Resolve ref against this checkout and return its Matcher; raise AmbiguousRef for competing items."""
    repos = forge_repos(core, root)
    moved = (transfers(core, assets) or {}) if assets is not None else {}
    resolution = resolve_ref(core, ref, (*repos, *((_repo(core, target.repo),) if target else ())), moved)
    return Matcher(core, resolution, repos, moved, short=short, issues=issues)


def resolve_input(core, root, ref, assets, command):
    """Matcher for a typed --ref; ambiguity raises with candidates and the exact command for FULL_REF."""
    found = matcher(core, root, ref, assets)
    if len(found.resolution.candidates) > 1:
        for candidate in found.resolution.candidates:
            print(f"candidate: {candidate}")
        raise AmbiguousRef(found.resolution, command)
    return found


def full_ref_command(command):
    """Expand a shell-quoted $FULL_REF placeholder produced by shlex quoting."""
    return command.replace("'$FULL_REF'", '"$FULL_REF"')


def ownership_hold(core, found, others, retry, record):
    """Hold text for evidence under another owner without a verified transfer."""
    old = core.ForgeItem.parse(others[0])
    mapping = json.dumps({_repo(core, old.repo): _repo(core, found.item.repo)})
    return (f"hold landing; unresolved ownership: review evidence for {', '.join(others)} is not proof for "
            f"{found.target}; if the repository moved, add {mapping} to preferences.{TRANSFERS} in base assets.yaml "
            f"and run {retry}; otherwise record a review of {found.target} with {record}")
