"""Mark unittest methods that run the real Ruff executable."""

from functools import wraps
from pathlib import Path

from tools.repo_lint import find_ruff, install_action


def requires_ruff(test):
    @wraps(test)
    def run(case):
        if not find_ruff(Path(__file__).resolve().parents[1]):
            case.fail(f"Ruff is required by {case.id()}. {install_action()}")
        return test(case)

    run.requires_ruff = True
    return run
