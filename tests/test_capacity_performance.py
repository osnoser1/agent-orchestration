"""Opt-in A5 comparison against a checkout of origin/main (AO_PERF_BASE)."""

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


def write_a5(root, archived):
    """A5: 200k rows, attributed reviews and rework across two models."""
    segments = (("ledger.jsonl.archive-0000000000000001", 960), ("ledger.jsonl", 40)) if archived else (("ledger.jsonl", 1000),)
    root.mkdir()
    (root / "quota.yaml").write_text("preferences: {}\n", encoding="utf-8")
    usage_index = 0
    for name, attempts in segments:
        with (root / name).open("w", encoding="utf-8") as stream:
            for item in range(attempts):
                stream.write(performance._usage_fixture_rows(usage_index, 197))
                usage_index += 197
                common = {"ref": f"item-{item}", "repo": "example", "ts": performance.NOW}
                rework = item % 5 == 0
                provider, model, effort = (("claudeAgent", "claude-opus-5-5", "medium") if item % 5 == 1
                                           else ("codex", "gpt-6.2-sol", "low"))
                for row in (
                    {"event": "select", "provider": provider, "model": model, "effort": effort,
                     "complexity": "standard", "risk": "low"},
                    {"event": "review-round", "run_id": f"review-{item}", "implementer": model,
                     "result": "findings" if rework else "clean"},
                    {"event": "complete", "provider": provider, "model": model, "outcome": "rework" if rework else "ok"},
                ):
                    stream.write(json.dumps({**common, **row}) + "\n")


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
                        write_a5(work, archived)
                        if capacity != "none":
                            with (work / "ledger.jsonl").open("a", encoding="utf-8") as stream:
                                for i in range(3):
                                    stream.write(json.dumps({"event": "capacity", "ts": "2026-11-20T20:00:00Z" if capacity == "expired" else performance.NOW,
                                        "provider": "codex", "model": "gpt-6.2-sol", "step": 0, "run_id": f"run-{i}",
                                        "until": "2026-11-20T20:05:00Z" if capacity == "expired" else "2026-11-20T21:05:00Z"}) + "\n")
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
