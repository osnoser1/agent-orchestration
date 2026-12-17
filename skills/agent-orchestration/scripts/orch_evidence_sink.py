"""Send an existing artifact to an optional evidence CLI."""

from contextlib import redirect_stdout
from io import StringIO
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory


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
    configured = core._map(core._preference(assets, "evidence"))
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
    return values, [f"assets preferences.evidence.{key}: expected {expected}" for key, valid, expected in checks if not valid]


def evidence_preference_errors(core, assets):
    return _settings(core, assets)[1]


def _ready(core, assets):
    settings, errors = _settings(core, assets)
    if errors:
        return None, "invalid configuration; run orch.py check with the same assets"
    if settings["enabled"] is False:
        return None, "disabled"
    argv = settings["command"]
    if not (executable := shutil.which(argv[0])):
        return None, "store command not found"
    settings["command"] = [os.path.abspath(executable), *argv[1:]]
    return settings, None


def _diagnostic(reason):
    print(f"evidence: {reason}", file=sys.stderr)


def _put(settings, artifact, checkout, repo):
    label = settings["repo"] or (repo if _valid_repo(repo) else None)
    if not label and checkout is None:
        return "repository unresolved; set preferences.evidence.repo"
    args = [*settings["command"], "put", str(artifact), "--base", str(artifact.parent),
            "--producer", settings["producer"]]
    if label:
        args.extend(("--repo", label))
    try:
        result = subprocess.run(args, cwd=checkout, timeout=settings["timeout_seconds"],
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return "store command timed out"
    except (OSError, ValueError):
        return "could not run store command"
    return f"store command failed (exit {result.returncode})" if result.returncode else None


def _put_text(settings, filename, content, checkout, repo):
    try:
        with TemporaryDirectory(prefix="orch-evidence-") as directory:
            artifact = Path(directory) / filename
            artifact.write_bytes(content.encode("utf-8"))
            failure = _put(settings, artifact, checkout, repo)
    except (OSError, UnicodeError):
        return "could not stage the artifact"
    return failure


def put_file(core, assets, path, *, checkout, repo=None):
    settings, skipped = _ready(core, assets)
    if failure := skipped or _put(settings, Path(os.path.abspath(os.path.expanduser(path))), checkout, repo):
        _diagnostic(failure)


def put_text(core, assets, filename, content, *, checkout, repo=None):
    settings, skipped = _ready(core, assets)
    if failure := skipped or _put_text(settings, filename, content, checkout, repo):
        _diagnostic(failure)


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
    if skipped:
        result = render()
        if result == 0:
            _diagnostic(skipped)
        return result
    output = _ReportOutput(sys.stdout)
    with redirect_stdout(output):
        result = render()
    if result == 0 and (failure := _put_text(settings, "retro-check.txt", output.report.getvalue(), checkout, repo)):
        _diagnostic(failure)
    return result
