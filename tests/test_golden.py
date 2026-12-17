"""Golden-output snapshots of orch.py and the escalate never-step-down property.

Snapshots: tests/fixtures/golden/<group>.txt, one `=== <argv>` case per run (compact, then `--full`), with the exit code,
stdout+stderr, and the follow-ups `select` left in the assets copy or the payload `launch` wrote. Inputs live in
tests/fixtures/golden/input and are copied to a fresh temp dir per run (HOME points there too), so ~/.config is never
read; paths print as <TMP>/<REPO>.
Regenerate only when a change intends to alter output: GOLDEN_UPDATE=1 python3 -m unittest tests.test_golden
"""
import contextlib
from copy import deepcopy
import difflib
from functools import cache
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

HERE = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(HERE)
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)
from tools.behaviour import fixture_checkout, fixture_env, fixture_target

from tests._isolation import isolate_module, run_orch  # noqa: E402
from tests.harness_fixture_evidence import t3_projection  # noqa: E402
from tools.behaviour import normalize_skill_update  # noqa: E402

setUpModule = isolate_module

SCRIPTS = os.path.join(REPO_ROOT, "skills", "agent-orchestration", "scripts")
ORCH = os.path.join(SCRIPTS, "orch.py")
CATALOG = os.path.join(REPO_ROOT, "skills", "agent-orchestration", "catalog.yaml")
GOLDEN = os.path.join(HERE, "fixtures", "golden")
INPUT = os.path.join(GOLDEN, "input")
NOW = "2026-11-20T21:00:00Z"
DIFF_LINES = 40

sys.path.insert(0, SCRIPTS)
import orch  # noqa: E402

AVAIL = {  # --available sets: healthy, low/instance ids, emergency/coordinator, tier-meeting models exhausted
    "main": "claudeAgent:claude-opus-5-5,claudeAgent:claude-sonnet-5-5,codex:gpt-6.2-sol,codex:gpt-6-luna,"
            "antigravity:gemini-4-neon,antigravity:claude-opus-5-5",
    "low": "claudeAgent_secondary_01:claude-opus-5-5,claudeAgent_secondary_01:claude-haiku-5-5,spent:gpt-6-2-sol,"
           "antigravity:gemini-4-hydrogen,antigravity:claude-sonnet-5-5,openai-api:gpt-6-2-sol",
    "edge": "codex:gpt-6-2-astra,codex:gpt-6-1-terra,antigravity:gemini-pro-orchestrator-neon,claudeAgent:claude-fable-5-2",
    "spent": "spent:claude-opus-5-5,spent:gpt-6-2-sol,antigravity:claude-opus-5-5,codex:gpt-6-1-terra,codex:gpt-6-luna",
}



def shared_catalog():
    """Parse the immutable bundled catalog once, with a fresh copy for each command."""
    assets = orch._sibling_module("orch_assets")
    original = assets.load_file
    catalog = original(CATALOG)

    def load(path):
        return deepcopy(catalog) if os.fspath(path) == CATALOG else original(path)

    return patch.object(assets, "load_file", load)


def common(assets="quota.yaml"):
    return ["--assets", "<TMP>/" + assets, "--catalog", "<REPO>/skills/agent-orchestration/catalog.yaml", "--now", NOW]


def matrix():
    """{group: [argv, ...]}; each argv runs compact and with --full."""
    sel, cx_all = [], ("trivial", "standard", "hard", "frontier")
    for name, avail in AVAIL.items():
        for cx in cx_all:
            for risk in ("low", "medium", "high"):
                ref = ["--ref", "item-%s-%s" % (cx, risk)] if name == "spent" else []
                sel.append(["select", "--complexity", cx, "--risk", risk, "--available", avail, *ref, *common()])
    for extra in (["--ui"], ["--ui", "--fallback", "defer", "--ref", "ui-1"], ["--prefer-family", "openai"],
                  ["--fail-on-low"], ["--below-tier", "proceed", "--ref", "bt-1"], ["--below-tier", "wait", "--ref", "bt-2"]):
        sel.append(["select", "--complexity", "hard", "--risk", "high", "--available", AVAIL["spent"], *extra, *common()])
    for impl in ("gpt-6-2-sol", "claude-opus-5-5", "gemini-4-neon"):
        for name in ("main", "low"):
            for cx, risk in (("standard", "low"), ("standard", "high"), ("hard", "medium"), ("frontier", "high")):
                sel.append(["select", "--role", "reviewer", "--complexity", cx, "--risk", risk, "--implementer", impl,
                            "--available", AVAIL[name], *common()])
    # A same-model reviewer at T3 beats a different model below T3 in a single-family harness.
    sel.append(["--harness", "codex", "select", "--role", "reviewer", "--complexity", "hard", "--risk", "medium",
                "--implementer", "gpt-6-2-sol@high", "--available", "codex:gpt-6-2-sol,codex:gpt-6-1-terra",
                *common()])
    for assets in ("quota.yaml", "quota-orch.yaml"):
        for name, avail in AVAIL.items():
            for coord in "012":
                sel.append(["select", "--role", "orchestrator", "--coordination", coord, "--available", avail, *common(assets)])
        for phase in ("plan", "review", "supervise"):
            sel.append(["select", "--role", "orchestrator", "--coordination", "1", "--phase", phase, "--current",
                        "claudeAgent:claude-opus-5-5@high", "--available", AVAIL["main"], *common(assets)])
    reset_avail = "codex:gpt-6-2-sol,claudeAgent:claude-opus-5-5"
    for cx in ("hard", "frontier"):
        sel.append(["select", "--role", "implementer", "--complexity", cx, "--risk", "medium",
                    "--available", reset_avail, *common("quota-manual-reset.yaml")])
    approval_args = ["select", "--complexity", "frontier", "--risk", "low",
                     "--available", "codex:gpt-6-2-sol,codex:gpt-6-2-astra", *common("quota-approvals.yaml")]
    sel += [approval_args, [*approval_args[:-1], "2026-11-20T22:00:00Z"]]
    pace = ["select", "--complexity", "hard", "--risk", "medium", "--ref", "worker-1",
            "--available", "provider-a:claude-opus-5-5,subscription-b:claude-opus-5-5", *common("quota-pace.yaml")]
    sel += [pace, [*pace[:-1], "2026-11-20T22:02:00Z"]]
    exhaust = [["exhaust", "codex", "limit reached", "--role", "implementer", "--complexity", "frontier",
                "--risk", "medium", "--available", reset_avail, *common("quota-manual-reset.yaml")]]
    rubric = ("--size", "--uncertainty", "--deps", "--consequences", "--verification", "--coordination")
    classify = [["classify", *[x for k, v in zip(rubric, r) for x in (k, v)], "--assets", "<TMP>/quota.yaml"]
                for r in ("000000", "100000", "111111", "212112", "222222", "020201")]
    led = ["--ledger", "<TMP>/ledger.jsonl", *common()]
    status = [["status", "codex", "low", *common()]]
    history = [["history", *x, *led] for x in ([], ["--last", "2"], ["--ref", "PR-1"], ["--ref", "nope"])]
    history += [["history", "--compare", "engine-a@high,engine-b@low", "--since", "2026-11-20T20:10:00Z",
                 "--ledger", "<TMP>/outcomes-ledger.jsonl", *common()]]
    history += [["history", "--role", r, *by, *led] for r in ("implementer", "reviewer", "orchestrator")
                for by in ([], ["--by", "model,effort"])]
    launch = [["launch", "<TMP>/%s.launch.yaml" % s, "--no-probe", *av, "--out", "<TMP>/payload.json", *common()]
              for s in ("orchestrator", "reviewer") for av in ([], ["--available", AVAIL["low"]])]
    launch.append(["launch", "<TMP>/orchestrator.launch.yaml", "--no-probe", "--available", "codex:gpt-6-2-sol",
                   "--out", "<TMP>/payload.json", *common("quota-approvals.yaml")])
    esc = lambda role, cur, avail, *more, assets="quota.yaml", cause="rework", ref="item-9": [  # noqa: E731
        "escalate", "--role", role, "--ref", ref, "--current", cur, "--cause", cause, "--available", avail,
        *more, "--dry-run", *led[:2], *common(assets)]
    hl, sl = ("--complexity", "hard", "--risk", "low"), ("--complexity", "standard", "--risk", "low")
    escalate = [
        esc("implementer", "codex:gpt-6-2-sol@medium", AVAIL["main"], *hl),
        esc("implementer", "claudeAgent:claude-haiku-5-5@xhigh", AVAIL["main"], *sl),
        esc("implementer", "codex:gpt-6-2-sol@xhigh", "codex:gpt-6-2-sol", *hl),
        esc("implementer", "claudeAgent:claude-fable-5-2@high", AVAIL["main"], *hl),
        esc("implementer", "codex:gpt-6-1-terra@none", AVAIL["edge"], *sl),
        esc("implementer", "antigravity:gemini-4-argon@low", AVAIL["low"], *sl),
        esc("reviewer", "antigravity:gemini-4-neon@high", AVAIL["main"], *hl, "--implementer", "gpt-6-2-sol"),
        esc("reviewer", "claudeAgent:claude-sonnet-5-5@xhigh", AVAIL["main"], *hl, "--implementer", "claude-opus-5-5"),
        esc("orchestrator", "claudeAgent:claude-opus-5-5@medium", AVAIL["main"], "--coordination", "1", assets="quota-orch.yaml"),
        esc("orchestrator", "codex:gpt-6-2-sol@high", AVAIL["main"], "--coordination", "2"),
        esc("orchestrator", "codex:gpt-6-2-sol@high", AVAIL["main"], "--coordination", "2", "--findings", "9", cause="findings"),
        esc("orchestrator", "antigravity:gemini-pro-orchestrator-neon@high", AVAIL["main"], "--coordination", "0"),
        esc("implementer", "codex:gpt-6-2-sol@xhigh", AVAIL["main"], *hl, ref="PR-1"),
        esc("implementer", "codex:gpt-6-2-sol@medium", AVAIL["main"], *hl, "--findings", "1", cause="findings"),
        esc("implementer", "codex:gpt-6-2-sol@medium", AVAIL["main"], *hl, "--findings", "4", cause="findings"),
        esc("implementer", "claudeAgent:claude-sonnet-5-5@high", AVAIL["low"], *hl, cause="status"),
        esc("implementer", "codex:no-such-model@high", AVAIL["main"], *hl),
    ]
    lc_avail = "claude:claude-opus-5-5,antigravity:gemini-4-neon"
    lc_base = ["--assets", "<TMP>/quota-land.yaml", "--catalog", "<REPO>/skills/agent-orchestration/catalog.yaml"]
    land_check = [
        ["land-check", "--ref", "PR-37", "--risk", "low", "--available", lc_avail, *lc_base, "--now", NOW],
        ["land-check", "--ref", "PR-37", "--risk", "medium", "--available", lc_avail, *lc_base, "--now", NOW],
        ["land-check", "--ref", "PR-99", "--risk", "high", "--available", lc_avail, *lc_base, "--now", NOW],
        ["land-check", "--ref", "PR-37", "--risk", "high", "--available", lc_avail, *lc_base, "--now", NOW],
        ["land-check", "--ref", "PR-37", "--risk", "high", "--available", lc_avail, *lc_base, "--now", "2026-11-20T11:00:00Z"],
        ["land-check", "--ref", "PR-37", "--risk", "high", "--available", lc_avail, *lc_base, "--now", "2026-11-20T22:00:00Z"],
        ["land-check", "--ref", "PR-37", "--risk", "high", "--available", "claude:claude-opus-5-5", *lc_base, "--now", NOW],
        ["land-check", "--ref", "PR-37", "--risk", "high", *lc_base, "--now", NOW],
        ["land-check", "--ref", "PR-38", "--risk", "high", "--available", "claude:claude-opus-5-5", *lc_base, "--now", NOW],
    ]
    review_ledger = ["--ledger", "<TMP>/evidence.jsonl", "--now", NOW]
    ranged_land = ["land-check", "--repo", "<TMP>/review-tree", "--ref", "PR-2", "--risk", "low", *review_ledger]
    land_check += [[*ranged_land, "--base", "<REVIEW_BASE>"],
                   [*ranged_land, "--base", "<REVIEW_PRIOR>"],
                   [*ranged_land, "--base", "<REVIEW_BASE>", "--head", "<REVIEW_PRIOR>"]]
    plan_check = [["plan-check", "<TMP>/" + f, *x] for f in ("plan-bounded.md", "plan-log.md", "missing.md", "plan-items.md")
                  for x in ([], ["--max-lines", "3", "--max-kb", "1"])]
    retro_check = [["retro-check", "--repo", r, "--ledger", "<TMP>/ledger.jsonl"] for r in ("demo", "shop", "project-c", "/src/none")]
    retro_check += [["retro-check", "--repo", r, "--dispatch", ref, "--ledger", "<TMP>/ledger.jsonl", "--now", NOW]
                    for r, ref in (("shop", "retro-5"), ("project-c", "retro-14"), ("project-c", "retro-12"))]
    retro_check += [["retro-check", "--repo", "running", "--ledger", "<TMP>/ledger.jsonl", "--now", when]
                    for when in (NOW, "2026-11-21T02:30:00Z")]
    retro_check += [["retro-check", "--repo", "running", "--claim", "fixture-claim", "--ledger", "<TMP>/ledger.jsonl", "--now", NOW, *flags]
                    for flags in ([], ["--file", "group-1", "--rows", "21", "--severity", "P3"])]
    retro_check.append(["retro-check", "--repo", "example", "--ledger", "<TMP>/ledger-daily.jsonl",
                        "--assets", "<TMP>/ledger-daily.yaml", "--now", NOW])
    tick = [["tick", "<TMP>/worker.threads.json", "--now", when] for when in (NOW, "2026-11-21T02:30:00Z")]
    tick += [["tick", "--plans-dir", "<TMP>/conversation-plans", "--snapshot", "<TMP>/conversations.json", "--now", NOW]]
    ledger_check = [["ledger-check", "--ledger", "<TMP>/ledger.jsonl", "--plans-dir", "<TMP>", "--repo", repo, "--now", NOW]
                    for repo in ("shop", "demo", "workers")]
    ledger_check += [["ledger-check", "--ledger", "<TMP>/ledger-daily.jsonl", "--assets", "<TMP>/ledger-daily.yaml", "--now", NOW]]
    review_round = [["review-round", "--repo", "workers", "--ref", "PR-2", "--run-id", "review-1", "--result", result, *led]
                    for result in ("clean", "findings", "regression", "design-gap")]
    review_round.append(["review-round", "--ref", "PR-2", "--text-only", *led])
    review_round.append(["review-round", "--ref", "PR-2", "--text-only", "--result", "findings", *led])
    cap_round = ["review-round", "--repo", "workers", "--ref", "PR-2", "--run-id", "review-2",
                 "--ledger", "<TMP>/ledger.jsonl", *common("review-caps.yaml")]
    review_round += [[*cap_round, "--finding-class", kind] for kind in ("other=2", "regression-vs-base")]
    review_round.append([*cap_round, "--finding-class", "follow-up=2", "--finding-class", "accepted-risk"])
    review_round.append([*cap_round, "--finding-class", "accepted-risk=2"])
    review_round.append([*cap_round, "--result", "design-gap"])
    review_round.append([*cap_round, "--result", "regression", "--finding-class", "accepted-risk"])
    review_round.append([*cap_round, "--self"])
    ranged_review = ["review-round", "--repo-dir", "<TMP>/review-tree", "--ref", "PR-2",
                     "--run-id", "review-next", "--base", "<REVIEW_BASE>", "--head", "<REVIEW_HEAD>",
                     "--evidence", "unit:passed", "--result", "clean", *review_ledger]
    review_round += [ranged_review, [*ranged_review, "--delta-from", "<REVIEW_PRIOR>"], [*ranged_review, "--dirty"]]
    rebalance = [["rebalance", "<TMP>/rebalance.json", "--available", pairs, *common("rebalance.yaml")]
                 for pairs in ("reserve:claude-sonnet-5-5", "reserve:claude-sonnet-5-5,first:claude-sonnet-5-5", "invalid-pair")]
    prod_check = [["prod-check", "--repo", "<TMP>/prod-policy", "--target", "deploy/live/app", "--now", NOW, *flags]
                  for flags in ([], ["--landed"], ["--landed", "--observation-until", "2026-11-20T22:00:00Z"],
                                ["--landed", "--observation-until", "2026-11-20T22:00:00"])]
    report = [["report", "--ledger", "<TMP>/ledger.jsonl", "--event", "event-1", "--conversation-language", "es", "--kind", kind]
              for kind in ("update", "ack", "resource-release", "no-reply")]
    report.append(["report", "--repo", "<TMP>/missing", "--event", "event-2", "--kind", "update", "--now", NOW])
    item_plan = "<TMP>/plan-items.md"
    item = [
        ["item", item_plan, "B", "--state", "queued", "--no-needs-owner", "--now", NOW],
        ["item", item_plan, "C", "--thread", "worker-1", "--thread", "worker-2", "--json", "--now", NOW],
        ["item", item_plan, "new task", "--after", "B", "--now", NOW],
        ["item", item_plan, "B", "--after", "B", "--now", NOW],
        ["item", item_plan, "i-00000000", "--state", "done", "--now", NOW],
        ["item", "sync", item_plan, "--now", NOW],
        ["item", "handoff", item_plan, "--now", NOW],
    ]
    plan = [
        ["plan", "close", "<TMP>/decision-plans/example.md", "--note", "Scope dropped", "--now", NOW],
        ["plan", "close", "<TMP>/missing.md", "--note", "Batch complete", "--now", NOW],
        ["plan", "reopen", "<TMP>/decision-plans/example.md", "--now", NOW],
    ]
    decide = [
        ["decide", "<TMP>/decision-plans/example.md", "review", "Use the current scope", "--source", "other-thread", "--now", NOW],
        ["decide", "<TMP>/decision-plans/example.md", "missing", "Use the current scope", "--now", NOW],
    ]
    surface = [["surface", *flags, "--now", NOW] for flags in (
        [], ["--phases", "3"], ["--owner-steers", "--approved"], ["--stacked", "--no-conversations"],
    )]
    snapshot = [["snapshot", "--from", "t3", "<TMP>/listing.json"],
                ["snapshot", "--from", "codex", "<TMP>/codex-sessions"]]
    schedule = [
        ["schedule-codex", "board", "example-board", "--calendar", "hourly", "--repo", "<TMP>", "--now", NOW, "--full"],
        ["schedule-codex", "tick", "example-tick", "--sessions", "<TMP>/codex-sessions", "--mine", "owner", "--now", NOW, "--full"],
        ["schedule-codex", "resume", "example-resume", "--at", NOW, "--spec", "missing.json", "--session", "00000000-0000-4000-8000-000000000001", "--now", NOW],
    ]
    receipt_assets = ["--assets", "<REPO>/tests/fixtures/behaviour/inputs/receipts.yaml"]
    scope = [["scope", "--base", "main", "--role", "orchestrator", "--task", "implementation", "--risk", "high",
              "--outcome", "Update the index", "--stop", "Index counts agree", *receipt_assets]]
    land_check.append([*ranged_land, "--base", "<REVIEW_BASE>", "--head", "<REVIEW_PRIOR>",
                       "--risk", "high", *receipt_assets])
    review_round.append([*ranged_review, "--catalog", "<REPO>/tests/fixtures/behaviour/inputs/catalog.yaml",
                         "--reviewer", "pool-b:engine-b@high", "--implementer", "engine-a"])
    policy = [["policy", "--context-tokens", tokens, "--repo", "<TMP>", "--assets", "<TMP>/" + assets]
              for tokens, assets in (("900000", "quota.yaml"), ("239999", "quota-context.yaml"), ("240000", "quota-context.yaml"))]
    policy.append(["policy", "--context-tokens", "750000", "--context-window", "1000000",
                   "--repo", "<TMP>", "--assets", "<TMP>/quota.yaml"])
    failure = [["failure", message, "--repo", "<TMP>", "--ref", "sample", "--provider", provider,
                "--role", "implementer", "--run-id", "run-example", *common()]
               for provider, message in (("claudeAgent", "stop_reason: refusal"), ("codex", "finish_reason: content_filter"),
                                         ("codex", "Potentially unintended activity"))]
    usage_args = ["--from", "manual", "--run-id", "turn-a", "--role", "orchestrator",
                  "--ledger", "<TMP>/new-usage.jsonl", "--now", NOW]
    usage = [["usage", "--from", "manual", "--ledger="],
             ["usage", *usage_args, "--assets", "<TMP>/quota.yaml"],
             ["usage", *usage_args, "--assets", "<TMP>/usage-assets.yaml", "--estimate", "input_tokens=40"],
             ["usage", "--from", "codex", "--sessions", "<TMP>/codex-sessions", "--since", "2026-11-20T19:00:00Z",
              "--ledger", "<TMP>/new-usage.jsonl", "--assets", "<TMP>/usage-assets.yaml"],
             ["usage", "--from", "claude", "--since", "2026-11-20T19:00:00Z", "--now", NOW,
              "--ledger", "<TMP>/new-usage.jsonl", "--assets", "<TMP>/usage-assets.yaml"],
             ["usage", "--from", "claude", "--map-from", "t3", "<TMP>/t3-usage.json", "--now", NOW,
              "--ledger", "<TMP>/new-usage.jsonl", "--assets", "<TMP>/usage-assets.yaml"]]
    history += [["history", *flags, "--ledger", "<TMP>/usage-ledger.jsonl", *common()]
                for flags in (["--usage", "--hide-amounts"], ["--role", "orchestrator", "--context"],
                              ["--role", "orchestrator", "--context", "--quality-events"])]
    history += [["history", "--role", "orchestrator", "--context", "--ledger", "<TMP>/missing-window.jsonl", *common()]]
    t3_sessions = [["export-sessions", "--from", "t3", "--state-db", f"<TMP>/{state}", "--out", "<TMP>/t3-sessions.json"]
                   for state in ("t3-state.sqlite", "t3-partial.sqlite", "missing.sqlite")]
    return {"failure": failure, "usage": usage, "export-sessions": t3_sessions, "policy": policy, "decide": decide, "schedule-codex": schedule, "snapshot": snapshot, "scope": scope, "select": sel, "classify": classify, "surface": surface, "history": history, "status": status, "launch": launch, "escalate": escalate, "land-check": land_check,
            "item": item, "plan": plan, "plan-check": plan_check, "retro-check": retro_check, "exhaust": exhaust, "tick": tick, "ledger-check": ledger_check,
            "review-round": review_round, "rebalance": rebalance, "prod-check": prod_check, "report": report,
            "board": [["board", "--plans-dir", "<TMP>", *flags, "--now", NOW] for flags in ([], ["--json"], ["--publish", "<TMP>/board.json"])]
                     + [["board", "--assets", "<TMP>/quota.yaml"],
                        ["board", "--plans-dir", "<TMP>/decision-plans", "--mine", "example-owner", "--now", NOW]]}


def review_revisions(tmp, env):
    checkout = os.path.join(tmp, "review-tree")
    os.mkdir(checkout)
    git_env = dict(env, GIT_AUTHOR_NAME="Test", GIT_AUTHOR_EMAIL="test@example.invalid",
                   GIT_COMMITTER_NAME="Test", GIT_COMMITTER_EMAIL="test@example.invalid",
                   GIT_AUTHOR_DATE=NOW, GIT_COMMITTER_DATE=NOW)

    def git(*args, stdin=""):
        return subprocess.run(["git", *args], cwd=checkout, env=git_env, check=True, input=stdin,
                              text=True, capture_output=True).stdout.strip()

    git("init", "-q", "--object-format=sha1")
    tree = git("mktree")
    base = git("commit-tree", tree, "-m", "base")
    prior = git("commit-tree", tree, "-p", base, "-m", "prior")
    head = git("commit-tree", tree, "-p", base, "-m", "head")
    git("checkout", "-q", "--detach", head)
    fixture_target(checkout, git_env, base)
    row = dict(event="review-round", repo="review-tree", ref="PR-2", run_id="review-initial", result="clean",
               base=base, head=prior, dirty=False, evidence=["unit:passed"])
    with open(os.path.join(tmp, "evidence.jsonl"), "w", encoding="utf-8") as fh:
        fh.write(json.dumps(row) + "\n")
    return {"<REVIEW_BASE>": base, "<REVIEW_PRIOR>": prior, "<REVIEW_HEAD>": head}


def run_case(argv):
    """Run one argv in a fresh temp copy of the inputs; return the normalised snapshot body."""
    with tempfile.TemporaryDirectory() as tmp:
        shutil.copytree(INPUT, tmp, dirs_exist_ok=True, copy_function=shutil.copyfile)
        if argv[0] == "board":
            for name in os.listdir(tmp):
                if name.endswith(".md"):
                    os.utime(os.path.join(tmp, name), (1795204800, 1795204800))  # 2026-11-20 20:00 UTC
        os.makedirs(os.path.join(tmp, "home"))
        env = {"HOME": os.path.join(tmp, "home"), "PATH": os.environ.get("PATH", ""), "NO_COLOR": "1",
               "AGENT_ORCHESTRATION_ASSETS": os.path.join(tmp, "quota.yaml"), "LANG": "C.UTF-8",
               "CLAUDE_CONFIG_DIR": os.path.join(tmp, "home", ".claude"), "CODEX_HOME": os.path.join(tmp, "home", ".codex")}
        if argv[0] == "exhaust":
            env["T3CODE_THREAD_ID"] = "golden-thread"
        if argv[:3] == ["usage", "--from", "claude"]:
            fixture = os.path.join(HERE, "fixtures", "conformance", "claude.json")
            projects = os.path.join(env["CLAUDE_CONFIG_DIR"], "projects", "example")
            os.makedirs(projects)
            with open(fixture, encoding="utf-8") as manifest:
                transcripts = json.load(manifest)["transcripts"]
            for name, rows in transcripts.items():
                with open(os.path.join(projects, f"{name}.jsonl"), "w", encoding="utf-8") as stream:
                    stream.writelines(json.dumps(row) + "\n" for row in rows)
            if "--map-from" in argv:
                with open(os.path.join(tmp, "t3-usage.json"), "w", encoding="utf-8") as stream:
                    json.dump({"threads": [{"threadId": "thread-example", "providerThreadId": "session-example"}]}, stream)
                os.mkdir(os.path.join(tmp, "plans"))
                with open(os.path.join(tmp, "plans", "usage.md"), "w", encoding="utf-8") as stream:
                    stream.write("## Current state\n- Owner thread: thread-example\n")
        if argv[0] == "export-sessions" and "<TMP>/missing.sqlite" not in argv:
            database = argv[argv.index("--state-db") + 1].replace("<TMP>", tmp)
            pairs = [
                ("thread-example", {"nativeThreadRef": {"nativeId": "session-a"}}),
                ("thread-example", {"nativeThreadRef": {"nativeId": "session-b"}}),
            ]
            if database.endswith("t3-partial.sqlite"):
                pairs.append(("invalid-example", {"nativeThreadRef": {"nativeId": "bad/session"}}))
            t3_projection(database, pairs)
        revisions = review_revisions(tmp, env) if any(x.startswith("<REVIEW_") for x in argv) else {}
        if argv[0] == "land-check" and not revisions:
            git_env = fixture_env(Path(tmp) / "home")
            base, _ = fixture_checkout(Path(tmp), git_env)
            fixture_target(Path(tmp), git_env, base)
        real = [revisions.get(x, x).replace("<TMP>", tmp).replace("<REPO>", REPO_ROOT) for x in argv]
        rc, stdout = run_orch(orch, ORCH, real, tmp, env)
        # On Python 3.14 argparse can use the unittest module as the in-process program name.
        unittest_prog = re.escape(os.path.basename(sys.executable) + " -m unittest")
        stdout = re.sub(rf"(?m)^{unittest_prog} (?=\S+: error:)", "orch.py ", stdout)
        body = "rc: %d\n%s" % (rc, stdout)
        for extra, path in (("select", "quota.yaml"), ("select", "quota-orch.yaml"), ("select", "quota-pace.yaml"), ("launch", "payload.json")):
            if argv[0] == extra and "<TMP>/" + path in argv and os.path.exists(os.path.join(tmp, path)):
                with open(os.path.join(tmp, path), encoding="utf-8") as fh:
                    text = fh.read()
                text = text[text.find("followups:"):] if path.endswith(".yaml") and "followups:" in text else text
                body += "--- %s\n%s\n" % (path, text.rstrip("\n"))
        if argv[0] == "schedule-codex":
            body = body.replace(sys.executable, "<PYTHON>")
        # the bare temp folder name too: commands that hide absolute paths print only a folder's last segment
        for src, dst in ((os.path.realpath(tmp), "<TMP>"), (tmp, "<TMP>"), (REPO_ROOT, "<REPO>"), (os.path.basename(tmp), "<TMP>")):
            body = body.replace(src, dst)
        for placeholder, commit in revisions.items():
            body = body.replace(commit, placeholder)
        return normalize_skill_update(body)


def render(argvs):
    runs = [(a + extra) for a in argvs for extra in ([], ["--full"])]
    return [("=== " + " ".join(a), run_case(a)) for a in runs]


def parse(text):
    cases, head = [], None
    for line in text.splitlines(keepends=True):
        if line.startswith("=== "):
            head = line.rstrip("\n")
            cases.append([head, ""])
        elif head is not None:
            cases[-1][1] += line
    return [tuple(c) for c in cases]


class GoldenOutput(unittest.TestCase):
    def test_snapshots(self):
        catalog = shared_catalog()
        catalog.start()
        self.addCleanup(catalog.stop)
        build_parser = patch.object(orch._cli_module, "build_parser", cache(orch._cli_module.build_parser))
        build_parser.start()
        self.addCleanup(build_parser.stop)
        update = os.environ.get("GOLDEN_UPDATE") == "1"
        for group, argvs in matrix().items():
            path = os.path.join(GOLDEN, group + ".txt")
            got = render(argvs)
            if update:
                with open(path, "w", encoding="utf-8") as fh:
                    fh.write("".join(h + "\n" + b for h, b in got))
                continue
            with open(path, encoding="utf-8") as fh:
                want = parse(fh.read())
            with self.subTest(group=group):
                for (wh, wb), (gh, gb) in zip(want, got):
                    if (wh, wb) != (gh, gb):
                        diff = list(difflib.unified_diff((wh + "\n" + wb).splitlines(), (gh + "\n" + gb).splitlines(),
                                                         "golden", "actual", lineterm=""))
                        self.fail("%s.txt case differs (GOLDEN_UPDATE=1 only if intended): %s\n%s"
                                  % (group, gh[4:], "\n".join(diff[:DIFF_LINES])))
                self.assertEqual(len(want), len(got), "%s.txt case count differs: regenerate with GOLDEN_UPDATE=1" % group)


class EscalateNeverStepsDown(unittest.TestCase):
    """Every catalog rung as --current, every role: a target scores strictly higher (or, from an unscored rung, is the same
    model at a higher rated effort), a reviewer never lands on the implementer's model, the orchestrator stays on its provider
    without approval, a target logs one escalate row and its selection receipt, and an ask (exit 2/3) logs nothing. On `--cause findings` a
    scored orchestrator rung climbs its own provider, asks about an emergency rung there, or continues."""

    def test_every_catalog_rung(self):
        catalog = orch.load_file(CATALOG)
        catalog_fixture = shared_catalog()
        catalog_fixture.start()
        self.addCleanup(catalog_fixture.stop)
        models = {m["id"]: m for m in catalog["models"]}
        ids = list(models)
        efforts = list(orch.EFFORT_ORDER) + list(catalog.get("emergency_efforts", []))
        emerg = set(catalog.get("emergency_efforts", ["max", "ultra"]))
        pairs = lambda keep: ",".join("%s:%s" % (p, m) for p in ("codex", "claudeAgent") for m in ids if keep(m))  # noqa: E731
        best = lambda m: max([v for v in (models[m].get("scores") or {}).values()] or [0])  # noqa: E731
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        Path(tmp, "AGENTS.md").write_text("## Orchestration\n- Repo-name: example-escalation\n")
        git = orch._git
        probe = ("rev-parse", "--show-toplevel")
        root_result = git(tmp, *probe)

        def fixture_git(cwd, *args, **kwargs):
            return root_result if os.fspath(cwd) == tmp and args == probe else git(cwd, *args, **kwargs)

        git_fixture = patch.object(orch, "_git", fixture_git)
        git_fixture.start()
        self.addCleanup(git_fixture.stop)
        ledger, parser, problems, runs = os.path.join(tmp, "ledger.jsonl"), orch.build_parser(), [], 0
        targets = {"implementer": 0, "reviewer": 0, "orchestrator": 0}
        pat = re.compile(r"^escalate: \w+ \S+ @ \S+ -> (\S+)/(\S+) @ (\S+) \(cause", re.M)
        every = pairs(lambda m: True)
        for i, mid in enumerate(ids):
            fam = [m for m in ids if m != mid and models[m]["family"] == models[mid]["family"]]
            hl = ["--complexity", "hard", "--risk", "low"]
            roles = [("implementer", hl, every), ("implementer", ["--complexity", "trivial", "--risk", "low"], every),
                     ("reviewer", hl + ["--implementer", ids[(i + 1) % len(ids)]], every),
                     ("orchestrator", ["--coordination", "0"], every),
                     ("orchestrator", ["--coordination", "1"], every),
                     ("orchestrator", ["--coordination", "1", "--findings", "9"], every)]
            if fam:  # only same-family models offered and the strongest of them implemented: the reviewer must skip it
                roles.append(("reviewer", hl + ["--implementer", max(fam, key=best)], pairs(lambda m: m == mid or m in fam)))
            for eff in efforts:
                for role, more, avail in roles:
                    findings = "--findings" in more
                    argv = ["escalate", "--role", role, "--ref", "p", "--current", "codex:%s@%s" % (mid, eff), "--cause",
                            "findings" if findings else "rework", "--available", avail, *more, "--ledger", ledger,  # real run: logging is under test
                            "--assets", os.path.join(tmp, "quota.yaml"), "--catalog", CATALOG, "--now", NOW, "--repo", tmp]
                    impl = more[-1] if role == "reviewer" else None
                    floor = (orch.FLOORS[orch.ORCH_TIERS_DEFAULT[int(more[1])]] if role == "orchestrator"
                             else orch.FLOORS[orch.TIER[more[1]][more[3]]])
                    cur_sc = orch._rung_score(models[mid], eff)
                    case = "%s %s@%s %s" % (role, mid, eff, " ".join(more))
                    out = io.StringIO()
                    try:
                        with contextlib.redirect_stdout(out):
                            rc = orch.escalate_cmd(parser.parse_args(argv))
                    except AssertionError as e:
                        problems.append("%s: orch assertion %s" % (case, e))
                        continue
                    runs += 1
                    text = out.getvalue()
                    rows = []
                    if os.path.exists(ledger):
                        with open(ledger, encoding="utf-8") as fh:
                            rows = [json.loads(line)["event"] for line in fh if line.strip()]
                        os.remove(ledger)  # a fresh ledger per case, so the cap never interferes
                    cont = "\naction: no same-provider rung above " in "\n" + text
                    if rows != (["select-receipt", "escalate"] if rc == 0 and not cont else []):
                        problems.append("%s: rc %s logged %s" % (case, rc, rows))
                    # Finding 2 invariant: an auto orchestrator with a higher same-provider tier-meeting rung (<= high) must climb it
                    if role == "orchestrator" and cur_sc is not None:
                        same_up = any(
                            v >= floor and v > cur_sc and not (m == mid and orch.EFFORT_ORDER.get(e, 99) <= orch.EFFORT_ORDER.get(eff, 99))
                            for m in ids if models[m].get("cost") != "emergency" and not models[m].get("coordinator")
                            for e, v in orch._rated_efforts(models[m], emerg, max_effort="high")
                        )
                        if same_up and (rc != 0 or cont):
                            problems.append("%s: dropped higher same-provider orchestrator rung (rc %s)" % (case, rc))
                    if rc != 0:
                        own_emergency = "\naction: ask the user once (only emergency models or efforts are higher: codex:" in "\n" + text
                        if rc not in (2, 3) or (findings and cur_sc is not None and not (rc == 3 and own_emergency)):
                            problems.append("%s: rc %s\n%s" % (case, rc, text))
                        continue
                    if cont:
                        if not findings or rc != 0:
                            problems.append("%s: continue outside the findings trigger\n%s" % (case, text))
                        continue
                    hit = pat.search(text)
                    if not hit:
                        problems.append("%s: rc 0 without a target line\n%s" % (case, text))
                        continue
                    targets[role] += 1
                    if role == "orchestrator" and hit.group(1) != "codex":
                        problems.append("%s -> %s: orchestrator left its provider without approval" % (case, hit.group(1)))
                    to_m, to_e = orch._rung_model(catalog, hit.group(2)), hit.group(3)
                    to_sc = orch._rung_score(to_m, to_e)
                    if to_sc is None:
                        problems.append("%s -> %s@%s: target unrated" % (case, to_m["id"], to_e))
                    elif cur_sc is not None and not to_sc > cur_sc:
                        problems.append("%s -> %s@%s: %s <= %s" % (case, to_m["id"], to_e, to_sc, cur_sc))
                    elif cur_sc is None and not (to_m["id"] == mid and orch.EFFORT_ORDER.get(to_e, 99) > orch.EFFORT_ORDER.get(eff, 99)):
                        problems.append("%s (unscored) -> %s@%s: not the same model at a higher effort" % (case, to_m["id"], to_e))
                    # Finding 1 invariant: target meets the role's tier floor (reviewers may fall below only when no tier-meeting candidate exists)
                    avail_mids = {p.partition(":")[2] for p in avail.split(",")}
                    must_meet = role != "reviewer" or any(
                        m != impl and models[m].get("cost") != "emergency" and orch.best_effort(models[m], floor, emerg) is not None
                        for m in avail_mids if m in models
                    )
                    if to_sc is not None and must_meet and to_sc < floor:
                        problems.append("%s -> %s@%s: %s < tier floor %s" % (case, to_m["id"], to_e, to_sc, floor))
                    if role == "reviewer" and to_m["id"] == impl:
                        problems.append("%s -> %s: the implementer's model" % (case, to_m["id"]))
        self.assertGreater(runs, 300)
        for role, floor in (("implementer", 50), ("reviewer", 50), ("orchestrator", 20)):  # a vacuous all-ask run fails here
            self.assertGreaterEqual(targets[role], floor, "%s: only %d escalation target(s)" % (role, targets[role]))
        if problems:
            self.fail("%d of %d escalate run(s) broke the property:\n%s" % (len(problems), runs, "\n".join(problems[:10])))


if __name__ == "__main__":
    unittest.main()
