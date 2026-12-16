"""Black-box coverage for the structured CLI contract and transport parity."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
import time
import subprocess
import tempfile
from unittest.mock import patch

from tests._isolation import isolate_module, run_cli
from tests._orch_test_support import CLI_NOW, ORCH, _OrchCliFixture, orch

setUpModule = isolate_module


class TestCommandApi(_OrchCliFixture):
    def plan(self, name, *, repo="acme/app", count=1, needs="no"):
        path = self.plans / f"{name}.md"
        head = ("## Current state\n- Owner thread: owner-a\n"
                f"- Repo: {repo}\n"
                "| ID | Item | State | Needs owner | PR / issue |\n|---|---|---|---|---|\n")
        path.write_text(head + "".join(
            f"| task-{i} | Example naïve {i} | pending | {needs} | #{i + 1} |\n"
            for i in range(count)), encoding="utf-8")
        return path

    @property
    def flags(self):
        return ("--assets", str(self.assets), "--plans-dir", str(self.plans), "--now", CLI_NOW)

    def board(self, *argv, want=0):
        stdout = self.cli("board", "--json", *argv, flags=self.flags, want=want)
        self.assertLessEqual(len(stdout.encode("utf-8")), 16_384)
        return json.loads(stdout)

    def test_board_budget(self):
        expected = [f"plan-{i:03d}" for i in range(100)]
        for name in expected:
            self.plan(name, count=12)
        page = self.board()
        self.assertEqual(page["schema"], 1)
        self.assertTrue(page["truncated"])
        self.assertTrue(page["next_cursor"])
        names = [plan["plan"] for plan in page["data"]["plans"]]
        while cursor := page["next_cursor"]:
            page = self.board("--cursor", cursor)
            self.assertFalse(any(plan.get("omitted") for plan in page["data"]["plans"]))
            names.extend(plan["plan"] for plan in page["data"]["plans"])
        self.assertEqual(names, expected)

    def test_projection_and_filters(self):
        self.plan("healthy")
        self.plan("exception", needs="yes: Approve?")
        self.plan("other", repo="acme/tools", needs="yes: Approve?")
        page = self.board("--repo", "Acme/App", "--repo-dir", str(self.root),
                          "--exceptions", "--fields", "plans")
        self.assertEqual(list(page["data"]), ["plans"])
        self.assertEqual([plan["plan"] for plan in page["data"]["plans"]], ["exception"])
        self.assertFalse(page["truncated"])

    def test_board_cursor_rejects_created_or_closed_plans(self):
        paths = [self.plan(name, count=8) for name in ("beta", "gamma", "omega")]
        cursor = self.board("--limit", "4096")["next_cursor"]
        self.assertIsNotNone(cursor)
        created = self.plan("alpha")
        for change in (created, paths[0]):
            if change == paths[0]:
                self.cli("plan", "close", change.stem, "--note", "Done", flags=self.flags)
            page = self.board("--limit", "4096", "--cursor", cursor, want=1)
            self.assertIn("cursor is stale", page["decision"]["next"])
            if change == created:
                created.unlink()

    def test_unknown_projection_fields_warn(self):
        page = self.board("--fields", "plans,planz")
        self.assertEqual(page["data"], {"plans": []})
        self.assertEqual(page["warnings"], ["remove unknown --fields names: planz"])

    def test_board_recovery_and_nudge_keep_filters(self):
        self.plan("sample", needs="yes: Approve?")
        module = orch._sibling_module("orch_board")
        request = {"jsonrpc": "2.0", "id": 1, "method": "mutate",
                   "params": {"command": "board", "argv": ["--json", "--repo", "acme/app", "--exceptions", *self.flags]}}
        with (patch.object(module, "_board_nudges", return_value=({"sample": "nudge"}, 0, None)),
              patch.object(module, "_board_conversations", return_value=[{"plan": "sample"}])):
            reply = orch.command_dispatcher().dispatch(request)
        action = reply["result"]["output"]["decision"]["next"]
        for flag in ("--nudge", "--full"):
            self.assertIn(f"board {flag} --json --repo acme/app --exceptions", action)

    def test_oversize_plan_can_be_recovered_with_larger_limit(self):
        self.plan("large", count=200)
        page = self.board("--limit", "2048", "--fields", "plans")
        self.assertTrue(page["truncated"])
        self.assertEqual(page["data"]["plans"], [{"plan": "large", "omitted": True}])
        output = self.cli("board", "--json", "--limit", "200000", flags=self.flags)
        self.assertEqual(len(json.loads(output)["data"]["plans"][0]["items"]), 200)

    def test_idempotency_retry(self):
        command = ("log", "--event", "friction", "--category", "navigation",
                   "--ref", "task-0", "--note", "Retry fixture", "--severity", "P2",
                   "--unlinked", "--idempotency-key", "friction-event")
        with ThreadPoolExecutor(2) as pool:
            first, duplicate = pool.map(lambda _: self.cli(*command), range(2))
        self.assertEqual(first, duplicate)
        self.assertEqual([row["event"] for row in self.rows()], ["friction"])
        self.assertIn("reuse the original command", self.cli(*command, "--note", "Different", want=1))

    def test_query_rejects_writing_variants_before_running_handlers(self):
        command_cases = (
            ("scope", ["--base", "HEAD", "--ref", "#5", "--author", "codex:gpt-6-2-sol@high",
                       "--author-role", "implementer", "--ledger", str(self.ledger)]),
            ("board", ["--json", "--reconcile", *self.flags]),
        )
        for command, argv in command_cases:
            with self.subTest(command=command):
                dispatcher = orch.command_dispatcher()
                with patch.object(dispatcher, "run", return_value=0) as run:
                    reply = dispatcher.dispatch({"jsonrpc": "2.0", "id": 1, "method": "query",
                                                 "params": {"command": command, "argv": argv}})
                self.assertEqual(reply.get("error", {}).get("code"), -32602, reply)
                run.assert_not_called()

    def test_retention_prunes_results_and_keeps_pending_reservations(self):
        command = ("log", "--event", "friction", "--category", "navigation", "--ref", "task-0",
                   "--note", "Retry fixture", "--severity", "P2", "--unlinked", "--idempotency-key")
        self.cli(*command, "old")
        root = self.assets.parent / ".idempotency"
        old, = root.glob("*.json")
        pending = root / ("0" * 64 + ".json")
        pending.write_text('{"fingerprint":"pending"}', encoding="utf-8")
        now = time.time()
        for path in (old, pending, root / ".sweep"):
            os.utime(path, (now - 2 * 86400,) * 2)
        with patch.dict(os.environ, {"AO_IDEMPOTENCY_RETENTION_DAYS": "1"}):
            self.cli(*command, "new")
            self.assertFalse(old.exists())
            self.assertTrue(pending.exists())
            self.cli(*command, "old")
        self.assertEqual(len(self.rows()), 3)

    def test_retention_skips_a_busy_receipt_lock(self):
        command = ("log", "--event", "friction", "--category", "navigation", "--ref", "task-0",
                   "--note", "Retry fixture", "--severity", "P2", "--unlinked", "--idempotency-key")
        self.cli(*command, "old")
        root = self.assets.parent / ".idempotency"
        old, = root.glob("*.json")
        past = time.time() - 8 * 86400
        for path in (old, root / ".sweep"):
            os.utime(path, (past, past))
        receipts = orch._sibling_module("orch_idempotency")
        with orch._file_lock(receipts._receipt_lock(root, old.name)):
            result = run_cli(ORCH, *command, "new", "--assets", str(self.assets), "--ledger", str(self.ledger),
                             "--now", CLI_NOW, cwd=self.root, capture_output=True, text=True, timeout=5)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertTrue(old.exists())
        os.utime(root / ".sweep", (past, past))
        self.cli(*command, "new")
        self.assertFalse(old.exists())

    def test_failed_replay_keeps_original_recovery_and_requires_fresh_key(self):
        self.plan("sample")
        command = ("item", "sample", "missing", "--json", "--idempotency-key", "missing-item")
        first = self.cli(*command, flags=self.flags, want=1)
        self.assertEqual(self.cli(*command, flags=self.flags, want=1), first)
        self.assertIn("use a new --idempotency-key", json.loads(first)["decision"]["next"])

    def test_rpc_queries_skip_policy_reconciliation_and_use_cli_diagnostics(self):
        self.plan("sample")
        self.write_assets("  board: {reconcile: true}\n")
        self.seed({"event": "friction", "ref": "sample", "repo": "acme/app"})
        request = {"jsonrpc": "2.0", "id": 1, "method": "query",
                   "params": {"command": "board", "argv": ["--json", *self.flags]}}
        dispatcher = orch.command_dispatcher()
        with patch.object(orch, "_forge_states", side_effect=AssertionError("query reconciled")) as reconcile:
            self.assertEqual(dispatcher.dispatch(request)["result"]["status"], 0)
            reconcile.assert_not_called()
        self.assertFalse(self.ledger.with_name(self.ledger.name + ".backlog-cache.json").exists())
        request["params"]["argv"].append("--bogus")
        with patch("sys.argv", ["/private/embedded-host.py"]):
            error = dispatcher.dispatch(request)["error"]
        self.assertEqual(error["code"], -32602)
        self.assertIn("usage: orch.py", error["data"])
        self.assertIn("python3 orch.py board --help", error["data"])
        self.assertNotIn("embedded-host.py", error["data"])

    def test_rpc_query_and_validation(self):
        self.plan("sample")
        dispatcher = orch.command_dispatcher()
        request = {"jsonrpc": "2.0", "id": "board", "method": "query",
                   "params": {"command": "board", "argv": ["--json", "--repo-dir", str(self.root), *self.flags]}}
        reply = dispatcher.dispatch(request)
        self.assertEqual((reply["jsonrpc"], reply["id"]), ("2.0", "board"))
        self.assertEqual(reply["result"]["output"], self.board("--repo-dir", str(self.root)))
        invalid = ({}, {**request, "method": "batch"},
                   {**request, "params": {"command": "board", "argv": ["--nudge"]}})
        self.assertEqual([r["error"]["code"] for r in dispatcher.dispatch(list(invalid))], [-32600, -32601, -32602])
        request.pop("id")
        self.assertIsNone(dispatcher.dispatch(request))

    def test_rpc_mutation_replays_the_structured_result(self):
        self.plan("sample")
        request = {"jsonrpc": "2.0", "id": 1, "method": "mutate",
                   "params": {"command": "item", "argv": [
                       "sample", "New task", "--new", "--json", "--idempotency-key", "new-task", *self.flags,
                   ]}}
        dispatcher = orch.command_dispatcher()
        with patch.object(dispatcher, "run", wraps=dispatcher.run) as run:
            reply = dispatcher.dispatch(request)
            retry = dispatcher.dispatch({**request, "id": 2})
        self.assertEqual(run.call_count, 1)
        self.assertEqual((reply["id"], retry["id"]), (1, 2))
        self.assertEqual(reply["result"], retry["result"])
        created = reply["result"]["output"]["data"]["id"]
        self.assertEqual([row["id"] for row in self.board()["data"]["plans"][0]["items"]].count(created), 1)

    def test_embedded_resume_captures_child_output(self):
        payload = {"argv": ["codex", "resume", "continuation"], "cwd": str(self.root)}
        listing = {"thread": {"status": "idle", "last_run_outcome": "quota"}}
        child = subprocess.CompletedProcess(payload["argv"], 0, "child stdout\n", "child stderr\n")
        with (patch.object(orch, "_adapt_listings", return_value=(listing, None, None)),
              patch.object(subprocess, "run", return_value=child) as run,
              redirect_stdout(io.StringIO()) as stdout, redirect_stderr(io.StringIO()) as stderr):
            status = orch._run_scheduled_codex_resume("thread", payload)
        self.assertEqual(status, 0)
        self.assertTrue(run.call_args.kwargs["capture_output"])
        self.assertIn("child stdout\n", stdout.getvalue())
        self.assertEqual(stderr.getvalue(), "child stderr\n")

    def test_rpc_caller_rereads_timezone_and_temp_directory(self):
        dispatcher = orch.command_dispatcher()
        before = dict(os.environ), tempfile.tempdir, time.localtime().tm_gmtoff
        for zone, offset in (("XXX-14", 14 * 3600), ("UTC0", 0)):
            directory = self.root / zone
            directory.mkdir()
            env = {**os.environ, "TZ": zone, "TMPDIR": str(directory)}
            with dispatcher.caller({"env": env, "umask": 0o022}):
                self.assertEqual((tempfile.gettempdir(), time.localtime().tm_gmtoff), (str(directory), offset))
        self.assertEqual((dict(os.environ), tempfile.tempdir, time.localtime().tm_gmtoff), before)
        with patch.dict(os.environ, {"LC_CTYPE": "C.UTF-8"}):
            env = {key: value for key, value in os.environ.items() if key != "LC_CTYPE"}
            with dispatcher.caller({"env": env, "umask": 0o022}):
                self.assertEqual(os.environ["LC_CTYPE"], "C.UTF-8")

    def test_hook_probe(self):
        for stdin, code in (('{"event":"probe"}', 0), ('["bad"]', 1)):
            result = run_cli(ORCH, "hook", "probe", input=stdin, capture_output=True, text=True)
            self.assertEqual((result.returncode, result.stdout, result.stderr), (code, "", ""))
