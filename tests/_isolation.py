"""Temporary orchestration state and a filesystem guard for unittest and its CLI runs."""

from contextlib import ExitStack, contextmanager
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


_CHILD_STATE = "AO_TEST_PROTECTED_STATE"
_BOOTSTRAP = str(Path(__file__).resolve())
_BLOCKED = 125
_MESSAGE = "test attempted to access user orchestration state"
_protected = ()


class UserStateAccess(BaseException):
    """Stop a test even if the code under test handles Exception as a recoverable error."""


def _paths(value):
    path = os.path.abspath(os.fsdecode(value))
    return {os.path.normcase(path), os.path.normcase(os.path.realpath(path))}


def _audit(event, args):
    if not _protected:
        return
    if event == "subprocess.Popen":
        executable, argv, _, _ = args
        name = os.path.basename(os.fsdecode(executable)).lower()
        scripts = {"orch.py", "repo.py"}
        if name in scripts or (name.startswith("python") and isinstance(argv, list)
                               and any(os.path.basename(os.fsdecode(arg)) in scripts for arg in argv[1:])
                               and _BOOTSTRAP not in argv):
            raise UserStateAccess("use run_cli to run orchestration scripts in the test sandbox")
        return
    if event in {"open", "os.listdir", "os.scandir", "os.mkdir", "os.remove", "os.rmdir", "os.chdir", "os.chmod", "os.truncate"}:
        candidates = args[:1]
    elif event in {"os.rename", "os.link", "os.symlink"}:
        candidates = args[:2]
    else:
        return
    for candidate in candidates:
        if isinstance(candidate, (str, bytes, os.PathLike)):
            if any(path == root or path.startswith((root + os.sep, root + "."))
                   for path in _paths(candidate) for root in _protected):
                raise UserStateAccess(_MESSAGE)


sys.addaudithook(_audit)


@contextmanager
def protect_paths(*paths):
    global _protected
    previous = _protected
    _protected = tuple(sorted({*previous, *(alias for path in paths for alias in _paths(path))}))
    try:
        yield
    finally:
        _protected = previous


def isolate_module():
    original_home = Path.home()
    config_dirs = [original_home / ".config/agent-orchestration"]
    if xdg := os.environ.get("XDG_CONFIG_HOME"):
        config_dirs.append(Path(xdg) / "agent-orchestration")
    state_names = ("ledger.jsonl", "catalog.local.yaml", "plans", "usage-cache", ".forge-states.json")
    protected = [*config_dirs, *(folder / name for folder in config_dirs for name in ("assets.yaml", *state_names))]
    if configured := os.environ.get("AGENT_ORCHESTRATION_ASSETS"):
        assets = Path(configured).expanduser().absolute()
        protected.extend(assets.with_name(name) for name in state_names)
        protected.append(assets)
    if terms := os.environ.get("AO_PRIVATE_TERMS"):
        protected.append(Path(terms).expanduser())

    stack = ExitStack()
    unittest.addModuleCleanup(stack.close)
    home = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="ao-test-home-")))
    config = home / ".config"
    state = config / "agent-orchestration"
    stack.enter_context(patch.dict(os.environ, HOME=str(home), USERPROFILE=str(home), XDG_CONFIG_HOME=str(config),
                                   AGENT_ORCHESTRATION_ASSETS=str(state / "assets.yaml"),
                                   AO_PRIVATE_TERMS=str(state / "private-terms.txt"),
                                   CLAUDE_CONFIG_DIR=str(home / ".claude"), CODEX_HOME=str(home / ".codex")))
    stack.enter_context(protect_paths(*protected))


def run_cli(script, *args, env=None, **kwargs):
    if not _protected:
        raise AssertionError("register isolate_module as setUpModule before running a CLI test")
    child_env = dict(os.environ if env is None else env)
    for key in ("HOME", "AGENT_ORCHESTRATION_ASSETS", "AO_PRIVATE_TERMS", "XDG_CONFIG_HOME"):
        child_env.setdefault(key, os.environ[key])
    child_env["USERPROFILE"] = child_env["HOME"]
    child_env[_CHILD_STATE] = json.dumps(_protected)
    result = subprocess.run([sys.executable, "-I", _BOOTSTRAP, os.fspath(script), *args], env=child_env, **kwargs)
    if result.returncode == _BLOCKED:
        raise AssertionError(_MESSAGE)
    return result


if __name__ == "__main__":
    sys.argv.pop(0)
    try:
        with protect_paths(*json.loads(os.environ[_CHILD_STATE])):
            runpy.run_path(sys.argv[0], run_name="__main__")
    except UserStateAccess as exc:
        print(exc, file=sys.stderr)
        sys.exit(_BLOCKED)
