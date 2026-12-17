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
import subprocess
import sys
from tempfile import gettempdir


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
    configured = core._preference(assets, "evidence_store", {})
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


def _file_digest(artifact):
    digest = hashlib.sha256()
    with artifact.open("rb") as stream:
        for block in iter(lambda: stream.read(65536), b""):
            digest.update(block)
    return digest.hexdigest()


def _idempotency_key(settings, checkout, repo, identity, digest):
    worktree = os.path.realpath(checkout) if checkout is not None else None
    payload = json.dumps([settings["repo"] or repo, worktree, settings["producer"], identity, digest],
                         separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _put(settings, artifact, checkout, repo, key):
    label = settings["repo"] or (repo if _valid_repo(repo) else None)
    if not label and checkout is None:
        if settings["enabled"] is True:
            return "repository unresolved; set preferences.evidence_store.repo"
        return None
    args = [*settings["command"], "put", str(artifact), "--base", str(artifact.parent),
            "--producer", settings["producer"], "--idempotency-key", key]
    if label:
        args.extend(("--repo", label))
    try:
        # Best-effort submission. subprocess.run kills and reaps the store process on timeout.
        result = subprocess.run(args, cwd=checkout, timeout=settings["timeout_seconds"],
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return "store command timed out"
    except (OSError, ValueError):
        return "could not run store command"
    return f"store command failed (exit {result.returncode})" if result.returncode else "stored"


def _put_text(settings, filename, content, checkout, repo, identity):
    try:
        data = content.encode("utf-8")
        key = _idempotency_key(settings, checkout, repo, identity, hashlib.sha256(data).hexdigest())
        user = os.getuid() if hasattr(os, "getuid") else 0
        directory = Path(gettempdir()) / f"orch-evidence-{user}-{key}"
        directory.mkdir(mode=0o700)
        try:
            artifact = directory / filename
            artifact.write_bytes(data)
            return _put(settings, artifact, checkout, repo, key)
        finally:
            shutil.rmtree(directory)
    except (OSError, UnicodeError):
        return "could not stage the artifact"


def put_file(core, assets, path, *, checkout, repo, identity):
    settings, notice = _ready(core, assets)
    if settings is not None:
        artifact = Path(os.path.abspath(os.path.expanduser(path)))
        try:
            key = _idempotency_key(settings, checkout, repo, identity, _file_digest(artifact))
        except OSError:
            notice = "could not read the artifact"
        else:
            notice = _put(settings, artifact, checkout, repo, key)
    if notice:
        _diagnostic(notice)


def put_text(core, assets, filename, content, *, checkout, repo, identity):
    settings, notice = _ready(core, assets)
    if settings is not None:
        notice = _put_text(settings, filename, content, checkout, repo, identity)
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


def capture_report(core, assets, render, *, checkout, repo):
    settings, skipped = _ready(core, assets)
    if settings is None:
        return render((lambda *_: _diagnostic(skipped)) if skipped else None)
    output = _ReportOutput(sys.stdout)

    def archive(decision, ref):
        content = output.report.getvalue() + f"action: {decision}\n"
        if notice := _put_text(settings, "retro-check.txt", content, checkout, repo, ("retro-check", ref)):
            _diagnostic(notice)

    with redirect_stdout(output):
        return render(archive)
