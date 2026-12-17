"""Shared CLI output contract fixtures and assertions."""

import importlib.util
import json
import os
import tempfile
from pathlib import Path
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(HERE)

from tests._isolation import run_cli, run_in_process, run_orch  # noqa: E402

MORE = "more (rerun with --full)"
ESC = "\x1b"

ORCH_FINAL = re.compile(r"^action: \S")
CHECK_FINAL = re.compile(r"^(ok: \S.*|error: \d+ problem\(s\); action: \S.*)$")
LINE_CHARS = 350  # no compact line longer than this (a list crammed into one line is still a list)
HELP_LINES = 25  # per-subcommand --help
TOP_HELP_LINES = 60


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return sys.modules[name]


class Case:
    """One command on a large fixture.

    final: regex the last line must match, and the only line that may match it (the decision line).
    last: text that `--full` shows but the compact output must not (proves the cap); None when nothing is capped.
    """

    def __init__(self, argv, budget, final, rc=0, last=None, cwd=None, env=None, shows=(), runner=None, hides=(), input_validation=False):
        self.argv, self.budget, self.final, self.rc = argv, budget, final, rc
        self.last, self.cwd, self.env, self.shows, self.runner = last, cwd, env or {}, shows, runner
        self.hides, self.input_validation = hides, input_validation


def run(script, case, *, module=None):
    """Run a case twice (compact, --full); return ((rc, lines), (rc, lines))."""
    results = []
    for extra in ([], ["--full"]):
        if case.runner:
            results.append(case.runner(extra))
            continue
        env = {**os.environ, **case.env}
        argv = case.argv() if callable(case.argv) else case.argv  # a callable builds a fresh fixture per run
        if module is not None and argv[0] in ("plan", "retro-check"):
            result = run_in_process(module, script, *argv, *extra, cwd=case.cwd or os.getcwd(), env=env)
            diagnostic = re.fullmatch(r"evidence: [^\n]+\n", result.stderr)
            rc, output = result.returncode, result.stdout + ("" if diagnostic else result.stderr)
        elif module is not None:
            rc, output = run_orch(module, script, [*argv, *extra], case.cwd or os.getcwd(), env)
        else:
            p = run_cli(script, *argv, *extra, cwd=case.cwd, env=env, stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT, universal_newlines=True)
            rc, output = p.returncode, p.stdout
        results.append((rc, output.removesuffix("\n").split("\n")))
    return results[0], results[1]

def assert_contract(tc, case, rc, lines, rc_full, full):
    text = "\n".join(lines)
    tc.assertEqual(rc, case.rc, text)
    tc.assertEqual(rc_full, case.rc, "--full must not change the exit code")
    tc.assertLessEqual(len(lines), case.budget, "compact output over budget:\n" + text)
    tc.assertNotIn(ESC, text + "\n".join(full))
    tc.assertLessEqual(max(len(l) for l in lines), LINE_CHARS, "a compact line is too long:\n" + text)
    tc.assertTrue(case.final.match(lines[-1]), "last line is not the decision:\n" + text)
    tc.assertEqual(len([l for l in lines if case.final.match(l)]), 1, "exactly one decision line:\n" + text)
    tc.assertTrue(case.final.match(full[-1]), "--full must end with the same decision line:\n" + "\n".join(full))
    for item in case.shows:
        tc.assertIn(item, text)
    for item in case.hides:
        tc.assertNotIn(item, text)
        tc.assertIn(item, "\n".join(full), "--full must still show %r" % item)
    if case.last:
        tc.assertIn(MORE, text)
        tc.assertNotIn(case.last, text, "compact output must cap the list")
        tc.assertIn(case.last, "\n".join(full), "--full must show everything")
        tc.assertNotIn(MORE, "\n".join(full))
        tc.assertGreater(len(full), len(lines))


def assert_help(tc, script, subcommands, label):
    env = dict(os.environ, COLUMNS="80")
    top = run_cli(script, "--help", stdout=subprocess.PIPE, universal_newlines=True, env=env).stdout
    tc.assertLessEqual(len(top.splitlines()), TOP_HELP_LINES, label)
    # A wrapped usage line takes 2 lines on Python 3.14 and 3 on 3.12 (CI): keep it on one line so the count holds everywhere.
    tc.assertEqual(top.splitlines()[1:2], [""], "%s --help usage must fit on one line" % label)
    tc.assertRegex(top, r"(?i)exit codes?", "%s --help must list the exit codes" % label)
    w60 = run_cli(script, "--help", stdout=subprocess.PIPE, universal_newlines=True, env=dict(os.environ, COLUMNS="60")).stdout
    w200 = run_cli(script, "--help", stdout=subprocess.PIPE, universal_newlines=True, env=dict(os.environ, COLUMNS="200")).stdout
    tc.assertEqual(w60, w200, "%s --help must be invariant to COLUMNS" % label)
    for name in subcommands:
        out = run_cli(script, name, "--help", stdout=subprocess.PIPE, universal_newlines=True, env=env).stdout
        tc.assertLessEqual(len(out.splitlines()), HELP_LINES, "%s %s --help is too long" % (label, name))
        tc.assertRegex(out, r"(?m)^example: python3 \S+ %s\b" % re.escape(name), "%s %s --help needs one example" % (label, name))


def backlog_cases(world, assets, now):
    os.mkdir(os.path.join(world.dir, "backlog"))
    assets = world.write(Path(assets).read_text(encoding="utf-8"), "backlog/assets.yaml")
    ledger = world.write("".join(json.dumps({
        "event": "friction", "ts": now, "repo": "demo", "ref": "work", "issue": f"#{i}",
    }) + "\n" for i in range(1, 17)), "backlog/ledger.jsonl")
    world.write(json.dumps({"example/demo": {str(i): {"state": "open", "ts": now} for i in range(1, 16)}}),
                "backlog/.forge-states.json")
    return [
        Case(["backlog", "--repo", "demo", "--ledger", ledger, *world.common(assets)],
             12, ORCH_FINAL, env=world.env, cwd=world.dir, last="#15:", shows=("action: dispatch #1 next", "1 without a forge observation")),
    ]


def pause_cases(world, item_plan):
    pause_plan = world.write("## Current state\n", "pause-many.md")
    world.write(json.dumps({"repo": "app", "threads": [
        {"id": f"pause-child-{i:02}", "ref": f"item-{i:02}", "role": "implementer", "state": "running"}
        for i in range(30)
    ]}), "pause-many.threads.json")

    def resume_args():
        text = Path(item_plan).read_text().replace(
            "## Current state\n", '## Current state\n<!-- orch:paused {"ref #42":"Owner hold"} -->\n', 1)
        path = world.write(text, "resume-one.md")
        return ["resume", "--plan", path, "--ref", "#42", *world.common()]

    return {
        "pause": [
            Case(["pause", "--plan", pause_plan, "--reason", "Wait for the owner", *world.common()],
                 13, ORCH_FINAL, last="child: pause-child-29", env=world.env, cwd=world.dir,
                 shows=("action: rerun with --full, then cancel",)),
        ],
        "resume": [
            Case(resume_args, 2, ORCH_FINAL, env=world.env, cwd=world.dir,
                 shows=("resumed: ref #42", "action: none")),
        ],
    }


def comparison_cases(w, assets, now):
    comparison = w.write("".join(json.dumps({
        "event": "review-round", "repo": "demo", "ref": f"item-{i}", "implementer": f"engine-{arm}",
        "ts": now, "result": "clean", "complexity": complexity, "risk": risk,
    }) + "\n" for i, (complexity, risk, arm) in enumerate(
        (c, r, a) for c in ("trivial", "standard", "hard", "frontier")
        for r in ("low", "medium", "high") for a in ("a", "b"))), "compare-ledger.jsonl")
    return [
        Case(["history", "--compare", "engine-a,engine-b", "--ledger", comparison, *w.common(assets)],
             15, re.compile(r"^ok: 12 stratum/strata$"), last="complexity=trivial risk=medium engine-b",
             shows=("standardized: 12 shared", "ok: 12 stratum/strata"), env=w.env, cwd=w.dir),
        Case(["history", "--compare", "engine-a", "--ledger", comparison, *w.common(assets)],
             1, ORCH_FINAL, rc=1, env=w.env, cwd=w.dir),
    ]

# ---------- large fixtures for orch.py ----------
class OrchWorld:
    """A temp dir with a 50-provider assets.yaml, a fake `agy`, and helpers that build cases."""

    def __init__(self, tc, now):
        self.now = now
        tmp = tempfile.TemporaryDirectory()
        tc.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.assets = os.path.join(self.dir, "assets.yaml")
        self.home = os.path.join(self.dir, "home")
        os.makedirs(self.home)
        self.env = {
            "HOME": self.home,
            "PATH": os.path.join(self.dir, "bin") + os.pathsep + os.environ.get("PATH", ""),
            "AGENT_ORCHESTRATION_ASSETS": self.assets,
            "NO_COLOR": "1",
            "CLAUDE_CONFIG_DIR": os.path.join(self.home, ".claude"),  # never probe the real accounts
            "CODEX_HOME": os.path.join(self.home, ".codex"),
        }
        os.makedirs(os.path.join(self.dir, "bin"))
        agy = os.path.join(self.dir, "bin", "agy")
        with open(agy, "w", encoding="utf-8") as fh:
            fh.write("#!/bin/sh\ncat '%s'\n" % os.path.join(os.path.dirname(__file__), "fixtures", "agy-usage-sample.json"))
        os.chmod(agy, 0o755)

    def write(self, text, name="assets.yaml"):
        path = os.path.join(self.dir, name)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        return path

    def select_assets(self, exhausted=40, followups=30):
        """Write select-assets.yaml (one file per case: cases are built before any runs); return its path."""
        lines = ["version: 1", "providers:", "  - id: claude", "    status: ok"]
        for i in range(exhausted):
            lines += ["  - id: ex%02d" % i, "    status: exhausted", "    exhausted_until: 2026-12-01T00:00:00+00:00"]
        lines.append("followups:")
        for i in range(followups):
            lines += ["  - kind: ui-review", "    ref: item-%02d" % i, "    needs: any"]
        return self.write("\n".join(lines) + "\n", "select-assets.yaml")

    def probe_assets(self, exhausted=30, ok=20, name="probe-assets.yaml"):
        lines = ["version: 1", "providers:"]
        for i in range(exhausted):  # a group filter that is 100% used: the provider reads as exhausted
            lines += ["  - id: ex%02d" % i, "    probe: {kind: antigravity, group: \"Claude and GPT models\"}"]
        for i in range(ok):
            lines += ["  - id: ok%02d" % i, "    probe: {kind: antigravity}"]
        return self.write("\n".join(lines) + "\n", name)

    def common(self, assets=None):
        return ["--assets", assets or self.assets, "--now", self.now]
