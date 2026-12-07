"""Shared setup and helpers for orchestration command tests."""

import contextlib
import io
import os
import subprocess
import sys
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS_DIR = os.path.join(REPO_ROOT, "skills", "agent-orchestration", "scripts")
ORCH = os.path.join(SCRIPTS_DIR, "orch.py")
CATALOG_PATH = os.path.join(REPO_ROOT, "skills", "agent-orchestration", "catalog.yaml")

sys.path.insert(0, SCRIPTS_DIR)
import orch as orch  # noqa: E402


def _Args(**kw):
    """CLI-argument stand-in. These tests assert the detailed (`--full`) output; compact output is covered in test_output_contract.py."""
    kw.setdefault("full", True)
    return mock.Mock(**kw)


def _run(fn, args):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = fn(args)
    return rc, buf.getvalue()


def _write(path, text):
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


def _hist(ledger, assets=None, ref=None, last=None, full=True, role=None):
    return _Args(ledger=ledger, assets=assets, ref=ref, last=last, now="2026-11-20T21:00:00Z", full=full, role=role)


GIT_CFG = ["-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false", "-c", "user.name=T", "-c", "user.email=t@example.com"]


def _git(root, *argv):
    p = subprocess.run(["git", *GIT_CFG, *argv], cwd=root, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
    assert p.returncode == 0, p.stdout
    return p.stdout
