"""Decision ledger rows, storage, and redaction."""

import errno
import glob
import json
import os
import re
import shlex
from collections import Counter, namedtuple
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from stat import S_ISREG
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


SKILL_COMPONENT = "skill:agent-orchestration"
LOG_EVENTS = ("select", "complete", "friction", "retro", "revert")
MEASURED_FINISH_OUTCOMES = ("ok", "rework")


VALID_ROLES = ("implementer", "reviewer", "orchestrator")


QUALITY_CLAIM_EVENTS = ("stalled-tick", "board-nudge")


# These events do not require a repository identity. An identity correction binds a row, not an attempt.
REPO_OPTIONAL_EVENTS = ("gate", "usage", "quota-sample", "capacity", "identity-correction", *QUALITY_CLAIM_EVENTS)


NON_ATTEMPT_EVENTS = (*REPO_OPTIONAL_EVENTS, "escalate", "friction", "retro", "retro-upstream", "dispatch", "select-receipt", "dispatch-check", "dispatch-exempt", "dispatch-hold", "instance-hold", "filing", "review-round", "review-cap", "merge-review-chain", "self-review", "report", "implementation", "revert")


NOTE_MAX = 160


# Backstop for friction notes (references/improvement.md): the orchestrator writes a one-line summary at capture time.
_PROMPTISH = re.compile(r"(?i)\b(?:system |user |assistant )?prompt\s*[:=].*$|\b(?:system|user|assistant)\s*:\s.*$")

_SECRET_KV = re.compile(r"""(?ix)\b([\w.-]*(?:pass(?:word|wd)?|pwd|secret|token|api[_-]?key|credential|auth|cookie|session)[\w.-]*)["']?\s*[:=]\s*(?:(?:bearer|token|basic)\s+)?(?:"(?:\\.|[^"\\])*"?|'(?:\\.|[^'\\])*'?|\S+)""")
_SECRET_PREFIX = re.compile(r"\b(?:gh[pousr]_|github_pat_|sk-|xox[abpr]-|AKIA)[A-Za-z0-9_-]{8,}")
_SECRETISH = re.compile(_SECRET_PREFIX.pattern + r"|\b[A-Za-z0-9+/_=-]{40,}")
_URL_PASSWORD = re.compile(r"(://[^/\s:@]+:)[^@\s/]+@")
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
        if _group is not None:
            _group.touch(path, stream.fileno())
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


def _encode_event(row, order=None):
    event = dict(row)
    if order is not None:
        event.pop("_ledger_order", None)
        event = {"_ledger_order": order, **event}
    event["skill_version"] = installed_skill_version()
    return json.dumps(event, separators=(",", ":")) + "\n"


DECISION_BYTES = 2 * 1024 * 1024
USAGE_BYTES = 32 * 1024 * 1024
OPTIMISTIC_ATTEMPTS = 2
WRITES_ENABLED = False
_Settings = namedtuple("_Settings", "layout rotate_bytes usage_rotate_bytes optimistic_attempts retention_enabled retention_days index",
                       defaults=("single", DECISION_BYTES, USAGE_BYTES, OPTIMISTIC_ATTEMPTS, False, 90, None))
_refs = _store_factory = _group = _repair = None
_options = ContextVar("ledger_options", default=_Settings)


@contextmanager
def ledger_settings(*, load=None, **overrides):
    token = _options.set(load or (lambda: _Settings(**overrides)))
    try:
        yield
    finally:
        _options.reset(token)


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


def command_settings(core, args, *, native_entry=None):
    @lru_cache(maxsize=1)
    def load():
        # All harnesses writing the same files must agree on the storage settings.
        assets = core._read_assets(core._opt_str(args, "assets") or core.def_assets())
        layout = core._preference(assets, "ledger.layout", "single")

        def limit(value, default, minimum=0):
            return value if type(value) is int and value >= minimum else default

        @lru_cache(maxsize=1)
        def index():
            return core._sibling_module("orch_projection").resolve_index(core, assets, native_entry)

        return _Settings(layout, limit(core._preference(assets, "ledger.rotate_bytes"), DECISION_BYTES),
                         limit(core._preference(assets, "ledger.usage_rotate_bytes"), USAGE_BYTES),
                         limit(core._preference(assets, "ledger.optimistic_attempts"), OPTIMISTIC_ATTEMPTS, 1),
                         core._preference(assets, "ledger.retention_enabled") is True,
                         limit(core._preference(assets, "ledger.retention_days"), 90, 1), index)

    return ledger_settings(load=load)


def backend(path):
    return _store_factory(path, _options.get())


def _append_ledger(ledger_path, entry, dedup_keys=(), *, latest_field=None, dedup_events=None, companion=None):
    return backend(ledger_path).append_decision(_refs.decorate(entry) if _refs else entry, dedup_keys=dedup_keys,
                                                latest_field=latest_field, dedup_events=dedup_events,
                                                companion=_refs.decorate(companion) if _refs else companion)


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


def append_quota_samples(core, path, samples, now, min_minutes):
    store = backend(path)

    def prepare():
        scopes = {_quota_scope(sample) for sample in samples}
        latest = {}
        if min_minutes:
            for source in (store.path, store.usage):
                for key, value in _latest_quota_samples(core, source, scopes.copy()).items():
                    if key not in latest or value[1].get("_ledger_order", 0) > latest[key][1].get("_ledger_order", 0):
                        latest[key] = value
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
        return new, None

    store.commit(True, prepare, scan=bool(min_minutes))


def _append_usage(ledger, entries, limit, timestamp):
    return backend(ledger).append_usage(entries, limit, timestamp)


def _rollup(path, suffix=".rollup"):
    try:
        with open(path + suffix, encoding="ascii") as source:
            index = json.load(source)
    except FileNotFoundError:
        return None
    except ValueError as exc:
        raise OSError("invalid ledger rollup index") from exc
    if (not isinstance(index, dict) or index.get("version") != 1
            or not isinstance(index.get("through"), str) or not re.fullmatch(r"[0-9]{16}", index["through"])
            or not isinstance(index.get("sources"), dict)):
        raise OSError("unsupported ledger rollup index")
    return index


def _numbered_archives(path):
    prefix = path + ".archive-"
    return sorted(p for p in glob.glob(glob.escape(prefix) + "*")
                  if re.fullmatch(r"[0-9]{16}", p[len(prefix):]))


def _numbered_rollups(path):
    return glob.glob(glob.escape(path) + ".rollup-" + "[0-9]" * 16)


def _ledger_archives(path):
    archives = _numbered_archives(path)
    index = _rollup(path)
    if not index:
        return archives
    through = index["through"]
    return [path + ".rollup-" + through, *(p for p in archives if p[-16:] > through)]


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


def _stage_index(path, index):
    with open(path + ".rollup.pending", "x", encoding="ascii", opener=_private_file) as target:
        target.write(json.dumps(index, separators=(",", ":")))
        target.flush()
        os.fsync(target.fileno())


def _replace_index(path, index):
    _stage_index(path, index)
    os.replace(path + ".rollup.pending", path + ".rollup")
    _sync_directory(os.path.dirname(path))


def _recover_rollup(path, folder, *, repair=False):
    tmp = Path(path + ".rollup.tmp")
    pending = Path(path + ".rollup.pending")
    if pending.exists() and not tmp.exists():
        try:
            staged = _rollup(path, ".rollup.pending")
        except OSError:
            staged = None
        if staged and staged["sources"]:
            orphan = path + ".rollup-" + staged["through"]
            current = _rollup(path)
            if not current or current["through"] < staged["through"]:
                if os.path.lexists(orphan) and _retention_stamp(orphan)[:3] != staged.get("data"):
                    raise OSError("rollup staging conflict")
                Path(orphan).unlink(missing_ok=True)
                _sync_directory(folder)
    pending.unlink(missing_ok=True)
    tmp.unlink(missing_ok=True)
    if repair:
        _finish_rollup(path, folder, repair=True)
    else:
        _finish_rollup(path, folder)


class _MixedLayout(ValueError):
    def __init__(self, message, moves=(), *, cleanup=False, order=(), action=None):
        super().__init__(message)
        self.moves, self.order, self.action = moves, order, action
        self.repairable = bool(moves) or cleanup

    @classmethod
    def gap(cls, message, path, number):
        missing = shlex.quote(f"{path}.archive-{number:016d}")
        return cls(f"{message}. Restore missing numbered segments from the same backup as the neighbouring files, "
                   f"starting with {missing}. If no matching backup exists and you accept the lost rows, "
                   f"create an empty placeholder with\n: >> {missing}",
                   action=f"restore {missing} from the same backup or, only if accepting lost rows, run `: >> {missing}`")


def _layout_repair(path, names, *, pending=False):
    return _repair().layout_plan(path, names, _rollup(path), _numbered_archives(path), _MixedLayout, pending=pending)


def _finish_rollup(path, folder, *, repair=False):
    index = _rollup(path)
    if index and index["sources"]:
        _sync_directory(folder)
        if _retention_stamp(path + ".rollup-" + index["through"])[:3] != index.get("data"):
            raise OSError("restore the published rollup before deleting sources")
        changed = []
        for suffix, stamp in index["sources"].items():
            if (not re.fullmatch(r"\.(archive|rollup)-[0-9]{16}", suffix)
                    or suffix[-16:] > index["through"] or suffix == ".rollup-" + index["through"]):
                raise OSError("invalid ledger rollup source")
            name = path + suffix
            try:
                current = _retention_stamp(name)
            except FileNotFoundError:
                continue
            if not isinstance(stamp, list) or current[:4] != stamp[:4]:
                match = _repair().matches_span(path, index, suffix)
                if match is None and not repair:
                    raise _MixedLayout(f"Partial copy in {shlex.quote(name)} is already published. Back up the ledger outside the ledger folder", cleanup=True)
                if match is False:
                    changed.append(name)
                    continue
                if _retention_stamp(name)[:4] != current[:4]:
                    raise OSError("ledger changed during rollup recovery")
                print(f"ledger: verified copy of published rows in {shlex.quote(name)}")
            if not changed:
                os.unlink(name)
        if changed:
            changed.extend(p for p in _numbered_archives(path)
                           if p[-16:] <= index["through"] and p[len(path):] not in index["sources"])
            raise _layout_repair(path, sorted(changed), pending=True)
        _sync_directory(folder)
        compact = {"version": 1, "through": index["through"], "sources": {}}
        if "repair" in index:
            compact["repair"] = index["repair"]
        _replace_index(path, compact)


def _copy_segment(name, target):
    with open(name, "rb") as source:
        last = b""
        while block := source.read(256 * 1024):
            target.write(block)
            last = block[-1:]
        if last and last != b"\n":
            target.write(b"\n")


def _publish_rollup(path, folder, sources):
    through = next(reversed(sources))[-16:]
    index = {"version": 1, "through": through, "sources": sources}
    tmp = path + ".rollup.tmp"
    pending = path + ".rollup.pending"
    with open(tmp, "xb", opener=_private_file) as target:
        for suffix in sources:
            _copy_segment(path + suffix, target)
        target.flush()
        os.fsync(target.fileno())
    index["data"] = _retention_stamp(tmp)[:3]
    _stage_index(path, index)
    _sync_directory(folder)
    with _file_lock(path + ".lock"):
        if any(_retention_stamp(path + suffix) != stamp for suffix, stamp in sources.items()):
            raise OSError("ledger changed during rollup")
        if os.path.lexists(path + ".rollup-" + through):
            raise _layout_repair(path, [path + ".rollup-" + through])
        os.replace(tmp, path + ".rollup-" + through)
        _sync_directory(folder)
        os.replace(pending, path + ".rollup")
        _sync_directory(folder)


def _private_file(path, flags):
    return os.open(path, flags, 0o600)


def _retain(path, cutoff):
    problems = _repair().segment_names(path, _MixedLayout)
    if problems:
        index = _rollup(path)
        if cutoff is not None or (index and not os.path.exists(path + ".rollup-" + index["through"])):
            raise problems
    try:
        _retain_segments(path, cutoff)
    except _MixedLayout:
        if problems:
            raise problems from None
        raise
    if problems:
        print(f"warning: {problems}")


def _inspect_segments(path, folder, *, repair=False):
    _recover_rollup(path, folder, repair=repair)
    index = _rollup(path)
    through = index["through"] if index else ""
    conflicts = [name for name in _numbered_rollups(path) if name[-16:] != through]
    if index:
        archives = _numbered_archives(path)
        conflicts.extend(p for p in archives if p[-16:] <= through)
        _retention_stamp(path + ".rollup-" + through)
        if not conflicts:
            missing = _repair().first_gap(index, [], archives, _MixedLayout)
            if missing is not None:
                raise _MixedLayout.gap("Ledger gap", path, missing)
            if "repair" in index:
                del index["repair"]
                _replace_index(path, index)
    if conflicts:
        raise _layout_repair(path, sorted(conflicts))
    return through


def _retain_segments(path, cutoff):
    if cutoff is None and not glob.glob(glob.escape(path) + ".rollup*"):
        return
    folder = os.path.dirname(path)
    with _file_lock(path + ".retention.lock"):
        through = _inspect_segments(path, folder)
        if cutoff is None:
            return
        sources = {}
        expected = int(through or 0) + 1
        for name in _ledger_archives(path):
            suffix = name[len(path):]
            stamp = _retention_stamp(name)
            if suffix.startswith(".archive-"):
                if int(suffix[-16:]) != expected:
                    raise _MixedLayout.gap("Ledger gap", path, expected)
                if stamp[3] > cutoff:
                    break
                expected += 1
            sources[suffix] = stamp
        if sources and next(reversed(sources)).startswith(".archive-"):
            _publish_rollup(path, folder, sources)
            _finish_rollup(path, folder)


def _rotate_ledger(path, limit):
    path = os.path.realpath(path)
    if not os.path.isfile(path):
        return False
    with _file_lock(path + ".lock"):
        return _rotate_locked(path, limit)


def _rotate_locked(path, limit):
    try:
        if os.path.getsize(path) < limit:
            return False
    except FileNotFoundError:
        return False
    number = max((int(name[-16:]) for name in _ledger_archives(path) + _numbered_rollups(path)), default=0) + 1
    os.replace(path, f"{path}.archive-{number:016d}")
    if _group is not None:
        _group.directory(os.path.dirname(path))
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
    emitted = 0
    while True:
        with _ledger_snapshot(path) as (archives, active):
            skip = emitted
            for archive in archives:
                try:
                    fh = open(archive, encoding="utf-8")
                except FileNotFoundError:
                    index = _rollup(path)
                    if not index or archive[-16:] > index["through"] or archive == path + ".rollup-" + index["through"]:
                        raise
                    break
                with fh:
                    for number, line in enumerate(fh, 1):
                        if skip:
                            skip -= 1
                            continue
                        emitted += 1
                        yield archive, number, line
            else:
                if active is not None:
                    for number, line in enumerate(active, 1):
                        yield path, number, line
                return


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


_entry_role = lambda e: e.get("role") if e.get("role") in (*VALID_ROLES, "unknown") else "implementer"  # noqa: E731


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


def _ledger_attempt(path, repo, ref, role, aliases, *, strict=False):
    current = {}
    for _, row in backend(path).attempt_rows(ref, role, strict=strict):
        if row.get("event") not in ("select", "complete") or _entry_role(row) != role or _alias_repo(row.get("repo"), aliases) != repo:
            continue
        match = row.get("ref") == ref
        if not (_refs.shadow_match(row, match, "attempt", repo, aliases=aliases) if _refs else match):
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
    for _, row in backend(path).iter_entries(strict=True):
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
    for pos, e in backend(ledger_path).iter_entries():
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
        backend(path).commit(False, lambda: (rows, None), scan=False)
    except (OSError, UnicodeError):
        return _QUALITY_CLAIM_WARNING
    return None


def _append_tier_friction(ledger, pending):
    store = backend(ledger)

    def prepare():
        seen = {row.get("thread_key") for _, row in store.iter_decisions()
                if row.get("event") == "friction" and row.get("failure_class") == "unapproved-fast-tier"
                and isinstance(row.get("thread_key"), str)}
        new = pending.keys() - seen
        return [row for key, row in pending.items() if key in new], new

    return store.commit(False, prepare, decisions_only=True, invalidates=lambda row: row.get("event") == "friction")


def _usage_rows(ledger, role=None, ref=None):
    return (row for _, row in backend(ledger).iter_entries() if row.get("event") == "usage"
            and (role is None or row.get("role") == role) and (ref is None or _ledger_ref_key(row.get("ref")) == ref))
