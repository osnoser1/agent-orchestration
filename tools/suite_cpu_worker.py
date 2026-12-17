"""Measure selected unittest methods with shared class and module fixtures."""

import argparse
import contextlib
from importlib import import_module
import json
import math
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.performance import TimedResult, getrusage, suite_cpu  # noqa: E402


def load_selected_methods(names):
    tests, skipped, mixins, errors = [], set(), set(), []
    for name in sorted(names):
        try:
            module, owner, method = name.rsplit(".", 2)
            cls = getattr(import_module(module), owner)
            if not isinstance(cls, type) or not issubclass(cls, unittest.TestCase):
                mixins.add(name)
            elif getattr(cls, "__unittest_skip__", False) or getattr(getattr(cls, method), "__unittest_skip__", False):
                skipped.add(name)
            else:
                tests.append(cls(method))
        except unittest.SkipTest:
            skipped.add(name)
        except Exception as exc:  # Match unittest's per-name discovery failure handling.
            errors.append(f"{name}: {type(exc).__name__}: {exc}")
    return unittest.TestSuite(tests), skipped, mixins, errors


def affected_methods(test, names):
    name = getattr(test, "test_case", test).id()
    if name in names:
        return {name}
    label, _, scope = name.partition(" (")
    if label in {"setUpModule", "tearDownModule", "setUpClass", "tearDownClass"} and scope.endswith(")"):
        return {candidate for candidate in names if candidate.startswith(scope[:-1] + ".")}
    return set()


def measure_selected_methods(names):
    if getrusage is None:
        print("child CPU accounting is unavailable", file=sys.stderr)
        return 1
    root = Path.cwd()
    sys.path[:0] = [str(root / "tests"), str(root)]
    names = set(names)
    with contextlib.redirect_stdout(sys.stderr):
        suite, skipped, mixins, errors = load_selected_methods(names)
        cpu = suite_cpu()
        result = unittest.TextTestRunner(stream=sys.stderr, resultclass=TimedResult).run(suite)
        total = suite_cpu() - cpu
    for test, _ in result.skipped:
        skipped.update(affected_methods(test, names))
    failures = [test for test, _ in result.errors + result.failures] + result.unexpectedSuccesses
    failed = set().union(*(affected_methods(test, names) for test in failures))
    excluded = skipped | failed
    timings = {name: elapsed for _, elapsed, name in result.timings if name not in excluded}
    excluded_cpu = math.fsum(elapsed for _, elapsed, name in result.timings if name not in timings)
    if errors:
        print(errors[-1], file=sys.stderr)
    print("\n" + json.dumps({
        "timings": timings, "cpu": max(math.fsum(timings.values()), total - excluded_cpu) if timings else 0,
        "skipped": sorted(skipped - failed), "mixins": sorted(mixins),
    }))
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--measure-tests", nargs="+", required=True, metavar="TEST")
    sys.exit(measure_selected_methods(parser.parse_args().measure_tests))
