"""Decision ledger rows, storage, and redaction."""

import errno
import glob
import json
import os
import re
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


SKILL_COMPONENT = "skill:agent-orchestration"

LOG_EVENTS = ("select", "complete", "friction", "retro", "revert")


MEASURED_FINISH_OUTCOMES = ("ok", "rework")


VALID_ROLES = ("implementer", "reviewer", "orchestrator")


QUALITY_CLAIM_EVENTS = ("stalled-tick", "board-nudge")


# These events do not require a repository identity.
REPO_OPTIONAL_EVENTS = ("gate", "usage", "quota-sample", "capacity", *QUALITY_CLAIM_EVENTS)


NON_ATTEMPT_EVENTS = (*REPO_OPTIONAL_EVENTS, "escalate", "friction", "retro", "retro-upstream", "dispatch", "select-receipt", "dispatch-check", "dispatch-exempt", "dispatch-hold", "instance-hold", "filing", "review-round", "review-cap", "merge-review-chain", "self-review", "report", "implementation", "revert")


NOTE_MAX = 160


# Backstop for friction notes (references/improvement.md): the orchestrator writes a one-line summary at capture time.
_PROMPTISH = re.compile(r"(?i)\b(?:system |user |assistant )?prompt\s*[:=].*$|\b(?:system|user|assistant)\s*:\s.*$")


_SECRET_KV = re.compile(r"(?i)\b([\w.-]*(?:pass(?:word|wd)?|pwd|secret|token|api[_-]?key|credential|auth|cookie|session)[\w.-]*)\s*[:=]\s*(?:\"[^\"]*\"?|'[^']*'?|\S+)")  # a quoted value goes whole


_SECRETISH = re.compile(r"\b(?:gh[pousr]_|github_pat_|sk-|xox[abpr]-|AKIA)[A-Za-z0-9_-]{8,}|\b[A-Za-z0-9+/_=-]{40,}")


_PATHISH = re.compile(r"(?<![\w.-])(?:[A-Za-z]:[\\/]|\\\\|~[\\/]|\.\.?[\\/]|/)[^\s,;'\"()<>]*|[^\s,;'\"()<>]*\\[^\s,;'\"()<>]*")


def def_ledger(core, assets_path=None):
    ap = assets_path or core.def_assets()
    return os.path.join(os.path.dirname(os.path.abspath(ap)), "ledger.jsonl")


@contextmanager
def _file_lock(path, *, blocking=True):
    # A process exit releases the OS lock, including when an atomic replace fails.
    while True:
        with open(path, "a+b") as lock:
            try:
                if os.name == "nt":
                    import msvcrt
                    lock.seek(0)
                    mode = msvcrt.LK_LOCK if blocking else msvcrt.LK_NBLCK
                    msvcrt.locking(lock.fileno(), mode, 1)
                else:
                    import fcntl
                    mode = fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB
                    fcntl.flock(lock.fileno(), mode)
            except OSError as exc:
                if blocking or exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    raise
                yield False
                return
            if os.name != "nt":
                # A closed tick can retire the POSIX lock while a caller is waiting on its inode.
                try:
                    if not os.path.samestat(os.fstat(lock.fileno()), os.stat(path)):
                        continue
                except FileNotFoundError:
                    continue
            yield None if blocking else True
            return


def _clean_ref(ref):
    """Return the historical key for ledger joins, including stored canonical forge refs."""
    label = ref.strip()
    if re.match(r"(?:[/~\\]|\.\.?/|[A-Za-z]:)", label):  # a filesystem path: keep only its last segment
        label = os.path.basename(label.rstrip("/\\"))
    return re.sub(r"[^A-Za-z0-9._#:-]+", "-", label).strip("-")[:64] or "item"


def _ledger_ref_key(ref):
    return _clean_ref(ref) if isinstance(ref, str) and ref.strip() else None


@contextmanager
def _ledger_writer(path):
    """Start a fresh row after an interrupted append. Caller holds the ledger lock."""
    with open(path, "a+", encoding="utf-8") as stream:
        if stream.buffer.seek(0, os.SEEK_END):
            stream.buffer.seek(-1, os.SEEK_END)
            if stream.buffer.read(1) != b"\n":
                stream.write("\n")
        yield stream


_SKILL_VERSION = re.compile(r"\d+\.\d+\.\d+")


@lru_cache(maxsize=1)
def installed_skill_version():
    try:
        skill = Path(__file__).resolve().parents[1] / "SKILL.md"
        with skill.open(encoding="utf-8") as stream:
            if stream.readline().strip() == "---":
                for line in stream:
                    if line.strip() == "---":
                        break
                    match = re.fullmatch(r'  version: *"(\d+\.\d+\.\d+)"\s*', line)
                    if match:
                        return match[1]
    except (OSError, UnicodeError):
        pass
    return "unknown"


def skill_version_group(row):
    version = row.get("skill_version")
    return version if isinstance(version, str) and _SKILL_VERSION.fullmatch(version) else "unknown"


def _encode_event(row):
    return json.dumps({**row, "skill_version": installed_skill_version()}, separators=(",", ":")) + "\n"


def _append_ledger(ledger_path, entry, dedup_keys=(), *, latest_field=None, dedup_events=None, companion=None):
    os.makedirs(os.path.dirname(os.path.abspath(ledger_path)), exist_ok=True)
    with _file_lock(os.path.realpath(ledger_path) + ".lock"):
        if dedup_keys:
            latest = None
            for _, row in _ledger_entries(ledger_path, strict=True):
                if dedup_events is not None and row.get("event") not in dedup_events:
                    continue
                if all(row.get(key) == entry[key] for key in dedup_keys):
                    if latest_field is None:
                        return False
                    latest = row
            if latest is not None and latest.get(latest_field) == entry[latest_field]:
                return False
        with _ledger_writer(ledger_path) as fh:
            rows = (entry, companion) if companion else (entry,)
            fh.write("".join(_encode_event(row) for row in rows))
    return True


_QUOTA_SAMPLE_TAIL_BYTES = 256 * 1024


def _quota_scope(row):
    return row.get("provider"), row.get("group"), row.get("window"), row.get("informational") is True


def _latest_quota_samples(core, path, scopes):
    try:
        with open(path, "rb") as fh:
            size = fh.seek(0, os.SEEK_END)
            offset = max(0, size - _QUOTA_SAMPLE_TAIL_BYTES - 1)
            fh.seek(offset)
            tail = fh.read(size - offset)
    except FileNotFoundError:
        return {}
    if offset:
        # Include the byte before the limit to recognise a row that begins at the boundary.
        tail = tail.partition(b"\n")[2]
    latest = {}
    for line in reversed(tail.split(b"\n")):
        try:
            row = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(row, dict) or row.get("event") != "quota-sample":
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


def append_quota_samples(core, path, samples, now, min_minutes):
    path = os.path.realpath(path)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with _file_lock(path + ".lock"):
        latest = _latest_quota_samples(core, path, {_quota_scope(sample) for sample in samples}) if min_minutes else {}
        new = []
        for sample in samples:
            key = _quota_scope(sample)
            if key in latest:
                stamp, previous = latest[key]
                if (0 <= (now - stamp).total_seconds() < 60 * min_minutes
                        and _similar_quota_reading(core, previous, sample, now)):
                    continue
            row = {"event": "quota-sample", "ts": now.isoformat(timespec="seconds"), **sample}
            new.append(row)
            latest[key] = now, row
        if new:
            with _ledger_writer(path) as fh:
                fh.writelines(_encode_event(row) for row in new)


def _append_usage(ledger, entries, limit, timestamp):
    os.makedirs(os.path.dirname(os.path.abspath(ledger)), exist_ok=True)
    with _file_lock(os.path.realpath(ledger) + ".lock"):
        count, recorded = 0, set()
        for _, row in _ledger_entries(ledger, strict=True):
            if row.get("event") == "usage":
                count += 1
                if isinstance(key := row.get("run_key"), str):
                    recorded.add(key)
        pending, new_keys = [], set()
        already_recorded, input_duplicates, matched, unknown, over_limit = 0, 0, 0, 0, False
        for entry, used_mapping in entries:
            key = entry["run_key"]
            if key in recorded:
                already_recorded += 1
                continue
            if key in new_keys:
                input_duplicates += 1
                continue
            if count + len(pending) >= limit:
                over_limit = True
                break
            new_keys.add(key)
            pending.append(_encode_event({**entry, "ts": timestamp}))
            matched += used_mapping
            unknown += entry["role"] == "unknown" and "ref" not in entry
        if pending:
            with _ledger_writer(ledger) as fh:
                fh.writelines(pending)
    return len(pending), already_recorded, input_duplicates, matched, unknown, over_limit


def _ledger_archives(path):
    prefix = path + ".archive-"
    return sorted(p for p in glob.glob(glob.escape(prefix) + "*")
                  if re.fullmatch(r"[0-9]{16}", p[len(prefix):]))


def _rotate_ledger(path, limit):
    path = os.path.realpath(path)
    if not os.path.isfile(path):
        return False
    with _file_lock(path + ".lock"):
        try:
            if os.path.getsize(path) < limit:
                return False
        except FileNotFoundError:
            return False
        archives = _ledger_archives(path)
        number = int(archives[-1].rsplit("-", 1)[1]) + 1 if archives else 1
        os.replace(path, f"{path}.archive-{number:016d}")
        return True


@contextmanager
def _ledger_snapshot(path, *, binary=False):
    path = os.path.realpath(path)
    options = {"mode": "rb"} if binary else {"encoding": "utf-8"}
    # Keep the open tail and archive list from counting a rotation twice.
    while True:
        try:
            active = open(path, **options)
        except FileNotFoundError:
            active = None
        try:
            archives = _ledger_archives(path)
            try:
                current = os.stat(path)
            except FileNotFoundError:
                current = None
            if active is None and current is not None:
                continue
            if active is not None and (current is None or not os.path.samestat(os.fstat(active.fileno()), current)):
                continue
            yield archives, active
            return
        finally:
            if active is not None:
                active.close()


def _ledger_lines(path):
    path = os.path.realpath(path)
    with _ledger_snapshot(path) as (archives, active):
        for archive in archives:
            with open(archive, encoding="utf-8") as fh:
                for number, line in enumerate(fh, 1):
                    yield archive, number, line
        if active is not None:
            for number, line in enumerate(active, 1):
                yield path, number, line


def _ledger_entries(ledger_path, strict=False, validate=False):
    """Yield object rows and their physical positions across archived and active segments."""
    try:
        for pos, (segment, number, line) in enumerate(_ledger_lines(ledger_path)):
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


_entry_role = lambda e: e.get("role") if e.get("role") in (*VALID_ROLES, "unknown") else "implementer"  # noqa: E731


def _clean_note(text):
    """A friction note as one short line: prompt text, secret values, and token-like strings redacted; paths of either
    separator cut to their last segment. Returns (note, changed)."""
    one = " ".join(text.split())
    out = _PROMPTISH.sub("<prompt redacted>", one)
    out = _SECRET_KV.sub(lambda m: m.group(1) + "=<redacted>", out)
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


def _ledger_attempt(path, repo, ref, role, aliases, *, strict=False):
    current = {}
    for _, row in _ledger_entries(path, strict=strict):
        if (row.get("ref") != ref or _entry_role(row) != role or row.get("event") not in ("select", "complete")
                or _alias_repo(row.get("repo"), aliases) != repo):
            continue
        if row["event"] == "select":
            current.clear()
        current[row["event"]] = row
    return current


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


def skill_version_counts(path, ref=None, role=None):
    counts = Counter()
    for _, row in _ledger_entries(path, strict=True):
        if ref is not None and _ledger_ref_key(row.get("ref")) != ref:
            continue
        if role is not None and _entry_role(row) != role:
            continue
        counts[skill_version_group(row)] += 1
    return counts


def read_ledger_refs(ledger_path, *, want=None):
    """`(runs, unreferenced)` from the ledger: per `(ref, role)` the latest attempt and its file position.

    A `select` starts a new attempt only for its own role (dropping that role's earlier completion and reviewer), so a
    reviewer or orchestrator logged under the item's ref never hides the implementer's outcome. Entries without `role`
    count as `implementer`.
    """
    runs, unreferenced = {}, 0
    for pos, e in _ledger_entries(ledger_path):
        if e.get("event") in NON_ATTEMPT_EVENTS:  # escalations, friction, and retros are not attempts
            continue
        ref = e.get("ref")
        if not isinstance(ref, str) or not ref.strip():
            unreferenced += 1
            continue
        ref = _clean_ref(ref)
        if want and ref != want:
            continue
        r = runs.setdefault((ref, _entry_role(e)), {})
        r["pos"] = pos
        if e.get("event") == "select":  # a new attempt (retry, other model) of this role starts clean
            r.pop("complete", None)
            r.pop("reviewer", None)
        if e.get("event") in ("select", "complete"):
            r[e["event"]] = e
        if e.get("reviewer"):
            r["reviewer"] = e["reviewer"]
    return runs, unreferenced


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


_QUALITY_CLAIM_WARNING = "quality claim telemetry could not be written; restore usage ledger access for future claims"


def _append_quality_claims(path, rows):
    if not rows:
        return None
    try:
        path = os.path.realpath(path)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with _file_lock(path + ".lock"):
            with _ledger_writer(path) as handle:
                handle.writelines(_encode_event(row) for row in rows)
    except (OSError, UnicodeError):
        return _QUALITY_CLAIM_WARNING
    return None


def _append_tier_friction(ledger, pending):
    ledger = os.path.realpath(ledger)
    os.makedirs(os.path.dirname(ledger), exist_ok=True)
    with _file_lock(ledger + ".lock"):
        seen = {row.get("thread_key") for _, row in _ledger_entries(ledger, strict=True)
                if row.get("event") == "friction" and row.get("failure_class") == "unapproved-fast-tier"
                and isinstance(row.get("thread_key"), str)}
        new = pending.keys() - seen
        if new:
            with _ledger_writer(ledger) as fh:
                fh.writelines(_encode_event(row)
                              for key, row in pending.items() if key in new)
        return new


def _usage_rows(ledger, role=None, ref=None):
    return (row for _, row in _ledger_entries(ledger) if row.get("event") == "usage"
            and (role is None or row.get("role") == role) and (ref is None or _ledger_ref_key(row.get("ref")) == ref))
