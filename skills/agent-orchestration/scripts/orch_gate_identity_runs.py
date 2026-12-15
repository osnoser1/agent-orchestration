"""Opaque turn identities. Decoding is only for validation and historical aliases."""

from itertools import chain
import re
from typing import NamedTuple


PLAIN = re.compile(r"[A-Za-z0-9._:/-]+")
_ESCAPE = re.compile(r"%([0-9a-fA-F]{2})")


class Run(NamedTuple):
    raw: str

    @property
    def key(self):
        """Preserve harness spelling, including escape case."""
        return self.raw


def _decoded(value):
    for _ in range(4):
        if "%" not in value:
            break
        value = _ESCAPE.sub(lambda m: chr(int(m[1], 16)), value)
    return value


EXPECTED = f"a turn ID of 1–200 characters matching {PLAIN.pattern} after up to four percent decodes (%XX)"


def parse(value):
    if not isinstance(value, str):
        reason = "expected a string"
    elif len(value) > 200:
        reason = "over 200 characters"
    elif not PLAIN.fullmatch(_decoded(value)):
        reason = "invalid character or escape"
    else:
        return Run(value)
    shown = repr(value[:80]) if isinstance(value, str) else type(value).__name__
    raise ValueError(f"invalid run ID {shown}: {reason}; expected {EXPECTED}")


def key(value):
    if not isinstance(value, str) or not 0 < len(value) <= 200:
        return None
    return Run(value).key if PLAIN.fullmatch(_decoded(value)) else None


def same(left, right):
    return (identity := key(left)) is not None and identity == key(right)


def observed_hint(hint, observed, entries):
    """Accept the decoded workaround only with one exact observed spelling."""
    if not key(observed) or not key(hint) or _decoded(observed) != hint:
        return False
    for _, row in entries:
        value = key(row.get("worker_run", row.get("run_id")))
        if value and value != observed and _decoded(value) == hint and (row.get("exact_run") or "%" in value):
            return False
    return True


def replays(row, field, observed, entries):
    """Match a bound turn, or a binding stored before exact spellings by its unique observed spelling.

    `entries` is read only for a legacy binding. The stored row stays as it is.
    """
    return same(row.get(field), observed) or (not row.get("exact_run") and observed_hint(row.get(field), observed, entries))


def legacy_keys(rows):
    """Resolve a historical decoded spelling only with one encoded candidate.

    Never equate two encoded spellings, or fold a known exact plain ID. The
    caller supplies a single history scope. No stored row is changed.
    """
    candidates = {}
    exact = set()
    for row in rows:
        value = key(row.get("worker_run", row.get("run_id")))
        if not value:
            continue
        if row.get("exact_run"):
            exact.add(value)
        if "%" in value:
            candidates.setdefault(_decoded(value), set()).add(value)
    return {alias: next(iter(values)) for alias, values in candidates.items()
            if len(values) == 1 and alias not in exact}


def historical(rows, *, evidence=None, candidate=None):
    """Project legacy run references onto exact keys in a read-only view."""
    incoming = ({"run_id": candidate, "exact_run": True},) if candidate else ()
    aliases = legacy_keys(chain((row for _, row in rows), incoming))
    if aliases and evidence:
        latest = {key(row.get("run_id")): row for _, row in rows if row.get("event") == "review-round"}
        aliases = {old: new for old, new in aliases.items()
                   if old not in latest or new not in latest or evidence(latest[old]) == evidence(latest[new])}
    if not aliases:
        return rows
    result = []
    for pos, row in rows:
        if not row.get("exact_run"):
            field = "worker_run" if "worker_run" in row else "run_id"
            value = key(row.get(field))
            changes = {field: aliases[value]} if value in aliases else {}
            if isinstance(row.get("resolves"), list):
                changes["resolves"] = [aliases.get(r, r) if isinstance(r, str) else r for r in row["resolves"]]
            if changes:
                row = {**row, **changes}
        result.append((pos, row))
    return result


class ReviewAttempt(NamedTuple):
    cycle: str
    base: str
    head: str
    selection: str | None
    run: str


def claim(decision, selection, run, base, head, stamp):
    """Return the first binding, or None for an exact replay."""
    pinned = decision["base"], decision["head"]
    cycle = decision.get("cycle") or decision.get("ts")
    if not cycle:
        raise ValueError("restore the timestamp of the original review-cap decision and rerun dispatch-check")
    requested = ReviewAttempt(cycle, base or pinned[0], head or pinned[1], selection, parse(run).key)
    if requested[1:3] != pinned:
        raise ValueError(f"rerun dispatch-check --final-review with --base {pinned[0]} --head {pinned[1]}")
    if decision.get("worker_run"):
        bound = ReviewAttempt(cycle, *pinned, decision.get("selection", selection), key(decision["worker_run"]))
        if requested != bound:
            pick = f"--selection={bound.selection}" if bound.selection else "omit --selection"
            raise ValueError(f"rerun dispatch-check --final-review with {pick} and --worker-run={bound.run}")
        return None
    return {**{k: v for k, v in decision.items() if k != "idempotency_key"},
            "cycle": cycle, "selection": selection, "worker_run": run, "exact_run": True, "ts": stamp}
