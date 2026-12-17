"""Temporary orchestration state and a filesystem guard for unittest and its CLI runs."""

from contextlib import ExitStack, contextmanager, redirect_stderr, redirect_stdout
import json
import os
import sys


_CHILD_STATE = "AO_TEST_PROTECTED_STATE"
_BOOTSTRAP = os.path.realpath(__file__)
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
    from pathlib import Path
    import tempfile
    import unittest
    from unittest.mock import patch

    from tools.test_scratch import test_scratch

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
    stack.enter_context(test_scratch())
    home = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="ao-test-home-")))
    config = home / ".config"
    state = config / "agent-orchestration"
    stack.enter_context(patch.dict(os.environ, HOME=str(home), USERPROFILE=str(home), XDG_CONFIG_HOME=str(config),
                                   AGENT_ORCHESTRATION_ASSETS=str(state / "assets.yaml"),
                                   AO_PRIVATE_TERMS=str(state / "private-terms.txt"),
                                   CLAUDE_CONFIG_DIR=str(home / ".claude"), CODEX_HOME=str(home / ".codex")))
    for key in ("CODEX_THREAD_ID", "T3CODE_THREAD_ID", "T3CODE_SESSION_ID"):
        os.environ.pop(key, None)
    stack.enter_context(protect_paths(*protected))


def _cli_env(env):
    child_env = dict(os.environ if env is None else env)
    for key in ("HOME", "AGENT_ORCHESTRATION_ASSETS", "AO_PRIVATE_TERMS", "XDG_CONFIG_HOME"):
        child_env.setdefault(key, os.environ[key])
    if "TMPDIR" in os.environ:
        child_env.setdefault("TMPDIR", os.environ["TMPDIR"])
    child_env["USERPROFILE"] = child_env["HOME"]
    return child_env


def run_cli(script, *args, env=None, **kwargs):
    import subprocess

    if not _protected:
        raise AssertionError("register isolate_module as setUpModule before running a CLI test")
    child_env = _cli_env(env)
    if (binary := os.environ.get("ORCH_BIN")) and os.path.basename(script) == "orch.py":
        from tests._engine_sandbox import oracle_command

        return subprocess.run(oracle_command(binary, args, _protected), env=child_env, **kwargs)
    child_env[_CHILD_STATE] = json.dumps(_protected)
    result = subprocess.run([sys.executable, "-I", _BOOTSTRAP, os.fspath(script), *args], env=child_env, **kwargs)
    if result.returncode == _BLOCKED:
        raise AssertionError(_MESSAGE)
    return result


def cli_shim(directory, script, env=None):
    """Return run_cli's environment for script, with an executable named after it first on PATH.

    A test that runs a printed command, such as `orch.py land-check ...` in `sh -c`, then runs
    the script in run_cli's sandbox.
    """
    import shlex

    if not _protected:
        raise AssertionError("register isolate_module as setUpModule before running a CLI test")
    child_env = _cli_env(env)
    if (binary := os.environ.get("ORCH_BIN")) and os.path.basename(script) == "orch.py":
        from tests._engine_sandbox import oracle_command

        command = oracle_command(binary, [], _protected)
    else:
        child_env[_CHILD_STATE] = json.dumps(_protected)
        command = [sys.executable, "-I", _BOOTSTRAP, os.fspath(script)]
    directory = os.fspath(directory)
    shim = os.path.join(directory, os.path.basename(script))
    with open(shim, "w", encoding="utf-8") as stream:
        stream.write(f'#!/bin/sh\nexec {shlex.join(command)} "$@"\n')
    os.chmod(shim, 0o755)
    child_env["PATH"] = directory + os.pathsep + child_env.get("PATH", "")
    return child_env


def run_orch(module, script, args, cwd, env):
    result = _run_in_process(module, script, *args, cwd=cwd, env=env, stderr_to_stdout=True)
    return result.returncode, result.stdout


def run_in_process(module, script, *args, cwd, env=None):
    """Capture separate streams with the same fixture environment as run_cli."""
    return _run_in_process(module, script, *args, cwd=cwd, env=_cli_env(env))


def _run_in_process(module, script, *args, cwd, env, stderr_to_stdout=False):
    import io
    import subprocess
    from unittest.mock import patch

    if not _protected:
        raise AssertionError("register isolate_module as setUpModule before running a CLI test")
    if os.environ.get("ORCH_BIN") and os.path.basename(script) == "orch.py":
        return run_cli(script, *args, cwd=cwd, env=env, stdout=subprocess.PIPE,
                       stderr=subprocess.STDOUT if stderr_to_stdout else subprocess.PIPE, text=True)
    output = io.BytesIO()
    errors = output if stderr_to_stdout else io.BytesIO()
    old_cwd = os.getcwd()
    try:
        os.chdir(cwd)
        with ExitStack() as stack:
            stack.enter_context(patch.dict(os.environ, env, clear=True))
            stack.enter_context(patch.object(sys, "argv", [script, *args]))
            if os.path.basename(script) == "orch.py":
                stack.enter_context(patch.object(module, "_FULL", False))
                stack.enter_context(patch.object(module, "_CURRENT_HARNESS", None))
            stdout = stack.enter_context(io.TextIOWrapper(output, encoding="utf-8", write_through=True))
            stderr = stdout if stderr_to_stdout else stack.enter_context(
                io.TextIOWrapper(errors, encoding="utf-8", write_through=True),
            )
            stack.enter_context(redirect_stdout(stdout))
            stack.enter_context(redirect_stderr(stderr))
            try:
                rc = module.main()
            except SystemExit as exc:
                rc = exc.code
            return subprocess.CompletedProcess(
                [script, *args], rc or 0, output.getvalue().decode("utf-8"),
                None if stderr_to_stdout else errors.getvalue().decode("utf-8"),
            )
    finally:
        os.chdir(old_cwd)


def bind_orch(script, workspace, *flags):
    """Bind a fixture's workspace and options for repeated in-process CLI calls."""
    from unittest.mock import patch

    with patch.object(sys, "path", [str(script.parent), *sys.path]):
        import orch

    def invoke(*args, cwd=None):
        return run_orch(orch, str(script), [*map(str, args), *flags], cwd or workspace, dict(os.environ))

    return invoke


if __name__ == "__main__":
    from importlib.machinery import SourceFileLoader

    sys.argv.pop(0)
    try:
        with protect_paths(*json.loads(os.environ[_CHILD_STATE])):
            # Preserve a separate interpreter and the real entry point while reusing compiled fixture code.
            loader = SourceFileLoader("__main__", sys.argv[0])
            entry = type(sys)("__main__")
            entry.__file__ = sys.argv[0]
            entry.__loader__ = loader
            entry.__package__ = ""
            sys.modules["__main__"] = entry
            exec(loader.get_code("__main__"), vars(entry))
    except UserStateAccess as exc:
        print(exc, file=sys.stderr)
        sys.exit(_BLOCKED)
