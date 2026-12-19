"""Bind an uncertain ledger row to a fetch-proven change without rewriting it."""

import json
import mmap
import os
import re
import shlex
from collections import Counter
from contextlib import ExitStack, suppress
from hashlib import sha256
from time import time_ns


EVENT = "identity-correction"
PENDING = "recording a repository change is not available yet (#908)"
# Bump when the segment index layout or its row filters change. Matches also follow the installed
# release, whose rules decide which rows are uncertain; a release alone never rescans for corrections.
_INDEX_FORMAT = 3
_TELEMETRY = ("usage", "quota-sample")
_NAME = re.compile(r"[A-Za-z0-9_.~-]+")
_NUMERIC = re.compile(r"[1-9][0-9]*")
_ROUTE_SEG = r"pull-requests|pulls?|issues|merge_requests"
_FLAT_URL = re.compile(r"(https?):-", re.I)
_FLAT_ROUTE_MARK = re.compile(rf"(?=-({_ROUTE_SEG})-(?=[^-]))", re.I)
_FLAT_NUMERIC_TAIL = re.compile(
    r"^([1-9][0-9]*)(?:-(?:files|commits(?:-[a-fA-F0-9]+)?|changes|diffs|checks|overview))?(?:#.*)?$", re.I)
_FLAT_NONNUMERIC_TAIL = re.compile(r"^(0[0-9]*|[A-Za-z][A-Za-z0-9_.:-]*)(?:#.*)?$")
_SCHEMELESS_ROUTE = re.compile(
    rf"^([^/?#]+(?:/[^/?#]+)*?)(?:/-)?/({_ROUTE_SEG})/([^/?#]+)(?:/[^?#]*)?(?:\?[^#]*)?(?:#.*)?$", re.I)
_FLAT_NAV_WORDS = ("files", "commits", "changes", "diffs", "checks", "overview")
_ALL_PATH_ROUTES = re.compile(rf"(?:^|/)({_ROUTE_SEG})/", re.I)
_ANY_URL_ROUTE = re.compile(rf"/({_ROUTE_SEG})/([^/?#]+)", re.I)
_UNVERIFIED_KEYS = frozenset(("version", "kind", "claim", "item_id", "item_kind"))


class RowProjection(dict):
    """Keep storage provenance outside the evidence and out of future writes."""

    def __init__(self, row, digest):
        super().__init__(row)
        self.digest = digest


class Bindings(dict):
    """Validated bindings by row digest. Hints are exact fields of each bound row."""

    def __init__(self, found=(), hints=()):
        super().__init__(found)
        self.hints = frozenset(hints)


def digest(row):
    if isinstance(row, RowProjection):
        return row.digest
    # Split storage adds this physical ordering header and strips it on read.
    if "_ledger_order" in row:
        row = {k: v for k, v in row.items() if k != "_ledger_order"}
    return sha256(json.dumps(row, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _hint(row):
    values = (row.get("event"), row.get("ts"), row.get("ref"))
    return values if all(value is None or isinstance(value, str) for value in values) else None


def corrected(row, key, corrections):
    """Rows with another digest share no hint, so most history needs no digest."""
    hints = getattr(corrections, "hints", None)
    if hints is not None and (hint := _hint(row)) is not None and hint not in hints:
        return key
    return corrections.get(digest(row), key)


def uncertain(core, row):
    if not row.get("ref") or row.get("event") in (EVENT, "gate", *_TELEMETRY):
        return False
    if row.get("component") == core._ledger.SKILL_COMPONENT:
        return False
    return core._refs.uncertain_key(core._refs._decode(core, row))


def proven(core, fact):
    key = core._refs._decode(core, {"ref_identity": fact})
    return key if key and key[0] in ("pr", "issue") and _NUMERIC.fullmatch(key[2]) else None


def _proven_repo(core, row):
    if "ref_identity" not in row:
        return None
    stored = core._refs._decode(core, row)
    return stored if stored and stored[0] == "unknown" else None


def _same_repo(core, claim, repo, project):
    """Match the stored name against repository spellings and the literal project, without aliases."""
    fold = str.lower if repo.startswith("github.com/") else str
    path = repo.split("/", 1)[1]
    if "/" in claim:
        stripped = claim.removesuffix(".git")
        if full := core._refs._qualified(stripped):
            return fold(full) == fold(repo)
        host, _, rest = stripped.partition("/")
        if rest and ("." in host or ":" in host or host.lower() == "localhost"):
            if (full := core._refs._repository(host.lower() + "/" + rest)) and fold(full) == fold(repo):
                return True
        return fold(stripped) == fold(path)
    names = (repo.replace("/", "-"), path.replace("/", "-"), path.rsplit("/", 1)[-1], project)
    return any(isinstance(name, str) and name and fold(claim) == fold(name) for name in names)


def _valid_truncated_rest(rest):
    if not rest:
        return True, True
    if rest.startswith("#"):
        return True, False
    if not rest.startswith("-"):
        return False, False
    nav = rest[1:].lower()
    if nav.startswith("commits-"):
        return bool(re.fullmatch(r"[0-9a-f]*", nav[8:])), False
    return any(word.startswith(nav) for word in _FLAT_NAV_WORDS), False


def _parse_flat_url(core, value):
    """Extract route, item, and unique split (if any) from a cleaned http(s):- label."""
    prefix = _FLAT_URL.match(value)
    truncated = len(value) >= 64
    routes = list(_FLAT_ROUTE_MARK.finditer(value, prefix.end()))
    if len(routes) != 1:
        return dict(before="" if routes else value[prefix.end():], route=None, kind=None, item=None, split_repo=None,
                    truncated=truncated, item_cut=False, mixed=len(routes) > 1, nonnumeric=False, valid_tail=False)
    match = routes[0]
    route = match[1].lower()
    kind = "issue" if route == "issues" else "pr"
    before, tail = value[prefix.end():match.start()], value[match.start() + len(match[1]) + 2:]
    item, valid_tail, nonnumeric, item_cut = None, False, False, False
    if m_num := _FLAT_NUMERIC_TAIL.fullmatch(tail):
        item, valid_tail, item_cut = m_num[1], True, truncated and tail == m_num[1]
    elif truncated and (m_pre := re.match(r"^([1-9][0-9]*)(.*)$", tail)):
        valid_tail, item_cut = _valid_truncated_rest(m_pre[2])
        item = m_pre[1] if valid_tail else None
    elif m_non := _FLAT_NONNUMERIC_TAIL.fullmatch(tail):
        item, nonnumeric = m_non[1], True
    split_repo = None
    if not truncated and valid_tail and core._clean_ref(value) == value:
        parts = before.split("-")
        if len(parts) == 3 and all(parts):
            split_repo = core._refs._claim(core, f"{prefix[1]}://{'/'.join(parts)}/{route}/{item}")[0] or None
    return dict(before=before, route=route, kind=kind, item=item, split_repo=split_repo, truncated=truncated,
                item_cut=item_cut, mixed=False, nonnumeric=nonnumeric, valid_tail=valid_tail)


def _flat_claim(core, value):
    if not _FLAT_URL.match(value):
        return None
    flat = _parse_flat_url(core, value)
    return (flat["kind"], flat["split_repo"], flat["item"]) if flat["split_repo"] and flat["kind"] and flat["item"] else None


def _valid_unverified(fact):
    return (isinstance(fact, dict) and type(fact.get("version")) is int and fact["version"] == 1
            and fact.get("kind") == "unverified" and not set(fact) - _UNVERIFIED_KEYS
            and all(isinstance(fact[k], str) for k in ("claim", "item_id", "item_kind") if k in fact)
            and fact.get("item_kind") in (None, "", "unknown", "pr", "issue"))


def _observe_flat(core, state, value):
    flat = _parse_flat_url(core, value)
    state["flats"].append((value, flat))
    state["explicit_route"] |= bool(flat["route"])
    bad_tail = (bool(flat["route"]) or not flat["truncated"]) and not flat["valid_tail"] and not flat["nonnumeric"]
    state["invalid"] |= flat["mixed"] or bad_tail
    state["nonnumeric"] |= flat["nonnumeric"]
    if flat["kind"]:
        state["kinds"].add(flat["kind"])
    if flat["item"] and not flat["item_cut"]:
        state["items"].add(flat["item"])


def _observe_url(core, state, value):
    claim = core._refs._claim(core, value)
    if claim and claim[0]:
        state["exact_repos"].add(claim[0])
        state["kinds"].add(claim[1])
        state["items"].add(claim[2])
        state["explicit_route"] = True
        return
    matches = list(_ANY_URL_ROUTE.finditer(value))
    if len(matches) == 1:
        state["explicit_route"] = True
        state["kinds"].add("issue" if matches[0][1].lower() == "issues" else "pr")
        state["items"].add(matches[0][2])
    elif "#" in value:
        tail = value.rpartition("#")[2]
        if tail and core._refs._ITEM.fullmatch(tail) and not _NUMERIC.fullmatch(tail):
            state["items"].add(tail)
    state["invalid"] = True


def _observe_label(core, state, value, *, from_local=False):
    value = value.strip()
    if not value:
        return
    refs = core._refs
    if _FLAT_URL.match(value):
        _observe_flat(core, state, value)
    elif "://" in value:
        _observe_url(core, state, value)
    elif short := refs._SHORT.fullmatch(value):
        state["items"].add(short[1])
        if value[:2].lower() == "pr":
            state["kinds"].add("pr")
    elif m := _SCHEMELESS_ROUTE.fullmatch(value):
        path_only = value.partition("#")[0].partition("?")[0]
        state["explicit_route"] = True
        state["invalid"] |= len(_ALL_PATH_ROUTES.findall(path_only)) > 1
        state["repo_claims"].append(m[1].removesuffix("/-"))
        state["kinds"].add("issue" if m[2].lower() == "issues" else "pr")
        state["items"].add(m[3])
    elif _ALL_PATH_ROUTES.search(value.partition("#")[0].partition("?")[0]):
        state["invalid"] = True
    elif "#" in value:
        repo_part, _, item_part = value.rpartition("#")
        if repo_part and refs._ITEM.fullmatch(item_part):
            state["repo_claims"].append(repo_part.removesuffix(".git"))
            state["items"].add(item_part)
        else:
            state["invalid"] = True
    elif from_local:
        state["nonnumeric"] = True
        state["items"].add(value)
    else:
        state["plain_labels"].append(value)


def _conflicting_repos(core, state, project):
    repos = {r.lower() if r.startswith("github.com/") else r for r in state["exact_repos"]}
    if len(repos) > 1:
        return True
    if len(repos) == 1:
        repo = next(iter(state["exact_repos"]))
        fold = str.lower if repo.startswith("github.com/") else str
        if any(c and not _same_repo(core, c, repo, project) for c in state["repo_claims"]):
            return True
        if any(f["split_repo"] and fold(f["split_repo"]) != fold(repo) for _, f in state["flats"]):
            return True
    return False


def _inspect_row(core, row):
    """Extract every stated item, route, and repository claim once for all entry points."""
    raw_fact = row.get("ref_identity")
    fact = core._map(raw_fact)
    stored = core._refs._decode(core, row)
    state = dict(
        proven_repo=_proven_repo(core, row),
        malformed="ref_identity" in row and stored is None and not _valid_unverified(raw_fact),
        exact_repos=set(), repo_claims=[], flats=[], plain_labels=[],
        items=set(), kinds=set(), invalid=False, nonnumeric=False, explicit_route=False,
    )
    if stored and stored[0] == "unknown":
        state["exact_repos"].add(stored[1])
        state["items"].add(stored[2])
    if _valid_unverified(raw_fact):
        if fact.get("item_id"):
            state["items"].add(fact["item_id"])
        if fact.get("item_kind") in ("pr", "issue"):
            state["kinds"].add(fact["item_kind"])
        if claim_val := (fact.get("claim") or "").strip():
            if "://" in claim_val or _FLAT_URL.match(claim_val) or "#" in claim_val or _SCHEMELESS_ROUTE.fullmatch(claim_val):
                _observe_label(core, state, claim_val)
            else:
                state["repo_claims"].append(claim_val)
    seen = set()
    for field, is_local in ((fact.get("local_id"), fact.get("external") == "unverified"), (row.get("ref"), False)):
        if isinstance(field, str) and field:
            key = (field.strip(), is_local)
            if key not in seen:
                seen.add(key)
                _observe_label(core, state, field, from_local=is_local)
    state["nonnumeric"] |= any(not _NUMERIC.fullmatch(item) for item in state["items"])
    state["contradictory"] = len(state["items"]) > 1 or len(state["kinds"]) > 1 or _conflicting_repos(core, state, row.get("repo"))
    return state


def _validate_flat_entry(raw_val, flat, key, fold, has_proven):
    kind, repo, item = key
    if flat["mixed"]:
        return False, "contradictory"
    if flat["nonnumeric"]:
        return False, "nonnumeric"
    if not has_proven:
        ok = bool(flat["split_repo"]) and (flat["kind"], flat["split_repo"], flat["item"]) == key
        return (True, "ok") if ok else (False, "flat")
    expected_flat = repo.replace("/", "-")
    if not flat["route"]:
        if not flat["truncated"]:
            return False, "route"
        body = raw_val[_FLAT_URL.match(raw_val).end():]
        full_prefix = expected_flat + ("--" if fold(body).startswith(fold(expected_flat) + "--") else "")
        return (True, "ok") if fold(full_prefix).startswith(fold(body)) else (False, "repo")
    if flat["kind"] != kind:
        return False, "route"
    if not flat["valid_tail"]:
        return False, "item"
    if flat["truncated"] and flat["item_cut"]:
        if not flat["item"] or not item.startswith(flat["item"]):
            return False, "item"
    elif flat["item"] != item:
        return False, "item"
    prefix_body = flat["before"][:-2] if flat["before"].endswith("--") else flat["before"]
    return (True, "ok") if fold(prefix_body) == fold(expected_flat) else (False, "repo")


def _validate_target(core, row, key, scope=None):
    """One validator for listing, shown_ref, --full, retry, dry-run, write, and _resolve."""
    if not key or not isinstance(key, tuple) or len(key) != 3:
        return False, "target"
    kind, repo, item = key
    if kind not in ("pr", "issue") or not isinstance(repo, str) or core._refs._repository(repo) != repo:
        return False, "target"
    if not isinstance(item, str) or not _NUMERIC.fullmatch(item):
        return False, "nonnumeric"
    if scope and (not scope[0] or core._alias_repo(row.get("repo"), scope[1]) != core._alias_repo(scope[0], scope[1])):
        return False, "project"
    info = _inspect_row(core, row)
    for flag, reason in (("malformed", "malformed"), ("nonnumeric", "nonnumeric"),
                         ("contradictory", "contradictory"), ("invalid", "contradictory")):
        if info[flag]:
            return False, reason
    if info["kinds"] and info["kinds"] != {kind}:
        return False, "route"
    if info["items"] and info["items"] != {item}:
        return False, "item"
    fold = str.lower if repo.startswith("github.com/") else str
    if any(fold(exact) != fold(repo) for exact in info["exact_repos"]):
        return False, "repo"
    for raw_val, flat in info["flats"]:
        ok, reason = _validate_flat_entry(raw_val, flat, key, fold, bool(info["proven_repo"]))
        if not ok:
            return False, reason
    if any(not isinstance(name, str) or (name and not _same_repo(core, name, repo, row.get("repo")))
           for name in info["repo_claims"]):
        return False, "repo"
    if not info["items"]:
        token = re.compile(r"(?<![A-Za-z0-9])" + re.escape(item) + r"(?![A-Za-z0-9])")
        if any(re.search(r"[0-9]", value) and not token.search(value) for value in info["plain_labels"]):
            return False, "item"
    return True, "ok"


def compatible(core, row, key, scope=None):
    """Bind only an item that agrees with each project, repository, kind and number the row states."""
    return _validate_target(core, row, key, scope)[0]


def _resolve(core, corrections, matches, aliases=None):
    """Apply one rule to the whole stream: one prior uncertain row and one proven, agreeing identity."""
    aliases = aliases or {}
    requested, scopes, first = {}, {}, {}
    for pos, key, fact, event_repo in corrections:
        first.setdefault(key, pos)
        requested.setdefault(key, set()).add(proven(core, fact))
        if event_repo is not None:
            scopes.setdefault(key, set()).add(event_repo)
    found, hints = {}, set()
    for key, rows in matches.items():
        if key not in requested or not rows:
            continue
        choices = requested[key]
        answer = next(iter(choices)) if len(choices) == 1 else None
        pos, row = rows[0]
        row_scopes = scopes.get(key)
        scope_ok = (all(bool(s) and compatible(core, row, answer, (s, aliases)) for s in row_scopes)
                    if row_scopes else compatible(core, row, answer))
        valid = len(rows) == 1 and pos < first[key] and uncertain(core, row) and scope_ok
        found[key] = answer if valid else None
        hints.add(_hint(row))
    return Bindings(found, hints - {None})


def _event_repo(row):
    if "repo" not in row:
        return None
    repo = row["repo"]
    return repo if isinstance(repo, str) and repo else ""


def _corrections(entries):
    return [(pos, row["row_digest"], row.get("identity"), _event_repo(row)) for pos, row in entries
            if row.get("event") == EVENT and isinstance(row.get("row_digest"), str)]


def bindings(core, entries, *, aliases=None):
    """Validate against the entire decision stream before any reader filters it."""
    corrections = _corrections(entries)
    wanted = {key for _, key, _, _ in corrections}
    matches = {}
    for pos, row in entries if wanted else ():
        if uncertain(core, row) and (key := digest(row)) in wanted:
            matches.setdefault(key, []).append((pos, row))
    return _resolve(core, corrections, matches, aliases=aliases)


def _rows_matching(view, start, end, needle):
    """Decision rows whose line holds the needle or a JSON escape that could spell it."""
    heads = set()
    for text in (needle, b"\\u"):
        at = view.find(text, start, end)
        while at != -1:
            head = max(start, view.rfind(b"\n", start, at) + 1)
            heads.add(head)
            tail = view.find(b"\n", at, end)
            at = -1 if tail == -1 else view.find(text, tail, end)
    for head in sorted(heads):
        tail = view.find(b"\n", head, end)
        line = view[head:end if tail == -1 else tail]
        offset = head
        for piece in line.split(b"\r"):
            try:
                row = json.loads(piece)
            except (ValueError, RecursionError):
                row = None
            if isinstance(row, dict) and row.get("event") not in _TELEMETRY:
                row.pop("_ledger_order", None)
                yield offset, row
            offset += len(piece) + 1


def _scan_corrections(view, start, end):
    return [[pos, row["row_digest"], row.get("identity"), _event_repo(row)]
            for pos, row in _rows_matching(view, start, end, b'"identity-correction"')
            if row.get("event") == EVENT and isinstance(row.get("row_digest"), str)]


def _scan_matches(core, view, start, end, wanted, found):
    for pos, row in _rows_matching(view, start, end, b'"ref"'):
        if uncertain(core, row) and (key := digest(row)) in wanted and len(found.setdefault(key, [])) < 2:
            found[key].append([pos, row])
    return found


def _segment(view, end, previous=None, start=0):
    """Extend a cached scan from `start`. Rows that corrections name are matched on demand."""
    entry = {"corrections": [], "wanted": [], "matches": {}}
    if start:
        entry = {"corrections": list(previous["corrections"]), "wanted": previous["wanted"],
                 "rules": previous.get("rules"),
                 "matches": {key: list(rows) for key, rows in previous["matches"].items()}}
    entry["corrections"] += _scan_corrections(view, start, end)
    return entry


def _complete(core, view, end, entry, wanted, start, rules):
    if entry["wanted"] != wanted or entry.get("rules") != rules:
        entry.update(wanted=wanted, rules=rules, matches={})
        start = 0
    if wanted and start < end:
        _scan_matches(core, view, start, end, set(wanted), entry["matches"])


def _read_index(path, version):
    try:
        with open(path, encoding="utf-8") as stream:
            cache = json.load(stream)
        if cache["version"] == version and isinstance(cache["archives"], dict):
            return cache
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        pass
    return {}


def _valid(entry):
    if not isinstance(entry, dict) or not isinstance(entry.get("wanted"), list):
        return False
    corrections, matches = entry.get("corrections"), entry.get("matches")
    return (isinstance(corrections, list) and isinstance(matches, dict)
            and all(isinstance(item, list) and len(item) == 4 and type(item[0]) is int
                    and isinstance(item[1], str) and (item[3] is None or isinstance(item[3], str))
                    for item in corrections)
            and all(isinstance(rows, list) and all(isinstance(pair, list) and len(pair) == 2 and type(pair[0]) is int
                                                   and isinstance(pair[1], dict) for pair in rows)
                    for rows in matches.values()))


def _view(stack, stream, size):
    return stack.enter_context(mmap.mmap(stream.fileno(), size, access=mmap.ACCESS_READ)) if size else b""


def load_bindings(core, path, *, aliases=None):
    """Validate corrections against the whole decision stream, reusing each unchanged segment's scan."""
    history = core._sibling_module("orch_selection_history")
    path = os.path.realpath(path)
    cache_path = path + ".identity-cache.json"
    enabled = os.getenv("AO_LEDGER_CACHE") != "0"
    version, rules = _INDEX_FORMAT, core._ledger.installed_skill_version()
    previous = _read_index(cache_path, version) if enabled else {}
    archives_before, active_before = previous.get("archives", {}), previous.get("active")
    segments = []
    with ExitStack() as stack:
        archives, active = stack.enter_context(core._ledger._ledger_snapshot(path, binary=True))
        for name in archives:
            stream = stack.enter_context(open(name, "rb"))
            identity = history._archive_identity(os.fstat(stream.fileno()))
            view = _view(stack, stream, identity[0])
            cached = archives_before.get(name)
            if _valid(cached) and cached.get("identity") == identity:
                entry, start = {**cached}, len(view)
            else:
                entry, start = {"identity": identity, **_segment(view, len(view))}, 0
            segments.append((name, view, len(view), entry, start))
        if active is not None:
            identity = history._active_identity(active)
            view = _view(stack, active, identity[0])
            end = view.rfind(b"\n") + 1 if identity[0] else 0
            now = time_ns()
            valid = _valid(active_before)
            offset = history._resume_offset(active, active_before, identity, now) if valid else None
            offset = offset if offset is not None and offset <= end else None
            verification = {"verified_at_ns": now, "read_at_ns": now, "reads_since_verification": 0}
            if offset is not None:
                verification.update(verified_at_ns=active_before["verified_at_ns"],
                                    reads_since_verification=active_before["reads_since_verification"] + 1)
            entry = _segment(view, end, active_before, offset or 0)
            entry.update(identity=identity, offset=end, anchor=history._anchor(active, end), **verification)
            segments.append((None, view, end, entry, offset or 0))
        wanted = sorted({item[1] for *_, entry, _ in segments for item in entry["corrections"]})
        for _, view, end, entry, start in segments:
            _complete(core, view, end, entry, wanted, start, rules)
        corrections, matches = [], {}
        for ordinal, (_, _, _, entry, _) in enumerate(segments):
            corrections += [((ordinal, pos), key, fact, event_repo) for pos, key, fact, event_repo in entry["corrections"]]
            for key, rows in entry["matches"].items():
                matches.setdefault(key, []).extend(((ordinal, pos), row) for pos, row in rows)
    archives_after = {name: entry for name, _, _, entry, _ in segments if name is not None}
    active_after = next((entry for name, _, _, entry, _ in segments if name is None), None)
    if enabled and (archives_after != archives_before or active_after != active_before):
        with suppress(OSError, ValueError, RecursionError):
            data = json.dumps({"version": version, "archives": archives_after, "active": active_after},
                              separators=(",", ":"))
            core._atomic_text(cache_path, data + "\n", mode=0o600)
    return _resolve(core, corrections, matches, aliases=aliases)


def label(repo, item, kind):
    if not repo.startswith("github.com/"):
        route = "issues" if kind == "issue" else "merge_requests"
        scheme = "http" if repo.partition("/")[0].endswith(":443") else "https"
        return f"{scheme}://{repo}/-/{route}/{item}"
    return f"https://{repo}/issues/{item}" if kind == "issue" else f"{repo}#{item}"


def _scope(core, args, root):
    aliases = core._repo_aliases(core._assets_at(core._opt_str(args, "assets") or core.def_assets()))
    return core._log_repo(None, aliases, root), aliases


def _remote_choices(change, row, info, scope):
    core = change.core
    if info["malformed"] or info["nonnumeric"] or info["contradictory"] or info["invalid"] or len(info["items"]) != 1:
        return
    item = next(iter(info["items"]))
    for repo in sorted(change.remotes):
        if not (repo := core._refs._repository(repo)):
            continue
        shared = core._refs.shared_numbers(repo)
        kinds = tuple(sorted(info["kinds"])) if info["kinds"] else (("pr",) if shared else ("pr", "issue"))
        for candidate in kinds:
            if _validate_target(core, row, (candidate, repo, item), scope)[0]:
                yield label(repo, item, candidate)


def retry(change, repo):
    """Suggest only this project's remotes that agree with the claim; keep every other argument."""
    core = change.core
    row = {"repo": repo, "ref": (change.raw or "").strip()}
    if fact := change.identity(repo):
        row["ref_identity"] = fact
    info = _inspect_row(core, row)
    choices = []
    if not info["nonnumeric"]:
        project, aliases = _scope(core, change.args, change.root)
        if project and core._alias_repo(repo, aliases) == project:
            choices = list(_remote_choices(change, row, info, (project, aliases)))
    flag = "--target" if change.args.cmd == "land-check" and core._opt_str(change.args, "target") else "--ref"
    names = lambda token: token.startswith("--") and len(token) > 2 and flag.startswith(token)  # noqa: E731
    commands = []
    for choice in choices or [None]:
        value = shlex.quote(choice) if choice else '"${FULL_REF:?}"'
        tokens, replace = [], False
        for arg in getattr(change.args, "_identity_argv", ()):
            option, equals, _ = arg.partition("=")
            if replace:
                tokens.append(value)
            elif equals and names(option):
                tokens.append(option + "=" + value)
            else:
                tokens.append(shlex.quote(arg))
            replace = not replace and not equals and names(arg)
        commands.append("orch.py " + " ".join(tokens))
    empty_note = ("none (unsupported nonnumeric item ID; set FULL_REF to a verified item)"
                  if info["nonnumeric"] else "none (set FULL_REF to a verified item)")
    return f"candidates: {', '.join(choices) or empty_note}; retry: " + " or ".join(commands)


def _printable(value, limit=80):
    text = " ".join(("" if value is None else str(value)).split())
    return "".join(ch if ch.isprintable() else "?" for ch in text)[:limit] or "-"


def shown_ref(core, row):
    """Describe a stored label from validated parts. A flattened URL can still hold credentials."""
    refs = core._refs
    fact = core._map(row.get("ref_identity"))
    value = row.get("ref") if isinstance(row.get("ref"), str) else ""
    info = _inspect_row(core, row)
    if (fact.get("external") == "unverified" and not info["contradictory"] and not info["invalid"]
            and not any(flat["mixed"] for _, flat in info["flats"]) and not (info["kinds"] - {"pr"})):
        local = fact.get("local_id")
        return local if isinstance(local, str) and refs._SHORT.fullmatch(local) else "local label"
    if "ref_identity" not in row and refs._SHORT.fullmatch(value.strip()):
        return value.strip()
    name = (next(iter(info["exact_repos"])) if len(info["exact_repos"]) == 1 else
            next((c for c in info["repo_claims"] if isinstance(c, str) and (refs._REPO.fullmatch(c) or _NAME.fullmatch(c))), ""))
    item = (next(iter(info["items"])) if len(info["items"]) == 1 else
            info["flats"][0][1]["item"] if len(info["flats"]) == 1 else "")
    item = item if isinstance(item, str) and refs._ITEM.fullmatch(item) else ""
    shown = f"{name or ('URL label' if info['flats'] or '://' in value else '?')}#{item or '?'}"
    if info["contradictory"] or any(flat["mixed"] for _, flat in info["flats"]):
        return shown + " (conflicting route)"
    if info["kinds"] == {"issue"}:
        return shown + " (issue)"
    if info["kinds"] == {"pr"} and info["explicit_route"]:
        return shown + " (pr)"
    return shown


def _candidate_lines(core, change, entries, command, requested, key, verified, scope):
    prior = bindings(core, entries, aliases=scope[1])
    rows = [(digest(row), row) for _, row in entries if uncertain(core, row)]
    counts = Counter(d for d, _ in rows)
    for d, row in rows:
        if requested and d != requested:
            continue
        if core._alias_repo(row.get("repo"), scope[1]) != scope[0]:
            if requested:
                yield f"{d}: row of project {_printable(row.get('repo'))}; rerun from its checkout with --dry-run"
            continue
        if d in prior or counts[d] > 1:
            if requested or not prior.get(d):
                yield f"{d}: {'already bound' if prior.get(d) else 'unresolved duplicate or conflict'}"
            continue
        info = _inspect_row(core, row)
        if key and not _validate_target(core, row, key, scope)[0]:
            continue
        fields = [_printable(row.get(field)) for field in ("event", "ts", "run_id")]
        description = " ".join([*fields, "repo=" + _printable(row.get("repo")), "ref=" + _printable(shown_ref(core, row))])
        if key:
            choices = [verified]
        elif info["nonnumeric"]:
            yield f"skipped: {description} | unsupported nonnumeric item ID"
            continue
        elif info["malformed"] or info["contradictory"] or info["invalid"]:
            yield f"skipped: {description} | contradictory or ambiguous row identity"
            continue
        elif info["items"]:
            choices = list(_remote_choices(change, row, info, scope))
        else:
            choices = [] if info["flats"] else [None]
        if not choices:
            yield f"skipped: {description} | no fetch remote of this checkout agrees with the row"
        for choice in choices:
            target = shlex.quote(choice) if choice else '"${FULL_REF:?}"'
            yield f"candidate: {description} | {command} --digest {d} --ref {target}"


def _missing_fact(core, row):
    info = _inspect_row(core, row)
    if not info["items"]:
        return "missing original repository and item proof"
    if "ref_identity" in row and core._map(row.get("ref_identity")).get("claim"):
        return "missing original repository fetch proof"
    return "missing original repository proof"


def _target_nonnumeric(core, change):
    if not change or not change.raw:
        return False
    probe = {"repo": "", "ref": change.raw.strip()}
    if change.fact:
        probe["ref_identity"] = change.fact
    return _inspect_row(core, probe)["nonnumeric"]


def _validate(core, entries, row_digest, key, scope, command, *, change=None):
    matches = [row for _, row in entries if digest(row) == row_digest]
    if len(matches) != 1 or not uncertain(core, matches[0]):
        raise ValueError("select one uncertain row with " + command + " --dry-run")
    row = matches[0]
    if core._alias_repo(row.get("repo"), scope[1]) != scope[0]:
        raise ValueError("the row belongs to another project; run orch.py correct-identity "
                         "--repo-dir <its checkout> --dry-run")
    info = _inspect_row(core, row)
    if info["nonnumeric"] or _target_nonnumeric(core, change):
        raise ValueError("unsupported nonnumeric item ID; inspect with " + command + " --dry-run")
    if not _validate_target(core, row, key, scope)[0]:
        raise ValueError("choose a matching fetch-proven item with " + command + " --dry-run")
    prior = bindings(core, entries, aliases=scope[1])
    if row_digest in prior and prior[row_digest] != key:
        raise ValueError("conflicting correction; inspect the original evidence with " + command + " --dry-run")
    return ("already recorded" if row_digest in prior else "valid"), bool(info["proven_repo"]), row


def _commit_correction(core, path, a, change, key, scope, command):
    store = core._ledger.backend(path)
    stamp = core.get_now(core._opt_str(a, "now")).isoformat(timespec="seconds")

    def prepare():
        entries = list(store.iter_decisions())
        state, kind_only, row = _validate(core, entries, a.digest, key, scope, command, change=change)
        if not kind_only:
            return [], ("parked", row)
        if state == "already recorded":
            return [], ("already recorded", row)
        return [dict(event=EVENT, repo=scope[0], row_digest=a.digest, identity=change.fact, ts=stamp)], ("recorded", row)

    return store.commit(False, prepare, scan=True, decisions_only=True, invalidates=None)


def correct(core, a):
    """Append only missing kinds for a proven repository and item. Other bindings remain proposals."""
    core._begin(a)
    change = core._refs.current_change()
    path = a.ledger or core.def_ledger(a.assets or core.def_assets())
    command = core._orch_command(a, "correct-identity", preserve=("repo_dir", "assets", "ledger"))
    key = proven(core, change.fact)
    verified = label(key[1], key[2], key[0]) if key else None
    scope = _scope(core, a, change.root)
    if not scope[0]:
        core._action("set Repo-name in the checkout policy, then run " + command + " --dry-run")
        return 1
    try:
        bulk, expect = bool(getattr(a, "bulk", False)), getattr(a, "expect", None)
        if a.digest and (bulk or expect is not None):
            raise ValueError("omit --digest when using --bulk or --expect; inspect with " + command + " --dry-run")
        if expect is not None and not bulk:
            raise ValueError("pass --bulk with --expect; inspect with " + command + " --dry-run")
        if bulk:
            return core._sibling_module("orch_identity_corrections_bulk").run_bulk(
                core, core._sibling_module("orch_identity_corrections"), a, change, path, command, scope
            )
        entries = list(core._ledger.backend(path).iter_decisions())
        if not a.digest or not a.ref:
            if a.ref and not key:
                msg = ("unsupported nonnumeric item ID; inspect with " if _target_nonnumeric(core, change)
                       else "choose a matching fetch-proven item with ")
                raise ValueError(msg + command + " --dry-run")
            for line in core._capped(_candidate_lines(core, change, entries, command, a.digest, key, verified, scope)):
                print(line)
            core._action("verify the row and item, then validate a candidate by adding --dry-run")
            return 0
        state, kind_only, row = _validate(core, entries, a.digest, key, scope, command, change=change)
        proposal = f"{command} --digest {a.digest} --ref {shlex.quote(verified)}"
        if not core._ledger_writes().may_write(a):
            next_step = proposal if kind_only else f"{PENDING}; keep {proposal}"
            core._action(f"binding {state}; {next_step}")
            return 0
        if kind_only:
            outcome, row = _commit_correction(core, path, a, change, key, scope, command)
            if outcome != "parked":
                if load_bindings(core, path, aliases=scope[1]).get(a.digest) != key:
                    raise ValueError("unresolved correction; inspect the bindings with " + command + " --dry-run")
                core._action("binding recorded" if outcome == "recorded" else "binding already recorded")
                return 0
        core._action(f"no correction written ({_missing_fact(core, row)}); {PENDING}; validate with {proposal} --dry-run")
    except (OSError, UnicodeError):
        core._action("restore ledger access and run " + command + " --dry-run")
    except ValueError as exc:
        core._action(str(exc))
    return 1
