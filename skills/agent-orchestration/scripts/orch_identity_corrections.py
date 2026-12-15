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
_INDEX_FORMAT = 2
_TELEMETRY = ("usage", "quota-sample")
_NAME = re.compile(r"[A-Za-z0-9_.~-]+")
_FLAT_URL = re.compile(r"(https?):-", re.I)
_FLAT_ROUTE = re.compile(r"-(pulls?|pull-requests|issues|merge_requests)-([1-9][0-9]*)(?=-|#|$)", re.I)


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
    key = core._refs._decode(core, row)
    return core._refs.uncertain_key(key)


def proven(core, fact):
    key = core._refs._decode(core, {"ref_identity": fact})
    return key if key and key[0] in ("pr", "issue") else None


def _same_repo(core, claim, repo, project):
    """Match the stored name against repository spellings and the literal project, without aliases."""
    fold = str.lower if repo.startswith("github.com/") else str
    if full := core._refs._qualified(claim):
        return fold(full) == fold(repo)
    path = repo.split("/", 1)[1]
    if "/" in claim:
        return fold(claim.removesuffix(".git")) == fold(path)
    names = (repo.replace("/", "-"), path.replace("/", "-"), path.rsplit("/", 1)[-1], project)
    return any(isinstance(name, str) and fold(claim.removesuffix("-")) == fold(name) for name in names)


def _flat_claim(core, value):
    """Recover one route only when flattening left a unique host/owner/repository split."""
    prefix = _FLAT_URL.match(value)
    if not prefix or len(value) >= 64 or core._clean_ref(value) != value:
        return None
    routes = list(_FLAT_ROUTE.finditer(value, prefix.end()))
    if len(routes) != 1:
        return None
    route = routes[0]
    parts = value[prefix.end():route.start()].split("-")
    if len(parts) != 3 or not all(parts):
        return None
    url = f"{prefix[1]}://{'/'.join(parts)}/{route[1]}/{route[2]}"
    repo, kind, item = core._refs._claim(core, url)
    return (kind, repo, item) if repo else None


def compatible(core, row, key, scope=None):
    """Bind only an item that agrees with each project, repository, kind and number the row states.

    `scope` is the checkout's (project, aliases), which the write path and the listing require.
    """
    if not key:
        return False
    kind, repo, item = key
    if scope and core._alias_repo(row.get("repo"), scope[1]) != scope[0]:
        return False
    refs = core._refs
    stored = refs._decode(core, row)
    if stored and stored[0] == "unknown":
        return stored[1:] == key[1:] and kind in ("pr", "issue")
    fact = core._map(row.get("ref_identity"))
    labels = [value for value in (row.get("ref"), fact.get("local_id")) if isinstance(value, str) and value]
    stated = refs._candidate_number(core, row)
    if stated and stated != item:
        return False
    claims = [fact.get("claim")] if fact.get("kind") == "unverified" else []
    kinds = {fact.get("item_kind")}
    for value in labels:
        if _FLAT_URL.match(value):
            if _flat_claim(core, value) != key:
                return False
        elif claim := refs._claim(core, value):
            if "://" in value and claim != (repo, kind, item):
                return False
            claims.append(claim[0])
            kinds.add(claim[1])
    if kinds & {"pr", "issue"} - {kind}:
        return False
    token = re.compile(r"(?<![A-Za-z0-9])" + re.escape(item) + r"(?![A-Za-z0-9])")
    if not stated and any(re.search(r"[0-9]", value) and not token.search(value) for value in labels):
        return False
    return all(isinstance(name, str) and (not name or _same_repo(core, name, repo, row.get("repo"))) for name in claims)


def _resolve(core, corrections, matches):
    """Apply one rule to the whole stream: one prior uncertain row and one proven, agreeing identity."""
    requested, first = {}, {}
    for pos, key, fact in corrections:
        first.setdefault(key, pos)
        requested.setdefault(key, set()).add(proven(core, fact))
    found, hints = {}, set()
    for key, rows in matches.items():
        if key not in requested or not rows:
            continue
        choices = requested[key]
        answer = next(iter(choices)) if len(choices) == 1 else None
        pos, row = rows[0]
        valid = len(rows) == 1 and pos < first[key] and uncertain(core, row) and compatible(core, row, answer)
        found[key] = answer if valid else None
        hints.add(_hint(row))
    return Bindings(found, hints - {None})


def _corrections(entries):
    return [(pos, row["row_digest"], row.get("identity")) for pos, row in entries
            if row.get("event") == EVENT and isinstance(row.get("row_digest"), str)]


def bindings(core, entries):
    """Validate against the entire decision stream before any reader filters it."""
    corrections = _corrections(entries)
    wanted = {key for _, key, _ in corrections}
    matches = {}
    for pos, row in entries if wanted else ():
        if uncertain(core, row) and (key := digest(row)) in wanted:
            matches.setdefault(key, []).append((pos, row))
    return _resolve(core, corrections, matches)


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
    return [[pos, row["row_digest"], row.get("identity")]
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
            and all(isinstance(item, list) and len(item) == 3 and type(item[0]) is int and isinstance(item[1], str)
                    for item in corrections)
            and all(isinstance(rows, list) and all(isinstance(pair, list) and len(pair) == 2 and type(pair[0]) is int
                                                   and isinstance(pair[1], dict) for pair in rows)
                    for rows in matches.values()))


def _view(stack, stream, size):
    return stack.enter_context(mmap.mmap(stream.fileno(), size, access=mmap.ACCESS_READ)) if size else b""


def load_bindings(core, path):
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
            corrections += [((ordinal, pos), key, fact) for pos, key, fact in entry["corrections"]]
            for key, rows in entry["matches"].items():
                matches.setdefault(key, []).extend(((ordinal, pos), row) for pos, row in rows)
    archives_after = {name: entry for name, _, _, entry, _ in segments if name is not None}
    active_after = next((entry for name, _, _, entry, _ in segments if name is None), None)
    if enabled and (archives_after != archives_before or active_after != active_before):
        with suppress(OSError, ValueError, RecursionError):
            data = json.dumps({"version": version, "archives": archives_after, "active": active_after},
                              separators=(",", ":"))
            core._atomic_text(cache_path, data + "\n", mode=0o600)
    return _resolve(core, corrections, matches)


def label(repo, item, kind):
    if not repo.startswith("github.com/"):
        route = "issues" if kind == "issue" else "merge_requests"
        scheme = "http" if repo.partition("/")[0].endswith(":443") else "https"
        return f"{scheme}://{repo}/-/{route}/{item}"
    return f"https://{repo}/issues/{item}" if kind == "issue" else f"{repo}#{item}"


def _scope(core, args, root):
    aliases = core._repo_aliases(core._assets_at(core._opt_str(args, "assets") or core.def_assets()))
    return core._log_repo(None, aliases, root), aliases


def _remote_choices(change, row, item, kind, scope):
    core = change.core
    for repo in sorted(change.remotes):
        if not (repo := core._refs._repository(repo)):
            continue
        shared = core._refs.shared_numbers(repo)
        if not shared and (not isinstance(item, str) or not re.fullmatch("[1-9][0-9]*", item)):
            continue
        kinds = (kind,) if kind else ("pr",) if shared else ("pr", "issue")
        for candidate in kinds:
            if compatible(core, row, (candidate, repo, item), scope):
                yield label(repo, item, candidate)


def retry(change, repo):
    """Suggest only this project's remotes that agree with the claim; keep every other argument."""
    core = change.core
    name, kind, item = change.claim or ("", None, "")
    choices = []
    if isinstance(item, str) and core._refs._ITEM.fullmatch(item):
        project, aliases = _scope(core, change.args, change.root)
        if project and core._alias_repo(repo, aliases) == project:
            row = {"repo": repo, "ref": "#" + item}
            if name:
                row["ref_identity"] = core._refs._unverified(name, item, kind or "unknown")
            choices = list(_remote_choices(change, row, item, kind, (project, aliases)))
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
    return f"candidates: {', '.join(choices) or 'none (set FULL_REF to a verified item)'}; retry: " + " or ".join(commands)


def _printable(value, limit=80):
    text = " ".join(("" if value is None else str(value)).split())
    return "".join(ch if ch.isprintable() else "?" for ch in text)[:limit] or "-"


def shown_ref(core, row):
    """Describe a stored label from validated parts. A flattened URL can still hold credentials."""
    refs = core._refs
    fact = core._map(row.get("ref_identity"))
    value = row.get("ref") if isinstance(row.get("ref"), str) else ""
    if fact.get("external") == "unverified":
        local = fact.get("local_id")
        return local if isinstance(local, str) and refs._SHORT.fullmatch(local) else "local label"
    if fact.get("kind") == "unverified":
        name, item, kind = fact.get("claim"), fact.get("item_id"), fact.get("item_kind")
    elif refs._SHORT.fullmatch(value):
        return value
    else:
        name, kind, item = refs._claim(core, value) or ("", None, "")
    name = name if isinstance(name, str) and (refs._REPO.fullmatch(name) or _NAME.fullmatch(name)) else ""
    item = item if isinstance(item, str) and refs._ITEM.fullmatch(item) else ""
    if not item and (route := _FLAT_ROUTE.search(value)):
        item = route[2]
    shown = f"{name or ('URL label' if _FLAT_URL.match(value) else '?')}#{item or '?'}"
    return shown + " (issue)" if kind == "issue" else shown


def _candidate_lines(core, change, entries, command, requested, key, verified, scope):
    prior = bindings(core, entries)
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
        item = core._refs._candidate_number(core, row)
        kind = core._map(row.get("ref_identity")).get("item_kind")
        if key and not compatible(core, row, key, scope):
            continue
        if key:
            choices = [verified]
        elif "ref_identity" not in row and isinstance(value := row.get("ref"), str) and _FLAT_URL.match(value):
            flat = _flat_claim(core, value)
            choices = list(_remote_choices(change, row, flat[2], flat[0], scope)) if flat else []
        elif item:
            choices = list(_remote_choices(change, row, item, kind if kind in ("pr", "issue") else None, scope))
        else:
            choices = [None]
        fields = [_printable(row.get(field)) for field in ("event", "ts", "run_id")]
        description = " ".join([*fields, "repo=" + _printable(row.get("repo")), "ref=" + _printable(shown_ref(core, row))])
        if not choices:
            yield f"skipped: {description} | no fetch remote of this checkout agrees with the row"
        for choice in choices:
            target = shlex.quote(choice) if choice else '"${FULL_REF:?}"'
            yield f"candidate: {description} | {command} --digest {d} --ref {target}"


def _validate(core, entries, row_digest, key, scope, command):
    matches = [row for _, row in entries if digest(row) == row_digest]
    if len(matches) != 1 or not uncertain(core, matches[0]):
        raise ValueError("select one uncertain row with " + command + " --dry-run")
    row = matches[0]
    if core._alias_repo(row.get("repo"), scope[1]) != scope[0]:
        raise ValueError("the row belongs to another project; run orch.py correct-identity "
                         "--repo-dir <its checkout> --dry-run")
    if not compatible(core, row, key, scope):
        raise ValueError("choose a matching fetch-proven item with " + command + " --dry-run")
    prior = bindings(core, entries)
    if row_digest in prior and prior[row_digest] != key:
        raise ValueError("conflicting correction; inspect the original evidence with " + command + " --dry-run")
    stored = core._refs._decode(core, row)
    return ("already recorded" if row_digest in prior else "valid"), bool(stored and stored[0] == "unknown")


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
        entries = list(core._ledger.backend(path).iter_decisions())
        if not a.digest or not a.ref:
            for line in core._capped(_candidate_lines(core, change, entries, command, a.digest, key, verified, scope)):
                print(line)
            core._action("verify the row and item, then validate a candidate by adding --dry-run")
            return 0
        state, kind_only = _validate(core, entries, a.digest, key, scope, command)
        proposal = f"{command} --digest {a.digest} --ref {shlex.quote(verified)}"
        if not core._ledger_writes().may_write(a):
            next_step = proposal if kind_only else f"{PENDING}; keep {proposal}"
            core._action(f"binding {state}; {next_step}")
            return 0
        if kind_only:
            if state == "valid":
                entry = dict(event=EVENT, repo=scope[0], row_digest=a.digest, identity=change.fact,
                             ts=core.get_now(core._opt_str(a, "now")).isoformat(timespec="seconds"))
                core._append_ledger(path, entry, dedup_keys=("event", "row_digest"))
                if load_bindings(core, path).get(a.digest) != key:
                    raise ValueError("unresolved correction; inspect the bindings with " + command + " --dry-run")
            core._action("binding recorded" if state == "valid" else "binding already recorded")
            return 0
        core._action(f"no correction written: {PENDING}; validate with {proposal} --dry-run")
    except (OSError, UnicodeError):
        core._action("restore ledger access and run " + command + " --dry-run")
    except ValueError as exc:
        core._action(str(exc))
    return 1
