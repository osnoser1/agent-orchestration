"""Black-box coverage for the structured CLI contract and transport parity."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import subprocess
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

    def test_oversize_plan_can_be_recovered_with_larger_limit(self):
        self.plan("large", count=200)
        page = self.board("--limit", "2048", "--fields", "plans")
        self.assertTrue(page["truncated"])
        self.assertEqual(page["data"]["plans"], [{"plan": "large", "omitted": True}])
        output = self.cli("board", "--json", "--limit", "200000", flags=self.flags)
        self.assertEqual(len(json.loads(output)["data"]["plans"][0]["items"]), 200)

    def test_idempotency_retry(self):
        path = self.plan("sample", needs="yes: Approve?")
        command = ("decide", "sample", "task-0", "Yes", "--idempotency-key", "owner-approval")
        with ThreadPoolExecutor(2) as pool:
            first, duplicate = pool.map(lambda _: self.cli(*command, flags=self.flags), range(2))
        self.assertEqual(first, duplicate)
        before = path.read_bytes()
        self.assertEqual(self.cli(*command, flags=self.flags), first)
        self.assertEqual(path.read_bytes(), before)
        item = json.loads(self.cli("item", "sample", "task-0", "--json", flags=self.flags))["data"]
        self.assertEqual([decision["text"] for decision in item["decisions"]], ["Yes"])
        self.assertIn("reuse the original command", self.cli(*command[:3], "No", *command[4:], flags=self.flags, want=1))

    def test_rpc_query_and_validation(self):
        self.plan("sample")
        dispatcher = orch.command_dispatcher()
        request = {"jsonrpc": "2.0", "id": "board", "method": "query",
                   "params": {"command": "board", "argv": ["--json", *self.flags]}}
        reply = dispatcher.dispatch(request)
        self.assertEqual((reply["jsonrpc"], reply["id"]), ("2.0", "board"))
        self.assertEqual(reply["result"]["output"], self.board())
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
        reply = dispatcher.dispatch(request)
        retry = dispatcher.dispatch({**request, "id": 2})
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

    def test_hook_probe(self):
        for stdin, code in (('{"event":"probe"}', 0), ('["bad"]', 1)):
            result = run_cli(ORCH, "hook", "probe", input=stdin, capture_output=True, text=True)
            self.assertEqual((result.returncode, result.stdout, result.stderr), (code, "", ""))
