"""Add structured friction evidence at a command's decision point."""

import re
from datetime import timezone

_TOKEN = r"[a-z0-9][a-z0-9._/-]{0,159}"
_SIGNATURE = re.compile(rf"{_TOKEN}:{_TOKEN}:{_TOKEN}")


def valid_signature(value):
    return isinstance(value, str) and _SIGNATURE.fullmatch(value) is not None


def oldest_in_window(core, assets, now, entries, default_window):
    window = core._preference(assets, "backlog.blocking_window_days")
    if not isinstance(window, (int, float)) or isinstance(window, bool) or not 0 < window < float("inf"):
        window = default_window
    stamps = [stamp for _, row in entries if row.get("event") == "friction" and valid_signature(row.get("signature"))
              and not row.get("unlinked") and not row.get("issue") and (stamp := core._ts(row))
              and 0 <= (now - stamp).total_seconds() <= window * 86400]
    return min(stamps).astimezone(timezone.utc).date().isoformat() if stamps else None


def index_cached_signatures(backlog, entry, identity):
    if entry.get("state") == "closed" and entry.get("signature_unverified"):
        return
    signatures = entry.get("signatures")
    if not isinstance(signatures, list):
        return
    for signature in signatures:
        if not valid_signature(signature):
            continue
        if entry.get("state") == "open":
            backlog.signatures.setdefault(signature, identity)
        elif (closed := backlog.core._ts({"ts": entry.get("closed_at")}, require_offset=True)) and closed <= backlog.now:
            previous = backlog.closed_signatures.get(signature)
            if not previous or (closed, identity) > previous:
                backlog.closed_signatures[signature] = closed, identity


def closed_reference(closed, stamp):
    if not closed:
        return ""
    if stamp <= closed[0]:
        return None
    repo, number = closed[1]
    return f"https://github.com/{repo}/issues/{number}"


def _token(value):
    text = re.sub(r"[^a-z0-9._/-]+", "-", (value or "").strip().casefold())
    return text.strip("-./_")[:160] or "unknown"


def signal(core, source, parts, stamp, *, repo=None, ref=None, run_id=None):
    signature = ":".join(map(_token, parts))
    row = {"event": "friction", "signature": signature, "source": source, "ts": stamp,
           "repo": repo or "unknown", "ref": core._ledger_ref_key(ref) or source,
           "category": "unknown", "severity": "P3", "component": core._ledger.SKILL_COMPONENT,
           "note": signature}
    if run_id:
        row["run_id"] = run_id
    return row


def append_signal(core, path, row):
    try:
        core._append_ledger(path, row)
    except (OSError, UnicodeError):
        print(f"note: could not record friction signal; restore write access to {path!r}")


def gate_kind(gate, reason):
    if gate == "review-round":
        return {"redesign": "stop-and-redesign", "dirty-range": "rejection"}.get(reason)
    if gate == "land-check" or gate.startswith("land-check-"):
        if reason not in ("review-required", "review-findings", "review-followup-ready", "review-followup-reset",
                          "checks-pending", "stale-base", "target-tip-unknown", "current-head-required"):
            return "hold"


def distinct_occurrences(core, dated, repository, dedup_hours):
    latest, occurrences = {}, {}
    gate_kinds = {"hold", "rejection", "stop-and-redesign"}
    buckets = {}
    for line, row, stamp in sorted(dated, key=lambda entry: (entry[2], entry[0])):
        signature = row.get("signature")
        if row["event"] != "friction" or not valid_signature(signature) or row.get("unlinked"):
            continue
        kind, source, reason = signature.split(":")
        if kind in gate_kinds and gate_kind(source, reason) != kind:
            occurrences[line] = None
            continue
        ref = core._ledger_ref_key(row.get("ref"))
        run, issue = row.get("run_id"), row.get("issue")
        if ref and ref != row.get("source"):
            identity = "ref", ref.casefold()
        elif isinstance(run, str) and run:
            identity = "run", run
        elif isinstance(issue, str) and issue:
            identity = "issue", issue
        else:
            occurrences[line] = None
            continue
        base = signature, repository(row.get("repo")), identity
        bucket, start = buckets.get(base, (0, stamp))
        if (stamp - start).total_seconds() >= dedup_hours * 3600:
            bucket, start = bucket + 1, stamp
        buckets[base] = bucket, start
        key = base, bucket
        occurrences[line] = key
        latest[key] = max(latest.get(key, (stamp, line)), (stamp, line))
    if not occurrences:
        return dated
    return [(line, row, stamp) for line, row, stamp in dated
            if line not in occurrences or latest.get(occurrences[line]) == (stamp, line)]


def filing_proposal(core, proposal, available):
    signature, closed_ref = proposal
    marker = f" with <!-- orch:friction-signature {signature} -->"
    if closed_ref:
        prefix = f"reopen {closed_ref} or file a follow-up for "
        if core._FULL:
            return prefix + signature + marker
        if (label_space := available - len(prefix + marker)) > 1:
            return prefix + core._shown(signature, label_space) + marker
        hint = "rerun board --full for the follow-up proposal"
        return hint if len(hint) <= available else ""
    prefix = "file an issue for "
    if core._FULL:
        return prefix + signature + marker
    label_space = available - len(prefix + marker)
    if label_space > 1:
        return prefix + core._shown(signature, label_space) + marker
    hint = "rerun board --full for the filing proposal"
    return hint if len(hint) <= available else ""
