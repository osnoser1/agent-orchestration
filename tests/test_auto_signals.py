import json
import os
from pathlib import Path
import sys
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tests._isolation import isolate_module, run_orch  # noqa: E402
from tests._orch_test_support import CLI_NOW, ORCH, _hours_ago, _OrchCliFixture, orch  # noqa: E402

setUpModule = isolate_module

SIGNATURE = "capacity:pool:engine"


class AutoSignalTests(_OrchCliFixture):
    def board(self, *args):
        return self.cli("board", *args, flags=("--assets", str(self.assets), "--now", CLI_NOW))

    def signal(self, signature=SIGNATURE, *, ts=CLI_NOW, repo="demo-app", source="exhaust", **fields):
        return dict(event="friction", signature=signature, source=source, ts=ts, repo=repo, **fields)

    def test_exhaust_records_capacity_and_quota_without_manual_logging(self):
        self.write_assets(providers="providers:\n  - id: pool\n    family: google\n")
        for message in ("model is at capacity", "usage limit reached"):
            self.cli("exhaust", "pool", message, "--model", "engine")
        signals = [row["signature"] for row in self.rows() if row["event"] == "friction"]
        self.assertEqual(signals, [SIGNATURE, "quota:pool:engine"])

    def test_escalation_cap_records_one_signal_and_dry_run_records_none(self):
        self.write_assets("  escalation: {max: 1}\n", providers="providers:\n  - id: pool\n    family: google\n")
        model = next(row["id"] for row in orch.load_catalog_with_local(orch.DEF_CATALOG, str(self.assets))["models"]
                     if "medium" in row.get("scores", {}))
        self.seed(dict(event="escalate", role="implementer", ref="item", ts=CLI_NOW))
        args = ("escalate", "--role", "implementer", "--ref", "item", "--complexity", "standard", "--risk", "low",
                "--current", f"pool:{model}@medium", "--cause", "rework", "--available", f"pool:{model}")
        self.cli(*args, "--dry-run", want=3)
        self.assertEqual(len(self.rows()), 1)
        self.cli(*args, want=3)
        self.assertEqual(self.rows()[-1].get("signature"), "cap:escalate:implementer")

    def test_gate_holds_emit_signals_once_per_new_decision(self):
        args = orch.argparse.Namespace(assets=str(self.assets), ledger=str(self.ledger), now=CLI_NOW)
        for gate, reason in (("land-check", "review-ledger"), ("review-round", "dirty-range"), ("review-round", "redesign")):
            recorder = orch._Gate(args, gate, "PR-3", repo="demo-app")
            recorder.hold(reason)
            recorder.hold(reason)
        self.assertEqual([row["signature"] for row in self.rows() if row["event"] == "friction"],
                         ["hold:land-check:review-ledger", "rejection:review-round:dirty-range",
                          "stop-and-redesign:review-round:redesign"])

    def test_expected_review_progress_does_not_emit_friction(self):
        args = orch.argparse.Namespace(assets=str(self.assets), ledger=str(self.ledger), now=CLI_NOW)
        for number in (1, 2):
            review = orch._Gate(args, "review-round", "PR-9", repo="demo-app")
            review.inputs = {"round": number}
            review.hold("continue")
            orch._Gate(args, "land-check", f"PR-{number}", repo="demo-app").hold("review-required")
        self.assertNotIn("file an issue", self.board())
        self.assertEqual([row["event"] for row in self.rows()], ["gate"] * 4)
        for number in (1, 2):
            self.seed(self.signal("hold:land-check:review-required", ref=f"PR-{number}"))
        self.assertNotIn("file an issue", self.board())

    def test_expected_landing_holds_do_not_recur_even_from_old_signals(self):
        for reason in ("stale-base", "target-tip-unknown", "current-head-required"):
            with self.subTest(reason=reason):
                args = orch.argparse.Namespace(assets=str(self.assets), ledger=str(self.ledger), now=CLI_NOW)
                for ref in ("PR-1", "PR-2"):
                    orch._Gate(args, "land-check", ref, repo="demo-app").hold(reason)
                gates = [row for row in self.rows() if row["event"] == "gate" and row["reason"] == reason]
                self.assertEqual(len(gates), 2)
                self.assertFalse(any(row.get("signature") == f"hold:land-check:{reason}" for row in self.rows()))
                for ts, ref in ((_hours_ago(25), "PR-1"), (CLI_NOW, "PR-1"), (CLI_NOW, "PR-2")):
                    self.seed(self.signal(f"hold:land-check:{reason}", source="land-check", ref=ref, ts=ts))
                self.assertNotIn("recurring:", self.board())
                self.assertNotIn("file an issue", self.board())

    def test_other_landing_holds_still_recur(self):
        args = orch.argparse.Namespace(assets=str(self.assets), ledger=str(self.ledger), now=CLI_NOW)
        for ref in ("PR-1", "PR-2"):
            orch._Gate(args, "land-check", ref, repo="demo-app").hold("review-ledger")
        self.assertIn("hold:land-check:review-ledger", self.board())
        self.assertIn("2 occurrence(s)", self.board())
        self.assertIn("file an issue", self.board())

    def test_repeated_cap_events_on_one_item_count_once_even_with_different_runs(self):
        signal = "cap:escalate:implementer"
        self.seed(self.signal(signal, source="escalate", ref="PR-9", run_id="run-a"),
                  self.signal(signal, source="escalate", ref="PR-9", run_id="run-b"))
        self.assertNotIn("file an issue", self.board())
        self.seed(self.signal(signal, source="escalate", ref="PR-10"))
        self.assertIn("2 occurrence(s)", self.board())

    def test_exhaust_identity_uses_thread_or_generated_run(self):
        self.write_assets(providers="providers:\n  - id: pool\n")
        for thread in ("thread-a", "thread-a", "thread-b"):
            with patch.dict(os.environ, {"T3CODE_THREAD_ID": thread}):
                self.cli("exhaust", "pool", "usage limit reached")
        self.assertIn("2 occurrence(s)", self.board())
        self.assertEqual([r["run_id"] for r in self.rows() if r["event"] == "friction"],
                         ["thread-a", "thread-a", "thread-b"])
        with patch.dict(os.environ, {"T3CODE_THREAD_ID": "", "CODEX_THREAD_ID": ""}):
            out = self.cli("exhaust", "pool", "usage limit reached", "--ref", "item")
        self.assertIn("run-id:", out)
        self.assertTrue(out.splitlines()[0].startswith("pool: exhausted until "))
        self.assertIn("--run-id", self.cli("exhaust", "--help"))

    def test_exhaust_harness_identity_and_ref(self):
        self.write_assets(providers="providers:\n  - id: pool\n")
        cases = [
            ({"T3CODE_THREAD_ID": " ", "CODEX_THREAD_ID": "codex-id"}, "codex-id"),
            ({"T3CODE_THREAD_ID": " t3-id ", "CODEX_THREAD_ID": ""}, "t3-id"),
            ({"T3CODE_THREAD_ID": "t3-id", "CODEX_THREAD_ID": ""}, "t3-id"),
            ({"T3CODE_THREAD_ID": "t3-id", "CODEX_THREAD_ID": "", "AGENT_ORCHESTRATION_HARNESS": "claude"}, None),
            ({"T3CODE_THREAD_ID": "t3-id", "CODEX_THREAD_ID": "", "AGENT_ORCHESTRATION_HARNESS": "other"}, None),
            ({"T3CODE_THREAD_ID": "t3-id", "CODEX_THREAD_ID": "codex-id", "AGENT_ORCHESTRATION_HARNESS": "codex"}, "codex-id"),
            ({"T3CODE_THREAD_ID": "bad id", "CODEX_THREAD_ID": ""}, None),
            ({"T3CODE_THREAD_ID": " ", "CODEX_THREAD_ID": " "}, None),
        ]
        for env, expected in cases:
            with self.subTest(env=env), patch.dict(os.environ, env, clear=False):
                out = self.cli("exhaust", "pool", "usage limit reached", "--ref", "item")
                row = self.rows()[-1]
                self.assertEqual(row["ref"], "item")
                if expected:
                    self.assertEqual(row["run_id"], expected)
                    self.assertNotIn("run-id:", out)
                else:
                    self.assertIn("run-id: " + row["run_id"], out)
                self.assertTrue(out.splitlines()[0].startswith("pool: exhausted until "))
                self.assertTrue(out.splitlines()[-1].startswith("action:"))

    def test_exhaust_uses_t3_thread_when_codex_marker_is_absent(self):
        self.write_assets(providers="providers:\n  - id: pool\n")
        env = {key: value for key, value in os.environ.items()
               if key not in ("CODEX_THREAD_ID", "AGENT_ORCHESTRATION_HARNESS")}
        env["T3CODE_THREAD_ID"] = "t3-only"
        with patch.dict(os.environ, env, clear=True):
            out = self.cli("exhaust", "pool", "usage limit reached")
        self.assertEqual(self.rows()[-1]["run_id"], "t3-only")
        self.assertNotIn("run-id:", out)

    def test_signal_dedup_exact_boundary_and_out_of_order(self):
        self.seed(self.signal(ref="item"), self.signal(ref="item", ts=_hours_ago(24)),
                  self.signal(ref="item", ts=_hours_ago(23)))
        self.assertIn("2 occurrence(s)", self.board())

    def test_self_without_ref_reuses_conversation_identity(self):
        for marker in ("thread-self", ""):
            with self.subTest(marker=marker):
                self.write_assets(providers="providers:\n  - id: pool\n    status: ok\n")
                env = {"T3CODE_THREAD_ID": marker, "CODEX_THREAD_ID": "", "AGENT_ORCHESTRATION_HARNESS": ""}
                args = ("exhaust", "pool", "usage limit reached", "--self", "--coordination", "2",
                        "--available", "pool:claude-opus-5-5")
                with patch.dict(os.environ, env):
                    out = self.cli(*args, want=4)
                    row = [r for r in self.rows() if r["event"] == "friction"][-1]
                    identity = row["run_id"]
                    self.assertEqual(row["ref"], "orchestrator-self-" + identity)
                    if marker:
                        self.assertEqual(identity, marker)
                    else:
                        self.assertIn("run-id: " + identity, out)
                        self.cli(*args, "--run-id", identity, want=4)
                        self.assertEqual(self.rows()[-1]["ref"], row["ref"])
                self.assertTrue(out.splitlines()[-1].startswith("action:"))

    def test_capacity_reports_from_two_threads_recur(self):
        self.write_assets(providers="providers:\n  - id: pool\n")
        for thread in ("thread-a", "thread-b"):
            with patch.dict(os.environ, {"T3CODE_THREAD_ID": thread}):
                self.cli("exhaust", "pool", "model is at capacity", "--model", "engine")
        self.assertIn("2 occurrence(s)", self.board())

    def test_signal_dedup_window_and_validation(self):
        self.seed(self.signal(ref="item", ts=_hours_ago(25)),
                  self.signal(ref="item", ts=_hours_ago(1)), self.signal(ref="item"))
        self.assertIn("2 occurrence(s)", self.board())
        self.write_assets("  backlog: {signal_dedup_hours: 48}\n")
        self.assertNotIn("file an issue", self.board())
        self.write_assets("  backlog: {signal_dedup_hours: 0}\n")
        self.assertIn("signal_dedup_hours", self.cli("check", want=1, flags=("--assets", str(self.assets))))

    def test_exhaust_uses_canonical_pool_for_capacity_and_quota(self):
        self.write_assets(providers="providers:\n  - id: pool\n    aliases: [private-route]\n")
        for provider in ("pool", "private-route"):
            self.cli("exhaust", provider, "model is at capacity", "--model", "engine")
            self.cli("exhaust", provider, "usage limit reached")
        signals = [row["signature"] for row in self.rows() if row["event"] == "friction"]
        self.assertEqual(signals, [SIGNATURE, "quota:pool:provider"] * 2)

    def test_board_clips_recurring_and_proposal_lines_without_cutting_markers(self):
        signature = ":".join(part * 145 for part in ("a", "b", "c"))
        self.seed(self.signal(signature, ref="PR-9"), self.signal(signature, ref="PR-10"))
        lines = [line for line in self.board().splitlines() if line.startswith(("recurring:", "action:"))]
        self.assertEqual(len(lines), 2, lines)
        for line in lines:
            self.assertLessEqual(len(line), orch.PLAN_LINE_MAX)
        self.assertIn("last seen", lines[0])
        self.assertIn("board --full", lines[1])
        self.assertIn(f"<!-- orch:friction-signature {signature} -->", self.board("--full"))

    def test_log_records_dispatch_and_delegate_failures(self):
        for surface in ("dispatch", "delegate"):
            self.cli("log", "--outcome", "failed", "--role", "implementer", "--ref", surface,
                     "--failure-class", "infra", "--failure-stage", surface)
        self.assertEqual([row["signature"] for row in self.rows() if row["event"] == "friction"],
                         ["failure:dispatch:infra", "failure:delegate:infra"])

    def test_log_worker_failure_without_launch_stage_keeps_the_completion(self):
        self.cli("log", "--outcome", "failed", "--role", "implementer", "--ref", "worker",
                 "--failure-class", "infra")
        self.assertEqual([row["event"] for row in self.rows()], ["complete"])

    def test_forge_marker_links_recurrences_across_repos(self):
        self.write_assets(providers="providers:\n  - id: pool\n")
        for repo, run_id in (("demo-app", "worker-a"), ("other-app", "worker-b")):
            self.cli("exhaust", "pool", "model is at capacity", "--model", "engine",
                     "--repo", repo, "--run-id", run_id)
        self.cli("exhaust", "pool", "model is at capacity", "--model", "engine",
                 "--repo", "other-app", "--run-id", "worker-b")
        forge = orch._sibling_module("orch_item_refs")
        response = {"data": {"repository": {"issues": {"nodes": [{
            "number": 7, "issueState": "OPEN", "createdAt": _hours_ago(300),
            "body": f"<!-- orch:friction-signature {SIGNATURE} -->",
        }], "pageInfo": {"hasNextPage": False}}}, "search": {"nodes": [], "pageInfo": {"hasNextPage": False}}}}
        run = forge.subprocess.run

        def fetch(argv, **kwargs):
            if argv[:3] == ["gh", "api", "graphql"]:
                return orch.argparse.Namespace(stdout=json.dumps(response), returncode=0)
            return run(argv, **kwargs)

        with patch.object(forge.subprocess, "run", side_effect=fetch):
            rc, board = run_orch(orch, ORCH, ["board", "--reconcile", "--forge-repo", "demo/demo-app",
                                            "--assets", str(self.assets), "--now", CLI_NOW], self.root, {})
        self.assertEqual(rc, 0, board)
        self.assertIn("https://github.com/demo/demo-app/issues/7", board)
        self.assertNotIn("file an issue", board)
        out = self.cli("backlog", "--repo", "demo/demo-app")
        self.assertIn("#7: 2 occurrence(s)", out)
        self.assertIn("https://github.com/demo/demo-app/issues/7", out)

    def test_closed_signature_only_proposes_for_new_occurrences(self):
        self.seed(self.signal(ref="old-a", ts=_hours_ago(48)),
                  self.signal(ref="old-b", ts=_hours_ago(24)))
        forge = orch._sibling_module("orch_item_refs")
        node = {"number": 7, "issueState": "CLOSED", "createdAt": _hours_ago(300),
                "closedAt": _hours_ago(12), "body": f"<!-- orch:friction-signature {SIGNATURE} -->"}
        response = {"issues": {"nodes": [], "pageInfo": {"hasNextPage": False}},
                    "search": {"nodes": [node], "pageInfo": {"hasNextPage": False}}}
        with patch.object(forge, "_github_graphql", return_value=response) as fetch:
            rc, out = run_orch(orch, ORCH, ["board", "--reconcile", "--forge-repo", "demo/demo-app",
                                           "--assets", str(self.assets), "--now", CLI_NOW], self.root, {})
        self.assertEqual(rc, 0, out)
        self.assertEqual(fetch.call_count, 1)
        self.assertNotIn("file an issue", out)
        self.assertNotIn("recurring:", out)
        self.seed(self.signal(ref="new", ts=CLI_NOW))
        out = self.board("--full")
        self.assertIn("1 occurrence(s)", out)
        self.assertIn("demo/demo-app/issues/7", out)
        self.assertTrue("reopen" in out or "follow-up" in out, out)
        self.assertIn(f"<!-- orch:friction-signature {SIGNATURE} -->", out)

    def test_failed_closed_search_keeps_open_markers_and_warns(self):
        self.seed(self.signal(ref="one"), self.signal(ref="two"))
        self.seed(self.signal("capacity:pool:closed", ref="a"), self.signal("capacity:pool:closed", ref="b"))
        cache = self.root / ".forge-states.json"
        cache.write_text(json.dumps({"demo/demo-app": {"8": {"state": "closed", "ts": CLI_NOW,
            "closed_at": CLI_NOW, "signatures": ["capacity:pool:closed"]}}}), encoding="utf-8")
        forge = orch._sibling_module("orch_item_refs")
        node = {"number": 7, "issueState": "OPEN", "createdAt": _hours_ago(300),
                "body": f"<!-- orch:friction-signature {SIGNATURE} -->"}
        data = {"repository": {"issues": {"nodes": [node], "pageInfo": {"hasNextPage": False}}}}
        original_run = forge.subprocess.run
        for errors in ([], [{"message": "search unavailable", "path": ["search"]}]):
            with self.subTest(errors=errors), patch.object(forge.subprocess, "run") as run:
                def fetch(argv, *, errors=errors, **kwargs):
                    if argv[:3] == ["gh", "api", "graphql"]:
                        payload_data = {**data, "search": {"nodes": [], "pageInfo": {"hasNextPage": False}}} if errors else data
                        return orch.argparse.Namespace(stdout=json.dumps({"data": payload_data, "errors": errors}),
                                                       returncode=1 if errors else 0)
                    return original_run(argv, **kwargs)
                run.side_effect = fetch
                rc, out = run_orch(orch, ORCH, ["board", "--reconcile", "--forge-repo", "demo/demo-app",
                                               "--assets", str(self.assets), "--now", CLI_NOW], self.root, {})
            self.assertEqual(rc, 0, out)
            self.assertIn("demo/demo-app/issues/7", out)
            self.assertIn("capacity:pool:closed", out)
            self.assertIn("closed", out)
            self.assertIn("board --reconcile", out)
            cached = json.loads(cache.read_text(encoding="utf-8"))["demo/demo-app"]["8"]
            self.assertEqual(cached["signatures"], ["capacity:pool:closed"])
            self.assertTrue(cached["signature_unverified"])

    def test_closed_signature_boundary_and_missing_close_time(self):
        self.seed(self.signal(ref="one", ts=_hours_ago(12)), self.signal(ref="two", ts=_hours_ago(12)))
        cache = self.root / ".forge-states.json"
        entry = {"state": "closed", "ts": CLI_NOW, "closed_at": _hours_ago(12), "signatures": [SIGNATURE]}
        cache.write_text(json.dumps({"demo/demo-app": {"7": entry}}), encoding="utf-8")
        self.assertNotIn("file an issue", self.board())
        self.assertNotIn("recurring:", self.board())
        entry.pop("closed_at")
        cache.write_text(json.dumps({"demo/demo-app": {"7": entry}}), encoding="utf-8")
        self.assertIn("file an issue", self.board())

    def test_closed_signature_search_uses_oldest_occurrence_in_window(self):
        self.write_assets("  backlog: {blocking_window_days: 7}\n")
        self.seed(self.signal(ref="outside", ts=_hours_ago(200)),
                  self.signal(ref="oldest", ts=_hours_ago(72)), self.signal(ref="newest", ts=_hours_ago(24)))
        forge = orch._sibling_module("orch_item_refs")
        calls = []
        def fetch(core, repo, query, timeout, *variables, **kwargs):
            calls.append((query, variables))
            page = {"nodes": [], "pageInfo": {"hasNextPage": False}}
            return {"issues": page, "search": page}
        with patch.object(forge, "_github_graphql", side_effect=fetch):
            rc, out = run_orch(orch, ORCH, ["board", "--reconcile", "--forge-repo", "demo/demo-app",
                                           "--assets", str(self.assets), "--now", CLI_NOW], self.root, {})
        self.assertEqual(rc, 0, out)
        self.assertEqual(len(calls), 1)
        self.assertIn("states:OPEN", calls[0][0])
        self.assertIn("search(", calls[0][0])
        variables = " ".join(calls[0][1])
        self.assertIn("closed:>=" + _hours_ago(72)[:10], variables)
        self.assertNotIn(_hours_ago(200)[:10], variables)

    def test_closed_search_skipped_without_occurrences_in_window(self):
        self.write_assets("  backlog: {blocking_window_days: 7}\n")
        self.seed(self.signal(ref="old", ts=_hours_ago(200)))
        forge = orch._sibling_module("orch_item_refs")
        page = {"nodes": [], "pageInfo": {"hasNextPage": False}}
        with patch.object(forge, "_github_graphql", return_value={"issues": page}) as fetch:
            rc, out = run_orch(orch, ORCH, ["board", "--reconcile", "--forge-repo", "demo/demo-app",
                                           "--assets", str(self.assets), "--now", CLI_NOW], self.root, {})
        self.assertEqual(rc, 0, out)
        self.assertEqual(fetch.call_count, 1)
        self.assertNotIn("search(", fetch.call_args.args[2])

    def test_closed_search_paginates_independently_from_open_issues(self):
        forge = orch._sibling_module("orch_item_refs")
        empty = {"nodes": [], "pageInfo": {"hasNextPage": False}}
        more = {"nodes": [], "pageInfo": {"hasNextPage": True, "endCursor": "next"}}
        closed = {"number": 7, "issueState": "CLOSED", "closedAt": _hours_ago(12),
                  "body": f"<!-- orch:friction-signature {SIGNATURE} -->"}
        responses = [{"issues": more, "search": more}, {"issues": empty},
                     {"search": {"nodes": [closed], "pageInfo": {"hasNextPage": False}}}]
        with patch.object(forge, "_github_graphql", side_effect=responses) as fetch:
            issues, search_ok = forge._open_issues(orch, "demo/demo-app", 5, "2026-11-01")
        self.assertTrue(search_ok)
        self.assertEqual(issues["7"]["state"], "closed")
        self.assertEqual(fetch.call_count, 3)
        self.assertIn("states:OPEN", fetch.call_args_list[1].args[2])
        self.assertIn("search(", fetch.call_args_list[2].args[2])

    def test_failed_later_search_page_discards_partial_closed_results(self):
        forge = orch._sibling_module("orch_item_refs")
        closed = {"number": 7, "issueState": "CLOSED", "closedAt": _hours_ago(12),
                  "body": f"<!-- orch:friction-signature {SIGNATURE} -->"}
        response = {"issues": {"nodes": [], "pageInfo": {"hasNextPage": False}},
                    "search": {"nodes": [closed], "pageInfo": {"hasNextPage": True, "endCursor": "next"}}}
        with patch.object(forge, "_github_graphql", side_effect=[response, {}]):
            issues, search_ok = forge._open_issues(orch, "demo/demo-app", 5, "2026-11-01")
        self.assertFalse(search_ok)
        self.assertEqual(issues, {})

    def test_cached_reader_preserves_positions_across_archives_and_usage(self):
        archive = self.ledger.with_name("ledger.jsonl.archive-0000000000000001")
        old = self.signal(ts=_hours_ago(48), ref="old-item")
        archive.write_text(json.dumps(old) + "\n", encoding="utf-8")
        self.seed(*(dict(event="usage", payload="x" * 1024) for _ in range(300)))
        history = orch._sibling_module("orch_selection_history")
        expected = [(0, old)]
        self.assertEqual(history.ranking_rows(orch, self.ledger, backlog=True), expected)
        new = self.signal(ref="new-item")
        self.seed(new)
        self.assertEqual(history.ranking_rows(orch, self.ledger, backlog=True), [*expected, (301, new)])
        self.assertIn("2 occurrence(s)", self.board())

    def test_board_threshold_window_top_three_and_quiet(self):
        self.assertNotIn("recurring:", self.board())
        first = "capacity:pool:first"
        self.seed(self.signal(first, ts=_hours_ago(24), ref="a"), self.signal(first, ref="b"),
                  self.signal("capacity:pool:old", ts=_hours_ago(200)))
        self.assertIn(f"action: file an issue for {first}", self.board())
        self.write_assets("  backlog: {auto_signal_threshold: 3}\n")
        self.assertNotIn("file an issue", self.board())
        for i in range(4):
            self.seed(*(self.signal(f"capacity:pool:engine-{i}", ref=f"item-{n}") for n in range(i + 3)))
        out = self.board()
        lines = [line for line in out.splitlines() if line.startswith("recurring:")]
        self.assertEqual(len(lines), 3, out)
        self.assertIn("engine-3", lines[0])
        self.assertIn("6 occurrence(s)", lines[0])
        self.assertIn("last seen 2026-11-20T21:00:00", lines[0])
        self.assertEqual(out.count("file an issue"), 1)
        (self.root / ".forge-states.json").write_text(json.dumps({"demo/demo-app": {"7": {
            "state": "open", "ts": CLI_NOW, "created_at": _hours_ago(300),
            "signatures": ["capacity:pool:old"], "kind": "issue",
        }}}), encoding="utf-8")
        self.assertIn("quiet", self.cli("backlog", "--repo", "demo/demo-app"))
        self.assertIn("quiet", self.board())

    def test_backlog_lists_missing_refs_with_reconciliation_command(self):
        self.seed(self.signal(issue="demo/demo-app#7"), self.signal(issue="demo/demo-app#12"))
        out = self.cli("backlog", "--repo", "demo/demo-app")
        self.assertIn("demo/demo-app#7", out)
        self.assertIn("demo/demo-app#12", out)
        self.assertIn("orch.py board --reconcile --forge-repo demo/demo-app", out)
        forge = orch._sibling_module("orch_item_refs")

        def observe(core, repo, query, timeout, *args, strict=False):
            if strict:
                return {"issues": {"nodes": [], "pageInfo": {"hasNextPage": False}}}
            return {f"r{number}": {"issueState": "OPEN"} for number in (7, 12)}

        with patch.object(forge, "_github_graphql", side_effect=observe):
            rc, board = run_orch(orch, ORCH, ["board", "--reconcile", "--forge-repo", "demo/demo-app",
                                            "--assets", str(self.assets), "--now", CLI_NOW], self.root, {})
        self.assertEqual(rc, 0, board)
        out = self.cli("backlog", "--repo", "demo/demo-app")
        self.assertNotIn("missing forge observation", out)
        self.assertIn("#7:", out)
        self.assertIn("#12:", out)

    def test_backdated_friction_names_why_or_writes(self):
        args = ("log", "--event", "friction", "--ref", "item", "--note", "past friction")
        env = {key: value for key, value in os.environ.items() if key != "AGENT_ORCHESTRATION_ASSETS"}
        rc, no_path = run_orch(orch, ORCH, [*args, "--now", _hours_ago(4)], self.root, env)
        self.assertEqual(rc, 0, no_path)
        self.assertIn("skipped friction write with --now", no_path)
        self.assertIn("--ledger", no_path)
        self.cli(*args, flags=("--now", _hours_ago(4), "--ledger", str(self.ledger)))
        self.assertEqual(self.rows()[0]["ts"], _hours_ago(4))
