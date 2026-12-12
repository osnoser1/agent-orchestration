"""Add structured friction evidence at a command's decision point."""

import re

_TOKEN = r"[a-z0-9][a-z0-9._/-]{0,159}"
_SIGNATURE = re.compile(rf"{_TOKEN}:{_TOKEN}:{_TOKEN}")


def valid_signature(value):
    return isinstance(value, str) and _SIGNATURE.fullmatch(value) is not None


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
