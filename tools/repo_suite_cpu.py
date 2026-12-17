"""Advisory CPU growth from added unittest methods."""

import ast
from collections import defaultdict, deque
from contextlib import suppress
import json
import math
import os
from pathlib import Path
import shlex
import signal
import subprocess
import sys
import tempfile

from . import suite_weights
from .repo_common import VERSIONS_PATH
from .repo_versions import git_output
from .unit_shards import module_names, test_file

DEFAULT_WARNING_SECONDS = 3
DEFAULT_MEASURE_TIMEOUT_SECONDS = 60
MEASURE_ROOT_ENV = "AO_SUITE_CPU_MEASURE_ROOT"
MEASUREMENT_WORKER = Path(__file__).with_name("suite_cpu_worker.py").resolve()


def test_methods(path, source):
    module = module_names(path)[-1]
    methods = {}
    for cls in ast.parse(source, filename=path).body:
        if not isinstance(cls, ast.ClassDef):
            continue
        for method in cls.body:
            if isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef)) and method.name.startswith("test"):
                name = f"{module}.{cls.name}.{method.name}"
                method.name = "test"
                methods[name] = ast.dump(method)
    return methods


def changed_methods(root, commit, run, unreadable):
    changes = git_output(root, run, "diff", "--name-status", "--no-renames", "--diff-filter=AMDT", "-z",
                         commit, "--", "tests").split("\0")
    sources = {path: status for status, path in zip(changes[::2], changes[1::2])}
    untracked = git_output(root, run, "ls-files", "--others", "--exclude-standard", "-z", "--", "tests")
    for path in filter(None, untracked.split("\0")):
        sources.setdefault(path, "A")
    before, after = {}, {}
    for path, status in sorted(sources.items()):
        if not test_file(path):
            continue
        current = root / path
        try:
            old = test_methods(path, os.fsencode(git_output(root, run, "show", f"{commit}:{path}"))) if status != "A" else {}
            new = test_methods(path, current.read_bytes()) if not current.is_symlink() and current.is_file() else {}
        except (OSError, ValueError, SyntaxError, RecursionError) as exc:
            unreadable(path, exc)
            continue
        before.update(old)
        after.update(new)

    removed = defaultdict(deque)
    for name in sorted(before.keys() - after.keys()):
        removed[before[name]].append(name)
    added, moved = set(), []
    for name in sorted(after.keys() - before.keys()):
        matches = removed.get(after[name])
        if matches:
            moved.append(matches.popleft())
        else:
            added.add(name)
    edited = {name for name in before.keys() & after.keys() if before[name] != after[name]}
    return added, edited, moved


def read_suite_cpu_policy(path):
    policy = json.loads(path.read_bytes())
    advisory = policy.get("suite_cpu", {}) if isinstance(policy, dict) else None
    if not isinstance(advisory, dict):
        raise ValueError("suite_cpu policy must be an object")
    threshold = advisory.get("warning_seconds", DEFAULT_WARNING_SECONDS)
    timeout = advisory.get("measure_timeout_seconds", DEFAULT_MEASURE_TIMEOUT_SECONDS)
    if type(threshold) not in (int, float) or not 0 <= threshold < math.inf:
        raise ValueError("suite_cpu.warning_seconds must be nonnegative and finite")
    if type(timeout) not in (int, float) or not 0 < timeout < math.inf:
        raise ValueError("suite_cpu.measure_timeout_seconds must be positive and finite")
    return threshold, timeout


def measurement_command(root, names):
    script = MEASUREMENT_WORKER.relative_to(root) if MEASUREMENT_WORKER.is_relative_to(root) else MEASUREMENT_WORKER
    return [sys.executable, "-I", str(script), "--measure-tests", *sorted(names)]


def measure_new_test_cpu(root, command, names, timeout):
    if os.environ.get(MEASURE_ROOT_ENV) == str(root):
        raise ValueError("already measuring this checkout")
    posix = os.name == "posix"
    with tempfile.TemporaryDirectory(prefix="suite-cpu-home-") as home, tempfile.TemporaryFile() as output:
        env = dict(os.environ, HOME=home, USERPROFILE=home, XDG_CONFIG_HOME=home,
                   CODEX_HOME=home, CLAUDE_CONFIG_DIR=home, **{MEASURE_ROOT_ENV: str(root)})
        for key in ("T3CODE_THREAD_ID", "T3CODE_SESSION_ID", "CODEX_THREAD_ID",
                    "AGENT_ORCHESTRATION_ASSETS", "AO_PRIVATE_TERMS"):
            env.pop(key, None)
        with subprocess.Popen(command, cwd=root, env=env, stdout=output, stderr=subprocess.DEVNULL,
                              start_new_session=posix) as process:
            try:
                rc = process.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                if posix:
                    with suppress(ProcessLookupError):
                        os.killpg(process.pid, signal.SIGKILL)
                else:
                    process.kill()
                raise
        if rc:
            raise ValueError(f"test run exited {rc}")
        output.seek(0)
        lines = output.read().splitlines()
        if not lines:
            raise ValueError("test run produced no CPU data")
        measured = json.loads(lines[-1])
        timings = measured["timings"]
        total = measured["cpu"]
        suite_weights.weight_total(timings)
        if timings.keys() != names or type(total) not in (int, float) or not 0 <= total < math.inf:
            raise ValueError("test run produced incomplete CPU data")
        return timings, total


def report_recorded(report, label, names, weights):
    if names:
        recorded = math.fsum(weights.get(name, 0) for name in names)
        report.info(f"{label}: {len(names)} tests, recorded {recorded:.1f} s")


def check_suite_cpu(root, report, base, run):
    root = Path(root).resolve()
    weights_path = root / suite_weights.SUITE_WEIGHTS
    if not weights_path.is_file():
        return
    rerun = f"rerun python3 tools/repo.py check --base {shlex.quote(base)}"

    def unreadable(path, error):
        report.warning("suite-cpu", f"skipped {path!r} ({error}); action: restore readable Python at {path!r}, then {rerun}")

    try:
        commit = git_output(root, run, "merge-base", "--", base, "HEAD").strip()
        threshold, timeout = read_suite_cpu_policy(root / VERSIONS_PATH)
        weights = suite_weights.read_weights(weights_path)
        added, edited, moved = changed_methods(root, commit, run, unreadable)
    except (ArithmeticError, OSError, ValueError, RecursionError) as exc:
        report.warning("suite-cpu", f"cannot estimate test CPU ({exc}); action: fix the Git base, "
                       f"{VERSIONS_PATH}, or {suite_weights.SUITE_WEIGHTS} as reported, then {rerun}")
        return

    costs = {name: weights[name] for name in added & weights.keys()}
    total = math.fsum(costs.values())
    unweighted = added - weights.keys()
    details = ""
    if unweighted:
        command = measurement_command(root, unweighted)
        try:
            timings, measured = measure_new_test_cpu(root, command, unweighted, timeout)
        except (ArithmeticError, OSError, ValueError, TypeError, KeyError, RecursionError, subprocess.SubprocessError) as exc:
            reason = f"timed out after {timeout:g} s" if isinstance(exc, subprocess.TimeoutExpired) else str(exc)
            exact = f"cd {shlex.quote(str(root))} && " if root != Path.cwd() else ""
            report.warning("suite-cpu", f"{len(unweighted)} new tests unmeasured ({reason}); "
                           f"action: run {exact}{shlex.join(command)}")
            details = f"; {len(unweighted)} unmeasured"
        else:
            costs.update(timings)
            total += measured
            shared = max(0, measured - math.fsum(timings.values()))
            details = f"; {len(timings)} measured, shared fixtures {shared:.1f} s"
    top = sorted(costs.items(), key=lambda item: (-item[1], item[0]))[:3]
    heaviest = ", ".join(f"{name} {cost:.1f} s" for name, cost in top) or "none"
    report.info(f"suite-cpu: +{total:.1f} s ({len(added)} new tests; heaviest: {heaviest}{details})")
    report_recorded(report, "changed", edited, weights)
    report_recorded(report, "moved", moved, weights)
    if total > threshold:
        report.warning("suite-cpu", f"estimated growth exceeds suite_cpu.warning_seconds ({threshold:g} s); action: "
                       f"share a fixture or subprocess across cases, run in-process, or merge cases, then {rerun}")
