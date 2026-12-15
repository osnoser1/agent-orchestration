"""Regression coverage for implementer handback triage and recording."""

import json
import shlex

from tests._isolation import isolate_module, run_cli
from tests.test_retro_stack import NOW, ORCH, RetroWorkspace

setUpModule = isolate_module


class HandbackTests(RetroWorkspace):
    rung = "pool-a:claude-sonnet-5-5@medium"
    candidates = "pool-a:claude-sonnet-5-5,pool-b:claude-sonnet-5-5"

    def setUp(self):
        super().setUp()
        self.report = self.root / "child report.txt"
        self.assets.write_text("providers: [{id: pool-a}, {id: pool-b}]\n", encoding="utf-8")

    def select(self, run=None, ref="task", *, provider="pool-a", effort="medium", effective=None):
        args = ("--run-id", run) if run else ()
        if effective:
            args += ("--effective", effective)
        rc, out = self.orch("log", "--event", "select", "--ref", ref, "--complexity", "standard",
                            "--risk", "low", "--provider", provider, "--model", "claude-sonnet-5-5",
                            "--effort", effort, *args)
        self.assertEqual(rc, 0, out)

    def handback(self, report, *flags, now=NOW, ref="task"):
        self.report.write_text(report, encoding="utf-8")
        rc, out = self.orch("handback", "--ref", ref, "--report", self.report,
                            "--candidates", self.candidates, *flags, now=now)
        self.assertEqual(rc, 0, out)
        return out, self.action(out)

    def action(self, out):
        lines = out.splitlines()
        self.assertEqual([line for line in lines if line.startswith("action: ")], lines[-1:], out)
        self.assertTrue(lines[-1].startswith("action: "), out)
        return lines[-1].removeprefix("action: ")

    def test_classification_uses_leading_status_and_delivery_evidence(self):
        cases = (
            ("STATUS: DONE\nStill looking", True, "incomplete"),
            ("STATUS: ESCALATE\nAssessment", True, "unknown"),
            ("Partial changes", False, "unknown"),
            ("Partial changes\nSTATUS: DONE", True, "incomplete"),
            ("PR https://forge.example/team/repo/pull/17", True, "delivery detected"),
            ("PR https://forge.example/team/repo/-/merge_requests/17", True, "delivery detected"),
            ("HEAD deadbeef1", True, "delivery detected"),
            ("HEAD: deadbeef1", True, "delivery detected"),
            ("head " + "a" * 40, True, "delivery detected"),
            ("PR https://forge.example/team/repo/pull/17, head deadbeef1", True, "delivery detected"),
            ("Commit SHA: abc1234", True, "incomplete"),
            ("Changes are in abc1234", True, "incomplete"),
            ("Pushed 1258037 bytes", True, "incomplete"),
            ("File: worktrees/t3-8025e1cf-5f1be4013ca16ebc/README.md", True, "incomplete"),
            ("UUID: b0a020d9-e88c-4f6e-b1c7-f2df85301cca", True, "incomplete"),
            ("head b0a020d9-e88c-4f6e-b1c7-f2df85301cca", True, "incomplete"),
            ("head -deadbeef1", True, "incomplete"),
            ("head xdeadbeef1", True, "incomplete"),
            ("head abc123", True, "incomplete"),
            ("head " + "a" * 41, True, "incomplete"),
            ("PR https://forge.example/foreign/repo/pull/17", True, "incomplete"),
            ("PR https://forge.example/foreign/repo/pull/17, head deadbeef1", True, "incomplete"),
        )
        for report, expect_pr, expected in cases:
            with self.subTest(report=report, expect_pr=expect_pr):
                out, _ = self.handback(report, "--repo", "forge.example/team/repo", *(("--expect-pr",) if expect_pr else ()))
                self.assertIn(f"handback: {expected} |", out)
        self.assertFalse(self.ledger.exists())

    def test_raw_json_stdin_reports_distinct_evidence_without_verifying_it(self):
        first = "https://forge.example/team/repo/pull/17"
        second = "https://forge.example/team/repo/pull/18"
        final = f"PR {second}, head ABC1234, checks and reviews pending"
        payload = {"pull_requests": [first, second], "output": [{"text": final}], "head": "abc1234"}
        result = run_cli(ORCH, "handback", "--ref", "task", "--report", "-",
                         "--assets", str(self.assets), cwd=self.root, input=json.dumps(payload),
                         capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(len(result.stdout.splitlines()), 2)
        self.assertIn("declared status: missing", result.stdout)
        self.assertIn(f'pull requests: ["{first}", "{second}"]', result.stdout)
        self.assertIn('head SHAs: ["abc1234"]', result.stdout)
        self.assertIn(f'final PR line: "{final}"', result.stdout)
        self.assertIn("delivery verified: no", result.stdout)
        self.assertEqual(self.action(result.stdout), "verify delivery for task using the 2 detected pull requests")

    def test_text_delivery_routes_to_verification_without_a_status(self):
        url = "https://forge.example/team/repo/pull/17"
        _, action = self.handback(f"PR {url}\nPR {url}, head abc1234", "--repo",
                                  "forge.example/team/repo", "--expect-pr")
        self.assertEqual(action, "verify delivery for task using the 1 detected pull request")
        _, action = self.handback("Head abc1234")
        self.assertEqual(action, "verify delivery for task using the detected head evidence")

    def test_done_needs_evidence_and_keeps_review_action_when_detected(self):
        out, action = self.handback("STATUS: DONE", "--expect-pr")
        self.assertIn("declared status: done", out)
        self.assertEqual(action, "ask the child for its delivery for task")
        out, action = self.handback(json.dumps({
            "run_id": "b0a020d9-e88c-4f6e-b1c7-f2df85301cca", "result": "STATUS: DONE",
        }), "--expect-pr")
        self.assertIn("head SHAs: []", out)
        self.assertEqual(action, "ask the child for its delivery for task")
        out, action = self.handback(json.dumps({"result": "STATUS: DONE\nhead abc1234"}), "--expect-pr")
        self.assertIn("handback: done", out)
        self.assertIn("delivery verified: no", out)
        self.assertEqual(action, "review the delivery evidence for task")

    def test_done_without_expected_pr_keeps_research_complete(self):
        out, action = self.handback("STATUS: DONE\nResearch findings")
        self.assertIn("handback: done | declared status: done", out)
        self.assertEqual(action, "review the result for task")

    def test_delivery_uses_item_repo_even_without_expected_pr_or_with_status(self):
        self.git("init", "-q")
        self.git("remote", "add", "origin", "https://forge.example/team/repo.git")
        checkout_pr = "https://forge.example/team/repo/pull/5"
        foreign = "https://forge.example/other/thing/pull/5"
        for flags, ref, context_pr in (
            ((), "task", foreign),
            (("--repo", "forge.example/other/thing"), "task", checkout_pr),
            ((), "forge.example/other/thing#7", checkout_pr),
            ((), foreign, checkout_pr),
        ):
            with self.subTest(flags=flags, ref=ref):
                out, _ = self.handback(f"See {context_pr} for context", *flags, ref=ref)
                self.assertIn("handback: unknown", out)
                self.assertIn("pull requests: []", out)
        out, action = self.handback(f"STATUS: DONE\nPR {foreign}, head deadbeef1", "--expect-pr", ref="task")
        self.assertIn("pull requests: [] | head SHAs: []", out)
        self.assertEqual(action, "ask the child for its delivery for task")

    def test_invalid_checkout_names_the_value_and_ends_with_one_action(self):
        self.report.write_text("STATUS: DONE", encoding="utf-8")
        missing = self.root / "missing"
        rc, out = self.orch("handback", "--ref", "task", "--report", self.report, "--repo-dir", missing)
        self.assertEqual(rc, 1, out)
        self.assertIn(f"invalid --repo-dir {str(missing)!r}", out)
        self.action(out)

        invalid_ref = "task\naction: injected"
        rc, out = self.orch("handback", "--ref", invalid_ref, "--report", self.report)
        self.assertEqual(rc, 1, out)
        self.assertIn(repr(invalid_ref), out)
        self.action(out)

    def test_repeated_url_prefixes_in_a_long_report_finish_quickly(self):
        # The old search scanned the remaining line at each of these 25,000 prefixes.
        self.report.write_text("http://a/" * 25_000, encoding="utf-8")
        result = run_cli(ORCH, "handback", "--ref", "task", "--report", str(self.report),
                         "--expect-pr", "--assets", str(self.assets), "--now", NOW,
                         cwd=self.root, capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("handback: incomplete", result.stdout)

    def test_records_selection_and_continued_turn_then_escalates(self):
        self.select("first")
        _, action = self.handback("Partial changes", "--expect-pr")
        self.assertIn(f"continue (1 of 2) on {self.rung}", action)
        _, action = self.handback("STATUS: INCOMPLETE\nPR https://forge.example/team/repo/pull/17",
                                  "--run-id", "second", "--effective", self.rung)
        command = shlex.split(action)
        self.assertEqual(command[:2], ["orch.py", "escalate"])
        self.assertEqual(command[command.index("--cause") + 1], "status")
        self.assertEqual(command[command.index("--available") + 1], self.candidates)
        rc, out = self.orch(*command[1:-4])
        self.assertEqual(rc, 0, out)
        self.assertIn("rerun select --role implementer", out)
        self.assertEqual([row["run_id"] for row in self.rows() if row["event"] == "complete"], ["first", "second"])

    def test_handback_and_log_share_forge_refs_and_read_legacy_selections(self):
        self.git("init", "-q")
        self.git("remote", "add", "origin", "https://github.com/team/example.git")
        ref = "github.com/team/example#7"
        url = "https://github.com/Team/Example/pull/7"
        for selected, reported, historical in (
            ("team/example#7", url, None),
            (url, "Team/Example#7", None),
            ("team/example#7", "Team/Example#7", "team-example#7"),
            (url, "Team/Example#7", "https:-github.com-Team-Example-pull-7"),
        ):
            with self.subTest(selected=selected, reported=reported, historical=historical):
                self.ledger.unlink(missing_ok=True)
                self.select("run-a", ref=selected)
                self.assertEqual(self.rows()[-1]["ref"], ref)
                if historical:
                    self.ledger.write_text(json.dumps({**self.rows()[-1], "ref": historical}) + "\n")
                out, action = self.handback("STATUS: INCOMPLETE", ref=reported)
                self.assertIn(f"continue (1 of 2) on {self.rung} for {ref}", action)
                self.assertNotIn("no earlier select", out)
                row = self.rows()[-1]
                self.assertEqual((row["event"], row["ref"], row["run_id"]), ("complete", ref, "run-a"))
                self.assertNotIn("select_missing", row)
                self.assertEqual(self.orch("history", "--ref", reported)[0], 0)

    def test_blocked_reports_offer_escalation_without_copying_child_text(self):
        self.select("first")
        self.handback("STATUS: INCOMPLETE")
        for blocker in ("Cannot progress", "Trace: private child text?"):
            out, action = self.handback(f"STATUS: BLOCKED\n{blocker}", "--run-id", "second", "--effective", self.rung)
            self.assertIn(f"read the blocker in {str(self.report)!r}:1", action)
            self.assertIn("advisory: run orch.py escalate --role implementer --ref task", out)
            self.assertIn(f"--available {self.candidates}", out)
            self.assertNotIn(blocker, out)
        self.assertEqual([row["run_id"] for row in self.rows() if row["event"] == "complete"], ["first", "second"])

    def test_design_blocks_count_only_when_enabled(self):
        rung = self.rung.replace("@medium", "@high")
        self.select("design", effort="high")
        self.handback("STATUS: BLOCKED", "--design-block")
        self.handback("STATUS: BLOCKED", "--design-block", "--run-id", "design")
        self.assertEqual([row["outcome"] for row in self.rows() if row["event"] == "complete"],
                         ["blocked-design"])
        self.handback("STATUS: INCOMPLETE", "--run-id", "next", "--effective", rung)

        for enabled in (False, True):
            with self.subTest(enabled=enabled):
                self.assets.write_text(
                    "providers: [{id: pool-a, policy: spend-first}, {id: pool-b, policy: preserve}]\n"
                    + ("preferences: {select: {count_design_blocks: true}}\n" if enabled else ""),
                    encoding="utf-8",
                )
                rc, out = self.orch("select", "--role", "implementer", "--complexity", "standard",
                                    "--risk", "low", "--available", self.candidates)
                self.assertEqual(rc, 0, out)
                pool = "pool-b" if enabled else "pool-a"
                self.assertTrue(self.action(out).startswith(f"dispatch {pool}/"), out)
                rc, out = self.escalate_status(rung)
                self.assertEqual(rc, 0, out)
                self.assertIn("rerun select" if enabled else "continue (1 of 2)", self.action(out))

    def test_reclassified_block_no_longer_counts(self):
        self.assets.write_text(
            "providers: [{id: pool-a, policy: spend-first}, {id: pool-b, policy: preserve}]\n",
            encoding="utf-8",
        )
        rung = self.rung.replace("@medium", "@high")
        self.select("design", effort="high")
        self.handback("STATUS: BLOCKED")
        out, _ = self.handback("STATUS: BLOCKED", "--design-block", "--run-id", "design", "--effective", rung)
        self.assertNotIn("'<run-id>'", out)
        self.assertNotIn("<provider:model@effort>", out)
        self.assertEqual([row["outcome"] for row in self.rows() if row["event"] == "complete"],
                         ["incomplete", "blocked-design"])

        _, action = self.handback("STATUS: INCOMPLETE", "--run-id", "next", "--effective", rung)
        rc, selected = self.orch("select", "--role", "implementer", "--complexity", "standard",
                                 "--risk", "low", "--available", self.candidates)
        self.assertEqual(rc, 0, selected)
        rc, escalated = self.escalate_status(rung)
        self.assertEqual(rc, 0, escalated)
        self.assertTrue(self.action(selected).startswith("dispatch pool-a/"), selected)
        self.assertIn("continue (1 of 2)", action)
        self.assertIn("continue (1 of 2)", self.action(escalated))

    def test_plain_handback_restores_count_and_dedupes_latest_outcome(self):
        self.select("design")
        flags = ("--run-id", "design", "--effective", self.rung)
        self.handback("STATUS: INCOMPLETE", *flags)
        self.handback("STATUS: BLOCKED", "--design-block", *flags)
        _, restored = self.handback("STATUS: INCOMPLETE", *flags)
        replay, repeated = self.handback("STATUS: INCOMPLETE", *flags)
        self.assertIn("continue (1 of 2)", restored)
        self.assertEqual(repeated, restored)
        self.assertIn("advisory: handback design is already logged for task", replay)
        self.assertEqual([row["outcome"] for row in self.rows() if row["event"] == "complete"],
                         ["incomplete", "blocked-design", "incomplete"])

    def test_legacy_handbacks_still_demote_after_final_completes(self):
        self.assets.write_text(
            "providers: [{id: pool-a, policy: spend-first}, {id: pool-b, policy: preserve}]\n",
            encoding="utf-8",
        )
        with self.ledger.open("w", encoding="utf-8") as ledger:
            for ref, final in (("one", "ok"), ("two", "rework")):
                for outcome in ("incomplete", final):
                    ledger.write(json.dumps({
                        "event": "complete", "repo": self.root.name, "ref": ref, "role": "implementer",
                        "effective": self.rung.replace("@medium", "@high"), "outcome": outcome, "ts": NOW,
                    }) + "\n")
        rc, out = self.orch("select", "--role", "implementer", "--complexity", "standard",
                            "--risk", "low", "--available", self.candidates)
        self.assertEqual(rc, 0, out)
        self.assertIn("2 early handbacks in 24h", out)
        self.assertTrue(self.action(out).startswith("dispatch pool-b/"), out)

    def test_design_block_names_only_unresolved_receipt_flags(self):
        self.report.write_text("STATUS: BLOCKED", encoding="utf-8")
        args = ("handback", "--ref", "task", "--report", self.report, "--design-block")
        for known, missing in ((("--effective", self.rung), "--run-id"), (("--run-id", "design"), "--effective")):
            with self.subTest(missing=missing):
                rc, out = self.orch(*args, *known)
                self.assertEqual(rc, 1, out)
                action = self.action(out)
                self.assertTrue(action.startswith(f"supply {missing} and run orch.py handback "), action)
                self.assertIn("--design-block", action)
                self.assertNotIn("'<run-id>'", action)
                self.assertNotIn("<provider:model@effort>", action)
        self.assertFalse(self.ledger.exists())

    def test_blocked_report_with_unavailable_catalog_still_records(self):
        malformed = self.root / "malformed.yaml"
        malformed.write_bytes(b"\xff")
        for run, path in (("missing", self.root / "missing.yaml"), ("unreadable", self.root), ("malformed", malformed)):
            with self.subTest(run=run):
                out, action = self.handback("STATUS: BLOCKED", "--catalog", path,
                                            "--run-id", run, "--effective", self.rung)
                self.assertIn("advisory: rung threshold unavailable (", out)
                self.assertIn("read the blocker", action)
                self.assertEqual(self.rows()[-1]["run_id"], run)

    def test_design_block_manual_action_preserves_the_outcome(self):
        with self.assets.open("a", encoding="utf-8") as assets:
            assets.write("preferences: {handback: {auto_classify: false}}\n")
        self.select("design")
        _, action = self.handback("STATUS: BLOCKED", "--design-block")
        self.assertIn("--outcome blocked-design", action)
        rc, out = self.orch(*shlex.split(action)[1:-4])
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.rows()[-1]["outcome"], "blocked-design")

    def test_design_block_on_incomplete_names_status_and_prints_corrected_command(self):
        self.report.write_text("STATUS: INCOMPLETE", encoding="utf-8")
        rc, out = self.orch("handback", "--ref", "task", "--report", self.report, "--design-block")
        self.assertEqual(rc, 1, out)
        action = self.action(out)
        self.assertIn("remove --design-block for the incomplete report", action)
        self.assertIn(f"run orch.py handback --report {shlex.quote(str(self.report))} --ref task", action)
        self.assertFalse(self.ledger.exists())

    def test_check_rejects_nonboolean_design_block_setting(self):
        self.assets.write_text("preferences: {select: {count_design_blocks: maybe}}\n", encoding="utf-8")
        rc, out = self.orch("check")
        self.assertEqual(rc, 1, out)
        self.assertIn("preferences.select.count_design_blocks: expected boolean", out)

    def escalate_status(self, rung):
        return self.orch("escalate", "--role", "implementer", "--cause", "status", "--ref", "task",
                         "--current", rung, "--complexity", "standard", "--risk", "low",
                         "--available", self.candidates)

    def test_cross_task_demotion_is_advisory_for_retries(self):
        self.select("other-turn", ref="other", effort="high")
        self.handback("STATUS: INCOMPLETE", ref="other")
        self.select("current-turn", effort="high")
        rung = self.rung.replace("@medium", "@high")
        expected = f"advisory: select would demote {rung} (2 early handbacks in 24h)"
        out, action = self.handback("STATUS: INCOMPLETE")
        self.assertIn(expected, out)
        self.assertIn("continue (1 of 2)", action)
        rc, out = self.escalate_status(rung)
        self.assertEqual(rc, 0, out)
        self.assertIn(expected, out)
        self.assertIn("continue (1 of 2)", self.action(out))

    def test_plain_blocked_counts_by_default(self):
        self.select("blocked", effort="high")
        self.handback("STATUS: BLOCKED")
        self.assertEqual(self.rows()[-1]["outcome"], "incomplete")
        rung = self.rung.replace("@medium", "@high")
        _, action = self.handback("STATUS: INCOMPLETE", "--run-id", "next", "--effective", rung)
        self.assertTrue(action.startswith("orch.py escalate "), action)

    def test_new_legacy_selection_replaces_old_effective_rung(self):
        self.select(effective=self.rung)
        self.select(provider="pool-b", effort="low")
        self.handback("STATUS: INCOMPLETE", "--run-id", "turn")
        self.assertEqual(self.rows()[-1]["provider"], "pool-b")
        self.assertEqual(self.rows()[-1]["effective"], "pool-b:claude-sonnet-5-5@low")

    def test_commands_apply_the_recent_handback_limit(self):
        available = ("--available", self.candidates)
        rung = self.rung.replace("@medium", "@high")
        selection = ("select", "--role", "implementer", "--complexity", "standard", "--risk", "low")
        escalation = ("escalate", "--role", "implementer", "--cause", "status", "--ref", "task",
                      "--current", rung, "--complexity", "standard", "--risk", "low")
        for limit, prefixes in (
            (0, ("continue", "continue", "continue")),
            (1, (None,)),
            (2, ("continue (1 of 2)", None)),
            (3, ("continue (1 of 3)", "continue (2 of 3)", None)),
        ):
            with self.subTest(limit=limit):
                self.ledger.unlink(missing_ok=True)
                limit_setting = "" if limit == 2 else f", early_handback_limit: {limit}"
                self.assets.write_text(
                    "providers: [{id: pool-a, policy: spend-first}, {id: pool-b, policy: preserve}]\n"
                    f"preferences: {{select: {{early_handback_window_hours: 1{limit_setting}}}, escalation: {{max: 3}}}}\n",
                    encoding="utf-8",
                )
                self.select("expired", effort="high")
                self.handback("STATUS: INCOMPLETE")
                for count, prefix in enumerate(prefixes, 1):
                    flags = ("--run-id", f"turn-{count}", "--effective", rung)
                    now = "2026-11-20T23:00:00Z"
                    _, handback = self.handback("STATUS: INCOMPLETE", *flags, now=now)
                    rc, out = self.orch(*selection, *available, now=now)
                    self.assertEqual(rc, 0, out)
                    selected = self.action(out)
                    rc, out = self.orch(*escalation, *available, now=now)
                    self.assertEqual(rc, 0, out)
                    escalated = self.action(out)
                    if prefix is None:
                        self.assertTrue(handback.startswith("orch.py escalate "), handback)
                        self.assertTrue(selected.startswith("dispatch pool-b/"), selected)
                        self.assertIn("rerun select --role implementer", escalated)
                        continue
                    self.assertTrue(handback.startswith(f"{prefix} on {rung}"), handback)
                    self.assertTrue(selected.startswith("dispatch pool-a/"), selected)
                    if limit == 0:
                        self.assertTrue(escalated.startswith("switch the implementer in place"), escalated)
                        self.assertEqual(self.rows()[-1]["event"], "escalate")
                    else:
                        self.assertTrue(escalated.startswith(f"{prefix} on pool-a/claude-sonnet-5-5 @ high"), escalated)

    def test_attribution_excludes_old_selections_and_dispatches(self):
        self.assets.write_text("preferences: {select: {early_handback_window_hours: 1}}\n")
        self.select("old-selection")
        self.dispatch("old-dispatch")
        _, action = self.handback("STATUS: INCOMPLETE", now="2026-11-20T23:00:00Z")
        self.assertIn("--run-id '<run-id>' --effective '<provider:model@effort>'", action)
        self.assertEqual(len(self.rows()), 2)

    def test_completed_latest_dispatch_does_not_route_replay_to_older_run(self):
        self.dispatch("older")
        self.dispatch("latest")
        self.handback("STATUS: INCOMPLETE", "--run-id", "latest")
        _, action = self.handback("STATUS: INCOMPLETE")
        self.assertIn("--run-id '<run-id>' --effective '<provider:model@effort>'", action)
        self.assertEqual([row["run_id"] for row in self.rows() if row["event"] == "complete"], ["latest"])

    def test_escalate_uses_first_nonblank_line_after_bom(self):
        for prefix in ("", "\n  \n", "\ufeff\n"):
            out, action = self.handback(prefix + "STATUS: ESCALATE\nAssessment", "--expect-pr")
            self.assertIn("handback: unknown", out)
            self.assertIn(f"escalation assessment at {str(self.report)!r}:{prefix.count(chr(10)) + 1}", action)
        self.assertFalse(self.ledger.exists())

    def test_reports_invalid_flags_and_decodes_non_utf8(self):
        self.report.write_bytes(b"STATUS: INCOMPLETE\n\xff")
        args = ("handback", "--ref", "task", "--report", self.report)
        rc, out = self.orch(*args, "--run-id", "bad run", "--effective", "bad-rung")
        self.assertEqual(rc, 1, out)
        self.assertIn("handback: incomplete", out)
        self.assertIn("invalid --run-id 'bad run'; expected", out)
        self.assertIn("invalid --effective 'bad-rung'; expected", out)
        self.assertIn("orch.py log --event complete", self.action(out))
        self.assertFalse(self.ledger.exists())

    def test_invalid_blocked_receipt_keeps_blocker_and_log_command(self):
        self.report.write_text("STATUS: BLOCKED\nNeeds a decision", encoding="utf-8")
        rc, out = self.orch("handback", "--report", self.report, "--ref", "task", "--run-id", "bad run")
        self.assertEqual(rc, 1, out)
        self.assertIn("invalid --run-id 'bad run'", out)
        self.assertIn(f"advisory: blocker at {str(self.report)!r}:1", out)
        self.assertIn("orch.py log --event complete", self.action(out))
        self.assertFalse(self.ledger.exists())

    def test_distinct_recent_turns_use_the_configured_window(self):
        with self.assets.open("a", encoding="utf-8") as assets:
            assets.write("preferences: {select: {early_handback_window_hours: 1}}\n")
        self.select("first")
        self.handback("STATUS: BLOCKED")
        _, action = self.handback("STATUS: INCOMPLETE", "--run-id", "second", "--effective", self.rung,
                                  now="2026-11-20T23:00:00Z")
        self.assertTrue(action.startswith("continue (1 of 2)"), action)

    def test_disabled_auto_recording_prints_runnable_command(self):
        with self.assets.open("a", encoding="utf-8") as assets:
            assets.write("preferences: {handback: {auto_classify: false}}\n")
        self.select("first")
        _, action = self.handback("STATUS: INCOMPLETE")
        self.assertEqual(len(self.rows()), 1)
        rc, out = self.orch(*shlex.split(action)[1:-4])
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.rows()[-1]["run_id"], "first")

    def test_ambiguity_never_picks_a_run_or_rung(self):
        self.select("first")
        self.select("parallel")
        _, action = self.handback("STATUS: INCOMPLETE")
        self.assertIn("--run-id '<run-id>' --effective '<provider:model@effort>'", action)
        self.assertEqual(len(self.rows()), 2)
        _, action = self.handback("STATUS: INCOMPLETE", "--run-id", "parallel")
        self.assertTrue(action.startswith("continue (1 of 2)"), action)
        self.assertEqual(self.rows()[-1]["run_id"], "parallel")

    def dispatch(self, run):
        with self.ledger.open("a", encoding="utf-8") as ledger:
            ledger.write(json.dumps({"event": "dispatch", "repo": self.root.name, "role": "implementer", "ref": "task",
                                     "run_id": run, "effective": self.rung, "ts": NOW}) + "\n")

    def test_dispatch_receipt_supplies_run_and_effective(self):
        self.select(ref="task")
        self.dispatch("dispatched")
        _, action = self.handback("STATUS: INCOMPLETE")
        self.assertTrue(action.startswith("continue (1 of 2)"), action)
        self.assertEqual(self.rows()[-1]["run_id"], "dispatched")

    def test_verified_managed_dispatch_binds_its_run_to_the_selection(self):
        self.git("init", "-q")
        self.git("remote", "add", "origin", f"https://github.com/org/{self.root.name}.git")
        self.select()
        plan = self.root / "work.md"
        plan.write_text(f"Repo: org/{self.root.name}\n\n## Current state\n- Owner thread: owner-a\n\n"
                        "| ID | Item | State | Needs owner |\n|---|---|---|---|\n"
                        "| task | Work | pending | no |\n", encoding="utf-8")
        dispatch = ("item", plan, "task", "--dispatch", "implementation")
        rc, out = self.orch(*dispatch)
        self.assertEqual(rc, 0, out)
        rc, out = self.orch(*dispatch, "--thread", "worker-a", "--thread-harness", "t3", "--worker-run", "run-a",
                            "--expected", self.rung, "--provider", "pool-a", "--model", "claude-sonnet-5-5",
                            "--effort", "medium", "--service-tier", "default")
        self.assertEqual(rc, 0, out)
        self.assertIn("dispatch-check: ok", out)
        _, action = self.handback("STATUS: INCOMPLETE")
        self.assertTrue(action.startswith("continue (1 of 2)"), action)
        self.assertEqual(self.rows()[-1]["run_id"], "run-a")

    def test_log_corrects_all_missing_flags_in_one_action(self):
        args = ("log", "--event", "complete", "--outcome", "incomplete", "--handback")
        rc, out = self.orch(*args)
        self.assertEqual(rc, 1, out)
        self.assertIn("--handback, --ref, --run-id, --effective", out)
        action = self.action(out)
        self.assertIn("--role implementer --outcome incomplete --ref '<item-ref>'", action)
        self.assertIn("--run-id '<run-id>' --effective '<provider:model@effort>'", action)
        self.select("first")
        self.select("other", ref="unrelated")
        rc, out = self.orch(*args, "--run-id", "first")
        self.assertEqual(rc, 1, out)
        action = self.action(out)
        self.assertIn(f"--ref task --run-id first --effective {self.rung}", action)
        self.assertEqual(len(self.rows()), 2)
