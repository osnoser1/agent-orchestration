"""Estimate the CPU cost of new and edited unit test methods without running them."""

import ast
import json
import math
import os
from pathlib import Path
import shlex

from . import suite_weights
from .repo_common import VERSIONS_PATH
from .repo_versions import git_output
from .unit_shards import module_names, test_file

DEFAULT_WARNING_SECONDS = 3
POLICY_KEY = "suite_cpu.warning_seconds"


def test_methods(path, source):
    module = module_names(path)[-1]
    return {
        f"{module}.{cls.name}.{method.name}": ast.dump(method)
        for cls in ast.parse(source, filename=path).body
        if isinstance(cls, ast.ClassDef)
        for method in cls.body
        if isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef)) and method.name.startswith("test")
    }


def changed_methods(root, commit, run):
    changes = git_output(root, run, "diff", "--name-status", "--no-renames", "--diff-filter=AM", "-z",
                         commit, "--", "tests").split("\0")
    sources = {path: status == "M" for status, path in zip(changes[::2], changes[1::2])}
    untracked = git_output(root, run, "ls-files", "--others", "--exclude-standard", "-z", "--", "tests")
    sources.update(dict.fromkeys(filter(None, untracked.split("\0")), False))
    changed = set()
    for path, existed in sorted(sources.items()):
        current = root / path
        if not test_file(path) or current.is_symlink() or not current.is_file():
            continue
        before = test_methods(path, os.fsencode(git_output(root, run, "show", f"{commit}:{path}"))) if existed else {}
        after = test_methods(path, current.read_bytes())
        changed.update(name for name, method in after.items() if method != before.get(name))
    return changed


def warning_threshold(path):
    policy = json.loads(path.read_bytes())
    advisory = policy.get("suite_cpu", {}) if isinstance(policy, dict) else None
    if not isinstance(advisory, dict):
        raise ValueError("suite_cpu policy must be an object")
    value = advisory.get("warning_seconds", DEFAULT_WARNING_SECONDS)
    if type(value) not in (int, float) or not 0 <= value < math.inf:
        raise ValueError(f"{POLICY_KEY} must be nonnegative and finite")
    return value


def check_suite_cpu(root, report, base, run):
    root = Path(root)
    weights_path = root / suite_weights.SUITE_WEIGHTS
    if not weights_path.is_file():
        return
    rerun = f"rerun python3 tools/repo.py check --base {shlex.quote(base)}"
    try:
        commit = git_output(root, run, "merge-base", "--", base, "HEAD").strip()
        changed = changed_methods(root, commit, run)
        policy = root / VERSIONS_PATH
        threshold = warning_threshold(policy)
        default = suite_weights.unweighted_default(suite_weights.read_policy(policy))
        weights = suite_weights.read_weights(weights_path)
        estimates = suite_weights.estimates(weights, weights.keys() | changed, unweighted_seconds=default)
        costs = sorted(((name, estimates[name]) for name in changed), key=lambda item: (-item[1], item[0]))
        total = math.fsum(cost for _, cost in costs)
    except (ArithmeticError, OSError, ValueError, SyntaxError, RecursionError) as exc:
        report.warning("suite-cpu", f"cannot estimate test CPU ({exc}); action: fix the test source, Git base, "
                       f"or repo policy reported above, then {rerun}")
        return
    heaviest = ", ".join(f"{name} {cost:.1f} s" for name, cost in costs[:3]) or "none"
    missing = len(changed - weights.keys())
    fallback = f"; {missing} unweighted at the unit-shard default" if missing else ""
    summary = f"+{total:.1f} s ({len(costs)} new/changed tests; heaviest: {heaviest}{fallback})"
    report.info(f"suite-cpu: {summary}")
    if total > threshold:
        report.warning("suite-cpu", f"{summary} exceeds {POLICY_KEY} ({threshold:g} s); action: "
                       f"share a fixture or subprocess across cases, run in-process, or merge cases, then {rerun}")
