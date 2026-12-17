"""Broken repository fixtures and the maintainer self-test."""

import enum
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

from .repo_checks import PYTHON_FLOOR, cmd_check, run_checks
from .repo_common import CAP, CHANGELOG_PATH, ORCH_SCRIPTS, SKILL_PATH, Report, capped, sh
from .repo_gate_imports import check_gate_imports
from .repo_lint import load_config
from .repo_markdown import AGENTS_MAX_LINES, SKILL_WORD_BUDGET
from .repo_pr import cmd_check_pr
from .repo_versions import git_output, release_plan


# ---------- self-test ----------
FIX_SKILL = """---
name: agent-orchestration
description: Demo skill.
compatibility: Optional helper requires Python 3.10+.
metadata:
  version: "1.0.0"
---

# Demo

See [the matrix](references/harnesses.md#harnesses) and [self](#demo).
Uses claude-sonnet-9. Pinned phrase stays here.
"""
FIX_TABLE = "## Harnesses\n\n| Harness | Notes |\n|---|---|\n| Alpha | a |\n| Beta | b |\n"
FIX_ORCH = """import argparse


POLICY_KEYS = ("Demo",)
PREFERENCE_KEYS = ("demo.limit",)


def read_config(assets):
    return _preference(assets, "demo.limit", 3)


def build_parser():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("check", "select"):
        sub.add_parser(name).add_argument("--full")
    return ap
"""
FIX_REPO = FIX_ORCH.replace('("check", "select")', '("check",)')
FIX_TERMS_PATH = "private-terms-fixture.txt"
FIX_FRAGMENT_PATH = "changes/fixture.md"
FIX_FRAGMENT = "---\nbump: patch\n---\n\n- No orchestrator-facing changes.\n"
FIX_FILES = {
    "ruff.toml": 'target-version = "py310"\n[lint]\nselect = []\n',
    "tools/lint-limits.json": '{"limits": {"*.py": 800}, "baseline": {}, "aggregates": {}}\n',
    "README.md": "# Readme\n\nThe helper requires Python 3.10+. Run `orch.py check`, `orch.py select --full` and `repo.py check`.\n\n| Harness | Path |\n|---|---|\n| Alpha | a |\n| Beta | b |\n| Others via `skills` | x |\n",
    "AGENTS.md": "# AGENTS.md\n\n- Be brief.\n",
    ".gitignore": "__pycache__/\n",
    ".claude-plugin/plugin.json": '{\n  "name": "demo",\n  "version": "1.0.0"\n}\n',
    "skills/agent-orchestration/SKILL.md": FIX_SKILL,
    CHANGELOG_PATH: "# Orchestrator changelog\n\n## 1.0.0\n\n- First release.\n",
    "skills/agent-orchestration/references/harnesses.md": "# Harnesses\n\n" + FIX_TABLE,
    "skills/agent-orchestration/references/repo-policy.md": "## Contract\n\n| `Demo` | Example field |\n",
    "skills/agent-orchestration/assets/assets.example.yaml": "preferences:\n  demo:\n    limit: 3\nproviders: []\n",
    "skills/agent-orchestration/catalog.yaml": "version: 1\nmodels:\n  - id: claude-sonnet-9\n    name: Sonnet\n    family: anthropic\n",
    "skills/agent-orchestration/scripts/orch.py": FIX_ORCH,
    "skills/agent-orchestration/scripts/orch_cli.py": 'CLI_DESCRIPTION = "Helper requires Python 3.10+."\n',
    "tools/repo.py": FIX_REPO,
    "tools/harnesses.json": '["Alpha", "Beta"]\n',
    "tools/model-id-allowlist.json": "[]\n",
    "tools/versions.json": json.dumps({
        "files": [
            {"file": ".claude-plugin/plugin.json", "pattern": '"version":\\s*"([^"]+)"'},
            {"file": "skills/agent-orchestration/SKILL.md", "pattern": '^  version:\\s*"([^"]+)"\\s*$'},
        ],
        "guarded_paths": ["skills/agent-orchestration/", ".claude-plugin/"],
    }),
    "tools/pinned-rules.json": json.dumps([{"file": "skills/agent-orchestration/SKILL.md", "phrase": "Pinned phrase   stays here.", "source": "#0 v0"}]),
}


def write_fixture(root):
    for rel, text in FIX_FILES.items():
        path = os.path.join(root, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="") as fh:
            fh.write(text)


def pr_recovery_scenario():
    """Exercise the pinned upstream recovery adapter without network access."""
    import subprocess

    node = shutil.which("node")
    if node is None:
        return "skip"
    script = Path(__file__).resolve().parent.parent / ".github/swarmready/ci-recovery/contract.test.mjs"
    try:
        result = subprocess.run([node, str(script)], capture_output=True, text=True, timeout=30, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return "could not run the CI recovery contract; install Node.js 22.17+ and rerun python3 tools/repo.py behaviour"
    if result.returncode:
        return "CI recovery contract failed; run node .github/swarmready/ci-recovery/contract.test.mjs"
    return "pass"


def release_queue_scenario():
    """Replay a release after a queued fragment, then inject a release-only edit."""
    with tempfile.TemporaryDirectory(prefix="ao-release-queue-") as folder:
        root = Path(folder)
        write_fixture(root)
        _write(root, FIX_FRAGMENT_PATH, FIX_FRAGMENT)
        _git_repo(root)

        def git(*args):
            return git_output(root, sh, *GIT_FIXTURE_CFG, *args).strip()

        cut = git("rev-parse", "HEAD")
        _, replacements, consumed = release_plan(root, cut)
        for path, content in replacements.items():
            _write(root, path, content)
        for path in consumed:
            (root / path).unlink()
        git("add", "-A")
        git("commit", "-qm", "Release v1.0.1", "-m", f"Release-Cut: {cut}")
        release = git("rev-parse", "HEAD")

        git("switch", "-q", "--detach", cut)
        ahead = "changes/next.md"
        _write(root, ahead, FIX_FRAGMENT.replace("patch", "minor"))
        _append(root, SKILL_PATH + "SKILL.md", "\nClarify existing guidance.\n")
        git("add", "-A")
        git("commit", "-qm", "Add the next release's fragment")
        base = git("rev-parse", "HEAD")
        git("merge", "-q", "--no-ff", "-m", "Merge group", release)
        for group_base in (base, cut):
            errors = run_checks(root, base=group_base, merge_group=True).errors
            if errors:
                return "; ".join(errors)
        if release_plan(root, "HEAD")[2] != [ahead]:
            return "the fragment ahead of the release was not kept for the next release"
        _write(root, "unexpected.txt", "Non-mechanical release change\n")
        git("add", "-A")
        git("commit", "--amend", "--no-edit", "-q")
        if not run_checks(root, base=base).errors:
            return "the merge group accepted a non-mechanical release edit"
        git("reset", "--hard", base)
        git("merge", "--squash", release)
        git("commit", "-qm", f"Release v1.0.1 (cut {cut}) (#1)")
        errors = run_checks(root, base=cut, merge_group=True).errors
        if errors:
            return "; ".join(errors)
        if not run_checks(root, base=cut).errors:
            return "a standalone PR claimed its own changes were ahead in the merge queue"
        git("switch", "-q", "--detach", release)
        _write(root, "unexpected.txt", "Non-mechanical edit on the original release branch\n")
        git("add", "-A")
        git("commit", "--amend", "--no-edit", "-q")
        tampered = git("rev-parse", "HEAD")
        git("switch", "-q", "--detach", base)
        git("merge", "-q", "--no-ff", "-m", "Merge tampered release", tampered)
        if not run_checks(root, base=cut, merge_group=True).errors:
            return "the merge group accepted a non-mechanical edit on the original release branch"
        git("switch", "-q", "--detach", base)
        _append(root, FIX_FRAGMENT_PATH, "- Temporarily change a consumed fragment.\n")
        git("commit", "-qam", "Edit a release input")
        git("revert", "--no-edit", "HEAD")
        git("merge", "-q", "--no-ff", "-m", "Merge over a reverted release input", release)
        if not run_checks(root, base=cut, merge_group=True).errors:
            return "the merge group accepted a protected base edit that was later reverted"
    return "pass"


def _edit(root, rel, old, new):
    path = os.path.join(root, rel)
    with open(path, encoding="utf-8", newline="") as fh:
        text = fh.read()
    assert old in text, "fixture edit %r not found in %s" % (old, rel)
    with open(path, "w", encoding="utf-8", newline="") as fh:
        fh.write(text.replace(old, new, 1))


def _write(root, rel, text):
    os.makedirs(os.path.dirname(os.path.join(root, rel)), exist_ok=True)
    with open(os.path.join(root, rel), "w", encoding="utf-8", newline="") as fh:
        fh.write(text)


def _append(root, rel, extra):
    with open(os.path.join(root, rel), "a", encoding="utf-8", newline="") as fh:
        fh.write(extra)


GIT_FIXTURE_CFG = [  # keep the fixture repo independent of the caller's git config and hooks
    "-c", "user.name=fixture", "-c", "user.email=fixture@example.com",
    "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null",
]


def _git_repo(root, init_args=()):
    for argv in (["git", "init", "-q"] + list(init_args), ["git", "add", "-A"], ["git"] + GIT_FIXTURE_CFG + ["commit", "-q", "-m", "base"]):
        rc, out = sh(argv, root)
        assert rc == 0, "git fixture setup failed: %s" % out


def self_test_cases():
    """(name, expected rule or None for 'must pass', mutation, base-ref)."""
    words = "word " * (SKILL_WORD_BUDGET + 1)
    return [
        ("baseline fixture passes", None, lambda r: None, None),
        ("hot path bypasses the shared reader", "hot-path",
         lambda r: (_write(r, SKILL_PATH + "scripts/orch_dispatch_select.py",
                           'def select(core, path):\n    return core._sibling_module("orch_helper").read(core, path)\n'),
                    _write(r, SKILL_PATH + "scripts/orch_helper.py",
                           "def read(core, path):\n    return list(core._ledger_entries(path))\n")), None),
        ("new module scans while holding a write lock", "locked-scan",
         lambda r: _write(r, SKILL_PATH + "scripts/orch_new_writer.py",
                          "def write(core, path):\n    with core._file_lock(path):\n"
                          "        return list(core._ledger_lines(path))\n"), None),
        ("new backend scan while holding a write lock", "locked-scan",
         lambda r: _write(r, SKILL_PATH + "scripts/orch_new_writer.py",
                          "def write(store):\n    with store.both_locks():\n"
                          "        return list(store.iter_decisions())\n"), None),
        ("version files disagree", "version", lambda r: _edit(r, ".claude-plugin/plugin.json", "1.0.0", "1.0.1"), None),
        ("--base without git history", "version-git", lambda r: None, "origin/main"),
        ("version not X.Y.Z", "version", lambda r: _edit(r, ".claude-plugin/plugin.json", "1.0.0", "v1"), None),
        ("guarded file changed without a fragment", "fragment",
         lambda r: (_git_repo(r), _append(r, SKILL_PATH + "SKILL.md", "More text.\n")), "HEAD"),
        ("guarded file changed with a fragment", None,
         lambda r: (_git_repo(r), _append(r, SKILL_PATH + "SKILL.md", "More text.\n"),
                    _write(r, FIX_FRAGMENT_PATH, FIX_FRAGMENT)), "HEAD"),
        ("guarded file changed with an invalid fragment", "fragment",
         lambda r: (_git_repo(r), _append(r, SKILL_PATH + "SKILL.md", "More text.\n"),
                    _write(r, FIX_FRAGMENT_PATH, FIX_FRAGMENT.replace("patch", "fix"))), "HEAD"),
        ("ordinary PR changes a version", "fragment",
         lambda r: (_git_repo(r), _edit(r, ".claude-plugin/plugin.json", "1.0.0", "1.0.1"),
                    _edit(r, SKILL_PATH + "SKILL.md", '"1.0.0"', '"1.0.1"'),
                    _write(r, FIX_FRAGMENT_PATH, FIX_FRAGMENT)), "HEAD"),
        ("shipped file renamed away (--base)", "fragment",
         lambda r: (_git_repo(r), sh(["git", "mv", SKILL_PATH + "references/harnesses.md", "moved.md"], r)), "HEAD"),
        ("unshipped file changed (--base)", None, lambda r: (_git_repo(r), _append(r, "README.md", "\nMore.\n")), "HEAD"),
        ("harness registry unsorted", "harness", lambda r: _edit(r, "tools/harnesses.json", '["Alpha", "Beta"]', '["Beta", "Alpha"]'), None),
        ("README table drops a harness", "harness", lambda r: _edit(r, "README.md", "| Beta | b |\n", ""), None),
        ("README table out of order", "harness",
         lambda r: _edit(r, "README.md", "| Alpha | a |\n| Beta | b |", "| Beta | b |\n| Alpha | a |"), None),
        ("matrix has an extra harness", "harness",
         lambda r: _edit(r, "skills/agent-orchestration/references/harnesses.md", "| Beta | b |\n", "| Beta | b |\n| Gamma | g |\n"), None),
        ("broken relative link", "links", lambda r: _append(r, "README.md", "\n[x](docs/missing.md)\n"), None),
        ("broken anchor", "links", lambda r: _append(r, "README.md", "\n[x](skills/agent-orchestration/SKILL.md#nope)\n"), None),
        ("dangling section pointer", "pointers",
         lambda r: _append(r, "README.md", "\n(`references/harnesses.md`, **No Such Section**)\n"), None),
        ("dangling anchor pointer", "pointers", lambda r: _append(r, "AGENTS.md", "\nSee references/harnesses.md#nope.\n"), None),
        ("section pointers that resolve pass", None,
         lambda r: _append(r, "skills/agent-orchestration/SKILL.md",
                           "\n(`references/harnesses.md`, **`harnesses`**, step 1) and `references/harnesses.md#harnesses`.\n"), None),
        ("link inside code is ignored", None, lambda r: _append(r, "README.md", "\n`[x](docs/missing.md)`\n"), None),
        ("SKILL.md over word budget", "budget", lambda r: _append(r, "skills/agent-orchestration/SKILL.md", words), None),
        ("AGENTS.md over line limit", "budget", lambda r: _append(r, "AGENTS.md", "- line\n" * AGENTS_MAX_LINES), None),
        ("absolute home path", "leak", lambda r: _append(r, "README.md", "\nSee /home/alice/notes.\n"), None),
        ("macOS home path", "leak", lambda r: _append(r, "README.md", "\nSee /Users/alice/notes.\n"), None),
        ("email address", "leak", lambda r: _append(r, "README.md", "\nMail alice@corp.com.\n"), None),
        ("private term in a tracked file", "private-terms",
         lambda r: (_git_repo(r), _append(r, "README.md", "\nexample-private.account\n"),
                    _write(r, FIX_TERMS_PATH, "example-private.account\n")), None),
        ("noreply and example emails pass", None,
         lambda r: _append(r, "README.md", "\nnoreply@anthropic.com bob@example.com\n"), None),
        ("unknown model id", "model", lambda r: _append(r, "README.md", "\nUse claude-opus-9-9.\n"), None),
        ("allowlisted model id passes", None,
         lambda r: (_append(r, "README.md", "\nUse claude-opus-9-9.\n"),
                    _edit(r, "tools/model-id-allowlist.json", "[]", '["claude-opus-9-9"]')), None),
        ("pinned phrase removed", "pinned", lambda r: _edit(r, "skills/agent-orchestration/SKILL.md", "Pinned phrase stays here.", "Gone."), None),
        ("pinned file missing", "pinned", lambda r: os.remove(os.path.join(r, "skills/agent-orchestration/SKILL.md")), None),
        ("doc names an unknown subcommand", "cli", lambda r: _append(r, "AGENTS.md", "\nRun `orch.py nope`.\n"), None),
        ("doc names an unknown flag", "cli", lambda r: _append(r, "AGENTS.md", "\nRun `orch.py check --bogus`.\n"), None),
        ("fenced command with an unknown flag", "cli",
         lambda r: _append(r, "AGENTS.md", "\n```bash\npython3 tools/repo.py check \\\n  --bogus\n```\n"), None),
        ("flags are checked per mention", None,
         lambda r: _append(r, "AGENTS.md", "\nRun `orch.py check --full`, then `orch.py select --full`; `--bogus` outside a mention is ignored.\n"), None),
        ("subcommand missing from README", "cli",
         lambda r: _edit(r, "README.md", ", `orch.py select --full`", ""), None),
        ("renamed turn comparison", "run-identity",
         lambda r: _append(r, SKILL_PATH + "scripts/orch.py", '\ndef match(row, t):\n    turn = row.get("run_id")\n    return turn == t\n'), None),
        ("raw turn alphabet", "run-identity",
         lambda r: _append(r, SKILL_PATH + "scripts/orch.py", '\ndef valid(row):\n    return core.RUN_ID.fullmatch(row["worker_run"])\n'), None),
        ("raw worker turn comparison", "run-identity",
         lambda r: _append(r, SKILL_PATH + "scripts/orch.py", '\ndef matches(row, turn):\n    return row.get("worker_run") == turn\n'), None),
        ("string literal cannot exempt a comparison", "run-identity",
         lambda r: _append(r, SKILL_PATH + "scripts/orch.py", '\ndef changed(run, t):\n    return run == t or "# run-identity-exempt: "\n'), None),
        ("snapshot exemption does not cover a second comparison", "run-identity",
         lambda r: _append(r, SKILL_PATH + "scripts/orch.py", '\ndef changed(run, past_run, row, t):\n'
                           '    # run-identity-exempt: snapshot\n    return past_run == run and row["run_id"] == t\n'), None),
        ("snapshot exemption cannot cover a chain", "run-identity",
         lambda r: _append(r, SKILL_PATH + "scripts/orch.py", '\ndef changed(run, past_run, t):\n'
                           '    return past_run == run == t  # run-identity-exempt: snapshot\n'), None),
        ("turn comparison exempted without a reason", "run-identity",
         lambda r: _append(r, SKILL_PATH + "scripts/orch.py",
                           '\ndef changed(row, turn):\n    # run-identity-exempt:\n    return row.get("run_id") != turn\n'), None),
        ("turn comparison exempted one line too early", "run-identity",
         lambda r: _append(r, SKILL_PATH + "scripts/orch.py", '\ndef changed(row, turn):\n    # run-identity-exempt: snapshot\n'
                           '    seen = row.get("run_id")\n    return seen != turn\n'), None),
        ("snapshot comparison with a stated exemption passes", None,
         lambda r: _append(r, SKILL_PATH + "scripts/orch.py",
                           '\ndef changed(row, turn):\n    # run-identity-exempt: any snapshot change restarts the clock\n'
                           '    first = row.get("run_id") != turn\n'
                           '    return first or row.get("worker_run") != turn  # run-identity-exempt: snapshot change\n'), None),
        ("unregistered preference", "knobs",
         lambda r: _append(r, SKILL_PATH + "scripts/orch.py", '\ndef lookup(a):\n    return _preference(a, "demo.missing", 3)\n'), None),
        ("undocumented preference", "knobs",
         lambda r: _edit(r, SKILL_PATH + "assets/assets.example.yaml", "    limit: 3\n", ""), None),
        ("preference overlaps nested keys", "knobs",
         lambda r: (_edit(r, SKILL_PATH + "scripts/orch.py", 'PREFERENCE_KEYS = ("demo.limit",)', 'PREFERENCE_KEYS = ("demo", "demo.limit")'),
                    _append(r, SKILL_PATH + "scripts/orch.py", '\ndef lookup(a):\n    return _preference(a, "demo", {})\n')), None),
        ("raw access bypasses preference registry", "knobs",
         lambda r: _append(r, "skills/agent-orchestration/scripts/orch.py", '\ndef defaults(data):\n    return data["preferences"]\n'), None),
        ("dynamic preference key bypasses source check", "knobs",
         lambda r: _append(r, "skills/agent-orchestration/scripts/orch.py", '\ndef lookup(data, key):\n    return _preference(data, key)\n'), None),
        ("unchecked preference path access", "knobs",
         lambda r: _append(r, "skills/agent-orchestration/scripts/orch.py", '\ndef lookup(data):\n    return _preference_value(data, "demo.anything")\n'), None),
        ("registered preference is unused", "knobs",
         lambda r: (_edit(r, SKILL_PATH + "scripts/orch.py", 'PREFERENCE_KEYS = ("demo.limit",)', 'PREFERENCE_KEYS = ("demo.limit", "demo.unused")'),
                    _edit(r, SKILL_PATH + "assets/assets.example.yaml", "    limit: 3", "    limit: 3\n    unused: false")), None),
        ("unused documented preference", "knobs",
         lambda r: _edit(r, "skills/agent-orchestration/assets/assets.example.yaml", "    limit: 3", "    limit: 3\n    unused: false"), None),
        ("commented opt-in preference with inline help", None,
         lambda r: _edit(r, SKILL_PATH + "assets/assets.example.yaml", "    limit: 3", "    # limit: 3  # Enable a limit"), None),
        ("preference example ignores prose comments", None,
         lambda r: _edit(r, "skills/agent-orchestration/assets/assets.example.yaml", "    limit: 3", "    limit: 3\n  # note: prose"), None),
        ("policy reference ignores fenced tables", None,
         lambda r: _append(r, "skills/agent-orchestration/references/repo-policy.md", "```md\n| `Unused` | Code sample |\n```\n"), None),
        ("undocumented policy field", "knobs",
         lambda r: _edit(r, "skills/agent-orchestration/scripts/orch.py", 'POLICY_KEYS = ("Demo",)', 'POLICY_KEYS = ("Demo", "Missing")'), None),
        ("unused documented policy field", "knobs",
         lambda r: _append(r, "skills/agent-orchestration/references/repo-policy.md", "| `Unused` | Example field |\n"), None),
        ("step without a Done when", "done-when",
         lambda r: _append(r, "skills/agent-orchestration/SKILL.md", "\n## 1. Step\nDo it.\n"), None),
        ("step with a Done when", None,
         lambda r: _append(r, "skills/agent-orchestration/SKILL.md", "\n## 1. Step\nDo it.\n\n*Done when*: done.\n"), None),
        ("reference procedure without a Done when", "done-when",
         lambda r: _append(r, "skills/agent-orchestration/references/harnesses.md", "\n## Steps\n1. One.\n2. Two.\n"), None),
        ("reference procedure with a Done when", None,
         lambda r: _append(r, "skills/agent-orchestration/references/harnesses.md", "\n## Steps\n1. One.\n2. Two.\n\n*Done when*: done.\n"), None),
        ("exempt lookup list passes", None,
         lambda r: (_append(r, "skills/agent-orchestration/references/harnesses.md", "\n## Ranking\n1. One.\n2. Two.\n"),
                    _write(r, "tools/done-when-exempt.json", '{"skills/agent-orchestration/references/harnesses.md": ["Ranking"]}')), None),
        ("stale done-when exemption", "done-when",
         lambda r: _write(r, "tools/done-when-exempt.json", '{"skills/agent-orchestration/references/harnesses.md": ["Gone"]}'), None),
        ("no skills at all", "skills", lambda r: os.remove(os.path.join(r, "skills/agent-orchestration/SKILL.md")), None),
    ]


def pr_self_test_cases():
    complete = "## Generality\nAny provider.\n## Configurability\n`limit` defaults to 3.\n## Determinism\n`orch.py` counts rows.\n## Verification\nOffline checks passed.\n## Not verified\nNo gaps."
    return [
        ("PR outside published skill", "", "", 0),
        ("PR body is complete", complete, "orch.py", 0),
        ("PR body can quote an HTML comment delimiter", "## Summary\nQuote `<!--` literally.\n" + complete, "orch.py", 0),
        ("PR body can show a delimiter in fenced code", "## Summary\n```html\n<!--\n```\n" + complete, "orch.py", 0),
        ("unclosed PR comment does not erase later sections", "## Summary\n<!-- draft\n" + complete + "\n<!-- note -->", "orch.py", 0),
        ("PR ignores headings in HTML comments", "<!--\n" + complete + "\n-->", "orch.py", 1),
        ("PR section ends at a level-one heading", complete.replace("`orch.py` counts rows.", "# Verification\nAll checks pass."), "orch.py", 1),
        ("PR section is missing", complete.replace("## Generality", "## Other"), "orch.py", 1),
        ("PR section is empty", complete.replace("Any provider.", ""), "orch.py", 1),
        ("PR section has template comment", complete.replace("Any provider.", "<!-- Describe generality. -->"), "orch.py", 1),
        ("PR section has placeholder", complete.replace("Any provider.", "- TBD"), "orch.py", 1),
        ("PR section has empty code block", complete.replace("Any provider.", "```yaml\n```"), "orch.py", 1),
        ("PR section documents defaults in YAML", complete.replace("`limit` defaults to 3.", "```yaml\nlimit: 3\n```"), "orch.py", 0),
        ("PR section is only a code example", "```md\n" + complete + "\n```", "orch.py", 1),
    ]


def suite_cpu_warning_scenario():
    with tempfile.TemporaryDirectory(prefix="repo-suite-cpu-") as tmp:
        write_fixture(tmp)
        path = "tests/test_sample.py"
        name = "test_sample.Sample.test_changed"
        _write(tmp, path, "class Sample:\n    def test_changed(self): return 1\n")
        new_name = "test_sample.Sample.test_added"
        _write(tmp, "tools/suite-weights.json", json.dumps({name: 12.0, new_name: 6.5}))
        _git_repo(tmp)
        _edit(tmp, path, "return 1", "return 2")
        _append(tmp, path, "    def test_added(self): return 1\n")
        lines = []
        rc = cmd_check(tmp, "HEAD", out=lines.append)
        ci_label = "; 1 estimated (CI)" if os.environ.get("GITHUB_ACTIONS") == "true" else ""
        summary = f"suite-cpu: +6.5 s (1 new tests; heaviest: {new_name} 6.5 s{ci_label})"
        warning = next((line for line in lines if line.startswith("warning: suite-cpu:")), "")
        if (rc == 0 and summary in lines and "changed: 1 tests, recorded 12.0 s" in lines
                and "action: share a fixture" in warning and lines[-1].startswith("ok:")):
            return "pass"
        return "expected a suite CPU warning and a successful check decision"


def headroom_self_tests():
    """Exercise the public check output with tracked and untracked fixture files."""
    for name, initial, changed, percent, expected in (
        ("touched above threshold", 91, True, None, True),
        ("touched below threshold", 89, True, None, False),
        ("untouched above threshold", 91, False, None, False),
        ("threshold equality stays silent", 90, True, None, False),
        ("configured threshold", 81, True, 80, True),
        ("deleted file", 91, "deleted", None, False),
        ("file outside globs", 91, "outside", None, False),
    ):
        with tempfile.TemporaryDirectory(prefix="repo-headroom-selftest-") as tmp:
            write_fixture(tmp)
            config = {"limits": {"*.py": 100}, "baseline": {}, "aggregates": {}}
            if percent is not None:
                config["headroom_percent"] = percent
            _write(tmp, "tools/lint-limits.json", json.dumps(config))
            rel = "large.txt" if changed == "outside" else "large.py"
            _write(tmp, rel, "# line\n" * initial)
            _git_repo(tmp)
            if changed == "deleted":
                os.remove(os.path.join(tmp, rel))
            elif changed:
                _edit(tmp, rel, "# line", "# changed")
            lines = []
            rc = cmd_check(tmp, "HEAD", out=lines.append)
            warnings = [line for line in lines if line.startswith("warning: line-headroom:")]
            wanted = (f"warning: line-headroom: large.py: {initial} lines, limit 100; action: "
                      "split large.py by responsibility in a separate refactor PR before adding code")
            good = rc == 0 and warnings == ([wanted] if expected else []) and lines[-1].startswith("ok:")
            yield name, good, lines


def invalid_headroom_self_tests():
    for value in ("90", 101, True):
        with tempfile.TemporaryDirectory(prefix="repo-invalid-headroom-") as tmp:
            write_fixture(tmp)
            config = {"limits": {"*.py": 100}, "baseline": {}, "aggregates": {}, "headroom_percent": value}
            source = json.dumps(config)
            _write(tmp, "tools/lint-limits.json", source)
            _git_repo(tmp)
            try:
                load_config(source)
                rejected = False
            except ValueError as exc:
                rejected = "headroom_percent" in str(exc)
            lines = []
            rc = cmd_check(tmp, "HEAD", out=lines.append)
            warning = ("warning: line-headroom: cannot use tools/lint-limits.json: "
                       "headroom_percent must be a number from 0 to 100; action: "
                       "fix the reported entry in tools/lint-limits.json, then rerun python3 tools/repo.py check --base HEAD")
            yield f"invalid headroom {value!r}", rejected and rc == 0 and warning in lines, lines


def headroom_cap_self_test():
    report = Report()
    for index in range(CAP + 2):
        report.warning("line-headroom", f"file-{index}: action: split file-{index}")
    compact, full = report.render_compact(), report.render_compact(full=True)
    good = len(compact) == CAP + 1 and compact[-1] == "… 2 more (rerun with --full)" and len(full) == CAP + 2
    return "headroom warnings capped", good, compact


def gate_import_self_tests():
    contract = "orch_gate_contract"
    rule = "orch_gate_rule_budget"
    core = "orch_gate_core"
    frame_attributes = (
        "gi_frame", "gi_code", "cr_frame", "cr_code", "ag_frame", "ag_code",
        "f_back", "f_builtins", "f_globals", "f_locals", "f_code", "tb_frame", "tb_next",
        "co_code", "co_consts", "func_globals",
    )
    cases = [
        ("no gate modules", {}, ()),
        ("pure import matrix", {
            contract: "from dataclasses import dataclass\nfrom collections.abc import Callable\n",
            rule: f"import re\nfrom {contract} import dataclass\n",
            core: f"import {rule}\nfrom {contract} import dataclass\n",
        }, ()),
        ("direct dependency", {rule: "import os\n"}, ((rule, 1, "import os"),)),
        ("aliased dependency", {rule: "import subprocess as proc\n"}, ((rule, 1, "import subprocess as proc"),)),
        ("from dependency", {rule: "from os import environ as env\n"}, ((rule, 1, "from os import environ as env"),)),
        ("relative dependency", {rule: f"from .{contract} import Verdict\n"},
         ((rule, 1, f"from .{contract} import Verdict"),)),
        ("relative import without module", {rule: f"from . import {contract}\n"},
         ((rule, 1, f"from . import {contract}"),)),
        ("indirect dependency", {
            rule: "import helper\n", "helper": "import utility\n", "utility": "import helper\nimport os\n",
        }, ((rule, 1, "import helper"),)),
        ("production dependency", {
            rule: "import production\n", "production": "import os\nimport subprocess\n",
        }, ((rule, 1, "import production"),)),
        ("multiple forbidden imports in one statement", {
            rule: "import production, helper\n", "production": "import os\n", "helper": "import sys\n",
        }, ((rule, 1, "import production, helper"),)),
        ("helper inherits rule policy", {
            core: f"import {rule}\n", rule: "import helper\n",
            "helper": "import orch_gate_rule_coverage\n", "orch_gate_rule_coverage": "",
        }, ((rule, 1, "import helper"),)),
        ("module loader", {rule: "load = __import__\nload('os')\n"}, ((rule, 1, "__import__"),)),
        ("importlib loader", {rule: "from importlib import import_module as load\nload('os')\n"},
         ((rule, 1, "from importlib import import_module as load"),)),
        ("reflected module", {rule: "import re\nmodule = re\ngetattr(module, name)\n"}, ((rule, 3, "getattr"),)),
        ("star import", {rule: "from typing import *\n"}, ((rule, 1, "from typing import *"),)),
        ("conditional import", {rule: "if condition:\n    import re\n"}, ((rule, 2, "import re"),)),
        ("optional rule import", {core: f"try:\n    import {rule} as budget\nexcept ImportError:\n    budget = None\n"}, ()),
        ("optional stdlib import with multiple names", {
            rule: "try:\n    from re import compile as pattern, escape\nexcept ImportError:\n    pattern = escape = None\n",
        }, ()),
        ("optional import of disallowed dependency", {
            core: "try:\n    import os\nexcept ImportError:\n    os = None\n",
        }, ((core, 2, "import os"),)),
        ("optional import handler imports", {
            core: "try:\n    import re\nexcept ImportError:\n    re = None\n    import os\n",
        }, ((core, 2, "import re"), (core, 5, "import os"))),
        ("optional import body contains a statement", {
            core: "try:\n    import re\n    pass\nexcept ImportError:\n    re = None\n",
        }, ((core, 2, "import re"),)),
        ("optional import handler contains a statement", {
            core: "try:\n    import re\nexcept ImportError:\n    re = None\n    pass\n",
        }, ((core, 2, "import re"),)),
        ("try import", {core: "try:\n    import re\nexcept ImportError:\n    pass\n"}, ((core, 2, "import re"),)),
        ("try with wrong exception", {core: "try:\n    import re\nexcept Exception:\n    re = None\n"},
         ((core, 2, "import re"),)),
        ("try with extra assignment", {core: "try:\n    import re\nexcept ImportError:\n    re = other = None\n"},
         ((core, 2, "import re"),)),
        ("try with else", {core: "try:\n    import re\nexcept ImportError:\n    re = None\nelse:\n    pass\n"},
         ((core, 2, "import re"),)),
        ("nested optional import", {core: "def load():\n    try:\n        import re\n    except ImportError:\n        re = None\n"},
         ((core, 3, "import re"),)),
        ("function import", {contract: "def helper():\n    import re\n"}, ((contract, 2, "import re"),)),
        ("rule imports core", {rule: f"import {core}\n", core: f"import {rule}\n"}, ((rule, 1, f"import {core}"),)),
        ("rule imports rule", {rule: "import orch_gate_rule_coverage\n", "orch_gate_rule_coverage": ""},
         ((rule, 1, "import orch_gate_rule_coverage"),)),
        ("contract imports rule", {contract: f"import {rule}\n", rule: ""}, ((contract, 1, f"import {rule}"),)),
        ("stdlib shadow", {rule: "import re\n", "re": "import os\n"}, ((rule, 1, "import re"),)),
        ("stdlib re-export of sys", {rule: "from typing import sys\n"}, ((rule, 1, "from typing import sys"),)),
        ("stdlib re-export of inspect", {rule: "from dataclasses import inspect\n"},
         ((rule, 1, "from dataclasses import inspect"),)),
        ("stdlib re-export of a module alias", {rule: "from enum import external_module\n"},
         ((rule, 1, "from enum import external_module"),)),
        ("stdlib attribute chain", {rule: "import typing as t\nmod = t\nmod.sys.modules\n"}, ((rule, 3, "mod.sys"),)),
        ("stdlib package private attribute", {rule: "import collections.abc\ncollections._sys\n"},
         ((rule, 2, "collections._sys"),)),
        ("function globals attribute", {rule: "f.__globals__\n"}, ((rule, 1, "f.__globals__"),)),
        ("object reflection chain", {rule: "().__class__.__base__.__subclasses__()\n"},
         tuple((rule, 1, access) for access in (
             "().__class__", "().__class__.__base__", "().__class__.__base__.__subclasses__",
         ))),
        ("literal dunder reflection", {rule: "getattr(f, '__globals__')\nsetattr(f, '__name__', v)\ndelattr(f, '__name__')\n"},
         ((rule, 1, "getattr"), (rule, 2, "setattr"), (rule, 3, "delattr"))),
        ("inherited constructor and post-init", {contract:
         "class Value(Base):\n"
         "    def __new__(cls, value):\n        return super().__new__(cls, value)\n"
         "    def __post_init__(self):\n        super().__post_init__()\n        super(Value, self).__post_init__()\n"}, ()),
        ("other constructor access", {contract: "Value.__new__(Value)\nctor = super().__new__\nsuper(Value, self).__new__(Value)\n"},
         ((contract, 1, "Value.__new__"), (contract, 2, "super().__new__"),
          (contract, 3, "super(Value, self).__new__"))),
        ("other inherited dunder", {contract: "class Value(Base):\n    def __post_init__(self):\n        super().__getattribute__('x')\n"},
         ((contract, 3, "super().__getattribute__"),)),
        ("contract normalizes its own instance", {contract:
         "class Value:\n"
         "    def __new__(instance, value):\n        object.__setattr__(instance, 'value', value)\n"
         "    def __post_init__(this, /):\n        if this.value:\n            object.__setattr__(this, 'value', 1)\n"},
         ((contract, 3, "object.__setattr__"),)),
        ("contract rejects object aliases", {contract:
         "o = object\nclass Value:\n    def __post_init__(self):\n        o.__setattr__(self, 'value', 1)\n"},
         ((contract, 4, "o.__setattr__"),)),
        ("core and rules cannot normalize instances", {
            module: "class Value:\n    def __post_init__(self):\n        object.__setattr__(self, 'value', 1)\n"
            for module in (rule, core)
        }, ((rule, 3, "object.__setattr__"), (core, 3, "object.__setattr__"))),
        ("contract write must be inside a normalizer method", {contract:
         "def __post_init__(self):\n    object.__setattr__(self, 'value', 1)\n"
         "class Value:\n    def update(self):\n        object.__setattr__(self, 'value', 1)\n"
         "    def __post_init__(self):\n        def helper(self):\n            object.__setattr__(self, 'value', 1)\n"
         "    def __new__(cls, init=object.__setattr__(cls, 'value', 1)):\n        pass\n"},
         tuple((contract, line, "object.__setattr__") for line in (2, 5, 8, 9))),
        ("contract write requires a direct call on its first parameter", {contract:
         "class Value:\n    def __post_init__(this, other):\n"
         "        object.__setattr__(other, 'value', 1)\n"
         "        object.__setattr__(this.child, 'value', 1)\n"
         "        write = object.__setattr__\n"
         "        object.__setattr__(this, *args)\n"
         "        object.__setattr__(this, 'value', value=1)\n"
         "        [object.__setattr__(this, 'value', 1) for this in others]\n"},
         tuple((contract, line, "object.__setattr__") for line in range(3, 9))),
        ("other setters and deleters remain blocked", {contract:
         "class Value:\n    def __post_init__(self):\n"
         "        self.__setattr__('value', 1)\n        object.__delattr__(self, 'value')\n"
         "        getattr(object, '__setattr__')(self, 'value', 1)\n"},
         ((contract, 3, "self.__setattr__"), (contract, 4, "object.__delattr__"), (contract, 5, "getattr"))),
        ("pure stdlib and record attributes", {
            rule: "import collections.abc\nimport re\nre.compile('x')\ncollections.abc.Mapping\nrow.open, row.input, row.print\n"
                  "value.__slots__, value.__name__\ngetattr(value, field.name)\n",
        }, ()),
        ("builtins", {rule: "compile\neval\nexec\nglobals\nopen\nprint\ninput\n"},
         tuple((rule, line, name) for line, name in enumerate(("compile", "eval", "exec", "globals", "open", "print", "input"), 1))),
        ("interactive builtins", {rule: "debug = breakpoint\nhelp(v)\nexit()\nquit()\n"},
         tuple((rule, line, name) for line, name in enumerate(("breakpoint", "help", "exit", "quit"), 1))),
        ("reflection builtins", {rule: "locals()\nvars(value)\n"}, ((rule, 1, "locals"), (rule, 2, "vars"))),
        ("bare dunders", {rule: "__loader__\n__spec__\n__builtins__\n__file__\n__name__\n"},
         tuple((rule, line, name) for line, name in enumerate(("__loader__", "__spec__", "__builtins__", "__file__"), 1))),
        ("frame and code attributes", {rule: "".join(f"value.{name}\n" for name in frame_attributes)},
         tuple((rule, line, f"value.{name}") for line, name in enumerate(frame_attributes, 1))),
        ("literal frame reflection", {rule: "getattr(value, 'f_code')\n"}, ((rule, 1, "getattr"),)),
        ("scoped builtin names", {rule:
         "def normalize(input, /, *, print):\n"
         "    def nested():\n        return input, print\n"
         "    return nested()\n"
         "def other():\n    print = 1\n    return print\n"
         "def default(print=print):\n    return print\n"
         "input()\n"}, ((rule, 8, "print"), (rule, 10, "input"))),
        ("builtin names across scope boundaries", {rule:
         "def outer(print):\n"
         "    def uses_builtin():\n        global print\n        return print\n"
         "class Example:\n    input = 1\n    def method(self):\n        return input\n"
         "(lambda print: print)(1)\n"
         "[input for input in input()]\n"}, ((rule, 4, "print"), (rule, 8, "input"), (rule, 10, "input"))),
    ]
    diagnostic_details = {
        "relative import without module": ("write an absolute import",),
        "production dependency": ("production.py:1: 'import os'", "production.py:2: 'import subprocess'"),
        "helper inherits rule policy": ("under rule policy: helper.py:1: 'import orch_gate_rule_coverage'",),
        "try import": ("place the import directly at module scope", "except ImportError"),
    }
    for name, files, expected in cases:
        with tempfile.TemporaryDirectory(prefix="repo-gate-import-selftest-") as tmp:
            for module, source in files.items():
                _write(tmp, ORCH_SCRIPTS + module + ".py", source)
            if name == "rule imports core":
                write_fixture(tmp)
                report = run_checks(tmp, terms_file=os.path.join(tmp, FIX_TERMS_PATH))
            else:
                scripts = Path(tmp, ORCH_SCRIPTS)
                sources = {path.relative_to(scripts): path.read_text(encoding="utf-8")
                           for path in scripts.glob("*.py")}
                report = Report()
                # Use a stable module-valued member across Python versions.
                with patch.object(enum, "external_module", sys, create=True):
                    check_gate_imports(sources, report, feature_version=PYTHON_FLOOR)
            errors = report.errors
            wanted = {f"gate-import: {ORCH_SCRIPTS}{module}.py:{line}: {offender!r}"
                      for module, line, offender in expected}
            actual = {error.partition("; action: ")[0] for error in errors if "; action: " in error}
            details = all(any(detail in error for error in errors) for detail in diagnostic_details.get(name, ()))
            yield f"gate imports: {name}", actual == wanted and len(errors) == len(wanted) and details, errors


def cmd_self_test(out=print, full=False):
    failures, cases, failed = 0, 0, []
    for name, rule, mutate, base in self_test_cases():
        tmp = tempfile.mkdtemp(prefix="repo-selftest-")
        try:
            write_fixture(tmp)
            mutate(tmp)
            errors = run_checks(tmp, base, terms_file=os.path.join(tmp, FIX_TERMS_PATH)).errors
            fired = sorted({e.split(":", 1)[0] for e in errors})
            if rule is None:
                good = not errors
                want = "no errors"
            elif rule == "knobs":
                good = sum(error.startswith("knobs:") for error in errors) == 1
                want = "exactly one knobs error"
            else:
                good = rule in fired
                want = "error rule %r" % rule
            cases += 1
            if good:
                if full:
                    out("self-test ok: %s -> %s" % (name, "pass" if rule is None else "%s fired" % rule))
            else:
                failures += 1
                failed.append("error: self-test: %s expected %s, got %s" % (name, want, errors or "no errors"))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    with tempfile.TemporaryDirectory(prefix="repo-pr-selftest-") as tmp:
        write_fixture(tmp)
        _git_repo(tmp)
        _append(tmp, SKILL_PATH + "SKILL.md", "\nSkill update.\n")
        _write(tmp, FIX_FRAGMENT_PATH, FIX_FRAGMENT)
        rc, detail = sh(["git", "add", "-A"], tmp)
        assert rc == 0, detail
        rc, detail = sh(["git"] + GIT_FIXTURE_CFG + ["commit", "-qm", "update skill"], tmp)
        assert rc == 0, detail
        for name, body, changes, want in pr_self_test_cases():
            _write(tmp, "body.md", body)
            lines = []
            base = "HEAD~1" if changes else "HEAD"
            rc = cmd_check_pr(tmp, base, os.path.join(tmp, "body.md"), out=lines.append)
            cases += 1
            if rc == want:
                if full:
                    out("self-test ok: %s -> %s" % (name, "pass" if not want else "check-pr fired"))
            else:
                failures += 1
                failed.append("error: self-test: %s expected exit %d, got %d: %s" % (name, want, rc, lines[-1]))
    extra_cases = (*headroom_self_tests(), *invalid_headroom_self_tests(), headroom_cap_self_test(), *gate_import_self_tests())
    for name, good, lines in extra_cases:
        cases += 1
        if not good:
            failures += 1
            failed.append("error: self-test: %s: got %s" % (name, lines))
        elif full:
            out("self-test ok: %s -> pass" % name)
    for line in capped(failed, full):
        out(line)
    if failures:
        out("error: %d problem(s); action: fix the rule or its fixture in tools/repo.py, then rerun check --self-test" % failures)
        return 1
    out("ok: self-test: %d cases, every rule fires" % cases)
    return 0
