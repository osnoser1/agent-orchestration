"""Output contract for every command of orch.py and tools/repo.py (source of truth; AGENTS.md points here).

The users of these commands are agents, so every output line costs tokens and long output gets
truncated by harnesses. Each command, run on a LARGE fixture, must:

1. be compact by default: at most BUDGET lines, no ANSI escapes;
2. end with exactly one decision line (`action: …`, `ok: …`, or `error: N problem(s); action: …`);
3. cap every list (10 items) with `… N more (rerun with --full)`, which `--full` removes.

A new subcommand without a case below fails `test_every_subcommand_has_a_contract_case`.
A `--json` flag (board) is for programs: it prints one JSON document whose `decision` field holds the decision line.
"""
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(HERE)
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)
from tests._isolation import isolate_module, run_cli, run_orch  # noqa: E402
from tests.harness_fixture_evidence import t3_projection  # noqa: E402
from tests.hold_actions import LEGACY_HOLDS, assert_gate_action  # noqa: E402

setUpModule = isolate_module

ORCH = os.path.join(REPO_ROOT, "skills", "agent-orchestration", "scripts", "orch.py")
REPO = os.path.join(REPO_ROOT, "tools", "repo.py")
AGY_SAMPLE = os.path.join(HERE, "fixtures", "agy-usage-sample.json")
PACE_FIXTURE = os.path.join(HERE, "fixtures", "golden", "input", "quota-pace.yaml")
NOW = "2026-11-20T21:00:00Z"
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
        self.input_validation = input_validation
        self.hides = hides  # detail text that only --full may print


def run(script, case, *, module=None):
    """Run a case twice (compact, --full); return ((rc, lines), (rc, lines))."""
    results = []
    for extra in ([], ["--full"]):
        if case.runner:
            results.append(case.runner(extra))
            continue
        env = {**os.environ, **case.env}
        argv = case.argv() if callable(case.argv) else case.argv  # a callable builds a fresh fixture per run
        if module is not None:
            rc, output = run_orch(module, script, [*argv, *extra], case.cwd or os.getcwd(), env)
        else:
            p = run_cli(script, *argv, *extra, cwd=case.cwd, env=env, stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT, universal_newlines=True)
            rc, output = p.returncode, p.stdout
        results.append((rc, output.removesuffix("\n").split("\n")))
    return results[0], results[1]


# ---------- large fixtures for orch.py ----------
class OrchWorld:
    """A temp dir with a 50-provider assets.yaml, a fake `agy`, and helpers that build cases."""

    def __init__(self, tc):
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
            fh.write("#!/bin/sh\ncat '%s'\n" % AGY_SAMPLE)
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
        return ["--assets", assets or self.assets, "--now", NOW]


class OrchContract(unittest.TestCase):
    def cases(self):
        w = OrchWorld(self)
        pairs = ["claude:claude-opus-5-5", "ex00:gpt-6-2-sol"]
        pairs += ["ex%02d:model-%d" % (i, i) for i in range(1, 40)] + ["un%02d:mystery-%d" % (i, i) for i in range(9)]
        avail = ",".join(pairs)  # 50 models
        assets = w.select_assets()
        env = w.env
        sel = ["select", "--complexity", "standard", "--risk", "low", "--available", avail, *w.common(assets)]
        cases = {
            "classify": [
                Case(
                    ["classify", "--size", "2", "--uncertainty", "1", "--deps", "2",
                     "--consequences", "1", "--verification", "1", "--coordination", "2", "--assets", assets],
                    6, ORCH_FINAL, env=env, cwd=w.dir,
                    shows=("complexity: hard", "risk: medium", "orchestrator: T3", "rubric: size=2,"),
                ),
            ],
            "select": [
                Case(sel, 5, ORCH_FINAL, last="ex39", env=env, cwd=w.dir, shows=("note: provider exhausted: ex00, ex01",),
                     hides=("reviewer degraded",)),  # the reviewer is chosen later: its degradation belongs to that step
                Case(["select", "--role", "orchestrator", "--coordination", "2", "--available", avail, *w.common(assets)],
                     6, ORCH_FINAL, last="ex39", env=env, cwd=w.dir, shows=("orchestrator tier T3", "ladder:")),
                Case(["select", "--role", "reviewer", "--complexity", "standard", "--risk", "high", "--available", avail, "--implementer", "gpt-6-2-sol", *w.common(assets)],
                     5, ORCH_FINAL, env=env, cwd=w.dir, shows=("dispatch reviewer",)),
                Case(["select", "--complexity", "standard", "--risk", "high", "--available", avail, "--implementer", "no-such-model", *w.common(assets)],
                     5, ORCH_FINAL, rc=1, env=env, cwd=w.dir),
            ],
        }
        cases["select"] += self.select_scenarios(w)
        cases["dispatch-check"] = [
            Case(["dispatch-check", "--ref", "work", "--expected", "claude:claude-opus-5-5@high",
                  "--provider", "claude", "--model", "claude-opus-5-5", "--effort", "medium",
                  "--service-tier", "default", *w.common(assets)],
                 2, ORCH_FINAL, rc=3, env=env, cwd=w.dir, shows=("dispatch-check: mismatch (effort)",)),
        ]
        cases["launch"] = self.launch_cases(w, assets, avail)
        stale_assets = w.write("providers: []\nfollowups:\n" + "".join(
            f"  - kind: resume\n    ref: stale-{i:02}\n    needs: any\n    seen_at: 2026-11-01T00:00:00Z\n"
            for i in range(30)), "stale-assets.yaml")
        cases["followups"] = [
            Case(["followups", "--due", "--available", "claude:claude-opus-5-5", *w.common(assets)], 3, ORCH_FINAL,
                 last="item-29", env=env, cwd=w.dir),
            Case(["followups", "--stale", *w.common(stale_assets)], 12, ORCH_FINAL,
                 last="stale-29", env=env, cwd=w.dir, shows=("stale: [resume] stale-00",)),
        ]
        cases["log"] = [
            Case(["log", "--complexity", "standard", "--risk", "low", "--provider", "claude", "--model", "claude-opus-5-5",
                  "--effort", "high", "--ledger", os.path.join(w.dir, "ledger.jsonl"), *w.common()],
                 3, re.compile(r"^logged \S"), env=env, cwd=w.dir),
            Case(["log", "--event", "complete", "--ref", "NO-SELECT", "--outcome", "ok",
                  "--ledger", os.path.join(w.dir, "ledger.jsonl"), *w.common()],
                 2, re.compile(r"^logged \S"), env=env, cwd=w.dir, shows=("has no earlier select",)),
            Case(["log", "--event", "friction", "--repo", "example", "--ref", "PR-5", "--note", "dispatch failed",
                  "--ledger", os.path.join(w.dir, "ledger.jsonl"), *w.common()],
                 2, CHECK_FINAL, env=env, cwd=w.dir, shows=("note: used friction defaults",)),
            Case(lambda: ["log", "--event", "retro", "--phase", "start", "--repo", "my-app",
                          "--ledger", w.write("", "new-retro.jsonl"), *w.common()],
                 1, ORCH_FINAL, env=env, cwd=w.dir, shows=("action: run retro for my-app",)),
        ]
        usage_ledger = os.path.join(w.dir, "usage-ledger.jsonl")
        usage_assets = w.write("preferences:\n  ledger:\n    usage_enabled: true\n", "usage-assets.yaml")
        cases["usage"] = [
            Case(["usage", "--from", "manual", "--run-id", "run-1", "--role", "reviewer",
                  "--ledger", usage_ledger, *w.common(usage_assets)], 1, CHECK_FINAL, env=env, cwd=w.dir),
            Case(["usage", "--from", "codex", "--sessions", w.dir,
                  "--ledger", usage_ledger, *w.common(usage_assets)], 2, ORCH_FINAL, env=env, cwd=w.dir),
            Case(["usage", "--from", "claude", "--sessions", w.dir,
                  "--ledger", usage_ledger, *w.common(usage_assets)], 2, ORCH_FINAL, env=env, cwd=w.dir),
            Case(["usage", "--from", "claude", "--sessions", w.dir, "--since", "2026-11-20",
                  "--ledger", usage_ledger, *w.common(usage_assets)], 1, ORCH_FINAL, rc=1, env=env, cwd=w.dir),
            Case(["usage", "--from", "claude", "--sessions", w.dir, "--map-from", "t3",
                  "--ledger", usage_ledger, *w.common(usage_assets)], 1, ORCH_FINAL, rc=1,
                 shows=("--map-from t3 FILE",), env=env, cwd=w.dir),
        ]
        database = os.path.join(w.dir, "t3-state.sqlite")
        target = os.path.join(w.dir, "t3-sessions.json")
        t3_projection(database, [("thread-example", {"nativeThreadRef": {"nativeId": f"session-{i}"}})
                                 for i in range(60)])
        cases["export-sessions"] = [
            Case(["export-sessions", "--from", "t3", "--state-db", database, "--out", target], 1, CHECK_FINAL, env=env, cwd=w.dir,
                 shows=("60 session reference(s) across 1 T3 thread(s)",)),
            Case(["export-sessions", "--from", "t3", "--state-db", os.path.join(w.dir, "missing.sqlite"), "--out", target],
                 2, CHECK_FINAL, rc=1, env=env, cwd=w.dir, shows=("export-sessions --help",)),
        ]
        hist = os.path.join(w.dir, "history-ledger.jsonl")
        with open(hist, "w", encoding="utf-8") as fh:
            for i in range(40):
                fh.write(json.dumps({"event": "select", "ref": "item-%02d" % i, "provider": "claude", "model": "claude-opus-5-5", "effort": "high"}) + "\n")
        sparse_usage = w.write('{"event":"usage","role":"orchestrator","usage":{"context_input_tokens":{"value":1}}}\n',
                               "sparse.jsonl")
        cases["history"] = [
            Case(["history", "--context", "--role", "orchestrator", "--ledger", hist, *w.common(assets)],
                 1, CHECK_FINAL, shows=("no matching usage rows",), env=env, cwd=w.dir),
            Case(["history", "--context", "--role", "orchestrator", "--ledger", sparse_usage],
                 9, ORCH_FINAL, shows=("quality coverage: sparse", "cannot bucket rows", "usage_ledger=$(mktemp)"), env=env, cwd=w.dir),
            Case(["history", "--ledger", hist, *w.common(assets)], 14, re.compile(r"^ok: 40 ref\(s\); 30 pending follow-up\(s\)$"),
                 last="item-00", env=env, cwd=w.dir),
            Case(["history", "--ledger", hist, "--role", "implementer", *w.common(assets)], 14, re.compile(r"^ok: 40 ref\(s\); 30 pending follow-up\(s\)$"),
                 last="item-00", env=env, cwd=w.dir),
            Case(["history", "--ledger", hist, "--ref", "no-such-item", *w.common(assets)], 3, CHECK_FINAL, rc=1, env=env, cwd=w.dir),
        ]
        by_ledger = os.path.join(w.dir, "by-ledger.jsonl")
        with open(by_ledger, "w", encoding="utf-8") as fh:
            for i in range(40):
                fh.write(json.dumps({"event": "select", "ref": "item-%02d" % i, "provider": "claude", "model": "m%02d" % i, "effort": "high"}) + "\n")
        cases["history"] += [
            Case(["history", "--ledger", by_ledger, "--role", "implementer", "--by", "model,effort", *w.common(assets)], 12,
                 re.compile(r"^ok: 40 combination\(s\) for role implementer$"), last="claude:m39@high", env=env, cwd=w.dir),
            Case(["history", "--ledger", by_ledger, "--by", "model,effort", *w.common(assets)], 3, CHECK_FINAL, rc=1, env=env, cwd=w.dir),
        ]
        esc = ["escalate", "--ref", "item-1", "--cause", "rework", "--ledger", os.path.join(w.dir, "esc-ledger.jsonl"), "--dry-run"]
        cases["escalate"] = [
            Case([*esc, "--role", "implementer", "--complexity", "standard", "--risk", "low", "--current", "claude:claude-opus-5-5@high",
                  "--available", avail, *w.common(assets)], 4, ORCH_FINAL, env=env, cwd=w.dir, shows=("escalate: implementer",)),
            Case([*esc, "--role", "implementer", "--complexity", "standard", "--risk", "low", "--current", "claude:claude-opus-5-5@xhigh",
                  "--available", avail, *w.common(assets)], 6, ORCH_FINAL, rc=3, last="ex39", env=env, cwd=w.dir,
                 shows=("note: provider exhausted: ex00",)),
            Case([*esc, "--role", "orchestrator", "--coordination", "2", "--current", "claude:claude-opus-5-5@high",
                  "--available", avail, *w.common(assets)], 6, ORCH_FINAL, rc=2, last="ex39", env=env, cwd=w.dir),
        ]
        cases["schedule-codex"] = [
            Case(["schedule-codex", "board", "example-board", "--calendar", "hourly", *w.common()],
                 8, ORCH_FINAL, env=env, cwd=w.dir, shows=("runs:", "timer:", "--on-calendar=hourly")),
            Case(["schedule-codex", "resume", "example-resume", "--at", NOW, "--spec", "missing.json", "--session", "00000000-0000-4000-8000-000000000001", "--now", NOW],
                 1, CHECK_FINAL, rc=1, env=env, cwd=w.dir, shows=("future --at",)),
        ]
        cases["status"] = [Case(["status", "claude", "low", *w.common()], 1, CHECK_FINAL, env=env, cwd=w.dir, shows=("ok: claude: low",))]
        cases["exhaust"] = self.exhaust_cases(w, avail)
        cases["defer"] = self.defer_cases(w, avail, assets)
        ledger = os.path.join(w.dir, "big-ledger.jsonl")
        with open(ledger, "w", encoding="utf-8") as fh:
            for i in range(500):
                fh.write(json.dumps({"ref": "item-1", "failure_class": "tool", "event": "complete", "outcome": "failed", "n": i}) + "\n")
        refusal_repo = os.path.join(w.dir, "refusal-repo")
        os.makedirs(os.path.join(refusal_repo, ".agents"), exist_ok=True)
        with open(os.path.join(refusal_repo, ".agents", "orchestration.md"), "w", encoding="utf-8") as fh:
            fh.write("- Repo-name: refusal-repo\n")

        def refusal_argv():
            path = os.path.join(w.dir, "refusal-ledger.jsonl")
            with open(path, "w", encoding="utf-8") as fh:
                for i in range(12):
                    fh.write(json.dumps({"event": "friction", "category": "refusal", "repo": "refusal-repo", "ref": "item-r",
                                         "role": "reviewer", "provider": f"pool-{i:02d}", "family": "openai",
                                         "run_id": f"r{i}"}) + "\n")
            return ["failure", "finish_reason: content_filter", "--ref", "item-r", "--repo", refusal_repo, "--ledger", path,
                    "--provider", "pool-00", "--model", "gpt-6-2-sol", "--run-id", "next", *w.common()]

        cases["failure"] = [
            Case(refusal_argv, 3, ORCH_FINAL, env=env, cwd=w.dir, last="pool-11", shows=("--full to print the select command excluding pool-00, pool-01, pool-02 … 9 more",)),
            Case(["failure", "tool error: harness error " + "x" * 2000, "--ref", "item-1", "--ledger", ledger, *w.common()],
                 3, ORCH_FINAL, env=env, cwd=w.dir),
            Case(["failure", "You've hit your weekly limit · resets Nov 23, 3am (America/New_York)", "--ref", "item-1", "--ledger", ledger, *w.common()],
                 3, ORCH_FINAL, env=env, cwd=w.dir),
        ]
        cases["scope"] = self.scope_cases(w)
        cases["check"] = self.check_cases(w)
        cases["probe"] = self.probe_cases(w)
        cases["policy"] = self.policy_cases(w)
        cases["land-check"] = self.land_check_cases(w)
        cases["surface"] = [
            Case(["surface", "--children", "4", *w.common()], 4, ORCH_FINAL, rc=3, env=env, cwd=w.dir,
                 shows=("surface: conversation", "rule: children")),
            Case(["surface", "--owner-steers", "--no-conversations", *w.common()], 4, ORCH_FINAL, env=env, cwd=w.dir,
                 shows=("surface: subagent", "rule: harness")),
        ]
        big_plan = w.write("# Queue\n" + "".join("- 2026-11-%02d: appended note %d\n" % (i % 28 + 1, i) for i in range(5000)), "queue.md")
        ok_plan = w.write("# Queue\n## Current state\n- PR 12 open\n## Remaining batches\n- b2\n", "ok.md")
        cases["plan-check"] = [
            Case(["plan-check", big_plan], 4, ORCH_FINAL, env=env, cwd=w.dir, shows=('warn: no "Current state" section', "queue.log.md")),
            Case(["plan-check", ok_plan], 2, ORCH_FINAL, env=env, cwd=w.dir, shows=("action: ok",)),
            Case(["plan-check", w.write("## Current state\n- a\n## " + "H" * 180 + "\n" + "brief " * 8000 + "\n", "q" * 200 + ".md")],
                 3, ORCH_FINAL, env=env, cwd=w.dir, shows=("bring the file under 40 KB",)),
            Case(["plan-check", os.path.join(w.dir, "m" * 200, "m" * 200 + ".md")], 2, ORCH_FINAL, rc=1, env=env, cwd=w.dir),
            Case(["plan-check", w.write("## " + "N" * 180 + "\n" + "brief " * 8000 + "\n", "n" * 53 + ".md")],  # no state, log name at the 60-char limit
                 4, ORCH_FINAL, env=env, cwd=w.dir, shows=('add a "## Current state" section', "n" * 53 + ".log.md")),
            Case(["plan-check", os.path.join(w.dir, "missing.md")], 2, ORCH_FINAL, rc=1, env=env, cwd=w.dir),
        ]
        plans = os.path.join(w.dir, "plans")
        os.makedirs(plans, exist_ok=True)
        for k in range(30):  # 30 plans x 5 items, long cells; briefs share the folder
            rows = "".join("| %s-%d | %s | #%d%s | %s |\n" % ("item" * 30, j, "state " * 30, j, "ref" * 40,
                                                                  "yes: " + "decide " * 40 if j == 0 else "no") for j in range(5))
            w.write("# P\n## Current state\n| Item | State | PR / issue | Needs owner |\n|---|---|---|---|\n" + rows, os.path.join("plans", "p%02d.md" % k))
            w.write("GOAL: brief %d\n" % k, os.path.join("plans", "p%02d-brief.md" % k))
        item_plan = w.write("## Current state\n| Item | Status | Needs owner |\n|---|---|---|\n"
                            + "".join(f"| entry-{i:02} | pending | no |\n" for i in range(30)), "items.md")
        cases["item"] = [
            Case(["item", item_plan, *w.common()], 1, ORCH_FINAL, rc=1, env=env, cwd=w.dir,
                 input_validation=True, shows=("pass a plan and item, or use item lifecycle",)),
            Case(["item", item_plan, "entry-00", "--state", "queued", *w.common()], 2, ORCH_FINAL,
                 env=env, cwd=w.dir, shows=("entry-00 -> queued",)),
            Case(["item", "handoff", item_plan, *w.common()], 14, ORCH_FINAL,
                 last="entry-29", env=env, cwd=w.dir, shows=("verified head: unrecorded", "action: take")),
            Case(["item", "sync", item_plan, *w.common()], 1, ORCH_FINAL,
                 env=env, cwd=w.dir, shows=("action: none",)),
        ]
        decision_plan = w.write("## Current state\n- Owner thread: plan-owner\n"
                                + Path(item_plan).read_text().split("\n", 1)[1], "decisions.md")
        close_plan = w.write(Path(decision_plan).read_text(), "close.md")
        cases["plan"] = [
            Case(["plan", "close", close_plan, "--note", "Batch finished", *w.common()],
                 1, ORCH_FINAL, env=env, cwd=w.dir, shows=("action: none; plan closed",)),
        ]
        cases["decide"] = [
            Case(["decide", decision_plan, "entry-00", "", *w.common()], 1, ORCH_FINAL, rc=1, env=env, cwd=w.dir,
                 input_validation=True, shows=("pass a nonempty single-line decision and a valid source thread ID",)),
            Case(["decide", decision_plan, "i-9ab8da42", "Use the current scope", "--source", "another-thread", *w.common()],
                 2, ORCH_FINAL, env=env, cwd=w.dir, shows=("action: send the message above to plan-owner",)),
            Case(["decide", decision_plan, "unknown", "Use the current scope", *w.common()],
                 3, ORCH_FINAL, rc=1, env=env, cwd=w.dir, shows=("message: Owner decision",)),
        ]
        cases["board"] = [
            Case(["board", "--plans-dir", plans], 13, re.compile(r"^(action|ok): \S"), last="p29: item", env=env, cwd=w.dir,
                 shows=("board: 30 plan(s), 150 item(s), 30 need the owner", "action: bring the 30 owner decision(s)")),
            Case(["board", "--plans-dir", os.path.join(w.dir, "x" * 300)], 2, re.compile(r"^(action|ok): \S"), env=env, cwd=w.dir),
            Case(["board", "--plans-dir", plans, "--publish", os.path.join(w.dir, "missing", "board.json")],
                 1, CHECK_FINAL, rc=1, env=env, cwd=w.dir),
        ]
        audit = w.write("".join(json.dumps({"event": "select", "repo": "app", "ref": f"audit-{i:02}"}) + "\n"
                                for i in range(30)), "audit.jsonl")
        cases["ledger-check"] = [
            Case(["ledger-check", "--ledger", audit, "--assets", w.assets], 12, ORCH_FINAL,
                 last="audit-29", env=env, cwd=w.dir),
            Case(["ledger-check", "--ledger", os.path.join(w.dir, "absent.jsonl"), "--assets", w.assets],
                 1, CHECK_FINAL, env=env, cwd=w.dir),
        ]
        threads = json.dumps({"repo": "app", "threads": [
            {"id": f"worker-{i:02}", "ref": f"PR-{i}", "role": "implementer", "state": "quota", "run_id": "run-1"}
            for i in range(30)]})
        files = iter((w.write(threads, "compact.threads.json"), w.write(threads, "full.threads.json")))
        cases["tick"] = [Case(lambda: ["tick", next(files), *w.common()], 12, ORCH_FINAL,
                              last="worker-29", env=env, cwd=w.dir)]
        batch = w.write(json.dumps({"threads": [
            {"id": f"worker-{i:02}", "status": "idle", "last_activity_at": NOW, "last_run_outcome": "interrupted"}
            for i in range(30)
        ]}), "snapshot.json")
        batch_dirs = []
        for suffix in ("compact", "full"):
            batch_dir = "batch-" + suffix
            os.mkdir(os.path.join(w.dir, batch_dir))
            w.write("## Current state\n- Owner thread: owner-a\n"
                    "| ID | Item | State | Needs owner | Threads |\n|---|---|---|---|---|\n"
                    + "".join(f"| item-{i:02} | Job {i} | in progress | no | worker-{i:02} |\n" for i in range(30)),
                    os.path.join(batch_dir, "plan.md"))
            batch_dirs.append(os.path.join(w.dir, batch_dir))
        dirs = iter(batch_dirs)
        cases["tick"].append(Case(lambda: ["tick", "--plans-dir", next(dirs), "--snapshot", batch, *w.common()],
                                  25, ORCH_FINAL, last="worker-29", env=env, cwd=w.dir,
                                  shows=("orchestrator: owner-a", "  action: send these steps to owner-a")))
        listing = w.write(json.dumps({"threads": [
            {"threadId": f"worker-{i:02}", "status": "interrupted", "updatedAt": NOW}
            for i in range(30)
        ]}), "listing.json")
        cases["snapshot"] = [
            Case(["snapshot", "--from", "t3", listing, "--out", os.path.join(w.dir, "converted.json")],
                 1, ORCH_FINAL, env=env, cwd=w.dir, shows=("run tick --snapshot",)),
            Case(["snapshot", "--from", "t3", batch + ".missing"], 1, CHECK_FINAL, rc=1, env=env, cwd=w.dir),
        ]
        state = {"observed_at": NOW, "alerts": [
            {"plan": "plan", "item": f"item-{i:02}", "thread": f"worker-{i:02}",
             "classification": "interrupted", "last_activity_at": NOW}
            for i in range(30)
        ]}
        board_only = os.path.join(w.dir, "board-conversations")
        os.mkdir(board_only)
        skill = Path(ORCH).parent.parent / "SKILL.md"
        version = re.search(r'^  version: "(\d+\.\d+\.\d+)"$', skill.read_text(encoding="utf-8"), re.M)[1]
        for name, data in (("plan.md", Path(batch_dirs[0], "plan.md").read_text()),
                           (".conversations.tick.json", json.dumps(state)),
                           (".skill-versions.json", json.dumps({"owner-a": version}))):
            w.write(data, os.path.join("board-conversations", name))
        cases["board"].append(Case(["board", "--plans-dir", board_only, "--mine", "owner-a", *w.common()],
                                   31, ORCH_FINAL, last="plan/item-29", env=env, cwd=w.dir,
                                   shows=("conversation: plan/item-00 | interrupted", "… 20 more")))
        empty_snapshot = w.write('{"threads": []}', "empty-snapshot.json")
        cases["tick"].append(Case(["tick", "--plans-dir", batch_dirs[0], "--snapshot", empty_snapshot, *w.common()],
                                  2, ORCH_FINAL, env=env, cwd=w.dir, hides=("worker-29",),
                                  shows=("action: provide verified observations for worker-00", "… 20 more")))
        # All three portable paths together exceed the compact line limit.
        long_path = "fixture path " * 9
        long_plans = os.path.join(w.dir, long_path + "plans")
        os.mkdir(long_plans)
        long_assets = w.write("preferences: {}\n", long_path + "assets.yaml")
        long_repo = os.path.join(w.dir, long_path + "repo")
        os.mkdir(long_repo)
        worker = ("thread:delegated-task:command%3Amcp%3Afixture-environment%3Adelegate-task%3A"
                  "01234567-89ab-4cde-8123-456789abcdef%3Aworker")
        w.write("## Current state\n- Owner thread: owner-a\n"
                "| ID | Item | State | Needs owner | Threads |\n|---|---|---|---|---|\n"
                f"| item-01 | Job | in progress | no | {worker} |\n", os.path.join(long_plans, "plan.md"))
        long_snapshot = w.write(json.dumps({"threads": [
            {"id": worker, "status": "idle", "last_activity_at": NOW, "last_run_outcome": "failed"}
        ]}), "long-snapshot.json")
        cases["tick"].append(Case(["tick", "--plans-dir", long_plans, "--snapshot", long_snapshot,
                                   "--assets", long_assets, "--repo", long_repo, "--now", NOW],
                                  21, ORCH_FINAL, env=env, cwd=w.dir,
                                  shows=(f"Worker ID: {worker}", "'--replace-thread=<worker-id>'", long_repo)))
        review_paths = iter((w.write("", "round-compact.jsonl"), w.write("", "round-full.jsonl")))
        cap_assets = w.write("preferences: {review: {max_rounds: 1, max_self_passes: 1}}\n", "review-caps.yaml")
        cap_ledger = w.write("", "review-caps.jsonl")
        cap_round = ["review-round", "--repo", "app", "--ref", "PR-8", "--run-id", "round-1",
                     "--ledger", cap_ledger, *w.common(cap_assets)]
        cases["review-round"] = [
            Case(lambda: ["review-round", "--repo", "app", "--ref", "PR-7", "--run-id", "review-1", "--result", "regression",
                          "--ledger", next(review_paths), *w.common()], 2, ORCH_FINAL, env=env, cwd=w.dir,
                 shows=("action: stop-and-redesign",)),
            Case(["review-round", "--ref", "PR-7", "--text-only", *w.common()], 1, ORCH_FINAL, env=env, cwd=w.dir),
            Case(["review-round", "--ref", "PR-7", "--text-only", "--result", "findings", *w.common()],
                 1, ORCH_FINAL, rc=1, env=env, cwd=w.dir, input_validation=True,
                 shows=("use --text-only by itself or record a review run with its result and evidence",)),
            Case([*cap_round, "--finding-class", "follow-up=2", "--finding-class", "accepted-risk"], 2, ORCH_FINAL,
                 env=env, cwd=w.dir, shows=("action: file 2 follow-up issue(s) and add 1 line(s) to Accepted risk",)),
            Case([*cap_round, "--self"], 2, ORCH_FINAL, env=env, cwd=w.dir,
                 shows=("action: stop self-review; request the cross-family review",)),
        ]
        pool_assets = w.write("providers:\n  - id: reserve\n    policy: preserve\n  - id: first\n    policy: spend-first\n", "pools.yaml")
        workers = w.write(json.dumps({"repo": "app", "threads": [
            {"id": f"worker-{i:02}", "ref": f"PR-{i}", "role": "implementer", "state": "running",
             "current": "reserve:claude-sonnet-5-5@high"}
            for i in range(30)]}), "rebalance.json")
        cases["rebalance"] = [
            Case(["rebalance", workers, "--available", "reserve:claude-sonnet-5-5,first:claude-sonnet-5-5", *w.common(pool_assets)],
                 12, ORCH_FINAL, last="worker-29", env=env, cwd=w.dir),
            Case(["rebalance", workers, "--available", "invalid-pair", *w.common(pool_assets)], 1, CHECK_FINAL, rc=1, env=env, cwd=w.dir),
        ]
        cases["prod-check"] = [
            Case(["prod-check", "--target", "non-production", *w.common()], 1, ORCH_FINAL, env=env, cwd=w.dir),
            Case(["prod-check", "--target", "production.example.invalid", "--repo", os.path.join(w.dir, "missing"),
                  *w.common()], 1, ORCH_FINAL, rc=3, env=env, cwd=w.dir),
        ]
        report_paths = iter((w.write("", "report-compact.jsonl"), w.write("", "report-full.jsonl")))
        cases["report"] = [
            Case(lambda: ["report", "--event", "owner-1", "--kind", "resource-release", "--ledger", next(report_paths), *w.common()],
                 1, ORCH_FINAL, env=env, cwd=w.dir, shows=("action: none",)),
            Case(["report", "--event", "owner-2", "--kind", "update", "--repo", os.path.join(w.dir, "missing"),
                  *w.common()], 1, ORCH_FINAL, rc=1, env=env, cwd=w.dir),
        ]
        retro_ledger = os.path.join(w.dir, "retro-ledger.jsonl")
        with open(retro_ledger, "w", encoding="utf-8") as fh:  # a hand-edited ledger: more categories than the cap
            for i in range(500):
                fh.write(json.dumps({"event": "friction", "repo": "big", "ref": "PR-%d" % i, "category": "cat-%02d" % (i % 15),
                                     "severity": "P%d" % (i % 4), "note": "note-%d" % i}) + "\n")
                fh.write(json.dumps({"event": "dispatch", "repo": "big", "ref": "retro-%d" % i, "ts": "2026-11-20T20:00:00+00:00"}) + "\n")
        retro_final = re.compile(r"^(action|ok): \S")
        started = w.write('{"event":"retro","phase":"start","repo":"running","ts":"2026-11-20T20:00:00+00:00"}\n', "active-retro.jsonl")
        cases["retro-check"] = [
            Case(["retro-check", "--repo", "big", "--ledger", retro_ledger], 4, retro_final, last="cat-14", hides=("note-499",),
                 env=env, cwd=w.dir, shows=("action: run retro for big (500 new friction row(s), 250 P0/P1)",)),
            Case(["retro-check", "--repo", "big", "--dispatch", "retro-new", "--ledger", retro_ledger, "--now", NOW], 2, retro_final,
                 env=env, cwd=w.dir, shows=("groups: 500 retro group(s) filed or dispatched", "action: hold retro-new")),
            Case(["retro-check", "--repo", "x" * 300, "--ledger", retro_ledger], 2, retro_final, env=env, cwd=w.dir),
            Case(["retro-check", "--repo", "y" * 300, "--dispatch", "z" * 300, "--ledger", retro_ledger, "--now", NOW], 2, retro_final,
                 env=env, cwd=w.dir, shows=("action: dispatch",)),
            Case(["retro-check", "--repo", "running", "--ledger", started, "--now", NOW], 1, ORCH_FINAL,
                 env=env, cwd=w.dir, shows=("action: retro already running (started 2026-11-20T20:00:00+00:00)",)),
        ]
        return cases

    def land_check_cases(self, w):
        lines = [
            "version: 1",
            "providers:",
            "  - id: claude",
            "    status: ok",
            "  - id: antigravity",
            "    status: exhausted",
            "    exhausted_until: 2026-11-20T21:30:00+00:00",
            "followups:",
        ]
        for i in range(15):
            lines += ["  - kind: preferred-review", "    ref: PR-37", "    needs: '!anthropic/T4'" if i == 0 else f"    needs: need-{i:02d}"]
        lc_assets = w.write("\n".join(lines) + "\n", "land-check-assets.yaml")
        avail = "claude:claude-opus-5-5,antigravity:gemini-4-neon"
        return [
            Case(["land-check", "--ref", "PR-37", "--risk", "low", *w.common(lc_assets)], 2, ORCH_FINAL, env=w.env, cwd=w.dir, shows=("action: land now",)),
            Case(["land-check", "--ref", "PR-37", "--risk", "high", "--available", avail, *w.common(lc_assets)], 13, ORCH_FINAL, rc=3,
                 env=w.env, cwd=w.dir, shows=("followup: preferred-review PR-37", "hold landing until")),
        ]

    def exhaust_cases(self, w, avail):
        env = w.env
        msg = "You've hit your weekly limit · resets Nov 23, 3am (America/New_York)"
        ctr = [0]

        def fresh_assets(text):
            ctr[0] += 1
            return w.write(text, "exhaust-%d.yaml" % ctr[0])

        def large_sel_assets():
            lines = ["version: 1", "providers:", "  - id: claude", "    status: ok", "  - id: codex", "    status: ok"]
            for i in range(40):
                lines += ["  - id: ex%02d" % i, "    status: exhausted", "    exhausted_until: 2026-12-01T00:00:00+00:00"]
            return fresh_assets("\n".join(lines) + "\n")

        big_avail = avail + ",codex:gpt-6-2-sol"
        return [
            Case(lambda: ["exhaust", "claude", msg, *w.common(fresh_assets("version: 1\nproviders:\n  - id: claude\n    status: ok\n"))],
                 3, ORCH_FINAL, env=env, cwd=w.dir, shows=("claude: exhausted until ",)),
            Case(lambda: ["exhaust", "claude", msg, "--complexity", "standard", "--risk", "low", "--available", big_avail, *w.common(large_sel_assets())],
                 6, ORCH_FINAL, last="ex39", env=env, cwd=w.dir, shows=("claude: exhausted until ", "dispatch codex/gpt-6-2-sol")),
            Case(lambda: ["exhaust", "claude", msg, "--self", "--coordination", "2",
                          "--available", "claude:claude-opus-5-5,codex:gpt-6-2-sol",
                          *w.common(fresh_assets("version: 1\nproviders:\n  - id: claude\n    status: ok\n  - id: codex\n    status: ok\n"))],
                 6, ORCH_FINAL, env=env, cwd=w.dir, shows=("claude: exhausted until ", "orchestrator tier T3", "switch this conversation to codex/gpt-6-2-sol")),
            Case(lambda: ["exhaust", "claude", msg, "--self", "--coordination", "2",
                          "--available", "claude:claude-opus-5-5,codex:gpt-6-2-sol",
                          *w.common(fresh_assets("version: 1\nproviders:\n  - id: claude\n    status: ok\n  - id: codex\n    status: exhausted\n    exhausted_until: 2026-11-23T06:50:00+00:00\n"))],
                 5, ORCH_FINAL, rc=4, env=env, cwd=w.dir, shows=("claude: exhausted until ", "orchestrator-self", "schedule this conversation's resume")),
        ]

    def defer_cases(self, w, avail, assets):
        env = w.env
        ctr = [0]

        def fresh_assets(text):
            ctr[0] += 1
            return w.write(text, "defer-%d.yaml" % ctr[0])

        hold_text = (
            "version: 1\npreferences:\n  below_tier: wait\nproviders:\n"
            "  - id: claude\n    status: exhausted\n    exhausted_until: 2026-11-23T08:00:00+00:00\n"
            "  - id: codex\n    status: exhausted\n    exhausted_until: 2026-11-23T09:00:00+00:00\n"
        )
        rev_text = (
            "version: 1\nproviders:\n"
            "  - id: claude\n    status: ok\n"
            "  - id: codex\n    status: exhausted\n    exhausted_until: 2026-11-23T08:00:00+00:00\n"
        )
        return [
            Case(["defer", "--ref", "item-1", "--role", "implementer", "--complexity", "standard", "--risk", "low",
                  "--available", avail, *w.common(assets)],
                 5, ORCH_FINAL, rc=5, last="ex39", env=env, cwd=w.dir, shows=("do not defer item-1",)),
            Case(["defer", "--ref", "item-cap", "--role", "implementer", "--complexity", "standard", "--risk", "low",
                  "--available", avail, "--pool-busy", "claude=2", "--pool-cap", "2", *w.common(assets)],
                 5, ORCH_FINAL, rc=0, last="ex39", env=env, cwd=w.dir, shows=("treat as a batch cap",)),
            Case(lambda: ["defer", "--ref", "item-user", "--user-hold", "--needs", "provider:codex/T3",
                          "--after", "2026-11-23T08:02:00+00:00", *w.common(fresh_assets("version: 1\nproviders:\n  - id: codex\n    status: ok\n"))],
                 3, ORCH_FINAL, rc=0, env=env, cwd=w.dir, shows=("followup recorded: [resume] item-user", "hold item-user as the user asked")),
            Case(lambda: ["defer", "--ref", "item-hold", "--role", "implementer", "--complexity", "hard", "--risk", "high",
                          "--available", "claude:claude-opus-5-5,codex:gpt-6-2-sol", *w.common(fresh_assets(hold_text))],
                 4, ORCH_FINAL, rc=0, env=env, cwd=w.dir, shows=("followup recorded: [resume] item-hold", "hold until 2026-11-23T08:02:00+00:00")),
            Case(["defer", "--ref", "item-rev", "--role", "reviewer", "--complexity", "standard", "--risk", "medium",
                  "--available", "claude:claude-opus-5-5,claude:claude-sonnet-5-5,codex:gpt-6-2-sol",
                  "--implementer", "claude:claude-opus-5-5", *w.common(fresh_assets(rev_text))],
                 4, ORCH_FINAL, rc=5, env=env, cwd=w.dir, shows=("[note] reviewer degraded:", "do not defer item-rev")),
            Case(["defer", "--ref", "item-orch", "--role", "orchestrator", "--coordination", "2",
                  "--available", avail, *w.common(assets)],
                 6, ORCH_FINAL, rc=5, last="ex39", env=env, cwd=w.dir, shows=("orchestrator tier T3", "do not defer item-orch")),
        ]

    def select_scenarios(self, w):
        """Every select outcome that records a follow-up or stops: compact keeps the recording line and ends on the action."""
        exhausted = w.write(
            "version: 1\nproviders:\n  - id: claude\n    status: exhausted\n    exhausted_until: 2026-11-23T08:00:00+00:00\n"
            "  - id: codex\n    status: ok\n", "exhausted-assets.yaml")
        ui = {}
        for mode in ("defer", "ask", "proceed"):
            ui[mode] = w.write(
                "version: 1\npreferences:\n  pay_per_use: never\n  ui_fallback: %s\nproviders:\n"
                "  - id: claude\n    policy: preserve\n    status: exhausted\n    exhausted_until: 2026-11-23T08:00:00+00:00\n"
                "  - id: antigravity\n    policy: spend-first\n    status: ok\n    groups:\n"
                "      - name: Gemini\n        models: [gemini-4-neon]\n        status: ok\n        used_percent: 30\n"
                "        window: 7d\n        resets_at: 2026-11-26T15:58:04+00:00\n"
                "      - name: Claude\n        models: [claude-opus-5-5, claude-sonnet-5-5]\n        status: exhausted\n"
                "        used_percent: 100\n        window: 7d\n        resets_at: 2026-11-27T15:59:36+00:00\n"
                "  - id: codex\n    status: ok\n" % mode, "ui-%s-assets.yaml" % mode)
        both = "claude:claude-opus-5-5,codex:gpt-6-2-sol"
        fast = w.write(
            "preferences:\n  approved_fast: [{target: pool, until: 2026-11-21T00:00:00Z}]\nproviders:\n"
            "  - id: pool\n    service_tier: fast-when-approved\n    probe: {kind: codex}\n", "fast-assets.yaml",
        )
        ui_avail = "claude:claude-sonnet-5-5,antigravity:claude-sonnet-5-5,antigravity:gemini-4-neon,codex:gpt-6-2-sol"
        with open(PACE_FIXTURE, encoding="utf-8") as fh:
            pace = w.write(fh.read(), "quota-pace.yaml")
        base = lambda assets, avail, *more: ["select", "--available", avail, *more, *w.common(assets)]  # noqa: E731

        def case(argv, rc, final, *shows):
            return Case(argv, 4, re.compile(final), rc=rc, shows=shows, env=w.env, cwd=w.dir)

        return [
            case(base(fast, "pool:gpt-6-2-sol", "--complexity", "standard", "--risk", "low"), 0,
                 r"^action: dispatch \S+ @ \S+ \(service_tier=fast, quota_multiplier=2\.5\) now;"),
            case(base(pace, "provider-a:claude-opus-5-5,subscription-b:claude-opus-5-5", "--complexity", "hard", "--risk", "medium", "--ref", "pace-step"), 0,
                 r"^action: queue only this step until 2026-11-20T22:02:00\+00:00 .*schedule a retry and continue other work$",
                 "over pace: 43% used, 11% of 7d elapsed", "followup recorded: [resume] pace-step"),
            case(base(exhausted, both, "--complexity", "hard", "--risk", "high", "--ref", "a-stage"), 0,
                 r"^action: stage: dispatch Phase 1 \S+ @ \S+ \(service_tier=default\) now; switch to \S+ @ \S+ at the Phase 1 boundary \(earliest reset 2026-11-23T08:00:00\+00:00\)",
                 "followup recorded: [resume] a-stage"),
            case(base(exhausted, both, "--complexity", "hard", "--risk", "high", "--below-tier", "proceed", "--ref", "a-proceed"), 0,
                 r"^action: dispatch \S+ @ \S+ \(service_tier=default\) now \(below T4\);.*provisional", "followup recorded: [resume] a-proceed"),
            case(base(exhausted, both, "--complexity", "hard", "--risk", "high", "--below-tier", "wait", "--ref", "a-wait"), 4,
                 r"^action: hold until 2026-11-23T08:02:00\+00:00; follow-up (?:recorded|in place): schedule its wakeup$",
                 "followup recorded: [resume] a-wait"),
            case(base(ui["defer"], ui_avail, "--complexity", "standard", "--risk", "low", "--ui", "--ref", "a-ui"), 3,
                 r"^action: hold until \S+ \(preferred ui-ux-review exhausted\); record a resume follow-up$"),
            case(base(ui["ask"], ui_avail, "--complexity", "standard", "--risk", "low", "--ui", "--ref", "a-ui"), 3,
                 r"^action: ask the user once \(preferred ui-ux-review exhausted"),
            case(base(ui["proceed"], ui_avail, "--complexity", "standard", "--risk", "low", "--ui", "--ref", "a-ui"), 0,
                 r"^action: dispatch \S+ @ \S+ \(service_tier=default\) now; .*mark it provisional", "followup recorded: [ui-review] a-ui"),
            case(base(exhausted, both, "--complexity", "hard", "--risk", "medium", "--implementer", "gpt-6-2-sol"), 0,
                 r"^action: dispatch reviewer \S+ @ \S+ \(service_tier=default\) now; use a fresh review context; state the reviewer degradation in the report", "[note] reviewer degraded"),
            case(base(exhausted, both, "--complexity", "hard", "--risk", "high", "--implementer", "gpt-6-2-sol", "--ref", "a-rev-wait"), 4,
                 r"^action: hold the review until \S+; follow-up (?:recorded|in place): schedule its wakeup$",
                 "followup recorded: [resume] a-rev-wait"),
            case(base(exhausted, both, "--complexity", "hard", "--risk", "high", "--below-tier", "proceed", "--implementer", "gpt-6-2-sol", "--ref", "a-rev-proceed-wait"), 4,
                 r"^action: hold the review until \S+; follow-up (?:recorded|in place): schedule its wakeup$",
                 "followup recorded: [resume] a-rev-proceed-wait"),
        ]

    def launch_cases(self, w, assets, avail):
        w.write("GOAL: Contract test brief.\n", "brief.md")
        ok_spec = w.write(
            "version: 1\nrole: orchestrator\ntitle: contract launch\nbrief: brief.md\n"
            "rubric: {size: 2, uncertainty: 1, deps: 2, consequences: 1, verification: 1, coordination: 2}\n"
            "workspace: {strategy: worktree, base: origin/main, children: shared}\n",
            "ok.launch.yaml",
        )
        bad_lines = ["version: 2", "role: bad", "brief: no-such.md", "rubric: {}", "workspace: {strategy: bad}"]
        for i in range(15):
            bad_lines.append("extra%02d: 1" % i)
        bad_spec = w.write("\n".join(bad_lines) + "\n", "bad.launch.yaml")
        long_dir = os.path.join(w.dir, "deeply-nested-launch-plan-directory-for-contract-test")
        os.makedirs(long_dir, exist_ok=True)
        with open(os.path.join(long_dir, "brief.md"), "w", encoding="utf-8") as fh:
            fh.write("GOAL: Long path contract test.\n")
        long_spec = os.path.join(long_dir, "orch-role-pr2-review-with-a-long-name.launch.yaml")
        with open(long_spec, "w", encoding="utf-8") as fh:
            fh.write(
                "version: 1\nrole: orchestrator\ntitle: long name contract launch\nrepo: osnoser1/agent-orchestration\nbrief: brief.md\n"
                "rubric: {size: 2, uncertainty: 1, deps: 2, consequences: 1, verification: 1, coordination: 2}\n"
                "workspace: {strategy: worktree, base: origin/main, children: shared}\n"
            )
        long_repo_spec = os.path.join(long_dir, "implementer-with-a-very-long-repository-basename.launch.yaml")
        with open(long_repo_spec, "w", encoding="utf-8") as fh:
            fh.write(
                "version: 1\nrole: implementer\ntitle: long repo contract launch\nrepo: osnoser1/a-very-long-repository-basename-for-tests\n"
                "brief: brief.md\nrubric: {size: 1, uncertainty: 1, deps: 0, consequences: 0, verification: 0, coordination: 0}\n"
            )
        launch_avail = "claudeAgent:claude-opus-5-5," + avail.partition(",")[2]
        long_avail = "claudeAgent_secondary_01:claude-opus-5-5," + avail.partition(",")[2]
        return [
            Case(
                ["launch", ok_spec, "--no-probe", "--available", launch_avail, *w.common(assets)],
                9, ORCH_FINAL, last="ex39", env=w.env, cwd=w.dir,
                shows=("role: orchestrator", "requested: claudeAgent:claude-opus-5-5@high", "payload:", "log: orch.py log"),
            ),
            Case(
                ["launch", long_spec, "--no-probe", "--available", long_avail, *w.common(assets)],
                9, ORCH_FINAL, last="ex39", env=w.env, cwd=w.dir,
                shows=("requested: claudeAgent_secondary_01:claude-opus-5-5@high", "log: orch.py log"),
            ),
            Case(  # medium effort + long instance id + long repo: the log: line still fits (optional flags dropped, noted)
                ["launch", long_repo_spec, "--no-probe", "--available", "claudeAgent_secondary_01:claude-opus-5-5", *w.common(assets)],
                9, ORCH_FINAL, env=w.env, cwd=w.dir,
                shows=("requested: claudeAgent_secondary_01:claude-opus-5-5@medium", "log: orch.py log"),
            ),
            Case(["launch", bad_spec, "--no-probe", *w.common(assets)], 13, CHECK_FINAL, rc=1, last="extra14", env=w.env, cwd=w.dir),
        ]

    def scope_cases(self, w):
        repo = os.path.join(w.dir, "repo")
        os.makedirs(repo)
        cfg = ["-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null"]

        def git(*argv):
            subprocess.run(["git", *cfg, *argv], cwd=repo, check=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)

        git("init", "-q", "-b", "main")
        with open(os.path.join(repo, "a.txt"), "w") as fh:
            fh.write("a\n")
        git("add", "-A")
        git("commit", "-q", "-m", "base")
        git("checkout", "-q", "-b", "feature")
        os.makedirs(os.path.join(repo, "elsewhere"))
        for i in range(200):  # outside --expect, over budget; 40 are also strays or manifests
            name = "elsewhere/f%03d%s" % (i, ".log" if i % 5 == 0 else "")
            with open(os.path.join(repo, name), "w") as fh:
                fh.write("x\n" * 5)
        for i in range(20):
            os.makedirs(os.path.join(repo, "pkg%02d" % i))
            with open(os.path.join(repo, "pkg%02d" % i, "package.json"), "w") as fh:
                fh.write("{}\n")
        base = ["scope", "--base", "main", "--repo", repo, "--max-files", "50", "--max-lines", "100", "--expect", "src/**"]
        return [
            Case(base, 3, ORCH_FINAL, last="f199", env=w.env, cwd=w.dir),
            Case(["scope", "--base", "no-such-ref", "--repo", repo], 4, ORCH_FINAL, rc=1, env=w.env, cwd=w.dir),
            Case(["scope", "--base", "main", "--repo", repo, "--role", "orchestrator", "--task", "implementation",
                  "--risk", "high", "--outcome", "Update the index", "--stop", "Index counts agree",
                  "--assets", w.write("preferences: {surface: {delegate_high_risk: true}}\n", "scope-assets.yaml")],
                 6, ORCH_FINAL, env=w.env, cwd=w.dir, shows=("Stop criterion: Index counts agree",)),
        ]

    def check_cases(self, w):
        # 60 providers, only 3 offered: 57 notes in one group
        lines = ["version: 1", "providers:"] + ["  - id: p%02d" % i for i in range(60)]
        ok_assets = w.write("\n".join(lines) + "\n", "ok-assets.yaml")
        # 40 providers with a bad status: 40 errors
        lines = ["version: 1", "providers:"]
        for i in range(40):
            lines += ["  - id: bad%02d" % i, "    status: nonsense"]
        bad_assets = w.write("\n".join(lines) + "\n", "bad-assets.yaml")
        targets = ", ".join(f"missing-{i:02d}" for i in range(20))
        unlisted = w.write(f"preferences:\n  approved_fast: [{targets}]\nproviders: []\n", "unlisted-assets.yaml")
        lockfile = w.write("{}\n", "empty-skill-lock.json")
        return [
            Case(["check", "--lockfile", ""], 2, CHECK_FINAL, rc=1,
                 shows=("error: --lockfile requires a non-empty path",), env=w.env, cwd=w.dir),
            Case(["check", "--assets", ok_assets, "--now", NOW, "--lockfile", lockfile, "--available", "p00:claude-opus-5-5"], 5,
                 CHECK_FINAL, last="p59", env=w.env, cwd=w.dir),
            Case(["check", "--assets", bad_assets, "--now", NOW, "--lockfile", lockfile], 13, CHECK_FINAL, rc=1, last="bad39", env=w.env, cwd=w.dir),
            Case(["check", "--assets", unlisted, "--now", NOW, "--lockfile", lockfile], 3, CHECK_FINAL,
                 hides=("missing-19",), shows=("warning: approvals reference providers absent from assets:", MORE),
                 env=w.env, cwd=w.dir),
        ]

    def probe_cases(self, w):
        assets = w.probe_assets()
        grouped = w.probe_assets(exhausted=0, ok=3, name="grouped-assets.yaml")
        unsaved = os.path.join(w.dir, "never-written.yaml")  # no assets file: results are not saved
        def expired_approvals():
            lines = ["preferences:", "  approved_emergency:"]
            lines.extend(f'    - {{target: "pool-{i:02d}:*", until: 2026-11-20T00:00:00Z}}' for i in range(19))
            lines.append("providers:")
            return ["--harness", "t3", "probe", *w.common(w.write("\n".join(lines) + "\n", "expired-approvals.yaml"))]

        return [
            Case(expired_approvals, 12, ORCH_FINAL, last="pool-18:*", env=w.env, cwd=w.dir,
                 shows=("expired approval: approved_emergency pool-00:*",)),
            Case(["--harness", "t3", "probe", *w.common(assets)], 12, ORCH_FINAL, rc=4, last="ex29", env=w.env, cwd=w.dir),
            Case(["--harness", "t3", "probe", *w.common(grouped)], 5, ORCH_FINAL, shows=("[not ok: Claude and GPT models]",), env=w.env, cwd=w.dir),
            Case(["probe", *w.common(unsaved)], 4, re.compile(r"^action: .*results not saved .*offer probe --init to the user"),
                 shows=("[note] no assets file",), env=w.env, cwd=w.dir),
        ]

    def policy_cases(self, w):
        ok_repo = os.path.join(w.dir, "policy-ok-repo")
        os.makedirs(ok_repo)
        globs = "; ".join("area%02d/**" % i for i in range(30))
        failures = "; ".join("/err%02d/ => rerun" % i for i in range(25))
        with open(os.path.join(ok_repo, "AGENTS.md"), "w", encoding="utf-8") as fh:
            fh.write(
                "# AGENTS\n\n## Orchestration\n"
                "- Implement: plan-exec\n"
                "- High risk: %s\n"
                "- Models: UI/UX work → family:anthropic\n"
                "- Known failures: %s\n" % (globs, failures)
            )
        bad_repo = os.path.join(w.dir, "policy-bad-repo")
        os.makedirs(bad_repo)
        bad_lines = "\n".join("- Unknown%02d: x" % i for i in range(25))
        with open(os.path.join(bad_repo, "AGENTS.md"), "w", encoding="utf-8") as fh:
            fh.write("# AGENTS\n\n## Orchestration\n" + bad_lines + "\n")
        return [
            Case(["policy", "--context-tokens", "900000", "--repo", ok_repo, "--assets", w.assets], 1, ORCH_FINAL,
                 shows=("action: keep context (unknown window; pass --context-window or refresh on harness signals)",), env=w.env, cwd=w.dir),
            Case(["policy", "--repo", ok_repo, "--assets", w.assets], 8, CHECK_FINAL, last="area29/**", env=w.env, cwd=w.dir),
            Case(["policy", "--repo", bad_repo, "--assets", w.assets], 15, CHECK_FINAL, rc=1, last="Unknown24", env=w.env, cwd=w.dir),
        ]

    def test_every_subcommand_has_a_contract_case(self):
        orch = load_module("orch_contract", ORCH)
        sub = next(a for a in orch.build_parser()._actions if hasattr(a, "choices") and a.choices and a.dest == "cmd")
        self.assertEqual(sorted(self.cases()), sorted(sub.choices), "add a contract case for every orch.py subcommand")

    def test_compact_output_is_bounded_and_ends_with_one_decision(self):
        from tests.test_behaviour import INPUTS, SKILL, behaviour, case_named

        orch = load_module("orch_contract_output", ORCH)
        parser = orch.build_parser()
        legacy = set()

        def check_gate(command, rc, output, *, input_validation=False):
            if observed := assert_gate_action(command, rc, output, parser, input_validation=input_validation):
                legacy.add(observed)
        for name, cases in self.cases().items():
            for i, case in enumerate(cases):
                with self.subTest(command=name, case=i):
                    (rc, lines), (rc_full, full) = run(ORCH, case, module=orch)
                    assert_contract(self, case, rc, lines, rc_full, full)
                    for output in (lines, full):
                        check_gate(name, rc, "\n".join(output), input_validation=case.input_validation)
        for name in ("recover-dispatch", "completion-driven-recovery", "queue-one-step", "sensitive-land-receipts"):
            with self.subTest(scenario=name):
                for recorded, actual in behaviour.replay_rows(case_named(name), SKILL, INPUTS, run_cli):
                    if args := recorded.get("orch"):
                        check_gate(args[0], actual["rc"], actual["response"])
        self.assertEqual(LEGACY_HOLDS - legacy, set(), "Remove unused legacy hold exceptions")

    def test_help_is_short_and_has_an_example(self):
        orch = load_module("orch_contract_help", ORCH)
        sub = next(a for a in orch.build_parser()._actions if a.dest == "cmd")
        assert_help(self, ORCH, sub.choices, "orch.py")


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


# ---------- large fixtures for tools/repo.py ----------
class RepoContract(unittest.TestCase):
    def setUp(self):
        self.repo = load_module("repo_contract", REPO)

    def fixture(self, mutate=None):
        tmp = tempfile.mkdtemp(prefix="repo-contract-")
        self.addCleanup(shutil.rmtree, tmp, True)
        self.repo.write_fixture(tmp)
        if mutate:
            mutate(tmp)
        return tmp

    def broken(self, root):
        links = "".join("[x](docs/missing%03d.md)\n" % i for i in range(100))
        leaks = "".join("See /home/alice%02d/notes.\n" % i for i in range(30))
        self.repo._append(root, "README.md", "\n" + links + leaks)

    def cases(self):
        broken = self.fixture(self.broken)
        clean = self.fixture()
        lint_root = self.fixture(lambda root: self.repo._write(root, "oversized.py", "\n" * 801))
        behaviour = self.repo.load_behaviour()
        happy_count = len(behaviour.happy_counts(behaviour.load_happy_paths(Path(REPO_ROOT))))
        no_base = self.fixture()
        missing_terms = {"AO_PRIVATE_TERMS": os.path.join(clean, "absent.txt")}
        private = self.fixture(self.repo._git_repo)
        term_path = os.path.join(private, "synthetic-terms.txt")
        self.repo._write(private, "synthetic-terms.txt", "example-private.account\n")
        self.repo._append(private, "README.md", "\n" + "example-private.account\n" * 40)
        skill_pr = self.fixture(self.repo._git_repo)
        self.repo._append(skill_pr, "skills/agent-orchestration/SKILL.md", "\nSkill change\n")
        self.repo._write(skill_pr, self.repo.FIX_FRAGMENT_PATH, self.repo.FIX_FRAGMENT)
        subprocess.run(["git", "add", "-A"], cwd=skill_pr, check=True)
        subprocess.run(["git", *self.repo.GIT_FIXTURE_CFG, "commit", "-qm", "skill change"], cwd=skill_pr, check=True)
        self.repo._write(skill_pr, "body.md", "## Generality\n<!-- Fill in -->\n## Configurability\nTBD\n")
        load_root = self.fixture()
        self.repo._write(load_root, self.repo.LOAD_ROUTES, json.dumps({
            f"workflow {i:02d}": ["references/harnesses.md#harnesses"] for i in range(12)
        }))
        return {
            "check": [
                Case(["check", "--root", broken], 25, CHECK_FINAL, rc=1, last="missing099", env=missing_terms),
                Case(["check", "--root", clean], 2, CHECK_FINAL, env=missing_terms,
                     shows=("note: private-terms: scan skipped; configure AO_PRIVATE_TERMS or ~/.config/agent-orchestration/private-terms.txt",)),
                Case(["check", "--root", no_base, "--base", "origin/no-such-ref"], 6, CHECK_FINAL, rc=1, env=missing_terms),
                Case(["check", "--root", private], 12, CHECK_FINAL, rc=1, last="README.md:40:",
                     env={"AO_PRIVATE_TERMS": term_path}, shows=("error: private-terms: README.md:",)),
                Case(["check", "--self-test"], 1, CHECK_FINAL),
            ],
            "check-pr": [
                Case(["check-pr", "--body-file", "unused.md", "--root", private, "--base", "HEAD"], 2, CHECK_FINAL),
                Case(["check-pr", "--body-file", "body.md", "--base", "HEAD~1", "--root", skill_pr], 7, CHECK_FINAL, rc=1,
                     cwd=skill_pr, shows=("fill in ## Generality", "fill in ## Configurability", "expected one ## Determinism",
                                          "expected one ## Verification", "expected one ## Not verified")),
            ],
            "lint": [
                Case(["lint", "--root", clean], 1, CHECK_FINAL),
                Case(["lint", "--root", lint_root], 2, ORCH_FINAL, rc=1, shows=("split oversized.py (801 > 800)",)),
            ],
            "load": [
                Case(["load", "--root", load_root], 13, CHECK_FINAL, last="workflow 11:",
                     shows=("… 2 more (rerun with --full)",), hides=("  references/harnesses.md#harnesses",)),
                Case(["load", "--root", clean], 2, CHECK_FINAL, rc=1),
            ],
            "behaviour": [
                Case(["behaviour"], 1, CHECK_FINAL, runner=self.behaviour_runner,
                     shows=(f"{happy_count} happy-path budgets matched",), hides=("happy path: dispatch: 3/3",)),
                Case(["behaviour", "--live"], 1, CHECK_FINAL, rc=1, shows=("supply all live pins and limits",)),
            ],
            "conformance": [
                Case(["conformance"], 4, CHECK_FINAL, shows=("replayed 3 harness fixture(s) offline",)),
                Case(["conformance", "--harness", "claude", "--harness-version", "2.1.330"], 2, CHECK_FINAL,
                     shows=("fixture: claude 2.1.330",)),
                Case(["conformance", "--harness", "codex", "--harness-version", "0.0.0"], 2, ORCH_FINAL,
                     shows=("unverified: codex 0.0.0",)),
                Case(["conformance", "--harness-version", "0.0.0"], 1, CHECK_FINAL, rc=1,
                     shows=("pair --harness-version with --harness",)),
            ],
            "golden-diff": [self.golden_diff_case(), self.golden_diff_case(err=True)],
            "release": [self.release_case()],
            "perf": [Case(["perf", "--runs", "0"], 2, CHECK_FINAL, rc=1, shows=("--runs must be positive",))],
        }

    def behaviour_runner(self, extra):
        lines = []
        args = self.repo.build_parser().parse_args(["behaviour", *extra])
        rc = self.repo.cmd_behaviour(args, out=lines.append, cli=run_cli)
        return rc, lines

    def golden_diff_case(self, err=False):
        repo = self.repo
        snap = lambda verb: "".join("=== select c%03d\nrc: 0\naction: %s %03d\n" % (i, verb, i) for i in range(60))  # noqa: E731

        def runner(extra):
            lines = []
            root = self.fixture()
            os.makedirs(os.path.join(root, repo.GOLDEN_DIR))
            repo._write(root, repo.GOLDEN_DIR + "/select.txt", snap("new"))
            fake = lambda argv, cwd: ((1, "fatal: bad ref") if err else  # noqa: E731
                                      (0, "tests/fixtures/golden/select.txt\n") if argv[1] == "ls-tree" else (0, snap("old")))
            rc = repo.cmd_golden_diff(root, "origin/main", fake, out=lines.append, full="--full" in extra)
            return rc, lines

        return Case(["golden-diff"], 2 if err else 13, CHECK_FINAL, rc=1 if err else 0, runner=runner,
                    last=None if err else "old 059 -> new 059")

    def release_case(self):
        repo = self.repo

        class Fake:
            def __call__(self, argv, cwd):
                if argv[:2] == ["git", "status"]:
                    return 0, " M x\n"
                if argv[:3] == ["git", "rev-parse", "--abbrev-ref"]:
                    return 0, "feature\n"
                return 1, "no network"

        root = self.fixture()

        def runner(extra):
            lines = []
            rc = repo.cmd_release(root, False, Fake(), lambda r: repo.Report(), out=lines.append, full="--full" in extra)
            return rc, lines

        return Case(["release"], 12, CHECK_FINAL, rc=1, runner=runner)

    def test_every_subcommand_has_a_contract_case(self):
        sub = next(a for a in self.repo.build_parser()._actions if a.dest == "cmd")
        self.assertEqual(sorted(self.cases()), sorted(sub.choices), "add a contract case for every repo.py subcommand")

    def test_compact_output_is_bounded_and_ends_with_one_decision(self):
        for name, cases in self.cases().items():
            for i, case in enumerate(cases):
                with self.subTest(command=name, case=i):
                    (rc, lines), (rc_full, full) = run(REPO, case)
                    assert_contract(self, case, rc, lines, rc_full, full)

    def test_self_test_is_one_line_unless_full(self):
        (rc, lines), (_, full) = run(REPO, Case(["check", "--self-test"], 1, CHECK_FINAL))
        self.assertEqual((rc, len(lines)), (0, 1), lines)
        self.assertGreater(len(full), 20)
        self.assertTrue(all("fired" in l or "pass" in l for l in full[:-1]))

    def test_check_errors_say_what_to_do(self):
        root = self.fixture(lambda r: self.repo._append(r, "README.md", "\n[x](docs/missing.md)\n"))
        (_, lines), _ = run(REPO, Case(["check", "--root", root], 5, CHECK_FINAL, rc=1))
        self.assertIn("fix or remove the broken link", lines[-1])
        (_, lines), _ = run(REPO, Case(["check", "--root", root, "--base", "origin/no-such-ref"], 7, CHECK_FINAL, rc=1))
        self.assertIn("run: git fetch", lines[-1])  # the closing line carries the git hint, not "run bump"
        self.assertNotIn("bump", lines[-1])

    def test_help_is_short_and_has_an_example(self):
        sub = next(a for a in self.repo.build_parser()._actions if a.dest == "cmd")
        assert_help(self, REPO, sub.choices, "repo.py")


if __name__ == "__main__":
    unittest.main()
