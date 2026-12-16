"""Ledger identities, redaction, quota readings, and preferences."""

import glob
import json
import os
import re
from datetime import datetime, timezone
from decimal import Decimal
from stat import S_ISREG
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

NOTE_MAX = 160


_PROMPTISH = re.compile(r"(?i)\b(?:system |user |assistant )?prompt\s*[:=].*$|\b(?:system|user|assistant)\s*:\s.*$")


_SECRET_KV = re.compile(r"""(?ix)\b([\w.-]*(?:pass(?:word|wd)?|pwd|secret|token|api[_-]?key|credential|auth|cookie|session)[\w.-]*)["']?\s*[:=]\s*(?:(?:bearer|token|basic)\s+)?(?:"(?:\\.|[^"\\])*"?|'(?:\\.|[^'\\])*'?|\S+)""")


_SECRET_PREFIX = re.compile(r"\b(?:gh[pousr]_|github_pat_|sk-|xox[abpr]-|AKIA)[A-Za-z0-9_-]{8,}")


_SECRETISH = re.compile(_SECRET_PREFIX.pattern + r"|\b[A-Za-z0-9+/_=-]{40,}")


_URL_PASSWORD = re.compile(r"(://[^/\s:@]+:)[^@\s/]+@")


_PATHISH = re.compile(r"(?<![\w.-])(?:[A-Za-z]:[\\/]|\\\\|~[\\/]|\.\.?[\\/]|/)[^\s,;'\"()<>]*|[^\s,;'\"()<>]*\\[^\s,;'\"()<>]*")


def _clean_ref(ref):
    """Return the historical key for ledger joins, including stored canonical forge refs."""
    label = ref.strip()
    if re.match(r"(?:[/~\\]|\.\.?/|[A-Za-z]:)", label):  # a filesystem path: keep only its last segment
        label = os.path.basename(label.rstrip("/\\"))
    return re.sub(r"[^A-Za-z0-9._#:-]+", "-", label).strip("-")[:64] or "item"


def _ledger_ref_key(ref):
    return _clean_ref(ref) if isinstance(ref, str) and ref.strip() else None


def ledger_preference_fields(core, assets):
    return (
        *core._sibling_module("orch_projection").fields(core, assets),
        ("ledger.repo_aliases", core._preference(assets, "ledger.repo_aliases"), core._repo_alias_map, "map of old names to canonical repo names"),
        ("ledger.daily_min_ratio", core._preference(assets, "ledger.daily_min_ratio"), core._RATIO, "number in [0, 1]"),
        ("ledger.daily_min_baseline_rows", core._preference(assets, "ledger.daily_min_baseline_rows"), core._POSITIVE_INT, "positive integer"),
        ("ledger.daily_timezone", core._preference(assets, "ledger.daily_timezone"), core._timezone_valid, "local or an IANA time zone"),
        ("ledger.friction_default_category", core._preference(assets, "ledger.friction_default_category"), core._FRICTION_CATEGORY, "friction category"),
        ("ledger.friction_default_severity", core._preference(assets, "ledger.friction_default_severity"), core._FRICTION_SEVERITY, "P0 through P3"),
        ("ledger.usage_enabled", core._preference(assets, "ledger.usage_enabled"), core._BOOL, "boolean"),
        ("ledger.usage_source_bytes", core._preference(assets, "ledger.usage_source_bytes"), core._POSITIVE_INT, "positive integer"),
        ("ledger.retention_enabled", core._preference(assets, "ledger.retention_enabled"), core._BOOL, "boolean"),
        ("ledger.retention_days", core._preference(assets, "ledger.retention_days"), core._POSITIVE_INT, "positive integer"),
        ("ledger.layout", core._preference(assets, "ledger.layout"), lambda value: value in ("single", "split"), "single or split"),
        ("ledger.rotate_bytes", core._preference(assets, "ledger.rotate_bytes"), core._NONNEGATIVE_INT, "non-negative integer"),
        ("ledger.usage_rotate_bytes", core._preference(assets, "ledger.usage_rotate_bytes"), core._NONNEGATIVE_INT, "non-negative integer"),
        ("ledger.optimistic_attempts", core._preference(assets, "ledger.optimistic_attempts"), core._POSITIVE_INT, "positive integer"),
        ("ledger.quota_sample_min_minutes", core._preference(assets, "ledger.quota_sample_min_minutes"), core._NONNEGATIVE_INT, "non-negative integer"),
        ("ledger.usage_max_rows", core._preference(assets, "ledger.usage_max_rows"), core._POSITIVE_INT, "positive integer"),
        ("ledger.usage_live_seconds", core._preference(assets, "ledger.usage_live_seconds"), core._NONNEGATIVE_INT, "non-negative integer"),
        ("ledger.session_export_skip_ratio", core._preference(assets, "ledger.session_export_skip_ratio"), core._RATIO, "number in [0, 1]"),
        ("ledger.context_unknown_window_ratio", core._preference(assets, "ledger.context_unknown_window_ratio"), core._RATIO, "number in [0, 1]"),
    )


_QUOTA_SAMPLE_TAIL_BYTES = 256 * 1024


def _quota_scope(row):
    return row.get("provider"), row.get("group"), row.get("window"), row.get("informational") is True


def _tail_rows(path, limit=_QUOTA_SAMPLE_TAIL_BYTES):
    try:
        with open(path, "rb") as fh:
            size = fh.seek(0, os.SEEK_END)
            offset = max(0, size - limit - 1)
            fh.seek(offset)
            tail = fh.read(size - offset)
    except FileNotFoundError:
        return
    if offset:
        # Include the byte before the limit to recognise a row that begins at the boundary.
        tail = tail.partition(b"\n")[2]
    for line in reversed(tail.split(b"\n")):
        try:
            row = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if isinstance(row, dict):
            yield row


def _latest_quota_samples(core, path, scopes):
    latest = {}
    for row in _tail_rows(path):
        if row.get("event") != "quota-sample":
            continue
        key = _quota_scope(row)
        if not all(isinstance(part, str) or part is None for part in key[:3]):
            continue
        if key in scopes and core._dispatch_quota_module._window_usage(row) is not None and (stamp := _ts(row)):
            latest[key] = stamp, row
            scopes.remove(key)
            if not scopes:
                break
    return latest


def _similar_quota_reading(core, previous, sample, now):
    delta = abs(Decimal(str(sample["used_percent"])) - Decimal(str(previous["used_percent"])))
    old_reset = core.parse_time(previous.get("resets_at"), now)
    new_reset = core.parse_time(sample.get("resets_at"), now)
    same_reset = old_reset == new_reset or (old_reset is not None and new_reset is not None
                                           and abs((new_reset - old_reset).total_seconds()) <= 60)
    return delta < 2 and same_reset


def redact_secret_values(text):
    text = _SECRET_KV.sub(lambda match: match.group(1) + "=<redacted>", text)
    return _SECRET_PREFIX.sub("<redacted>", _URL_PASSWORD.sub(r"\1<redacted>@", text))


def _clean_note(text):
    """A friction note as one short line: prompt text, secret values, and token-like strings redacted; paths of either
    separator cut to their last segment. Returns (note, changed)."""
    one = " ".join(text.split())
    out = _PROMPTISH.sub("<prompt redacted>", one)
    out = redact_secret_values(out)
    out = _SECRETISH.sub("<redacted>", out)
    out = _PATHISH.sub(lambda m: re.split(r"[\\/]", m.group(0).rstrip("/\\"))[-1] or "<path>", out)
    if len(out) > NOTE_MAX:
        out = out[: NOTE_MAX - 1] + "…"
    return out, out != one


def _repo_key(raw):
    """A repo's ledger identity: its full basename (paths stripped), compared and stored untruncated."""
    return re.split(r"[\\/]", os.path.normpath(raw.strip().rstrip("/\\")))[-1] or "unknown"  # either separator, on any OS


def _suspicious_repo(repo):
    return (not isinstance(repo, str) or repo in {"", "unknown"}
            or bool(re.search(r"[/\\]|^\.|^t3-[a-f0-9]{6,}$|^wt(?:-|$)|-[a-f0-9]{8,}$", repo, re.I)))


def _valid_repo_alias(old, new):
    return isinstance(old, str) and bool(old.strip()) and isinstance(new, str) and _repo_key(new) not in (".", "..", "unknown")


def _repo_alias_map(value):
    return isinstance(value, dict) and all(_valid_repo_alias(old, new) for old, new in value.items())


def _shown(name, n=80):
    """A name in a message; in a command an over-long name becomes a placeholder rather than a wrong, cut value."""
    return name if len(name) <= n else name[: n - 1] + "…"


def _ts(e, *, require_offset=False):
    try:
        t = datetime.fromisoformat(str(e.get("ts")).replace("Z", "+00:00"))
    except ValueError:
        return None
    if t.tzinfo:
        return t
    return None if require_offset else t.replace(tzinfo=timezone.utc)


def _alias_repo(raw, aliases):
    return aliases.get(_repo_key(raw), raw) if isinstance(raw, str) else None


def _ledger_zone(name):
    if name == "local":
        return None
    return timezone.utc if name == "UTC" else ZoneInfo(name)


def _timezone_valid(value):
    if not isinstance(value, str):
        return False
    try:
        _ledger_zone(value)
        return True
    except (ValueError, ZoneInfoNotFoundError):
        return False


def _numbered_archives(path):
    prefix = path + ".archive-"
    return sorted(p for p in glob.glob(glob.escape(prefix) + "*")
                  if re.fullmatch(r"[0-9]{16}", p[len(prefix):]))


def _numbered_rollups(path):
    return glob.glob(glob.escape(path) + ".rollup-" + "[0-9]" * 16)


def _sync_directory(folder):
    fd = os.open(folder, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _retention_stamp(name):
    stat = os.lstat(name)
    if not S_ISREG(stat.st_mode):
        raise OSError("expected a regular ledger segment")
    return [stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns]


def _copy_segment(name, target):
    with open(name, "rb") as source:
        last = b""
        while block := source.read(256 * 1024):
            target.write(block)
            last = block[-1:]
        if last and last != b"\n":
            target.write(b"\n")


def _private_file(path, flags):
    return os.open(path, flags, 0o600)


def _decode_lines(lines, strict, validate):
    try:
        for pos, (segment, number, line) in enumerate(lines):
            try:
                e = json.loads(line)
            except ValueError:
                e = None
            if isinstance(e, dict):
                yield pos, e
            elif validate and line.strip():
                name = _shown(os.path.basename(segment), 100)
                raise ValueError(f"repair malformed review ledger row in {name} line {number} and rerun land-check")
    except (OSError, UnicodeError):
        if strict:
            raise
