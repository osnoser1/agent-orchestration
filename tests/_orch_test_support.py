"""Shared setup and helpers for orchestration command tests."""

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from tests._isolation import run_cli, run_in_process

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS_DIR = os.path.join(REPO_ROOT, "skills", "agent-orchestration", "scripts")
ORCH = os.path.join(SCRIPTS_DIR, "orch.py")
FIXTURE_PATH = os.path.join(REPO_ROOT, "tests", "fixtures", "agy-usage-sample.json")
CATALOG_PATH = os.path.join(REPO_ROOT, "skills", "agent-orchestration", "catalog.yaml")

sys.path.insert(0, SCRIPTS_DIR)
import orch as orch  # noqa: E402



def run_orch_in_process(script, *args, cwd, env=None, **_capture_options):
    return run_in_process(orch, script, *args, cwd=cwd, env=env)


def smoke_each_command():
    """Use the real entry point once per command in a matrix of fixture calls."""
    seen = set()

    def invoke(script, *args, **kwargs):
        command = args[2] if args[0] == "--harness" else args[0]
        runner = run_orch_in_process if command in seen else run_cli
        seen.add(command)
        return runner(script, *args, **kwargs)

    return invoke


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


def _assert_none_due(tc, text):
    """`followups` with nothing due prints only its closing `action:` line."""
    lines = text.strip().splitlines()
    tc.assertEqual(len(lines), 1, text)
    tc.assertTrue(lines[0].startswith("action: no follow-up is due"), text)


def _sel(assets_path, available, **kw):
    base = dict(
        assets=assets_path,
        catalog=CATALOG_PATH,
        now="2026-11-20T21:00:00Z",
        complexity="hard",
        risk="high",
        available=available,
        ui=False,
        fail_on_low=False,
        prefer_family=None,
        fallback=None,
        below_tier=None,
        ref=None,
        implementer=None,
    )
    base.update(kw)
    return _Args(**base)


def _exh(assets_path, provider, message, group=None, model=None, now="2026-11-20T21:00:00Z"):
    return _Args(
        assets=assets_path, catalog=CATALOG_PATH, now=now, provider=provider, message=message, group=group, model=model
    )


def _fu(assets_path, now="2026-11-20T21:00:00Z", **kw):
    base = dict(
        assets=assets_path, catalog=CATALOG_PATH, now=now, available=None, due=False, add=False, done=None,
        kind=None, ref=None, needs=None, after=None, on_recovery=False,
    )
    base.update(kw)
    return _Args(**base)


def _probe(assets_path, now="2026-11-20T21:00:00Z", provider=None, init=False):
    return _Args(
        assets=assets_path, catalog=CATALOG_PATH, now=now, provider=provider,
        low_threshold=None, exhausted_threshold=None, available=None, init=init,
    )


GROUPED_AG = (
    "  - id: antigravity\n"
    "    policy: spend-first\n"
    "    status: {pst}\n"
    "{pextra}"
    "    groups:\n"
    '      - name: "Gemini Models"\n'
    "        models: [gemini-4-neon, gemini-4-hydrogen]\n"
    "        status: {gem}\n"
    "        used_percent: {gem_pct}\n"
    "        window: 7d\n"
    "        resets_at: 2026-11-21T00:13:07+00:00\n"
    '      - name: "Claude and GPT models"\n'
    "        models: [claude-opus-5-5, claude-sonnet-5-5]\n"
    "        status: exhausted\n"
    "        used_percent: 100\n"
    "        window: 7d\n"
    "        resets_at: 2026-11-27T15:59:36+00:00\n"
    "        exhausted_until: 2026-11-27T15:59:36+00:00\n"
    '      - name: "Gemini 4 Argon"\n'
    "        models: [gemini-4-argon]\n"
    "        status: {arg}\n"
    "        used_percent: {arg_pct}\n"
    "        window: 7d\n"
    "        resets_at: 2026-11-27T21:23:09+00:00\n"
)


def _grouped_ag(pst="ok", pextra="", gem="ok", gem_pct=10, arg="ok", arg_pct=0):
    return GROUPED_AG.format(pst=pst, pextra=pextra, gem=gem, gem_pct=gem_pct, arg=arg, arg_pct=arg_pct)


def _run_orch(fn, args):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = fn(args)
    return rc, buf.getvalue()


def _write_anthropic_exhausted_assets(path, ui_fallback=None):
    pref_line = f"  ui_fallback: {ui_fallback}\n" if ui_fallback else ""
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(
            "# user comment preserved\n"
            "version: 1\n"
            "updated: 2026-11-20T09:00:00+00:00\n"
            "preferences:\n"
            "  pay_per_use: never\n"
            f"{pref_line}"
            "providers:\n"
            "  - id: claude\n"
            "    policy: preserve\n"
            "    status: exhausted\n"
            "    exhausted_until: 2026-11-23T08:00:00+00:00\n"
            "  - id: antigravity\n"
            "    policy: spend-first\n"
            "    status: ok\n"
            "    groups:\n"
            '      - name: "Gemini Models"\n'
            "        models: [gemini-4-neon, gemini-4-hydrogen]\n"
            "        status: ok\n"
            "        used_percent: 30\n"
            "        window: 7d\n"
            "        resets_at: 2026-11-26T15:58:04+00:00\n"
            '      - name: "Claude and GPT models"\n'
            "        models: [claude-opus-5-5, claude-sonnet-5-5]\n"
            "        status: exhausted\n"
            "        used_percent: 100\n"
            "        window: 7d\n"
            "        resets_at: 2026-11-27T15:59:36+00:00\n"
            "  - id: codex\n"
            "    policy: normal\n"
            "    status: ok\n"
        )


ANTIGRAVITY_ULTRA = (  # an Ultra plan: Argon draws from the Gemini Models pool, at 65 %
    "version: 1\nproviders:\n"
    "  - id: antigravity\n    status: ok\n    probe: {kind: antigravity}\n    groups:\n"
    "      - name: Gemini Models\n        models: [gemini-4-neon, gemini-4-hydrogen, gemini-4-argon]\n        status: ok\n"
    "        used_percent: 65\n        window: 7d\n        resets_at: 2026-11-26T15:58:04+00:00\n"
    "      - name: Claude and GPT models\n        models: [claude-opus-5-5, claude-sonnet-5-5]\n        status: ok\n"
    "        used_percent: 10\n        window: 7d\n"
)


class _DeferExhaustFixture:
    NOW = "2026-11-22T02:00:00Z"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def _write_assets(self, text, name="assets.yaml"):
        path = os.path.join(self.tmp.name, name)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        return path

    def _defer(self, assets, **kw):
        defaults = dict(
            ref="item-1",
            role="implementer",
            complexity="standard",
            risk="medium",
            coordination=None,
            available="claudeAgent:claude-opus-5-5,codex:gpt-6-2-sol",
            implementer=None,
            ui=False,
            prefer_family=None,
            below_tier=None,
            user_hold=False,
            needs=None,
            after=None,
            on_recovery=False,
            pool_busy=None,
            pool_cap=2,
            catalog=CATALOG_PATH,
            assets=assets,
            now=self.NOW,
            full=False,
        )
        defaults.update(kw)
        return _run_orch(orch.defer_cmd, _Args(**defaults))

    def _exhaust(self, assets, provider, message, **kw):
        defaults = dict(
            provider=provider,
            message=message,
            group=None,
            model=None,
            is_self=False,
            complexity=None,
            risk=None,
            coordination=None,
            available=None,
            role=None,
            implementer=None,
            ui=False,
            below_tier=None,
            ref=None,
            schedule=None,
            catalog=CATALOG_PATH,
            assets=assets,
            now=self.NOW,
            full=False,
        )
        defaults.update(kw)
        return _run_orch(orch.exhaust, _Args(**defaults))


class _RepoPolicyFixture:
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = os.path.join(self.tmp.name, "repo")
        os.makedirs(self.repo)
        self.assets = os.path.join(self.tmp.name, "assets.yaml")

    def put(self, rel, text):
        path = os.path.join(self.repo, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        return path

    def write_assets(self, text):
        with open(self.assets, "w", encoding="utf-8") as fh:
            fh.write(text)

    def run_policy(self, check=False, full=True, assets=None):
        args = _Args(
            repo=self.repo,
            check=check,
            full=full,
            assets=assets or self.assets,
            catalog=CATALOG_PATH,
        )
        return _run_orch(orch.policy_cmd, args)


CLI_NOW = "2026-11-20T21:00:00Z"
CLI_PROVIDERS = "providers:\n  - id: antigravity\n  - id: claude\n  - id: codex\n"


def _hours_ago(hours):
    return (datetime.fromisoformat(CLI_NOW) - timedelta(hours=hours)).isoformat()


class _OrchCliFixture(unittest.TestCase):
    cli_runner = staticmethod(run_cli)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.assets, self.ledger = self.root / "assets.yaml", self.root / "ledger.jsonl"
        self.plans = self.root / "plans"
        self.plans.mkdir()
        (self.root / "AGENTS.md").write_text("## Orchestration\n- Repo-name: demo-app\n", encoding="utf-8")
        self.write_assets()

    def write_assets(self, preferences="", providers=CLI_PROVIDERS):
        settings = "preferences:\n" + preferences if preferences else ""
        self.assets.write_text("version: 1\n" + settings + providers, encoding="utf-8")

    def cli(self, *args, want=0, flags=None):
        if flags is None:
            flags = ("--assets", str(self.assets), "--ledger", str(self.ledger), "--now", CLI_NOW)
        p = self.cli_runner(ORCH, *args, *flags, cwd=self.root, capture_output=True, text=True)
        self.assertEqual(p.returncode, want, p.stdout + p.stderr)
        return p.stdout

    def seed(self, *rows):
        with open(self.ledger, "a", encoding="utf-8") as fh:
            fh.writelines(json.dumps(row) + "\n" for row in rows)

    def rows(self):
        if not self.ledger.exists():
            return []
        return [json.loads(line) for line in self.ledger.read_text(encoding="utf-8").splitlines()]
