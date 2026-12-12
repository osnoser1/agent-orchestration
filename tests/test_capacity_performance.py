"""A5 workload and opt-in timing comparison (AO_PERF_BASE)."""

import json
import os
from pathlib import Path
import statistics
import tempfile
import unittest
from time import perf_counter

from tests._isolation import isolate_module, run_cli
from tools import performance

setUpModule = isolate_module
ROOT = Path(__file__).resolve().parents[1]
BASE = os.environ.get("AO_PERF_BASE")


def closure_rows(item):
    run = f"worker-{item}"
    provider, model, effort = (("claudeAgent", "claude-opus-5-5", "medium") if item % 5 == 1
                               else ("codex", "gpt-6.2-sol", "low"))
    rung = f"{provider}:{model}@{effort}"
    rework = item % 5 == 0
    common = {"ref": f"item-{item}", "repo": "example", "ts": performance.NOW, "role": "implementer"}
    identity = {"provider": provider, "model": model, "effort": effort, "complexity": "standard", "risk": "low"}
    evidence = {**identity, "run_id": run, "effective": rung}
    yield {**common, **evidence, "event": "select", "worker_run": run, "executed_model": model, "verified": True}
    yield {**common, **evidence, "event": "complete", "outcome": "rework" if rework else "ok",
           "failure_class": None}
    yield {**common, "event": "review-round", "run_id": f"review-{item}", "implementer": model,
           "implementer_run": run, "implementer_effort": effort, "complexity": "standard", "risk": "low",
           "result": "findings" if rework else "clean", "finding_classes": {"regression-vs-base": int(rework)},
           "scope": "diff", "head": f"{item:040x}", "red_ci": False}
    if rework:
        yield {**common, "event": "escalate", "run_id": run, "cause": "rework", "from": rung,
               "to": f"{provider}:{model}@high"}


def extra_rows(capacity):
    common = {"ts": performance.NOW, "ref": "extra", "repo": "example", "run_id": "extra", "role": "implementer"}
    identity = {"provider": "codex", "model": "gpt-6.2-sol", "effort": "low"}
    yield {**common, **identity, "event": "select-receipt", "effective": "codex:gpt-6.2-sol@low",
           "complexity": "standard", "risk": "low"}
    yield {**common, **identity, "event": "dispatch-check", "result": "ok", "executed_model": identity["model"],
           "worker_run": "extra", "verified": True}
    yield {**common, "event": "revert", "ref": "item-0"}
    yield {**common, **identity, "event": "implementation", "base": f"{0:040x}", "head": f"{1:040x}",
           "family": "openai"}
    yield {**common, "event": "self-review", "result": "clean"}
    yield {**common, "event": "friction", "failure_class": "context-cap"}
    yield {**common, "event": "stalled-tick", "classification": "stalled"}
    yield {**common, **identity, "event": "quota-sample", "used_percent": 35, "group": "standard",
           "window": "weekly", "resets_at": "2026-11-24T21:00:00Z", "informational": False}
    if capacity != "none":
        stamp = "2026-11-20T20:00:00Z" if capacity == "expired" else performance.NOW
        until = "2026-11-20T20:05:00Z" if capacity == "expired" else "2026-11-20T21:05:00Z"
        # A completion clears one cooldown, leaving the other active.
        for provider, model in (("codex", "gpt-6.2-sol"), ("claudeAgent", "claude-opus-5-5")):
            yield {**common, "event": "capacity", "provider": provider, "model": model,
                   "ts": stamp, "until": until, "step": 0}
        yield {**common, **identity, "event": "complete", "role": "reviewer", "outcome": "ok"}


def write_a5(root, archived, capacity="none", *, closures=1000, usage_per_closure=197):
    """Write matching fixtures for both cache modes and both cost measurements."""
    root.mkdir()
    (root / "quota.yaml").write_text(
        "preferences: {}\nproviders: [{id: codex, status: ok}, {id: claudeAgent, status: ok}]\n", encoding="utf-8")
    split = closures * 96 // 100 if archived else 0
    for name, items in (("ledger.jsonl.archive-0000000000000001", range(split)),
                        ("ledger.jsonl", range(split, closures))):
        if not items and name != "ledger.jsonl":
            continue
        with (root / name).open("w", encoding="utf-8") as stream:
            for item in items:
                stream.write(performance._usage_fixture_rows(item * usage_per_closure, usage_per_closure))
                for row in closure_rows(item):
                    stream.write(json.dumps(row) + "\n")
            if name == "ledger.jsonl":
                for row in extra_rows(capacity):
                    stream.write(json.dumps(row) + "\n")


@unittest.skipUnless(BASE, "set AO_PERF_BASE to an origin/main checkout for A5 timing")
class CapacityA5(unittest.TestCase):
    def test_warm_select_with_and_without_capacity(self):
        base = Path(BASE)
        cases = ((False, "none"), (False, "expired"), (False, "active"),
                 (True, "none"), (True, "expired"), (True, "active"))
        with tempfile.TemporaryDirectory(prefix="ao-capacity-a5-") as tmp:
            for archived, capacity in cases:
                with self.subTest(archived=archived, capacity=capacity):
                    works = [Path(tmp) / f"{archived}-{capacity}-{i}" for i in range(2)]
                    for work in works:
                        write_a5(work, archived, capacity)
                    name = performance.LARGE_LEDGER_SELECT
                    args = performance.commands()[name]
                    trees = (base, ROOT)
                    samples = [[], []]
                    for round_index in range(16):
                        for i in ((0, 1) if round_index % 2 == 0 else (1, 0)):
                            home = str(works[i] / "home")
                            env = {"HOME": home, "USERPROFILE": home, "XDG_CONFIG_HOME": home,
                                   "AGENT_ORCHESTRATION_ASSETS": str(works[i] / "quota.yaml"),
                                   "CLAUDE_CONFIG_DIR": home, "CODEX_HOME": home, "PATH": "",
                                   "LANG": "C.UTF-8", "NO_COLOR": "1", "GIT_CONFIG_NOSYSTEM": "1"}
                            start = perf_counter()
                            result = run_cli(trees[i] / performance.ENTRY, *args, cwd=works[i], env=env, capture_output=True)
                            ms = (perf_counter() - start) * 1000
                            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                            if round_index:
                                samples[i].append(ms)
                    old, new = map(statistics.median, samples)
                    print(f"A5 archived={archived} capacity={capacity}: {old:.1f} -> {new:.1f} ms ({new-old:+.1f} ms)", flush=True)
                    self.assertLessEqual(new - old, 15, "warm select exceeds the allowed +15 ms")
