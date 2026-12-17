"""Send an existing artifact to an optional evidence CLI."""

from contextlib import redirect_stdout
import hashlib
from io import StringIO
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
import subprocess
import sys
from tempfile import TemporaryFile


_DEFAULTS = {
    "enabled": "auto",
    "command": "swarmready evidence",
    "producer": "agent-orchestration",
    "repo": None,
    "timeout_seconds": 2,
}


def _command(value):
    if isinstance(value, str) and value.isprintable():
        try:
            argv = shlex.split(value)
        except ValueError:
            return None
        if argv and argv[0].strip():
            return argv
    return None


def _valid_repo(value):
    if not isinstance(value, str):
        return False
    value = value.lower()
    return bool(re.fullmatch(r"local-[a-f0-9]{12}", value) or (
        "/" in value and not value.startswith("local-")
        and all(re.fullmatch(r"[a-z0-9._-]+", part) and part not in (".", "..") for part in value.split("/"))
    ))


def _settings(core, assets):
    configured = core._preference(assets, "evidence_store")
    if configured is None:
        configured = {}
    if not isinstance(configured, dict):
        return {}, ["assets preferences.evidence_store: expected a map of store settings"]
    values = {key: configured.get(key, default) for key, default in _DEFAULTS.items()}
    values["command"] = _command(values["command"])
    producer, repo, timeout = (values[key] for key in ("producer", "repo", "timeout_seconds"))
    checks = (
        ("enabled", type(values["enabled"]) is bool or values["enabled"] == "auto", "auto, true, or false"),
        ("command", values["command"] is not None, "a non-empty command with balanced quotes"),
        ("producer", isinstance(producer, str) and re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", producer),
         "a lowercase producer label with letters, digits, and hyphens"),
        ("repo", repo is None or _valid_repo(repo), "a repository key (host/path, owner/repo, or local-<sha12>) or null"),
        ("timeout_seconds", type(timeout) in (int, float) and 0 < timeout <= 60, "a number above 0 and at most 60"),
    )
    errors = [f"assets preferences.evidence_store.{key}: expected {expected}"
              for key, valid, expected in checks if not valid]
    errors.extend(f"assets preferences.evidence_store.{key}: unknown setting, remove it"
                  for key in sorted(configured.keys() - _DEFAULTS.keys(), key=str))
    return values, errors


def evidence_preference_errors(core, assets):
    return _settings(core, assets)[1]


def _ready(core, assets):
    settings, errors = _settings(core, assets)
    if errors or settings["enabled"] is False:
        return None, None
    argv = settings["command"]
    if not (executable := shutil.which(argv[0])):
        return None, "store command not found" if settings["enabled"] is True else None
    settings["command"] = [os.path.abspath(executable), *argv[1:]]
    return settings, None


def _diagnostic(reason):
    sys.stdout.flush()
    print(f"evidence: {reason}", file=sys.stderr)


def _checkout_source(core, checkout):
    if checkout is None:
        return None, None
    status, commit = core._git(checkout, "rev-parse", "--verify", "HEAD")
    head = commit.strip()
    if status or not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", head):
        return None, None
    status, branch = core._git(checkout, "symbolic-ref", "--quiet", "HEAD")
    return head, None if status else branch.strip()


def _idempotency_key(settings, checkout, repo, identity, digest, *, source=(None, None)):
    worktree = os.path.realpath(checkout) if checkout is not None else None
    payload = json.dumps([settings["repo"] or repo, worktree, settings["producer"], identity, source, digest],
                         separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _store_error_code(output):
    try:
        envelope = json.loads(output.read(65536))
    except (ValueError, RecursionError):
        return None
    error = envelope.get("error") if isinstance(envelope, dict) and envelope.get("ok") is False else None
    return error.get("code") if isinstance(error, dict) else None


def _put(core, settings, artifact, checkout, label, key, source):
    args = [*settings["command"], "put", str(artifact), "--base", str(artifact.parent),
            "--producer", settings["producer"], "--idempotency-key", key, "--json"]
    if label:
        args.extend(("--repo", label))
    try:
        with TemporaryFile() as output:
            # Best-effort submission. subprocess.run kills and reaps the store process on timeout.
            result = subprocess.run(args, cwd=checkout, timeout=settings["timeout_seconds"],
                                    stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.DEVNULL)
            if not result.returncode:
                return "stored"
            output.seek(0)
            # swarm-ax/swarmready#566 removes actor drift from the fingerprint in 0.2.x.
            if (source[0] and _store_error_code(output) == "EVIDENCE_IDEMPOTENCY_MISMATCH"
                    and _checkout_source(core, checkout) == source):
                return "already stored"
    except subprocess.TimeoutExpired:
        return "store command timed out"
    except (OSError, ValueError):
        return "could not run store command"
    return f"store command failed (exit {result.returncode})"


def _private_directory(directory):
    try:
        directory.mkdir(mode=0o700, parents=True)
        return True
    except FileExistsError:
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or (os.name != "nt" and
                (info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700)):
            raise OSError("evidence state directory must be private") from None
        return False


def _record_artifact(core, settings, directory, receipt, filename, data, checkout, label, key, source):
    staging = directory / ("capture-" + key)
    if not _private_directory(staging):
        shutil.rmtree(staging)
        staging.mkdir(mode=0o700)
    try:
        artifact = staging / filename
        artifact.write_bytes(data)
        notice = _put(core, settings, artifact, checkout, label, key, source)
        if notice in ("stored", "already stored"):
            core._atomic_text(receipt, "", mode=0o600, transient=True)
        return notice
    finally:
        shutil.rmtree(staging)


def _submit(core, settings, ledger_path, filename, data, checkout, repo, identity):
    label = settings["repo"] or (repo if _valid_repo(repo) else None)
    if not label and checkout is None:
        if settings["enabled"] is True:
            return "repository unresolved; set preferences.evidence_store.repo"
        return None
    source = _checkout_source(core, checkout)
    key = _idempotency_key(settings, checkout, repo, identity, hashlib.sha256(data).hexdigest(), source=source)
    directory = Path(ledger_path).absolute().parent / "evidence-store"
    receipt = directory / (key + ".receipt")
    try:
        _private_directory(directory)
        with core._file_lock(receipt.with_suffix(".lock")):
            if receipt.is_file():
                return None
            return _record_artifact(core, settings, directory, receipt, filename, data, checkout, label, key, source)
    except OSError:
        return "could not access evidence state"


def put_file(core, assets, path, *, ledger_path, checkout, repo, identity):
    settings, notice = _ready(core, assets)
    if settings is not None:
        artifact = Path(os.path.expanduser(path))
        try:
            data = artifact.read_bytes()
        except OSError:
            notice = "could not read the artifact"
        else:
            notice = _submit(core, settings, ledger_path, artifact.name, data, checkout, repo, identity)
    if notice:
        _diagnostic(notice)


def put_text(core, assets, filename, content, *, ledger_path, checkout, repo, identity):
    settings, notice = _ready(core, assets)
    if settings is not None:
        notice = _submit(core, settings, ledger_path, filename, content.encode("utf-8"), checkout, repo, identity)
    if notice:
        _diagnostic(notice)


class _ReportOutput:
    def __init__(self, stream):
        self.stream = stream
        self.report = StringIO()

    def write(self, text):
        self.report.write(text)
        return self.stream.write(text)

    def flush(self):
        self.stream.flush()


def capture_report(core, assets, render, *, ledger_path, checkout, repo):
    settings, skipped = _ready(core, assets)
    if settings is None:
        return render((lambda *_: _diagnostic(skipped)) if skipped else None)
    output = _ReportOutput(sys.stdout)

    def archive(decision, ref):
        content = output.report.getvalue() + f"action: {decision}\n"
        notice = _submit(core, settings, ledger_path, "retro-check.txt", content.encode("utf-8"),
                         checkout, repo, ("retro-check", ref))
        if notice:
            _diagnostic(notice)

    with redirect_stdout(output):
        return render(archive)
