"""Plan dispatch, worker lifecycle, and completion recovery."""

from concurrent.futures import ThreadPoolExecutor
import json
import shlex
import subprocess
import unittest

from tests._isolation import isolate_module, run_cli
from tests._plan_items_fixture import PlanItemsFixture, HEADER, ORCH

setUpModule = isolate_module


class PlanItems(PlanItemsFixture, unittest.TestCase):
    def test_dispatch_workspace_and_target_repository(self):
        host = self.root / "host"
        for name in ("host", "app"):
            checkout = self.root / name
            subprocess.run(["git", "init", "-q", str(checkout)], check=True)
            subprocess.run(["git", "-C", str(checkout), "remote", "add", "upstream",
                            f"git@github.com:acme/{name}.git"], check=True)
        for name, ref, repo, fallback in (
            ("Local", "acme/host#1", "github.com/acme/host", None),
            ("Remote", "acme/app#2", "github.com/acme/app", "gh pr create -R acme/app"),
            ("Other", "FORGE.EXAMPLE/team/tool#3", "forge.example/team/tool",
             "example-cli open forge.example/team/tool"),
        ):
            with self.subTest(ref=ref):
                self.run_orch("item", "sample", name, "--new", "--ref", ref)
                self.assets.write_text(
                    f"preferences:\n  workspace:\n    root: {self.root / 'my worktrees'}\n"
                    "    pr_commands:\n      forge.example: [example-cli, open]\n"
                    if name == "Other" else ""
                )
                rows = self.board()["items"]
                item = next(row["id"] for row in rows if row["title"] == name)
                output = self.run_orch("item", "sample", item, "--dispatch", "implement", cwd=host)
                receipt = json.loads(self.plan.with_name(self.plan.name + ".dispatch.json").read_text())
                record = next(record for record in receipt.values() if record["item"] == item)
                self.assertEqual(record["repo"], repo)
                if fallback:
                    self.assertIn("WORKSPACE:", output)
                    expected_path = (self.root / "my worktrees" if name == "Other"
                                     else self.root / "app-wt") / item
                    command = next(line.removeprefix("Create: ") for line in output.splitlines()
                                   if line.startswith("Create: "))
                    self.assertIn("worktree add", command)
                    self.assertIn(str(expected_path), shlex.split(command))
                    if name == "Other":
                        self.assertIn(f"https://{repo}.git", shlex.split(command))
                    else:
                        self.assertIn("fetch -- upstream HEAD", command)
                        self.assertNotIn("clone", shlex.split(command))
                    self.assertIn(fallback, output)
                else:
                    self.assertNotIn("WORKSPACE:", output)
                self.assets.unlink()

    def test_dispatch_workspace_command_reuses_existing_branch_and_worktree(self):
        projects = self.root / "project files"
        host, source = projects / "host", projects / "app"
        projects.mkdir()
        for checkout in (host, source):
            subprocess.run(["git", "init", "-q", str(checkout)], check=True)
        git = ["git", "-C", str(source)]
        subprocess.run([*git, "remote", "add", "origin", "https://github.com/acme/app.git"], check=True)
        subprocess.run([*git, "-c", "user.name=Test", "-c", "user.email=test@example.test",
                        "commit", "-q", "--allow-empty", "-m", "Initial"], check=True)
        self.assets.write_text("preferences:\n  workspace:\n    branch_prefix: dispatch/\n    base: main\n")
        self.run_orch("item", "sample", "Work", "--new", "--ref", "acme/app#4")
        item = self.board()["items"][0]["id"]
        args = ("item", "sample", item, "--dispatch", "implement")
        output = self.run_orch(*args, cwd=host)
        command = next(line.removeprefix("Create: ") for line in output.splitlines() if line.startswith("Create: "))
        self.assertIn("fetch -- origin main", command)
        subprocess.run([*git, "branch", f"dispatch/{item}"], check=True)
        for _ in range(2):
            subprocess.run(["sh", "-c", command], check=True, capture_output=True)
        replay = self.run_orch(*args, cwd=host)
        self.assertIn("Create: " + command, replay)
        self.assertIn("reconcile", replay)

    def test_dispatch_workspace_reports_unresolved_targets_and_configuration(self):
        host = self.root / "host"
        host.mkdir()
        (self.root / "app").mkdir()
        cases = (
            ("Collision", "acme/app#1", "", "belongs to another checkout"),
            ("Ambiguous", "acme/app#1, acme/other#2", "", "use one target repository"),
            ("Mixed forges", "acme/app#1, forge.example/acme/tool#3", "", "use one target repository"),
            ("Missing adapter", "forge.example/acme/tool#3", "", "workspace.pr_commands for forge.example"),
            ("Invalid root", "acme/tool#1", "preferences:\n  workspace:\n    root: relative\n",
             f"{self.assets}: assets preferences.workspace.root"),
            ("Unknown", "#7", "", "target repository unknown"),
        )
        for title, ref, config, expected in cases:
            with self.subTest(title=title):
                self.assets.write_text(config)
                self.run_orch("item", "sample", title, "--new", "--ref", ref)
                item = next(row["id"] for row in self.board()["items"] if row["title"] == title)
                result = self.run_orch("item", "sample", item, "--dispatch", "implement",
                                       cwd=host, want=0 if title == "Unknown" else 1)
                self.assertIn(expected, result)
                self.assertNotIn("WORKSPACE:", result)

    def test_dispatch_replays_and_replacement_preserve_peer_harnesses(self):
        codex_id = "00000000-0000-4000-8000-000000000001"
        self.run_orch("item", "sample", "Task", "--new")
        item = self.board()["items"][0]["id"]
        for step, worker, tag in (("first", "worker-a", "t3"), ("second", codex_id, "codex")):
            command = ("item", "sample", item, "--dispatch", step)
            self.run_orch(*command)
            record = (*command, "--thread", worker)
            self.run_orch(*record)
            self.run_orch(*record, "--thread-harness", tag)
            self.assertIn("dispatch already recorded", self.run_orch(*record, "--thread-harness", tag))
        self.assertEqual(self.board()["items"][0]["thread_harnesses"], {"worker-a": "t3", codex_id: "codex"})
        updated = json.loads(self.run_orch("item", "sample", item, "--replace-thread", "worker-a",
                                          "--thread", "worker-b", "--thread-harness", "t3", "--json"))["data"]
        self.assertEqual(updated["thread_harnesses"], {"worker-b": "t3", codex_id: "codex"})
        updated = json.loads(self.run_orch("item", "sample", item, "--thread", "", "--json"))["data"]
        self.assertEqual(updated["threads"], [])
        self.assertNotIn("thread_harnesses", updated)

    def test_open_listings_route_missing_workers_per_item_and_day(self):
        worker = "00000000-0000-4000-8000-000000000009"
        for harness in ("t3", "codex"):
            with self.subTest(harness=harness):
                plans = self.root / f"{harness}-plans"
                plans.mkdir()
                plan = plans / "plan.md"
                plan.write_text(HEADER + "- Owner thread: owner-a\n"
                                "| ID | Item | State | Needs owner | Threads |\n|---|---|---|---|---|\n"
                                "| first | First | running | no | |\n"
                                "| second | Second | running | no | |\n"
                                "| done | Done | done | no | done-worker |\n", encoding="utf-8")
                for item in ("first", "second"):
                    self.run_orch("item", plan, item, "--thread", worker, "--thread-harness", harness)
                if harness == "t3":
                    listing = self.root / "listing.json"
                    listing.write_text(json.dumps({"threads": [], "nextCursor": 1, "total": 1}))
                    partial = self.run_orch("tick", "--plans-dir", plans, "--from", harness, listing)
                    self.assertIn("refresh the snapshot", partial)
                    self.assertNotIn("not open", partial)
                    listing.write_text(json.dumps({"threads": [], "nextCursor": None, "total": 0}))
                else:
                    listing = self.root / "sessions"
                    listing.mkdir()
                args = ("tick", "--plans-dir", plans, "--from", harness, listing)
                output = self.run_orch(*args)
                self.assertIn("action: send these steps to owner-a", output)
                self.assertEqual(output.count("not open: confirm the outcome and update the item"), 2)
                for item in ("first", "second"):
                    self.assertIn(f"{item} --state '<state>'", output)
                self.assertNotIn("refresh the snapshot", output)
                self.assertNotIn("done-worker", output)
                self.assertNotIn("orchestrator:", self.run_orch(*args))
                self.assertIn("plan/second | not open:", self.run_orch(*args, now="2026-11-21T21:00:00Z"))
                snapshot = self.root / f"{harness}-snapshot.json"
                self.run_orch("snapshot", "--from", harness, listing, "--out", snapshot)
                restored = self.run_orch("tick", "--plans-dir", plans, "--snapshot", snapshot,
                                         now="2026-11-22T21:00:00Z")
                self.assertEqual(restored.count(" | not open:"), 2)

    def test_managed_launch_and_resume_check_plan(self):
        for title in ("API", "UI"):
            self.run_orch("item", "sample", title, "--new")
        (self.root / "brief.md").write_text("Coordinate the batch.\n")
        spec = self.root / "batch.yaml"
        spec.write_text(
            "role: orchestrator\nbrief: brief.md\nplan: plans/sample.md\nmulti_item: true\n"
            "available: [codex:gpt-6.2-sol]\n"
            "rubric: {size: 0, uncertainty: 0, deps: 0, consequences: 0, verification: 0, coordination: 0}\n"
        )
        output = self.run_orch("launch", spec, "--no-probe")
        self.assertIn("payload:", output)
        payload = json.loads((self.root / "batch.payload.json").read_text())
        self.assertIn("item handoff", payload["message"])
        self.assertIn("--multi-item", payload["message"])
        nested = self.plans / "nested"
        nested.mkdir()
        nested_plan = nested / self.plan.name
        nested_plan.write_bytes(self.plan.read_bytes())
        spec.write_text(spec.read_text().replace("plans/sample", "plans/nested/sample"))
        self.assertTrue(self.run_orch("launch", spec, "--no-probe", want=1).splitlines()[-1].startswith("action: move the plan"))
        self.assertFalse((self.root / "batch.payload.json").exists())
        self.assertIn("action: move the plan", self.run_orch("item", "handoff", nested_plan, "--multi-item", want=1))
        self.plan.write_text("## Current state\n")
        self.assertIn("action: add an Items table", self.run_orch("item", "handoff", self.plan, "--multi-item", want=1))
        direct = run_cli(ORCH, "plan-check", str(self.plan), "--plans-dir", str(self.plans), "--multi-item",
                         cwd=self.root, capture_output=True, text=True)
        self.assertEqual(direct.returncode, 1)
        self.assertIn("action: add an Items table", direct.stdout)
        self.assertIn("action: no remaining work recorded", self.run_orch("item", "handoff", self.plan))

    def test_lost_response_replayed_then_visible_to_all_plans_tick(self):
        first, second = [json.loads(self.run_orch("item", "sample", title, "--new", "--json"))["data"]["id"]
                         for title in ("API", "UI")]
        prepare = ("item", "sample", first, "--dispatch", "implementation")
        key = self.run_orch(*prepare).splitlines()[0]
        harness = {key: "worker-api"}
        self.assertIn(key, self.run_orch(*prepare))
        self.assertIn(key, self.run_orch("item", "handoff", "sample", "--multi-item"))
        self.assertIn(key, self.run_orch("item", "sample", first, "--dispatch", "another-step"))
        self.run_orch(*prepare, "--thread", harness[key])
        snapshot = self.root / "threads.json"
        snapshot.write_text('{"threads": []}\n')
        self.assertIn("worker-api", self.run_orch("tick", "--snapshot", snapshot))
        before = self.plan.read_bytes()
        self.run_orch(*prepare, "--thread", "worker-api")
        self.run_orch(*prepare, "--thread", "other-worker", want=1)
        self.assertEqual(self.plan.read_bytes(), before)
        self.assertEqual(self.board()["items"][1]["id"], second)
        self.assertEqual(self.board()["items"][1]["threads"], [])
        self.run_orch("item", "sample", first, "--state", "done", "--thread", "")
        terminal = self.plan.read_bytes()
        self.run_orch(*prepare, "--thread", "worker-api")
        self.assertEqual(self.plan.read_bytes(), terminal)

    def test_closed_item_retires_orphan_dispatch_and_unblocks_handoff(self):
        api, ui = [json.loads(self.run_orch("item", "sample", title, "--new", "--json"))["data"]["id"]
                   for title in ("API", "UI")]
        prepare = ("item", "sample", api, "--dispatch", "implementation")
        self.run_orch(*prepare)
        receipt = self.plan.with_name(self.plan.name + ".dispatch.json")
        pending = receipt.read_bytes()
        closed = self.run_orch("item", "sample", api, "--state", "cancelled")
        self.assertIn("retired 1 pending dispatch receipt", closed)
        settled = json.loads(receipt.read_text())
        self.assertEqual(next(iter(settled.values()))["retired"], "item closed")
        self.assertIn("dispatch retired (item closed)", self.run_orch(*prepare))
        self.assertIn(f"action: take {ui}", self.run_orch("item", "handoff", "sample", "--multi-item"))
        receipt.write_bytes(pending)
        self.assertIn(f"action: take {ui}", self.run_orch("item", "handoff", "sample", "--multi-item"))
        self.assertIn("dispatch retired (item closed)", self.run_orch(*prepare))

    def test_abandon_dispatch_keeps_item_ready_for_a_new_step(self):
        item = json.loads(self.run_orch("item", "sample", "API", "--new", "--json"))["data"]["id"]
        prepare = ("item", "sample", item, "--dispatch", "before")
        original = self.run_orch(*prepare).splitlines()[0]
        for _ in range(2):
            self.assertIn("dispatch retired (no child found)", self.run_orch(*prepare, "--abandon-dispatch"))
        self.assertIn(f"action: take {item}", self.run_orch("item", "handoff", "sample"))
        self.run_orch(*prepare, "--thread", "worker", want=1)
        new = self.run_orch("item", "sample", item, "--dispatch", "after")
        self.assertNotIn(original, new)
        self.assertIn("dispatch with the printed request ID", new)

    def test_termination_between_plan_write_and_receipt_ack(self):
        item = json.loads(self.run_orch("item", "sample", "API", "--new", "--json"))["data"]["id"]
        prepare = ("item", "sample", item, "--dispatch", "implementation")
        self.run_orch(*prepare)
        receipt = self.plan.with_name(self.plan.name + ".dispatch.json")
        pending = receipt.read_bytes()
        self.run_orch(*prepare, "--thread", "worker-api")
        receipt.write_bytes(pending)
        assigned = self.plan.read_bytes()
        self.run_orch(*prepare, "--thread", "worker-api")
        self.assertEqual(self.plan.read_bytes(), assigned)
        self.assertEqual(self.board()["items"][0]["threads"], ["worker-api"])
        self.assertIn("dispatch already recorded", self.run_orch(*prepare))

    def test_late_receipt_preserves_terminal_state(self):
        item = json.loads(self.run_orch("item", "sample", "API", "--new", "--json"))["data"]["id"]
        prepare = ("item", "sample", item, "--dispatch", "implementation")
        self.run_orch(*prepare)
        self.run_orch("item", "sample", item, "--state", "done")
        self.run_orch(*prepare, "--thread", "worker-api")
        row = json.loads(self.run_orch("item", "sample", item, "--json"))["data"]
        self.assertEqual((row["state"], row["threads"]), ("done", ["worker-api"]))

    def test_completion_recovery_from_report_and_racing_tick(self):
        api = json.loads(self.run_orch("item", "sample", "API", "--new", "--thread", "worker", "--state", "running", "--json"))["data"]["id"]
        ui = json.loads(self.run_orch("item", "sample", "UI", "--new", "--after", api, "--json"))["data"]["id"]
        snapshot = self.plans / "sample.threads.json"

        def observe(*threads):
            snapshot.write_text(json.dumps({"repo": "sample", "threads": threads}))
            return self.run_orch("tick", "--managed", snapshot)

        stopped = {"id": "parent", "ref": "phase", "role": "orchestrator", "state": "quota", "run_id": "parent-run"}
        finished = {"id": "worker", "ref": api, "role": "implementer", "state": "done", "run_id": "worker-run", "notifies": True}
        self.assertIn("allowed unbound route", observe(stopped, finished))
        running = {**stopped, "state": "idle"}
        self.assertIn("worker-run", observe(running, finished))
        report = ("report", "--event", "worker-run", "--kind", "update", "--repo", self.root)
        self.run_orch(*report)
        self.assertIn("action: none", self.run_orch(*report))
        self.assertIn("worker-run", observe(running, finished))
        complete = ("item", "sample", api, "--complete-event", "worker-run", "--thread", "worker", "--state", "done")
        once = self.run_orch(*complete)
        self.assertIn(f"ready: {ui}", once)
        self.assertIn("orch.py item ready", observe(running, finished))
        step = ("item", "sample", ui, "--dispatch", "implementation")
        request = self.run_orch(*step).splitlines()[0].removeprefix("request: ")
        self.assertIn(request, self.run_orch(*complete))
        self.assertIn(request, self.run_orch(*step))
        self.run_orch(*step, "--thread", "worker-ui")
        self.assertIn("action: none", self.run_orch(*complete))
        self.assertIn("action: none", observe(running, finished))
        self.run_orch("item", "sample", ui, "--state", "done")
        self.assertIn("stop supervision; all items closed", observe(stopped, finished))

    def lifecycle_dispatch(self, item, *, step="implement", worker="worker", run="run-1"):
        dispatch = ("item", "sample", item, "--dispatch", step)
        request = self.run_orch(*dispatch).splitlines()[0].removeprefix("request: ")
        if run:
            self.run_orch(*dispatch, "--thread", worker, "--thread-harness", "fixture", "--worker-run", run)
        return request

    def lifecycle_input(self, name, data):
        path = self.root / (name + ".json")
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def test_retro_advisory_on_terminal_transition_only(self):
        (self.root / "AGENTS.md").write_text("## Orchestration\n- Repo-name: sample\n")
        (self.root / "ledger.jsonl").write_text(json.dumps({
            "event": "friction", "repo": "sample", "severity": "P1", "category": "navigation",
            "ts": "2026-11-20T18:00:00Z", "ref": "work",
        }) + "\n")
        for method in ("lifecycle", "complete-event"):
            item = json.loads(self.run_orch("item", "sample", method, "--new", "--json"))["data"]["id"]
            self.lifecycle_dispatch(item, run=method)
            event = {"item": item, "worker": "worker", "harness": "fixture", "run_id": method,
                     "kind": "terminal", "state": "done"}
            if method == "lifecycle":
                args = ("item", "lifecycle", "sample", "--event-file", "-")
                output = self.run_orch(*args, input=json.dumps(event))
                replay = self.run_orch(*args, input=json.dumps(event))
            else:
                args = ("item", "sample", item, "--complete-event", method, "--thread", "worker", "--state", "done")
                output, replay = self.run_orch(*args), self.run_orch(*args)
            self.assertIn("advisory: retro due for sample", output)
            self.assertNotIn("retro due", replay)

    def test_lifecycle_terminal_notice_and_snapshot_share_event_and_successor_reservation(self):
        item = json.loads(self.run_orch("item", "sample", "API", "--new", "--json"))["data"]["id"]
        successor = json.loads(self.run_orch("item", "sample", "UI", "--new", "--after", item, "--json"))["data"]["id"]
        unrelated = json.loads(self.run_orch("item", "sample", "Other", "--new", "--json"))["data"]["id"]
        self.lifecycle_dispatch(item)
        native_event = {"item": item, "worker": "worker", "harness": "fixture",
                        "run_id": "run-1", "kind": "terminal", "state": "done"}
        notice = self.lifecycle_input("native", native_event)
        snapshot = self.lifecycle_input("sample.threads", {"repo": "sample", "threads": [
            {"id": "worker", "ref": item, "harness": "fixture", "run_id": "run-1",
             "state": "done", "role": "implementer", "verified": {"state": "done"}}
        ]})
        args = ("item", "lifecycle", "sample")
        managed_snapshot = self.plans / snapshot.name
        managed_snapshot.write_bytes(snapshot.read_bytes())
        self.assertIn("item lifecycle", self.run_orch("tick", "--managed", managed_snapshot))
        with ThreadPoolExecutor(max_workers=2) as pool:
            native = pool.submit(self.run_orch, *args, "--event-file", notice)
            recovered = pool.submit(self.run_orch, *args, "--snapshot", snapshot)
            outputs = [native.result(), recovered.result()]
        event, reserve = (next(line for line in outputs[0].splitlines() if line.startswith(prefix))
                          for prefix in ("event: ", "reserve: "))
        self.assertIn(event, outputs[1])
        self.assertIn(reserve, outputs[1])
        self.assertIn(successor, reserve)
        self.assertNotIn(unrelated, outputs[0])
        self.assertIn("item lifecycle", self.run_orch("tick", "--managed", managed_snapshot))
        self.assertIn(event, self.run_orch(*args, "--event-file", "-", input=json.dumps(native_event)))
        shortcut = self.run_orch("item", "sample", item, "--complete-event", "run-1", "--thread", "worker", "--state", "done")
        self.assertIn(event, shortcut)
        self.assertIn(reserve, shortcut)
        self.assertIn(next(line for line in outputs[0].splitlines() if line.startswith("report: ")), shortcut)
        receipt = self.plan.with_name(self.plan.name + ".dispatch.json")
        records = json.loads(receipt.read_text())
        records[event.removeprefix("event: ")].pop("applied")
        receipt.write_text(json.dumps(records))
        recovered = self.run_orch(*args, "--snapshot", snapshot)
        self.assertIn(event, recovered)
        self.assertIn(reserve, recovered)
        dispatch = shlex.split(reserve.removeprefix("reserve: "))[1:]
        with ThreadPoolExecutor(max_workers=2) as pool:
            attempts = list(pool.map(lambda _: self.run_orch(*dispatch), range(2)))
        self.assertEqual(sum("dispatch with the printed request" in out for out in attempts), 1)
        self.assertIn(attempts[0].splitlines()[0], attempts[1])
        self.assertIn("reconcile", self.run_orch(*args, "--snapshot", snapshot))
        self.run_orch(*dispatch, "--thread", "worker-ui")
        duplicate = self.run_orch(*args, "--event-file", notice)
        self.assertIn(event, duplicate)
        self.assertNotIn("reserve: ", duplicate)
        self.assertIn("orch.py item ready", self.run_orch("tick", "--managed", managed_snapshot))
        self.assertEqual(self.run_orch("tick", "--managed", managed_snapshot), "action: none\n")

    def test_lifecycle_dispatch_action_binds_the_verified_run(self):
        item = json.loads(self.run_orch("item", "sample", "API", "--new", "--json"))["data"]["id"]
        result = self.run_orch("item", "sample", item, "--dispatch", "implementation")
        command = shlex.split(result.splitlines()[-1].partition(", then run ")[2])
        self.assertIn("--worker-run=<run-id>", command)
        self.assertIn("--expected=<P:M@E,tier>", command)
        self.assertIn("--observed=<file>", command)
        observed = self.lifecycle_input("settings", {"provider": "codex", "model": "gpt-6-2-sol",
                                                     "effort": "high", "service_tier": "default"})
        bindings = {"<child-id>": "worker", "<harness>": "fixture", "<run-id>": "run%253A1",
                    "<P:M@E,tier>": "codex:gpt-6-2-sol@high,default", "<file>": str(observed)}
        arguments = [flag.partition("=")[0] + "=" + bindings[flag.partition("=")[2]]
                     if flag.partition("=")[2] in bindings else flag for flag in command[1:]]
        self.assertIn("dispatch-check: ok", self.run_orch(*arguments))
        event = {"item": item, "worker": "worker", "harness": "fixture",
                 "run_id": "run%253A1", "kind": "terminal", "state": "done"}
        notice = self.lifecycle_input("native", event)
        self.assertIn("event: complete-", self.run_orch("item", "lifecycle", "sample", "--event-file", notice))

    def test_lifecycle_rejects_foreign_worker_harness_and_run(self):
        item = json.loads(self.run_orch("item", "sample", "API", "--new", "--json"))["data"]["id"]
        self.lifecycle_dispatch(item)
        self.lifecycle_dispatch(item, step="rerun", run="run-2")
        before = self.plan.read_bytes()
        event = {"item": item, "worker": "worker", "harness": "fixture",
                 "run_id": "run-2", "kind": "terminal", "state": "done"}
        for field, foreign in (("worker", "stranger"), ("harness", "other"), ("run_id", "run-1")):
            with self.subTest(field=field):
                notice = self.lifecycle_input("native", {**event, field: foreign})
                result = self.run_orch("item", "lifecycle", "sample", "--event-file", notice, want=1)
                self.assertIn("dispatch", result)
                self.assertIn("--worker-run", result)
                self.assertEqual(self.plan.read_bytes(), before)

    def test_lifecycle_milestone_during_dispatch_and_interrupted_delivery(self):
        self.plan.write_text(HEADER + "- Owner thread: owner\n")
        item = json.loads(self.run_orch("item", "sample", "API", "--new", "--json"))["data"]["id"]
        request = self.lifecycle_dispatch(item, run=None)
        args = ("item", "lifecycle", "sample", "--event-file")
        event = {"item": item, "worker": "worker", "harness": "fixture", "run_id": "run-1",
                 "event_id": "published", "kind": "milestone", "request_id": request,
                 "state": "blocked", "owner": "yes: Approve rollout?", "ref": "demo/app#42"}
        notice = self.lifecycle_input("native", event)
        reserved_plan = self.plan.read_bytes()
        receipt = self.plan.with_name(self.plan.name + ".dispatch.json")
        reservation = json.loads(receipt.read_text())[request]
        result = self.run_orch(*args, notice)
        self.assertIn("report --event", result)
        records = json.loads(receipt.read_text())
        event_key = next(line.removeprefix("event: ") for line in result.splitlines() if line.startswith("event: "))
        # The plan was written and the process stopped before its application receipt/action.
        records[event_key].pop("applied")
        receipt.write_text(json.dumps(records))
        before = self.plan.read_bytes()
        self.assertEqual(self.run_orch(*args, notice), result)
        self.assertEqual(self.plan.read_bytes(), before)
        # A matching dispatch acknowledgement can also finish a journaled milestone.
        self.plan.write_bytes(reserved_plan)
        records[request] = reservation
        receipt.write_text(json.dumps(records))
        self.run_orch("item", "sample", item, "--dispatch", "implement",
                      "--thread", "worker", "--thread-harness", "fixture", "--worker-run", "run-1")
        self.assertEqual(self.run_orch(*args, notice), result)
        row = self.board()["items"][0]
        self.assertEqual((row["state"], row["threads"], row["ref"]), ("blocked", ["worker"], "demo/app#42"))
        self.assertIn("Approve rollout?", self.plan.read_text())
        quiet = {k: event[k] for k in ("item", "worker", "harness", "run_id", "kind")}
        quiet.update(event_id="progress-1", note="Checks running")
        notice = self.lifecycle_input("native", quiet)
        self.assertIn("action: silent", self.run_orch(*args, notice))
        self.assets.write_text("preferences: {supervision: {report_progress: always}}\n")
        notice = self.lifecycle_input("native", {**quiet, "event_id": "progress-2"})
        self.assertIn("report --event", self.run_orch(*args, notice))
        policy = self.root / ".agents" / "orchestration.md"
        policy.parent.mkdir()
        policy.write_text('- Supervision: {"report_progress": "on-state-change"}\n')
        notice = self.lifecycle_input("native", {**quiet, "event_id": "progress-3"})
        self.assertIn("action: silent", self.run_orch(*args, notice, "--repo", self.root))

    def test_lifecycle_interrupted_milestone_preserves_unrelated_edits_and_snapshot_progress(self):
        first = json.loads(self.run_orch("item", "sample", "API", "--new", "--json"))["data"]["id"]
        second = json.loads(self.run_orch("item", "sample", "UI", "--new", "--json"))["data"]["id"]
        self.lifecycle_dispatch(first)
        self.lifecycle_dispatch(second, worker="worker-ui")
        event = {"item": first, "worker": "worker", "harness": "fixture", "run_id": "run-1",
                 "event_id": "published", "kind": "milestone", "ref": "demo/app#42"}
        notice = self.lifecycle_input("native", event)
        args = ("item", "lifecycle", "sample", "--event-file", notice)
        previous = self.plan.read_bytes()
        result = self.run_orch(*args, "--owner-thread", "owner")
        self.assertIn("add Owner thread: owner", result)
        journal = self.plan.with_name(self.plan.name + ".dispatch.json")
        records = json.loads(journal.read_text())
        key = next(line.removeprefix("event: ") for line in result.splitlines() if line.startswith("event: "))
        del records[key]["applied"]
        journal.write_text(json.dumps(records))
        self.plan.write_bytes(previous)
        self.run_orch("item", "sample", first, "--note", "New local note")
        self.run_orch(*args)
        self.assertIn("demo/app#42", self.plan.read_text())
        self.assertIn("New local note", self.plan.read_text())

        journal.write_text(json.dumps(records))
        self.run_orch("item", "sample", first, "--ref", "demo/app#99")
        snapshot = self.lifecycle_input("recovery", {"repo": "sample", "threads": [
            {"id": "worker", "ref": first, "harness": "fixture", "run_id": "run-1", "state": "running",
             "role": "implementer", "verified": {"event_id": "published", "ref": "demo/app#42"}},
            {"id": "worker-ui", "ref": second, "harness": "fixture", "run_id": "run-1", "state": "done",
             "role": "implementer", "verified": {"state": "done"}}
        ]})
        out = self.run_orch("item", "lifecycle", "sample", "--snapshot", snapshot, want=1)
        self.assertIn("reconcile", out)
        self.assertIn("event: complete-", out)
        self.assertIn("demo/app#99", self.plan.read_text())
        self.assertEqual(json.loads(self.run_orch("item", "sample", second, "--json"))["data"]["state"], "done")

    def test_lifecycle_batch_receipt_uses_current_row_after_forge_lookup(self):
        self.plan.write_text("Repo: demo/app\n- Owner thread: owner\n" + HEADER)
        item = json.loads(self.run_orch("item", "sample", "API", "--new", "--ref", "#4", "--json"))["data"]["id"]
        env, calls = self.fake_forge({"demo/app": {4: {"pullState": "MERGED"}, 5: {"pullState": "MERGED"}}})
        args = ("item", "sync", "sample", "--receipt")
        out = self.run_orch(*args, env=env)
        self.assertTrue(calls.exists(), "explicit sync must read the forge under default preferences")
        self.assertEqual([json.loads(line) for line in calls.read_text().splitlines()], [["demo/app", [4]]])
        self.assertIn('"state":"pending"', out)
        self.assertIn('"observations":[["demo/app",4,"merged"]]', out)
        self.assertIn("1 lagging", out)
        args = (*args, "--apply")
        self.assets.write_text("preferences: {board: {forge_cache_ttl_seconds: 0}}\n")
        fake_gh = self.root / "bin" / "gh"
        script = fake_gh.read_text()
        fake_gh.write_text(script.replace("print(json.dumps", """plan = Path(os.environ['AO_TEST_PLAN'])
tmp = plan.with_suffix('.tmp')
tmp.write_text(plan.read_text().replace('#4 |', '#5 |'))
tmp.replace(plan)
print(json.dumps"""))
        out = self.run_orch(*args, env={**env, "AO_TEST_PLAN": str(self.plan)})
        self.assertIn("rerun item sync", out)
        self.assertNotIn("plan receipt:", out)
        self.assertIn("#5", self.plan.read_text())
        self.assertIn("pending", self.plan.read_text())
        fake_gh.write_text(script)
        out = self.run_orch(*args, env=env)
        receipt = json.loads(next(line.removeprefix("plan receipt: ") for line in out.splitlines()
                                  if line.startswith("plan receipt: ")))
        row = receipt["items"][0]
        self.assertEqual((row["id"], row["state"], row["ref"]), (item, "done", "#5"))
        self.assertEqual(receipt["observations"], [["demo/app", 5, "merged"]])

    def test_managed_tick_reports_stalled_pool_holder_with_ready_work_once(self):
        worker = json.loads(self.run_orch("item", "sample", "API", "--new", "--thread", "worker",
                                         "--state", "running", "--json"))["data"]["id"]
        queued = json.loads(self.run_orch("item", "sample", "UI", "--new", "--json"))["data"]["id"]
        result = self.run_orch("defer", "--ref", queued, "--plan", self.plan, "--complexity", "trivial",
                               "--risk", "low", "--available", "codex:gpt-6.2-sol", "--pool-busy", "codex=1",
                               "--pool-cap", "1")
        self.assertIn("at cap 1/1", result)
        snapshot = self.plans / "sample.threads.json"
        snapshot.write_text(json.dumps({"repo": "sample", "threads": [
            {"id": "worker", "ref": worker, "role": "implementer", "state": "running",
             "run_id": "worker-run", "progress_at": "2026-11-19T10:00:00Z"}
        ]}))
        first = self.run_orch("tick", "--managed", snapshot)
        self.assertIn("worker: no progress for 2100 min", first)
        self.assertIn("orch.py item ready", first)
        second = self.run_orch("tick", "--managed", snapshot, now="2026-11-20T21:30:00Z")
        self.assertEqual(second, "action: none\n")
        snapshot.write_text(snapshot.read_text().replace('"state": "running"', '"state": "idle"'))
        reopened = self.run_orch("tick", "--managed", snapshot, now="2026-11-20T22:00:00Z")
        self.assertIn("orch.py item ready", reopened)
        self.assertNotIn("no progress", reopened)

    def test_managed_tick_stops_after_closing_batch_with_orphan_dispatch(self):
        api = json.loads(self.run_orch("item", "sample", "API", "--new", "--thread", "worker",
                                      "--state", "running", "--json"))["data"]["id"]
        orphan = json.loads(self.run_orch("item", "sample", "UI", "--new", "--json"))["data"]["id"]
        self.run_orch("item", "sample", orphan, "--dispatch", "implementation")
        receipt = self.plan.with_name(self.plan.name + ".dispatch.json")
        pending = receipt.read_bytes()
        self.run_orch("item", "sample", orphan, "--state", "cancelled")
        self.run_orch("item", "sample", api, "--complete-event", "run", "--thread", "worker", "--state", "done")
        snapshot = self.plans / "sample.threads.json"
        snapshot.write_text(json.dumps({"repo": "sample", "threads": [
            {"id": "worker", "ref": api, "role": "implementer", "state": "done", "run_id": "run"}
        ]}))
        for restore in (False, True):
            if restore:
                # Model interruption after the close was written but before the orphan's retirement was saved.
                records = json.loads(receipt.read_text())
                records.update(json.loads(pending))
                receipt.write_text(json.dumps(records))
            self.assertEqual(self.run_orch("item", "ready", "sample"), "action: none\n")
            self.assertIn("stop supervision; all items closed", self.run_orch("tick", "--managed", snapshot))

    def test_completion_recovers_when_plan_write_preceded_ack(self):
        item = json.loads(self.run_orch("item", "sample", "API", "--new", "--thread", "worker", "--state", "running", "--json"))["data"]["id"]
        complete = ("item", "sample", item, "--complete-event", "run", "--thread", "worker", "--state", "done")
        self.run_orch(*complete)
        receipt = self.plan.with_name(self.plan.name + ".dispatch.json")
        records = json.loads(receipt.read_text())
        next(iter(records.values())).pop("applied")
        receipt.write_text(json.dumps(records))
        snapshot = self.plans / "sample.threads.json"
        snapshot.write_text(json.dumps({"repo": "sample", "threads": [
            {"id": "worker", "ref": item, "role": "implementer", "state": "done", "run_id": "run"}
        ]}))
        self.assertIn("route the listed completions", self.run_orch("tick", "--managed", snapshot))
        plan = self.plan.read_bytes()
        self.run_orch(*complete)
        self.assertEqual(self.plan.read_bytes(), plan)
        self.assertIn("stop supervision", self.run_orch("tick", "--managed", snapshot))

    def test_managed_defer_advances_independent_items_and_preserves_hold(self):
        api, ui = [json.loads(self.run_orch("item", "sample", title, "--new", "--json"))["data"]["id"]
                   for title in ("API", "UI")]
        dependent = json.loads(self.run_orch("item", "sample", "Later", "--new", "--after", api, "--json"))["data"]["id"]
        select_args = ("--ref", api, "--plan", self.plan)
        hold = self.run_orch("defer", *select_args, "--user-hold", "--needs", "T2", "--after", "2026-11-21T00:00:00Z")
        self.assertIn(f"hold {api} as the user asked", hold)
        self.assertIn(f"independent: {ui}", hold)
        self.assertNotIn(f"independent: {dependent}", hold)
        common = ("--complexity", "trivial", "--risk", "low", "--available", "codex:gpt-6.2-sol")
        capped = self.run_orch("defer", *select_args, *common, "--pool-busy", "codex=2")
        self.assertIn("at cap 2/2", capped)
        self.assertIn(f"independent: {ui}", capped)
        ready = self.run_orch("item", "ready", "sample", "--skip", api)
        self.assertIn(f"ready: {ui}", ready)
        self.assertNotIn(f"ready: {api}", ready)

    def test_managed_stage_preserves_reset_and_advances_without_usage_for_other_item(self):
        api, ui = [json.loads(self.run_orch("item", "sample", title, "--new", "--json"))["data"]["id"]
                   for title in ("API", "UI")]
        self.assets.write_text(
            "version: 1\nproviders:\n"
            "  - id: claudeAgent\n    status: exhausted\n    exhausted_until: 2026-11-22T06:50:00+00:00\n"
            "  - id: codex\n    status: ok\n"
        )
        stage = self.run_orch("select", "--plan", self.plan, "--ref", api, "--complexity", "hard", "--risk", "high",
                              "--available", "claudeAgent:claude-opus-5-5,codex:gpt-6.2-sol")
        self.assertIn("2026-11-22T06:52:00+00:00", stage)
        self.assertIn("stage: dispatch Phase 1", stage)
        self.assertIn(f"independent: {ui}", stage)
        independent = self.run_orch("select", "--plan", self.plan, "--ref", ui, "--complexity", "trivial",
                                   "--risk", "low", "--available", "codex:gpt-6.2-sol")
        self.assertIn("action: dispatch", independent)

    def test_orchestrator_launch_and_closure_use_same_ledger_ref(self):
        (self.root / "brief.md").write_text("Coordinate the batch.\n")
        spec = self.root / "phase.yaml"
        spec.write_text(
            "role: orchestrator\nbrief: brief.md\nrepo: .\n"
            "available: [codex:gpt-6.2-sol]\n"
            "rubric: {size: 0, uncertainty: 0, deps: 0, consequences: 0, verification: 0, coordination: 0}\n"
        )
        output = self.run_orch("launch", spec, "--no-probe")
        command = next(line for line in output.splitlines() if line.startswith("log: "))
        flags = shlex.split(command)[3:]
        supplied = [*flags, "--effective", "codex:gpt-6.2-sol@unknown"]
        if "--assets" in supplied:
            pos = supplied.index("--assets")
            del supplied[pos:pos + 2]
        ref = flags[flags.index("--ref") + 1]
        payload = json.loads((self.root / "phase.payload.json").read_text())
        self.assertIn(f"--role orchestrator --ref {ref}", payload["message"])
        self.assertIn("native notices in the same turn", payload["message"])
        select = ("log", *supplied)
        close = ("log", "--ref", ref, "--role", "orchestrator", "--outcome", "ok", "--handback", "--repo", self.root.name)
        self.run_orch(*select)
        self.run_orch(*close)
        self.assertIn("select already logged", self.run_orch(*select))
        self.assertIn("complete already logged", self.run_orch(*close))
        history = self.run_orch("history", "--role", "orchestrator", "--by", "model,effort")
        self.assertIn("unknown", history)
        ledger = [json.loads(line) for line in (self.root / "ledger.jsonl").read_text().splitlines()]
        target_effort = supplied[supplied.index("--effort") + 1]
        self.assertEqual([(r["event"], r["effort"], r["effective"], r["surface"]) for r in ledger],
                         [(ev, target_effort, "codex:gpt-6-2-sol@unknown", "conversation")
                          for ev in ("select", "complete")])
        self.assertTrue(ledger[-1]["handback"])
        self.assertIn("handback", self.run_orch("history", "--role", "orchestrator"))
        self.assertNotIn("without complete", self.run_orch("ledger-check", "--repo", self.root.name))

    def test_item_thread_associations_replace_and_clear(self):
        self.run_orch("item", "sample", "Analyze changes", "--state", "in progress")
        entry = self.board()["items"][0]
        self.assertEqual(entry["threads"], [])
        out = self.run_orch("item", "sample", entry["id"], "--thread", "worker-a", "--thread", "worker-b",
                            "--thread", "worker-a", "--json")
        self.assertEqual(json.loads(out)["data"]["threads"], ["worker-a", "worker-b"])
        self.run_orch("item", "sample", entry["id"], "--note", "Keep both assignments")
        self.assertEqual(self.board()["items"][0]["threads"], ["worker-a", "worker-b"])
        original = self.plan.read_bytes()
        out = self.run_orch("item", "sample", entry["id"], "--json", now="2026-11-21T21:00:00Z")
        self.assertEqual(json.loads(out)["data"]["threads"], ["worker-a", "worker-b"])
        self.assertEqual(self.plan.read_bytes(), original)
        self.run_orch("item", "sample", entry["id"], "--thread", "")
        self.assertEqual(self.board()["items"][0]["threads"], [])

    def test_delegated_thread_ids_and_replacement_keep_other_workers(self):
        worker = "thread:delegated-task:command%3Amcp%3Aabc%3Adelegate-task%3Areview-1"
        self.plan.write_text(HEADER + f"- Owner thread: {worker}\n", encoding="utf-8")
        result = self.run_orch("item", "sample", "Analyze changes", "--state", "in progress",
                               "--thread", worker, "--thread=-é", "--json")
        entry = json.loads(result)["data"]
        self.assertEqual(entry["threads"], [worker, "-é"])

        new = "worker@replacement"
        self.run_orch("item", "sample", entry["id"], "--replace-thread", worker, "--thread", new)
        self.run_orch("item", "sample", entry["id"], "--replace-thread", worker, "--thread", new)
        self.assertEqual(self.board()["items"][0]["threads"], [new, "-é"])
        self.run_orch("item", "sample", entry["id"], "--replace-thread", worker, "--thread", "different", want=1)
        self.assertEqual(self.board()["items"][0]["threads"], [new, "-é"])

    def test_thread_id_length_and_empty_replacements(self):
        self.run_orch("item", "sample", "Analyze changes", "--thread=worker-a", "--thread=worker-b")
        item = self.board()["items"][0]["id"]
        original = self.plan.read_bytes()
        for bad in ("", "x" * 201):
            with self.subTest(length=len(bad)):
                self.run_orch("item", "sample", item, "--replace-thread=worker-a", "--thread=" + bad, want=1)
                self.assertEqual(self.plan.read_bytes(), original)
        limit = "x" * 200
        self.run_orch("item", "sample", item, "--thread=" + limit)
        self.assertEqual(self.board()["items"][0]["threads"], [limit])
        self.assets.write_text("preferences: {board: {thread_id_max_chars: 250}}\n", encoding="utf-8")
        override = "x" * 250
        self.run_orch("item", "sample", item, "--thread=" + override)
        self.assertEqual(self.board()["items"][0]["threads"], [override])
        self.run_orch("item", "sample", item, "--thread=" + override + "x", want=1)
        (self.root / ".agents").mkdir()
        (self.root / ".agents/orchestration.md").write_text(
            '- Board: {"thread_id_max_chars": 260}\n', encoding="utf-8")
        self.run_orch("item", "sample", item, "--repo", self.root, "--thread=" + "x" * 260)

    def test_managed_completion_accepts_encoded_run(self):
        item = json.loads(self.run_orch("item", "sample", "API", "--new", "--thread", "worker", "--state", "running", "--json"))["data"]["id"]
        snapshot = self.plans / "sample.threads.json"
        run = "run:thread:mcp%3Alaunch%3Aabc:ordinal:1"
        snapshot.write_text(json.dumps({"repo": "sample", "threads": [
            {"id": "worker", "ref": item, "role": "implementer", "state": "done", "run_id": run}]}))
        self.assertIn(run, self.run_orch("tick", "--managed", snapshot))
        self.run_orch("item", "sample", item, "--complete-event", run, "--thread", "worker", "--state", "done")
        self.assertNotIn("completion:", self.run_orch("tick", "--managed", snapshot))
