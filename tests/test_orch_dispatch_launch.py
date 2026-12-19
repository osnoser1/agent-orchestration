import json
import os
import shlex
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests._isolation import isolate_module, run_cli
from tests._orch_test_support import CATALOG_PATH, _Args, _run, _write, orch

setUpModule = isolate_module


class TestLaunchSpec(unittest.TestCase):
    """`orch.py launch <spec>`: validation, effort option keys, harness model ids, headers, overrides, roles, non-dispatch."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.assets = os.path.join(self.tmp.name, "assets.yaml")
        _write(
            self.assets,
            "version: 1\nproviders:\n"
            "  - id: antigravity\n    policy: normal\n    status: ok\n"
            "  - id: claudeAgent\n    policy: normal\n    status: ok\n"
            "  - id: codex\n    policy: spend-first\n    status: ok\n",
        )
        self.brief = os.path.join(self.tmp.name, "brief.md")
        _write(self.brief, "GOAL: Ship the orchestrator launch spec.\n")

    def _launch(self, spec_text, name="task.launch.yaml", available=None, out=None, assets=None, full=False, no_probe=True):
        spec_path = os.path.join(self.tmp.name, name)
        _write(spec_path, spec_text)
        args = _Args(
            available=available,
            no_probe=no_probe,
            out=out,
            assets=assets or self.assets,
            catalog=CATALOG_PATH,
            now="2026-11-20T21:00:00Z",
            full=full,
        )
        args.spec = spec_path
        return _run(orch.launch_cmd, args)

    def test_child_launcher_preserves_grandchild_provider_switch_header(self):
        routing = orch._sibling_module("orch_coordinator_routing")
        spec = ("role: orchestrator\nbrief: brief.md\n"
                "rubric: {size: 2, uncertainty: 1, deps: 2, consequences: 1, verification: 1, coordination: 2}\n"
                "ladder: auto\navailable: [codex:gpt-6.2-sol, claudeAgent:claude-opus-5-5]\n")
        with mock.patch.object(routing, "coordinator", return_value="grandparent"):
            rc, out = self._launch(spec)
        self.assertEqual(rc, 0, out)
        with open(os.path.join(self.tmp.name, "task.payload.json"), encoding="utf-8") as fh:
            message = json.load(fh)["message"]
        switch = next(line for line in message.splitlines() if line.startswith("provider switch ("))
        self.assertIn("ask the user first", switch)
        self.assertLessEqual(len(switch), 200)

    def test_capacity_blocks_launch_and_reports_remaining_time(self):
        ledger = os.path.join(self.tmp.name, "ledger.jsonl")
        orch._append_ledger(ledger, {"event": "capacity", "ts": "2026-11-20T21:00:00+00:00", "provider": "codex",
                                     "model": "gpt-6-2-sol", "step": 0, "until": "2026-11-20T21:05:00+00:00"})
        spec = ("role: implementer\nbrief: brief.md\n"
                "rubric: {size: 0, uncertainty: 0, deps: 0, consequences: 0, verification: 0, coordination: 0}\n"
                "available: [codex:gpt-6-2-sol]\n")
        rc, output = self._launch(spec)
        self.assertNotEqual(rc, 0, output)
        self.assertIn("capacity backoff", output)
        self.assertIn("5m remaining", output)

    def test_assets_errors_remove_stale_payload_before_and_after_dispatch(self):
        spec = Path(self.tmp.name, "task.launch.yaml")
        _write(
            spec,
            "role: implementer\nbrief: brief.md\n"
            "rubric: {size: 0, uncertainty: 0, deps: 0, consequences: 0, verification: 0, coordination: 0}\n"
            "available: [codex:gpt-6-2-sol]\n",
        )
        payload = Path(self.tmp.name, "payload.json")
        argv = ["launch", str(spec), "--assets", self.assets, "--out", str(payload), "--no-probe"]
        for discovery in ([], ["--available", "codex:gpt-6-2-sol"]):
            for invalid in ("providers: true\n", "providers: [{id: codex, status: invalid}]\n"):
                with self.subTest(discovery=discovery, invalid=invalid):
                    _write(self.assets, invalid)
                    _write(payload, '{"modelSelection": {}, "clientRequestId": "previous"}')
                    result = run_cli(Path(orch.__file__).with_name("orch.py"), *argv, *discovery,
                                     cwd=self.tmp.name, capture_output=True, text=True)
                    self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                    self.assertIn("removed stale payload", result.stdout)
                    self.assertFalse(payload.exists())

    def _launch_with_stale_payload(self, *options, use_default_out=False, symlink=False):
        spec = Path(self.tmp.name, "task.launch.yaml")
        _write(
            spec,
            "role: implementer\nbrief: brief.md\n"
            "rubric: {size: 0, uncertainty: 0, deps: 0, consequences: 0, verification: 0, coordination: 0}\n"
            "available: [codex:gpt-6-2-sol]\n",
        )
        payload = spec.with_name("task.payload.json" if use_default_out else "custom.json")
        content = '{"modelSelection": {}, "clientRequestId": "previous"}'
        target = payload.with_name("target.json") if symlink else payload
        _write(target, content)
        if symlink:
            payload.symlink_to(target)
        argv = ["launch", str(spec), "--assets", self.assets, *options]
        if not use_default_out:
            argv.extend(["--out", str(payload)])
        result = run_cli(Path(orch.__file__).with_name("orch.py"), *argv,
                         cwd=self.tmp.name, capture_output=True, text=True)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        return payload, content, result.stdout

    def test_scalar_tier_floors_removes_stale_payload(self):
        _write(self.assets, "preferences: {tier_floors: 5}\nproviders: [{id: codex}]\n")
        payload, _, out = self._launch_with_stale_payload("--no-probe")
        self.assertIn(f"error: {self.assets}: preferences.tier_floors: expected a mapping\n", out)
        self.assertIn(f"action: fix preferences.tier_floors at the reported location in {self.assets} to map tier names to numbers and rerun\n", out)
        self.assertFalse(payload.exists())

    def test_unreadable_assets_remove_stale_payload(self):
        Path(self.assets).write_bytes(b"\xff")
        for discovery in ((), ("--available", "codex:gpt-6-2-sol")):
            with self.subTest(discovery=discovery):
                payload, _, out = self._launch_with_stale_payload("--no-probe", *discovery)
                self.assertIn("restore read access", out)
                self.assertIn("removed stale payload", out)
                self.assertFalse(payload.exists())

    def test_invalid_alias_removes_stale_payload(self):
        _write(self.assets, "providers: [{id: codex, aliases: [123]}]\n")
        for discovery in ((), ("--available", "codex:gpt-6-2-sol")):
            with self.subTest(discovery=discovery):
                payload, _, out = self._launch_with_stale_payload("--no-probe", *discovery)
                self.assertIn("fix provider aliases", out)
                self.assertIn("removed stale payload", out)
                self.assertFalse(payload.exists())

    def test_assets_error_removes_default_payload(self):
        _write(self.assets, "providers: false\n")
        payload, _, out = self._launch_with_stale_payload("--no-probe", use_default_out=True)
        self.assertIn("removed stale payload", out)
        self.assertFalse(payload.exists())

    def test_run_resume_keeps_payload_on_assets_error(self):
        resume = ("--harness", "codex", "--resume", "00000000-0000-4000-8000-000000000001", "--run-resume=Continue.")
        for options, error in (
            ((), "use the block-form providers list"),
            (("--no-probe",), "fix provider aliases"),
            (("--no-probe", "--available", "codex:gpt-6-2-sol"), "fix provider aliases"),
        ):
            with self.subTest(options=options):
                _write(self.assets, "providers: [{id: codex, aliases: [123]}]\n")
                payload, content, out = self._launch_with_stale_payload(*resume, *options)
                self.assertIn(error, out)
                self.assertEqual(payload.read_text(encoding="utf-8"), content)
                self.assertNotIn("removed stale payload", out)

    def test_assets_error_warns_and_keeps_symlinked_payload(self):
        _write(self.assets, "providers: false\n")
        payload, content, out = self._launch_with_stale_payload("--no-probe", symlink=True)
        self.assertIn(f"warning: stale payload at {payload} is a symlink", out)
        self.assertTrue(payload.is_symlink())
        self.assertEqual(payload.read_text(encoding="utf-8"), content)

    def test_scheduled_codex_resume_with_plan_preserves_session_and_handoff(self):
        plan = Path(self.tmp.name, "work plan.md")
        _write(plan, "# Work plan\n\n## Current state\n\nReady to resume.\n")
        spec = Path(self.tmp.name, "task.launch.yaml")
        _write(
            spec,
            'role: orchestrator\nbrief: brief.md\nplan: "work plan.md"\n'
            "rubric: {size: 0, uncertainty: 0, deps: 0, consequences: 0, verification: 0, coordination: 0}\n"
            "available: [codex:gpt-6.2-sol]\n",
        )
        session = "00000000-0000-4000-8000-000000000001"
        args = orch.build_parser().parse_args([
            "launch", str(spec), "--harness", "codex", "--resume", session, "--run-resume=Continue.",
            "--assets", self.assets, "--now", "2026-11-20T21:00:00Z", "--no-probe",
        ])
        with mock.patch.object(orch, "_run_scheduled_codex_resume", return_value=0) as run_resume:
            rc, out = _run(orch.launch_cmd, args)

        self.assertEqual(rc, 0, out)
        run_resume.assert_called_once()
        actual_session, payload = run_resume.call_args.args
        handoff = shlex.join(["orch.py", "item", "handoff", str(plan), "--check-plan", "--assets", self.assets])
        self.assertIn(f"resume: run {handoff} and follow its action", payload["message"].splitlines())
        self.assertEqual(actual_session, session)

    def test_implementer_launch_uses_family_preference_and_preserves_the_raw_model(self):
        with open(self.assets, encoding="utf-8") as fh:
            existing = fh.read()
        _write(self.assets, existing + "preferences: {implementer_family: anthropic}\n")
        payload = os.path.join(self.tmp.name, "payload.json")
        rc, out = self._launch(
            "role: implementer\nbrief: brief.md\n"
            "rubric: {size: 1, uncertainty: 1, deps: 1, consequences: 0, verification: 1, coordination: 0}\n"
            "available: [codex:gpt-6.2-sol, claudeAgent:vendor/claude-opus-5-5]\n",
            out=payload,
        )
        self.assertEqual(rc, 0, out)
        with open(payload, encoding="utf-8") as fh:
            pick = json.load(fh)["modelSelection"]
        self.assertEqual((pick["instanceId"], pick["model"]), ("claudeAgent", "vendor/claude-opus-5-5"))

    def test_select_launch_and_rebalance_agree_on_provider_precedence(self):
        model = "claude-sonnet-5-5"
        available = f"reserve:{model},first:{model}"
        snapshot = Path(self.tmp.name, "threads.json")
        payload = Path(self.tmp.name, "payload.json")
        common = ("--assets", self.assets, "--available", available, "--now", "2026-11-20T21:00:00Z")
        script = Path(orch.__file__).with_name("orch.py")
        for winner, current in (("first", "reserve"), ("reserve", "first")):
            with self.subTest(winner=winner):
                _write(self.assets, "providers:\n"
                       f"  - id: {winner}\n    policy: spend-first\n    effort_key: effort\n"
                       f"  - id: {current}\n    policy: preserve\n    effort_key: effort\n")
                snapshot.write_text(json.dumps({"repo": "example", "threads": [
                    {"id": "worker-1", "ref": "work", "role": "implementer", "state": "running",
                     "current": f"{current}:{model}@high"},
                ]}), encoding="utf-8")
                select = run_cli(script, "select", "--complexity", "standard", "--risk", "low", *common,
                                 cwd=self.tmp.name, capture_output=True, text=True)
                self.assertEqual(select.returncode, 0, select.stdout + select.stderr)
                self.assertIn(f"action: dispatch {winner}/{model} @", select.stdout)

                rc, out = self._launch(
                    "role: implementer\nbrief: brief.md\n"
                    "rubric: {size: 1, uncertainty: 1, deps: 0, consequences: 0, verification: 0, coordination: 0}\n",
                    available=available, out=str(payload),
                )
                self.assertEqual(rc, 0, out)
                launch = json.loads(payload.read_text(encoding="utf-8"))["modelSelection"]
                self.assertEqual((launch["instanceId"], launch["model"]), (winner, model))

                rebalance = run_cli(script, "rebalance", snapshot, *common, cwd=self.tmp.name, capture_output=True, text=True)
                self.assertEqual(rebalance.returncode, 0, rebalance.stdout + rebalance.stderr)
                self.assertIn(f"suggest: worker-1 -> {winner}:{model}@high", rebalance.stdout)

    def test_validation_collects_multiple_errors_in_one_run(self):
        bad_spec = (
            "version: 1\n"
            "unknown_top: 123\n"
            "role: reviewer\n"
            "brief: missing-brief.md\n"
            "rubric: {size: 2, uncertainty: 5}\n"
            "ladder: [not-a-pme]\n"
            "available: [codex:gpt-6.2-sol]\n"
            "workspace: {strategy: worktree, children: invalid_child}\n"
            "caps: {max_escalations: 4, max_children_per_pool: -1, budget: {codex: -2}}\n"
        )
        rc, out = self._launch(bad_spec, name="broken.launch.yaml")
        self.assertEqual(rc, 1, out)
        lines = out.strip().splitlines()
        for expected in (
            "unknown_top",
            "brief",
            "rubric",
            "ladder",
            "implementer",
            "workspace.base",
            "workspace.children",
            "caps.max_escalations",
            "caps.max_children_per_pool",
            "caps.budget",
        ):
            self.assertIn(expected, out)
        self.assertIn("error: 10 problem(s); action: fix ", lines[-1])
        self.assertTrue(lines[-1].endswith("action: fix " + os.path.join(self.tmp.name, "broken.launch.yaml") + " and rerun launch"), lines[-1])
        self.assertFalse(os.path.exists(os.path.join(self.tmp.name, "broken.payload.json")))

        # Empty brief file and bad role also flagged
        empty_brief = os.path.join(self.tmp.name, "empty.md")
        _write(empty_brief, "   \n")
        rc2, out2 = self._launch(
            "version: 1\nrole: boss\nbrief: empty.md\n"
            "rubric: {size: 1, uncertainty: 1, deps: 1, consequences: 1, verification: 1, coordination: 1}\n"
            "available: [codex:gpt-6.2-sol]\nworkspace: {strategy: existing_worktree}\n",
            name="bad2.launch.yaml",
        )
        self.assertEqual(rc2, 1, out2)
        self.assertIn("role", out2)
        self.assertIn("empty.md", out2)
        self.assertIn("worktree_path", out2)

    def test_orchestrator_payload_codex_service_tier_harness_id_and_header(self):
        assets_dir = Path(self.tmp.name, "nested worktree " * 8 + "config")
        assets_dir.mkdir()
        self.assets = str(Path(self.assets).rename(assets_dir / "assets.yaml"))
        spec = (
            "version: 1\n"
            "role: orchestrator\n"
            'title: "agent-orchestration: orchestrator role PRs"\n'
            "repo: swarm-ax/agent-orchestration\n"
            "brief: brief.md\n"
            "rubric: {size: 2, uncertainty: 1, deps: 2, consequences: 1, verification: 1, coordination: 2}\n"
            "ladder: auto\n"
            "available: [codex:gpt-6.2-sol, claudeAgent:claude-opus-5-5]\n"
            "workspace: {strategy: worktree, base: origin/main, children: shared}\n"
            "caps: {max_escalations: 2, max_children_per_pool: 2, budget: {antigravity: 10, claudeAgent: 4}}\n"
        )
        rc, out = self._launch(spec, name="orch.launch.yaml")
        self.assertEqual(rc, 0, out)
        payload_path = os.path.join(self.tmp.name, "orch.payload.json")
        self.assertTrue(os.path.isfile(payload_path))
        self.assertIn("role: orchestrator · hard/medium · tier T3 (coordination 2)", out)
        self.assertIn("requested: codex:gpt-6.2-sol@medium", out)
        self.assertIn("ladder: codex/gpt-6.2-sol @ medium -> codex/gpt-6.2-sol @ high ; provider switch: claudeAgent/claude-opus-5-5 @ high", out)
        self.assertIn(f"payload: {payload_path}", out)
        self.assertRegex(out, r"log: orch\.py log .*--role orchestrator .*--ref orch-[a-f0-9]{24}")
        self.assertIn("--requested codex:gpt-6.2-sol@medium", out)
        action = out.strip().splitlines()[-1]
        location = payload_path if payload_path in action else "the payload: path above"
        self.assertLessEqual(len(action), 350, action)
        self.assertEqual(
            action,
            f"action: call t3_thread_launch with the JSON in {location}; "
            "then run dispatch-check with the launch observation and requested selection",
        )

        # Parse and run the emitted selection log command.
        log_line = next(l for l in out.splitlines() if l.startswith("log: orch.py log "))
        filled = log_line[len("log: orch.py "):]
        ledger_path = os.path.join(self.tmp.name, "parsed-ledger.jsonl")
        parsed_log_args = orch.build_parser().parse_args(filled.split() + ["--ledger", ledger_path, "--assets", self.assets, "--now", "2026-11-20T21:00:00Z"])
        rc_l, out_l = _run(orch.log_cmd, parsed_log_args)
        self.assertEqual(rc_l, 0, out_l)
        with open(ledger_path, encoding="utf-8") as fh:
            logged_row = json.loads(fh.read().strip())
        self.assertEqual(logged_row["repo"], "agent-orchestration")
        self.assertEqual(logged_row["role"], "orchestrator")
        self.assertEqual(logged_row["surface"], "conversation")
        self.assertEqual(logged_row["requested"], "codex:gpt-6-2-sol@medium")
        self.assertNotIn("effective", logged_row)

        with open(payload_path, encoding="utf-8") as fh:
            payload = json.load(fh)
        self.assertIn("--ref " + logged_row["ref"], payload["message"])
        self.assertEqual(payload["title"], "agent-orchestration: orchestrator role PRs")
        self.assertEqual(
            payload["modelSelection"],
            {
                "instanceId": "codex",
                "model": "gpt-6.2-sol",
                "options": [
                    {"id": "reasoningEffort", "value": "medium"},
                    {"id": "serviceTier", "value": "default"},
                ],
            },
        )
        self.assertEqual(
            payload["workspaceStrategy"],
            {"type": "worktree", "baseRef": "origin/main", "startFromOrigin": True},
        )
        self.assertEqual(
            payload["clientRequestId"],
            "launch-agent-orchestration-orchestrator-role-prs-codex-gpt-6.2-sol-medium-202611202100",
        )
        msg = payload["message"]
        header, sep, body = msg.partition("\n\n")
        self.assertEqual(sep, "\n\n")
        self.assertEqual(body, "GOAL: Ship the orchestrator launch spec.\n")
        hlines = header.splitlines()
        assets_arg = shlex.quote(self.assets)
        for line in hlines:
            self.assertLessEqual(len(line.replace(f"--assets {assets_arg}", "--assets <path>")), 200, line)
        self.assertEqual(
            hlines,
            [
                "ORCHESTRATOR — repeat this block, updated, at every phase boundary",
                "supervision: run orch.py board --mine <your-thread-id> at each phase boundary and follow its action",
                "model: codex/gpt-6.2-sol @ medium (rung 1 of 2)",
                "ladder: codex/gpt-6.2-sol @ medium -> codex/gpt-6.2-sol @ high",
                "provider switch (phase boundary, ask the user first): claudeAgent/claude-opus-5-5 @ high",
                "escalate on (orch.py escalate): outcome rework | 3+ findings exposing a gap in your brief or plan (references/escalation.md) "
                "(workers: 3+) | a child's STATUS: ESCALATE",
                "escalation cap: at most 2 escalations; never step down mid-phase",
                "caps: children per pool 2; budget antigravity 10, claudeAgent 4",
                "workspace: worktree from origin/main; children shared",
                "SERVICE_TIER: default; native subagents inherit this tier",
                "rubric: size=2,uncertainty=1,deps=2,consequences=1,verification=1,coordination=2 (hard/medium)",
                "verify: use dispatch-check after dispatch (references/harnesses.md#verify-dispatch)",
                "OWNER_LANGUAGE: the owner's message language",
                f"phase close or handback: run orch.py log --role orchestrator --ref {logged_row['ref']} "
                f"--repo agent-orchestration --assets {assets_arg} --outcome <outcome> [--handback]",
                "completion: handle native notices in the same turn; route non-notifying workers through the snapshot tick",
            ],
        )

    def test_implementer_and_reviewer_option_keys_and_headers(self):
        # Implementer on antigravity -> thought_level, no ladder/switch/escalate lines
        impl_spec = (
            "version: 1\n"
            "role: implementer\n"
            'title: "impl worker"\n'
            "brief: brief.md\n"
            "rubric: {size: 1, uncertainty: 1, deps: 1, consequences: 0, verification: 0, coordination: 0}\n"
            "available: [antigravity:gemini-4-neon]\n"
            "workspace: {strategy: root}\n"
        )
        out_impl = os.path.join(self.tmp.name, "custom-impl.json")
        rc, out = self._launch(impl_spec, name="impl.launch.yaml", out=out_impl)
        self.assertEqual(rc, 0, out)
        with open(out_impl, encoding="utf-8") as fh:
            p_impl = json.load(fh)
        self.assertEqual(
            p_impl["modelSelection"],
            {"instanceId": "antigravity", "model": "gemini-4-neon", "options": [{"id": "thought_level", "value": "low"}]},
        )
        self.assertEqual(p_impl["workspaceStrategy"], {"type": "root"})
        h_impl = p_impl["message"].partition("\n\n")[0].splitlines()
        self.assertEqual(h_impl[0], "IMPLEMENTER — repeat this block, updated, at every phase boundary")
        self.assertEqual(h_impl[1], "model: antigravity/gemini-4-neon @ low")
        for forbidden in ("ladder:", "provider switch", "escalate on:", "caps:"):
            self.assertFalse(any(l.startswith(forbidden) for l in h_impl), h_impl)

        # Reviewer on claudeAgent_secondary_01 -> effort, existing_worktree
        rev_spec = (
            "version: 1\n"
            "role: reviewer\n"
            'title: "cross-family review"\n'
            "brief: brief.md\n"
            "rubric: {size: 2, uncertainty: 1, deps: 1, consequences: 1, verification: 1, coordination: 1}\n"
            "implementer: antigravity:gemini-4-neon\n"
            "available: [antigravity:gemini-4-neon, claudeAgent_secondary_01:claude-opus-5-5]\n"
            "workspace: {strategy: existing_worktree, worktree_path: /tmp/wt}\n"
        )
        rc_r, out_r = self._launch(rev_spec, name="rev.launch.yaml")
        self.assertEqual(rc_r, 0, out_r)
        with open(os.path.join(self.tmp.name, "rev.payload.json"), encoding="utf-8") as fh:
            p_rev = json.load(fh)
        self.assertEqual(
            p_rev["modelSelection"],
            {"instanceId": "claudeAgent_secondary_01", "model": "claude-opus-5-5", "options": [{"id": "effort", "value": "high"}, {"id": "fastMode", "value": False}]},
        )
        self.assertEqual(p_rev["workspaceStrategy"], {"type": "existing_worktree", "worktreePath": "/tmp/wt"})
        h_rev = p_rev["message"].partition("\n\n")[0].splitlines()
        self.assertEqual(h_rev[0], "REVIEWER — repeat this block, updated, at every phase boundary")

        # Unknown provider without effort_key fails with clear error; setting effort_key in assets succeeds
        unk_spec = (
            "version: 1\nrole: implementer\ntitle: unk\nbrief: brief.md\n"
            "rubric: {size: 1, uncertainty: 0, deps: 0, consequences: 0, verification: 0, coordination: 0}\n"
            "available: [customProv:gemini-4-neon]\nworkspace: {strategy: root}\n"
        )
        rc_u, out_u = self._launch(unk_spec, name="unk.launch.yaml")
        self.assertEqual(rc_u, 1, out_u)
        self.assertIn("no effort option key for customProv: set effort_key on it in assets.yaml", out_u)

        ap_custom = os.path.join(self.tmp.name, "custom-assets.yaml")
        _write(ap_custom, "version: 1\nproviders:\n  - id: customProv\n    effort_key: custom_effort\n    status: ok\n")
        rc_u2, out_u2 = self._launch(unk_spec, name="unk.launch.yaml", assets=ap_custom)
        self.assertEqual(rc_u2, 0, out_u2)
        with open(os.path.join(self.tmp.name, "unk.payload.json"), encoding="utf-8") as fh:
            self.assertEqual(json.load(fh)["modelSelection"]["options"], [{"id": "custom_effort", "value": "low"}])

    def test_spec_ladder_and_max_escalations_override_preferences(self):
        ap = os.path.join(self.tmp.name, "prefs-orch.yaml")
        _write(
            ap,
            "version: 1\npreferences:\n  orchestrator:\n"
            "    max_escalations: 2\n"
            "    ladder: [antigravity:gemini-4-argon@high, antigravity:gemini-4-neon@medium, antigravity:gemini-4-neon@high]\n"
            "providers:\n  - id: antigravity\n    status: ok\n  - id: codex\n    status: ok\n",
        )
        spec = (
            "version: 1\nrole: orchestrator\ntitle: override\nbrief: brief.md\n"
            "rubric: {size: 2, uncertainty: 1, deps: 1, consequences: 1, verification: 1, coordination: 2}\n"
            "ladder: [codex:gpt-6.2-sol@medium, codex:gpt-6.2-sol@high, antigravity:gemini-4-neon@high]\n"
            "caps: {max_escalations: 0}\n"
            "workspace: {strategy: worktree, base: main}\n"
        )
        # CLI --available overrides spec available; max_escalations=0 caps same-provider ladder to 1 rung; base=main has startFromOrigin=False
        rc, out = self._launch(
            spec,
            name="ovr.launch.yaml",
            available="codex:gpt-6.2-sol,antigravity:gemini-4-neon",
            assets=ap,
        )
        self.assertEqual(rc, 0, out)
        self.assertIn("requested: codex:gpt-6.2-sol@medium", out)
        self.assertIn("ladder: codex/gpt-6.2-sol @ medium ; provider switch: antigravity/gemini-4-neon @ high", out)
        with open(os.path.join(self.tmp.name, "ovr.payload.json"), encoding="utf-8") as fh:
            payload = json.load(fh)
        self.assertEqual(payload["workspaceStrategy"], {"type": "worktree", "baseRef": "main", "startFromOrigin": False})
        self.assertIn("model: codex/gpt-6.2-sol @ medium (rung 1 of 1)", payload["message"])
        self.assertIn("at most 0 escalations", payload["message"])

    def test_non_dispatch_outcome_exits_3_and_writes_no_payload(self):
        ap_ex = os.path.join(self.tmp.name, "ex-assets.yaml")
        _write(
            ap_ex,
            "version: 1\nproviders:\n"
            "  - id: codex\n    status: exhausted\n    exhausted_until: 2026-11-25T00:00:00+00:00\n",
        )
        spec = (
            "version: 1\nrole: orchestrator\ntitle: blocked\nbrief: brief.md\n"
            "rubric: {size: 2, uncertainty: 1, deps: 2, consequences: 1, verification: 1, coordination: 2}\n"
            "available: [codex:gpt-6.2-sol]\nworkspace: {strategy: root}\n"
        )
        rc, out = self._launch(spec, name="blocked.launch.yaml", assets=ap_ex)
        self.assertEqual(rc, 3, out)
        self.assertIn("action: run select --role orchestrator --coordination 2 --available codex:gpt-6.2-sol and follow its action line; launch only resolves a dispatchable model", out)
        self.assertFalse(os.path.exists(os.path.join(self.tmp.name, "blocked.payload.json")))

        # Implementer that would stage (tier-meeting exhausted, below-tier available) also exits 3 and writes no payload
        impl_stage = (
            "version: 1\nrole: implementer\ntitle: stage-blocked\nbrief: brief.md\n"
            "rubric: {size: 2, uncertainty: 2, deps: 2, consequences: 2, verification: 1, coordination: 0}\n"
            "available: [codex:gpt-6.2-sol, antigravity:gemini-4-argon]\nworkspace: {strategy: root}\n"
        )
        rc2, out2 = self._launch(impl_stage, name="stage.launch.yaml", assets=ap_ex)
        self.assertEqual(rc2, 3, out2)
        self.assertIn("launch only resolves a dispatchable model", out2)
        self.assertFalse(os.path.exists(os.path.join(self.tmp.name, "stage.payload.json")))

    def test_same_family_reviewer_notes_header_and_action(self):
        rev_deg = (
            "version: 1\nrole: reviewer\ntitle: same-family review\nrepo: swarm-ax/agent-orchestration\nbrief: brief.md\n"
            "rubric: {size: 1, uncertainty: 1, deps: 1, consequences: 0, verification: 0, coordination: 0}\n"
            "implementer: codex:gpt-6.1-terra\n"
            "available: [codex:gpt-6.2-sol]\nworkspace: {strategy: root}\n"
        )
        rc, out = self._launch(rev_deg, name="deg-rev.launch.yaml")
        self.assertEqual(rc, 0, out)
        self.assertIn("[note] same-family review: no different-family candidate meets T2; using a different model with fresh context.", out)
        self.assertTrue(out.strip().splitlines()[-1].endswith("; use a fresh review context"), out)
        self.assertNotIn("degrad", out.lower())
        with open(os.path.join(self.tmp.name, "deg-rev.payload.json"), encoding="utf-8") as fh:
            p_deg = json.load(fh)
        h_deg = p_deg["message"].partition("\n\n")[0].splitlines()
        self.assertIn("reviewer: same-family (different model, fresh context)", h_deg)

    def test_no_assets_probe_skip_probe_failure_note_unwritable_out_stale_cleanup_and_ignored_keys(self):
        spec = (
            "version: 1\nrole: implementer\ntitle: worker\nbrief: brief.md\n"
            "rubric: {size: 1, uncertainty: 0, deps: 0, consequences: 0, verification: 0, coordination: 0}\n"
            "ladder: auto\ncaps: {max_escalations: 1}\n"
            "available: [claudeAgent:claude-sonnet-5-5]\nworkspace: {strategy: root}\n"
        )
        # 1. Missing assets file without --no-probe -> skips probe with note, plus notes ignored ladder/max_escalations for implementer
        missing_assets = os.path.join(self.tmp.name, "no-such-assets.yaml")
        rc1, out1 = self._launch(spec, name="w1.launch.yaml", assets=missing_assets, no_probe=False)
        self.assertEqual(rc1, 0, out1)
        self.assertIn("note: no assets file: probe skipped (run orch.py probe --init)", out1)
        self.assertIn("note: ignored for role implementer: caps.max_escalations", out1)  # `ladder: auto` is the default
        self.assertFalse(os.path.exists(missing_assets))

        # 2. Existing assets file whose providers have no probe settings, run WITHOUT --no-probe -> succeeds
        no_probe_cfg_assets = os.path.join(self.tmp.name, "no-probe-cfg.yaml")
        _write(no_probe_cfg_assets, "version: 1\nproviders:\n  - id: claudeAgent\n    status: ok\n")
        rc2, out2 = self._launch(spec, name="w2.launch.yaml", assets=no_probe_cfg_assets, no_probe=False)
        self.assertEqual(rc2, 0, out2)
        self.assertNotIn("probe failed", out2)

        # 3. Probe raises or exits non-zero -> prints note: probe failed (...); resolving on the last known quota
        with mock.patch("orch._probe", side_effect=RuntimeError("boom")):
            rc3, out3 = self._launch(spec, name="w3.launch.yaml", assets=no_probe_cfg_assets, no_probe=False)
        self.assertEqual(rc3, 0, out3)
        self.assertIn("note: probe failed (boom); resolving on the last known quota", out3)

        # 4. --out pointing to a directory -> clean error, exit 1, no traceback
        rc4, out4 = self._launch(spec, name="w4.launch.yaml", out=self.tmp.name)
        self.assertEqual(rc4, 1, out4)
        self.assertIn(f"error: cannot write payload to {self.tmp.name}:", out4)
        self.assertTrue(out4.strip().splitlines()[-1].startswith("error: 1 problem(s); action:"), out4)

        # 4b. A mistyped --out that names the spec itself is never deleted (only launch payload JSON is)
        spec_path = os.path.join(self.tmp.name, "w1.launch.yaml")
        ex_assets0 = os.path.join(self.tmp.name, "ex-only0.yaml")
        _write(ex_assets0, "version: 1\nproviders:\n  - id: claudeAgent\n    status: exhausted\n    exhausted_until: 2026-11-25T00:00:00+00:00\n")
        rc4b, out4b = self._launch(spec, name="w1.launch.yaml", assets=ex_assets0, out=spec_path)
        self.assertEqual(rc4b, 3, out4b)
        self.assertTrue(os.path.isfile(spec_path))
        self.assertNotIn("removed stale payload", out4b)

        # 5. Stale payload at --out is deleted on exit 3 (and on validation error) with a note line
        stale_payload = os.path.join(self.tmp.name, "w1.payload.json")
        self.assertTrue(os.path.isfile(stale_payload))
        ex_assets = os.path.join(self.tmp.name, "ex-only.yaml")
        _write(ex_assets, "version: 1\nproviders:\n  - id: claudeAgent\n    status: exhausted\n    exhausted_until: 2026-11-25T00:00:00+00:00\n")
        rc5, out5 = self._launch(spec, name="w1.launch.yaml", assets=ex_assets)
        self.assertEqual(rc5, 3, out5)
        self.assertFalse(os.path.exists(stale_payload))
        self.assertIn(f"note: removed stale payload {stale_payload}", out5)

        # 6. check rejects bad provider effort_key
        bad_ek = os.path.join(self.tmp.name, "bad-ek.yaml")
        _write(bad_ek, "version: 1\nproviders:\n  - id: customProv\n    effort_key: 123\n")
        rc6, out6 = _run(orch.check, _Args(assets=bad_ek, catalog=CATALOG_PATH, now="2026-11-20T21:00:00Z", lockfile=""))
        self.assertEqual(rc6, 1, out6)
        self.assertIn("effort_key", out6)

    def test_launch_header_names_escalate_and_its_configured_thresholds(self):
        cand = {"provider": "codex", "pair": "codex:gpt-6-2-sol", "model": {"id": "gpt-6-2-sol"},
                "effort": "medium", "service_tier": "default"}
        ws = {"present": False}
        line = next(l for l in orch._build_launch_header(
            role="orchestrator", cand=cand, same_rungs=[cand], switch_rung=None, max_esc=2, caps={}, ws=ws,
            rubric_str="r", complexity="hard", risk="low", thresholds=(5, 4),
        )
                    if l.startswith("escalate on"))
        self.assertIn("| 4+ findings exposing a gap in your brief or plan (references/escalation.md) (workers: 5+) |", line)
        self.assertIn("escalation cap: at most 2 escalations; never step down mid-phase",
                      orch._build_launch_header(
                          role="orchestrator", cand=cand, same_rungs=[cand], switch_rung=None, max_esc=2, caps={},
                          ws=ws, rubric_str="r", complexity="hard", risk="low",
                      ))
