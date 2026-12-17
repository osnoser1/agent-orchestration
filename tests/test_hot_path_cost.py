"""Deterministic costs for warm dispatch with the same workload as A5."""

import ast
from collections import Counter, defaultdict
from contextlib import ExitStack
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tests._isolation import isolate_module, run_orch
from tests._orch_test_support import ORCH, orch
from tests.test_capacity_performance import write_a5
from tools import performance, repo_hot_path

setUpModule = isolate_module
ROOT = Path(__file__).resolve().parents[1]
HISTORY = orch._sibling_module("orch_selection_history")
CALIBRATION = orch._sibling_module("orch_calibration")
CORRECTIONS = orch._sibling_module("orch_identity_corrections")


def _count_rows(counts, reader, *args, **kwargs):
    for row in reader(*args, **kwargs):
        counts["decoded"] += 1
        yield row


def _measure(invoke):
    counts = Counter()
    with ExitStack() as stack:
        for module, symbol in ((HISTORY, "_parsed_rows"), (orch._ledger, "_ledger_lines"), (CORRECTIONS, "_rows_matching")):
            original = getattr(module, symbol)
            stack.enter_context(patch.object(module, symbol, side_effect=lambda *args, reader=original, **kw:
                                             _count_rows(counts, reader, *args, **kw)))
        for label, module, symbol in (
            ("passes", orch._ledger, "_ledger_snapshot"),
            ("resolvers", orch, "_catalog_model_resolver"),
            ("fits", CALIBRATION, "Dataset"),
        ):
            original = getattr(module, symbol)

            def count(*args, key=label, call=original, **kwargs):
                counts[key] += 1
                return call(*args, **kwargs)

            stack.enter_context(patch.object(module, symbol, side_effect=count))
        result = invoke()
    return counts, result


def _commands(work):
    select = performance.commands()[performance.LARGE_LEDGER_SELECT]
    (work / "brief.md").write_text("Summarize the fixture.\n", encoding="utf-8")
    (work / "task.launch.yaml").write_text(
        "role: implementer\nbrief: brief.md\n"
        "rubric: {size: 2, uncertainty: 1, deps: 1, consequences: 1, verification: 1, coordination: 0}\n"
        f"available: [{performance.AVAILABLE}]\n", encoding="utf-8")
    return {
        "select implementer": select,
        "select reviewer": [*select, "--role", "reviewer", "--implementer", "claude-opus-5-5"],
        "escalate": ["escalate", "--role", "implementer", "--ref", "fresh-item", "--current", "codex:gpt-6.2-sol@medium", "--cause", "rework", "--complexity", "standard", "--risk", "low",
                     "--available", performance.AVAILABLE, "--assets", "quota.yaml", "--now", performance.NOW, "--dry-run"],
        "launch": ["launch", "task.launch.yaml", "--assets", "quota.yaml", "--now", performance.NOW, "--no-probe"],
    }


def _event_selector(node):
    return (repo_hot_path.name(node) == "event"
            or isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant) and node.slice.value == "event"
            or isinstance(node, ast.Call) and repo_hot_path.name(node.func) == "get"
            and any(isinstance(arg, ast.Constant) and arg.value == "event" for arg in node.args[:1]))


def _filters(tree):
    for node in ast.walk(tree):
        if not isinstance(node, ast.Compare):
            continue
        for left, right in zip([node.left, *node.comparators], node.comparators):
            value = right if _event_selector(left) else left if _event_selector(right) else None
            if isinstance(value, (ast.Tuple, ast.Set, ast.List)):
                yield from repo_hot_path._strings(value.elts)
            elif isinstance(value, ast.Constant) and isinstance(value.value, str):
                yield value.value


class HotPathCost(unittest.TestCase):
    def test_warm_cost(self):
        for archived in (False, True):
            with self.subTest(archived=archived), tempfile.TemporaryDirectory() as tmp:
                runs = defaultdict(list)
                for size in (20, 40):
                    work = Path(tmp) / str(size)
                    write_a5(work, archived, "active", closures=size, usage_per_closure=3)
                    for command, argv in _commands(work).items():
                        def invoke(argv=argv, work=work):
                            return run_orch(orch, ORCH, argv, work, {**os.environ, "AO_LEDGER_CACHE": "1", "PATH": ""})

                        rc, output = invoke()
                        self.assertEqual(rc, 0, output)
                        counts, (rc, output) = _measure(invoke)
                        self.assertEqual(rc, 0, output)
                        runs[command].append(counts)
                for command, (small, large) in runs.items():
                    with self.subTest(command=command, small=dict(small), large=dict(large)):
                        self.assertIn("passes", small)
                        self.assertLessEqual(max(small["passes"], large["passes"]), 2 if command == "escalate" else 1)
                        resolver_budget = {"select implementer": 7, "select reviewer": 4, "escalate": 6, "launch": 4}
                        self.assertLessEqual(max(small["resolvers"], large["resolvers"]), resolver_budget[command])
                        self.assertEqual(small["resolvers"], large["resolvers"])
                        self.assertEqual(small["fits"] + large["fits"], 0)
                        self.assertLessEqual(large["decoded"], 2 * small["decoded"])
                        if command == "escalate":
                            # #555: the legacy escalation count reads each original row once.
                            self.assertLessEqual(small["decoded"], 135)
                            self.assertLessEqual(large["decoded"], 259)
                        else:
                            self.assertEqual(small["decoded"] + large["decoded"], 0)

    def test_keyed_local_mutation_parses_assets_like_an_unkeyed_one(self):
        """#1016 r2: with the skill's template, durability off adds no assets parse to a keyed write or its replay."""
        template = (ROOT / "skills/agent-orchestration/assets/assets.example.yaml").read_text(encoding="utf-8")
        self.assertEqual(template.count("    # durability: on"), 1)
        original = orch._assets._parse_assets
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            assets = work / "assets.yaml"
            assets.write_text(template, encoding="utf-8")
            env = {**os.environ, "AGENT_ORCHESTRATION_ASSETS": str(assets), "AO_NO_DAEMON": "1", "PATH": ""}

            def parses(ref, *key):
                calls = []
                argv = ["log", "--ledger", str(work / "ledger.jsonl"), "--ref", ref, "--complexity", "standard",
                        "--risk", "low", "--provider", "codex", "--model", "gpt-6.2-sol", "--effort", "low", *key]
                with patch.object(orch._assets, "_parse_assets", side_effect=lambda *a, **k: calls.append(1) or original(*a, **k)):
                    rc, output = run_orch(orch, ORCH, argv, work, env)
                self.assertEqual(rc, 0, output)
                return len(calls)

            unkeyed = parses("plain")
            self.assertGreater(unkeyed, 0)
            self.assertEqual(parses("keyed", "--idempotency-key", "K1"), unkeyed)
            self.assertEqual(parses("keyed", "--idempotency-key", "K1"), 0)
            self.assertEqual(template.count("    # group_commit_ms: 2"), 1)

    def test_durability_prefilter_parses_every_shape_that_may_say_on(self):
        may_say_on = orch._sibling_module("orch_idempotency")._may_say_on
        for text, expected in (
                (b"preferences:\n  daemon:\n    durability: on\n", True),
                (b"preferences: {daemon: {durability: on}}\n", True),
                (b'{"preferences": {"daemon": {"durability": "on"}}}', True),
                (b"    durability : 'on'\n", True),
                (b"    durability:\n      on\n", True),
                (b"    durability: offline\n", True),
                (b"# durability: on\n", False),
                (b"    durability: off  # on syncs\r\n", True),
                (b"preferences: {daemon: {durability: off, mode: on}}", True),
                (b"    group_commit_ms: 2  # With durability on, wait\n", True)):
            with self.subTest(text=text):
                self.assertIs(may_say_on(text), expected)

    def test_warm_correction_lookup_reads_only_appended_rows(self):
        proven = {"version": 1, "kind": "pr", "authority": "github.com", "repo_path": "team/example", "item_id": "7",
                  "proof": {"fetch": "github.com/team/example"}}
        runs = []
        with tempfile.TemporaryDirectory() as tmp:
            for size in (20, 40):
                work = Path(tmp) / str(size)
                write_a5(work, True, "active", closures=size, usage_per_closure=3)
                claims = [{"event": "review-round", "repo": "example", "ref": "example#7", "ts": performance.NOW,
                           "run_id": f"claim-{i}", "implementer": "gpt-6.2-sol", "result": "findings"} for i in range(2)]
                with (work / "ledger.jsonl.archive-0000000000000001").open("a", encoding="utf-8") as stream:
                    stream.writelines(json.dumps(row) + "\n" for row in claims)
                correction = {"event": CORRECTIONS.EVENT, "repo": "example", "row_digest": CORRECTIONS.digest(claims[0]),
                              "identity": proven}
                with (work / "ledger.jsonl").open("a", encoding="utf-8") as stream:
                    stream.write(json.dumps(correction) + "\n")
                argv = [*_commands(work)["select reviewer"], "--ref", "example#7", "--repo", "example"]

                def invoke(argv=argv, work=work):
                    return run_orch(orch, ORCH, argv, work, {**os.environ, "AO_LEDGER_CACHE": "1", "PATH": ""})

                rc, output = invoke()
                self.assertEqual(rc, 0, output)
                self.assertTrue((work / "ledger.jsonl.identity-cache.json").exists())
                counts, (rc, output) = _measure(invoke)
                self.assertEqual(rc, 0, output)
                runs.append(counts)
        small, large = runs
        # The index resumes after the rows that the previous command appended; history size does not matter.
        self.assertLessEqual(max(small["passes"], large["passes"]), 2)
        self.assertEqual(small["decoded"], large["decoded"])
        self.assertLessEqual(large["decoded"], 4)

    def test_fixture_covers_reader_filters_and_payloads(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "fixture"
            write_a5(work, True, "active", closures=20, usage_per_closure=3)
            ledger = work / "ledger.jsonl"
            pinned = {"ref": "capped-item", "repo": "example", "ts": performance.NOW, "base": "a" * 40, "head": "b" * 40}
            cap_rows = [
                {"event": "runtime-evidence", "id": "event-1", "kind": "npm-need", "version": "1",
                 "target": "linux", "evidence": "fixture"},
                {**pinned, "event": "gate", "gate": "review-round", "reason": "continue"},
                {**pinned, "event": "report"},
                {"event": "identity-correction", "row_digest": "0" * 64, "identity": {}},
                {**pinned, "event": "review-round", "run_id": "fix", "result": "clean",
                 "patch_id": "c" * 40 + ":" + "d" * 64, "preserved_from": "a" * 40 + ":" + "b" * 64,
                 "delta_from": "e" * 40},
                {**pinned, "event": "review-cap", "decision": "final-review", "worker_run": "final",
                 "cycle": "review-cycle", "selection": "pick", "exact_run": True},
                {**pinned, "event": "review-round", "run_id": "final", "result": "clean", "cap_decision": "land"},
                {**pinned, "event": "review-round", "run_id": "rebased", "result": "clean", "cap_decision": "land",
                 "full_rebase": True},
            ]
            with ledger.open("a", encoding="utf-8") as stream:
                stream.writelines(json.dumps(row) + "\n" for row in cap_rows)
            raw = [json.loads(line) for path in work.glob("ledger.jsonl*") for line in path.read_text().splitlines()]
            usage = {}
            projected = HISTORY.ranking_rows(orch, ledger, usage=usage, usage_until=orch.get_now(performance.NOW))
            fields = defaultdict(set)
            for row in [*raw, *(row for _, row in projected)]:
                fields[row["event"]].update(row)
            trees = repo_hot_path._trees(ROOT)
            for module in repo_hot_path._reachable(trees):
                self.assertEqual(set(_filters(trees[module])) - fields.keys(), set(), module)
            self.assertTrue(set(HISTORY._FIELDS) <= {row["event"] for _, row in projected})
            required = {
                **{event: set(keys) for event, keys in HISTORY._FIELDS.items() if keys is not None},
                "usage": {"role", "run_key", "observed_at", "model", "usage"},
                "quota-sample": {"provider", "group", "window", "resets_at", "used_percent", "informational"},
                "dispatch-check": {"result", "worker_run", "executed_model", "verified"},
                "select-receipt": {"run_id", "effective", "complexity", "risk"},
            }
            for event, keys in required.items():
                self.assertEqual(keys - fields[event], set(), event)
            self.assertEqual({row["result"] for row in raw if row["event"] == "review-round"}, {"clean", "findings"})
            self.assertTrue(any(row["event"] == "complete" and row["outcome"] == "rework" for row in raw))
            self.assertTrue(usage)


    def test_backlog_reader_fixture_covers_projected_events(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "ledger.jsonl"
            events = ("friction", "failure", "complete", "select", "filing", "retro-upstream", "review-round", "review-cap",
                      "escalate", "gate", "dispatch", "dispatch-exempt", "dispatch-hold")
            fixture = [{"event": event, "ts": performance.NOW, "ref": "item", "repo": "example"} for event in events]
            fixture[0].update(signature="cap:escalate:implementer", source="escalate")
            ledger.write_text("".join(json.dumps(row) + "\n" for row in fixture), encoding="utf-8")
            expected = list(enumerate(fixture))
            self.assertEqual(set(HISTORY.BACKLOG_EVENTS), set(events))
            self.assertEqual(HISTORY.ranking_rows(orch, ledger, backlog=True), expected)
            self.assertEqual(HISTORY.ranking_rows(orch, ledger, backlog=True), expected)
