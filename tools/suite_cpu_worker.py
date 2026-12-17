"""Measure selected unittest methods with shared class and module fixtures."""

import argparse
import contextlib
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.performance import TimedResult, getrusage, suite_cpu  # noqa: E402


def measure_selected_methods(names):
    if getrusage is None:
        print("child CPU accounting is unavailable", file=sys.stderr)
        return 1
    root = Path.cwd()
    sys.path[:0] = [str(root / "tests"), str(root)]
    with contextlib.redirect_stdout(sys.stderr):
        suite = unittest.TestLoader().loadTestsFromNames(names)
        cpu = suite_cpu()
        result = unittest.TextTestRunner(stream=sys.stderr, resultclass=TimedResult).run(suite)
        total = suite_cpu() - cpu
    timings = {name: elapsed for _, elapsed, name in result.timings}
    if not result.wasSuccessful() or result.skipped or timings.keys() != set(names):
        return 1
    print("\n" + json.dumps({"timings": timings, "cpu": total}))
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--measure-tests", nargs="+", required=True, metavar="TEST")
    sys.exit(measure_selected_methods(parser.parse_args().measure_tests))
