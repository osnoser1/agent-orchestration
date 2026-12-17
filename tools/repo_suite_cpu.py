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
from .repo_common import VERSIONS_PATH, capped
from .repo_versions import git_output
from .unit_shards import module_names, test_file

DEFAULT_WARNING_SECONDS = 3
DEFAULT_MEASURE_TIMEOUT_SECONDS = 60
MEASURE_ROOT_ENV = "AO_SUITE_CPU_MEASURE_ROOT"
MEASUREMENT_WORKER = Path(__file__).with_name("suite_cpu_worker.py").resolve()
HOME_VARIABLES = ("HOME", "USERPROFILE", "XDG_CONFIG_HOME", "CODEX_HOME", "CLAUDE_CONFIG_DIR")
SCRUB_ENV = {
    "GH_TOKEN", "GITHUB_TOKEN", "SSH_AUTH_SOCK", "T3CODE_THREAD_ID", "T3CODE_SESSION_ID", "CODEX_THREAD_ID",
    "AGENT_ORCHESTRATION_ASSETS", "AO_PRIVATE_TERMS",
}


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
    mode = advisory.get("measure", "auto")
    if mode not in ("auto", "off"):
        raise ValueError("suite_cpu.measure must be auto or off")
    return threshold, timeout, mode


def measurement_command(root, names):
    script = MEASUREMENT_WORKER.relative_to(root) if MEASUREMENT_WORKER.is_relative_to(root) else MEASUREMENT_WORKER
    return [sys.executable, "-I", str(script), "--measure-tests", *sorted(names)]


def measurement_replay(root, names):
    cd = f"cd {shlex.quote(str(root))} && " if root != Path.cwd() else ""
    home_env = " ".join(f'{key}="$measure_home"' for key in HOME_VARIABLES)
    command = shlex.join(measurement_command(root, names))
    cleanup = """trap 'rm -rf "$measure_home"' EXIT"""
    return (f"( {cd}measure_home=$(mktemp -d) && {cleanup} && "
            f'env -i PATH="$PATH" {home_env} {command} </dev/null )')


def stderr_last_line(stream):
    stream.seek(max(0, stream.seek(0, os.SEEK_END) - 4096))
    lines = stream.read().decode(errors="replace").rstrip().splitlines()
    return lines[-1].strip() if lines else ""


def measure_new_test_cpu(root, names, timeout):
    if os.environ.get(MEASURE_ROOT_ENV) == str(root):
        raise ValueError("already measuring this checkout")
    posix = os.name == "posix"
    command = measurement_command(root, names)
    with (tempfile.TemporaryDirectory(prefix="suite-cpu-home-") as home,
          tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as errors):
        env = {key: value for key, value in os.environ.items()
               if key not in SCRUB_ENV and not key.endswith(("_TOKEN", "_API_KEY"))}
        env.update(dict.fromkeys(HOME_VARIABLES, home))
        env[MEASURE_ROOT_ENV] = str(root)
        with subprocess.Popen(command, cwd=root, env=env, stdin=subprocess.DEVNULL, stdout=output, stderr=errors,
                              start_new_session=posix) as process:
            try:
                rc = process.wait(timeout=timeout)
            except subprocess.TimeoutExpired as exc:
                if posix:
                    with suppress(ProcessLookupError):
                        os.killpg(process.pid, signal.SIGKILL)
                else:
                    process.kill()
                process.wait()
                last = stderr_last_line(errors)
                raise ValueError(f"timed out after {timeout:g} s" + (f": {last}" if last else "")) from exc
        last = stderr_last_line(errors)
        if rc:
            raise ValueError(f"test run exited {rc}" + (f": {last}" if last else ""))
        output.seek(0)
        lines = output.read().splitlines()
        if not lines:
            raise ValueError(last or "test run produced no CPU data")
        try:
            measured = json.loads(lines[-1])
            timings = measured["timings"]
            total = measured["cpu"]
            skipped, mixins = set(measured["skipped"]), set(measured["mixins"])
            if not isinstance(timings, dict) or type(total) not in (int, float) or not 0 <= total < math.inf:
                raise ValueError("invalid timings or total")
            if timings:
                suite_weights.weight_total(timings)
            known = timings.keys() | skipped | mixins
            if not known <= names or len(known) != len(timings) + len(skipped) + len(mixins):
                raise ValueError("unexpected or overlapping test names")
        except (ArithmeticError, KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"invalid CPU data: {exc}" + (f"; {last}" if last else "")) from exc
        return timings, total, skipped, mixins, names - known, last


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
        threshold, timeout, mode = read_suite_cpu_policy(root / VERSIONS_PATH)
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
    if unweighted and os.environ.get("GITHUB_ACTIONS") == "true":
        estimates = suite_weights.estimates(weights, weights.keys() | unweighted)
        costs.update((name, estimates[name]) for name in unweighted)
        total = math.fsum(costs.values())
        details = f"; {len(unweighted)} estimated (CI)"
    elif unweighted and mode == "off":
        details = f"; {len(unweighted)} unmeasured (suite_cpu.measure=off)"
        report.info(f"suite-cpu: action: run {measurement_replay(root, unweighted)}")
    elif unweighted:
        try:
            timings, measured, skipped, mixins, unmeasured, reason = measure_new_test_cpu(root, unweighted, timeout)
        except (ArithmeticError, OSError, ValueError, TypeError, KeyError, RecursionError, subprocess.SubprocessError) as exc:
            unmeasured, reason = unweighted, str(exc)
        else:
            costs.update(timings)
            total += measured
            if timings:
                shared = max(0, measured - math.fsum(timings.values()))
                details = f"; {len(timings)} measured, shared fixtures {shared:.1f} s"
            for label, names in (("skipped", skipped), ("mixin-only", mixins)):
                if names:
                    report.info(f"suite-cpu: {label} at 0 s: {', '.join(capped(sorted(names), False))}")
        if unmeasured:
            report.warning("suite-cpu", f"{len(unmeasured)} new tests unmeasured ({reason or 'no timing recorded'}); "
                           f"action: run {measurement_replay(root, unmeasured)}")
            details += f"; {len(unmeasured)} unmeasured"
    top = sorted(costs.items(), key=lambda item: (-item[1], item[0]))[:3]
    heaviest = ", ".join(f"{name} {cost:.1f} s" for name, cost in top) or "none"
    report.info(f"suite-cpu: +{total:.1f} s ({len(added)} new tests; heaviest: {heaviest}{details})")
    report_recorded(report, "changed", edited, weights)
    report_recorded(report, "moved", moved, weights)
    if total > threshold:
        report.warning("suite-cpu", f"estimated growth exceeds suite_cpu.warning_seconds ({threshold:g} s); action: "
                       f"share a fixture or subprocess across cases, run in-process, or merge cases, then {rerun}")
