"""Bind an uncertain ledger row to a fetch-proven change without rewriting it."""

import json
import shlex
from collections import Counter
from hashlib import sha256


EVENT = "identity-correction"


class RowProjection(dict):
    """Keep storage provenance outside the evidence and out of future writes."""

    def __init__(self, row, digest):
        super().__init__(row)
        self.digest = digest


def digest(row):
    if isinstance(row, RowProjection):
        return row.digest
    # Split storage adds this physical ordering header and strips it on read.
    if "_ledger_order" in row:
        row = {k: v for k, v in row.items() if k != "_ledger_order"}
    return sha256(json.dumps(row, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def uncertain(core, row):
    if not row.get("ref") or row.get("event") in (EVENT, "gate", "usage", "quota-sample"):
        return False
    if row.get("component") == core._ledger.SKILL_COMPONENT:
        return False
    key = core._refs._decode(core, row)
    return not key or key[0] == "claim"


def proven(core, fact):
    key = core._refs._decode(core, {"ref_identity": fact})
    return key if key and key[0] in ("pr", "issue") else None


def compatible(core, row, key):
    if not key:
        return False
    item = core._refs._candidate_number(core, row)
    fact = core._map(row.get("ref_identity"))
    kind = fact.get("item_kind")
    return (not item or key[2] == item) and (kind not in ("pr", "issue") or key[0] == kind)


def bindings(core, entries):
    """Validate against the entire decision stream before any reader filters it."""
    requested = {}
    first = {}
    for pos, row in entries:
        if row.get("event") == EVENT and isinstance(key := row.get("row_digest"), str):
            first.setdefault(key, pos)
            requested.setdefault(key, set()).add(proven(core, row.get("identity")))
    if not requested:
        return {}
    found = {}
    for pos, row in entries:
        if not row.get("ref") or (key := digest(row)) not in requested:
            continue
        choices = requested[key]
        answer = next(iter(choices)) if len(choices) == 1 else None
        valid = key not in found and pos < first[key] and uncertain(core, row) and compatible(core, row, answer)
        found[key] = answer if valid else None
    return found


def load_bindings(core, path):
    store = core._ledger.backend(path)
    if not any(row.get("event") == EVENT for row in store.event_candidates(EVENT)):
        return {}
    return bindings(core, list(store.iter_decisions()))


def label(repo, item, kind):
    return f"https://{repo}/issues/{item}" if kind == "issue" else f"{repo}#{item}"


def candidate_refs(change, item, kind):
    if not isinstance(item, str) or not change.core._refs._ITEM.fullmatch(item):
        return []
    return [label(repo, item, kind) for repo in sorted(change.remotes) if change.core._refs._repository(repo)]


def retry(change):
    """Preserve repeated flags, quoting, relative paths and the original harness."""
    item = change.claim[2] if change.claim else ""
    choices = candidate_refs(change, item, change.claim[1] if change.claim else None)
    args = list(getattr(change.args, "_identity_argv", ()))
    flag = "--target" if change.args.cmd == "land-check" and change.core._opt_str(change.args, "target") else "--ref"
    commands = []
    for choice in choices or [None]:
        tokens = []
        replace = False
        for arg in args:
            if replace or arg.startswith(flag + "="):
                tokens.append((flag + "=" if not replace else "") + (shlex.quote(choice) if choice else '"${FULL_REF:?}"'))
                replace = False
            else:
                tokens.append(shlex.quote(arg))
                replace = arg == flag
        commands.append("orch.py " + " ".join(tokens))
    return f"candidates: {', '.join(choices) or 'none (set FULL_REF to a verified item)'}; retry: " + " or ".join(commands)


def _candidate_lines(core, change, store, command, requested, key, verified):
    entries = list(store.iter_decisions())
    prior = bindings(core, entries)
    rows = [(digest(row), row) for _, row in entries if uncertain(core, row)]
    counts = Counter(d for d, _ in rows)
    for d, row in rows:
        if (requested and d != requested) or (key and not compatible(core, row, key)):
            continue
        if d in prior or counts[d] > 1:
            if requested or not prior.get(d):
                state = "already bound" if prior.get(d) else "unresolved duplicate or conflict"
                yield f"{d}: {state}"
            continue
        item = core._refs._candidate_number(core, row)
        kind = core._map(row.get("ref_identity")).get("item_kind")
        choices = [verified] if key else candidate_refs(change, item, kind)
        description = " ".join(str(row.get(field) or "-") for field in ("event", "ts", "run_id"))
        description = core._shown(" ".join(description.split()))
        for choice in choices or [None]:
            target = shlex.quote(choice) if choice else '"${FULL_REF:?}"'
            yield f"candidate: {description} | {command} --digest {d} --ref {target}"


def correct(core, a):
    core._begin(a)
    change = core._refs.current_change()
    path = a.ledger or core.def_ledger(a.assets or core.def_assets())
    store = core._ledger.backend(path)
    command = core._orch_command(a, "correct-identity", preserve=("repo_dir", "assets", "ledger"))
    fact = change.fact
    key = proven(core, fact)
    verified = label(key[1], key[2], key[0]) if key else None

    def prepare():
        entries = list(store.iter_decisions())
        matches = [row for _, row in entries if digest(row) == a.digest]
        if len(matches) != 1 or not uncertain(core, matches[0]):
            raise ValueError("select one uncertain row with " + command + " --dry-run")
        row = matches[0]
        if not compatible(core, row, key):
            raise ValueError("choose a matching fetch-proven item with " + command + " --dry-run")
        prior = bindings(core, entries)
        if a.digest in prior:
            if prior[a.digest] != key:
                raise ValueError("conflicting correction; inspect the original evidence with " + command + " --dry-run")
            return [], "already recorded"
        return [dict(event=EVENT, row_digest=a.digest, identity=fact,
                     ts=core.get_now(a.now).isoformat(timespec="seconds"))], "recorded"

    try:
        if not a.digest or not a.ref:
            lines = _candidate_lines(core, change, store, command, a.digest, key, verified)
            for line in core._capped(lines):
                print(line)
            core._action("verify the row and item before running a candidate command")
            return 0
        if not core._sibling_module("orch_ledger_writes").may_write(a):
            prepare()
            core._action(f"run {command} --digest {a.digest} --ref {shlex.quote(verified)}")
            return 0
        result = store.commit(False, prepare, decisions_only=True)
        core._action("identity correction " + result)
        return 0
    except (OSError, UnicodeError):
        core._action("restore ledger access and run " + command + " --dry-run")
    except ValueError as exc:
        core._action(str(exc))
    return 1
