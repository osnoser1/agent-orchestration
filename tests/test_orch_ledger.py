import concurrent.futures
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)
from tests._isolation import isolate_module, run_cli  # noqa: E402
from tests._orch_test_support import CATALOG_PATH, ORCH, _Args, _hist, _run, _write, orch  # noqa: E402

setUpModule = isolate_module


class TestDecisionLedger(unittest.TestCase):
    def test_log_appends_jsonl_next_to_assets_and_strips_repo_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            assets_path = os.path.join(tmp, "assets.yaml")
            ledger_path = os.path.join(tmp, "ledger.jsonl")

            sel_log = _Args(
                assets=assets_path,
                ledger=None,
                now="2026-11-20T21:00:00Z",
                event="select",
                complexity="hard",
                risk="high",
                ui=True,
                provider="antigravity",
                model="gemini-4-neon",
                effort="high",
                reviewer="claude/claude-opus-5-5@xhigh",
                outcome=None,
                findings=None,
                repo="/home/someone/private/demo-app/",
                provisional=True,
            )
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(orch.log_cmd(sel_log), 0)

            done_log = _Args(
                assets=assets_path,
                ledger=None,
                now="2026-11-20T21:30:00Z",
                event=None,
                complexity="hard",
                risk="high",
                ui=True,
                provider="antigravity",
                model="gemini-4-neon",
                effort="high",
                reviewer="claude/claude-opus-5-5@xhigh",
                outcome="ok",
                findings=2,
                repo="/home/someone/private/demo-app",
                provisional=False,
            )
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(orch.log_cmd(done_log), 0)

            self.assertTrue(os.path.isfile(ledger_path))
            with open(ledger_path, encoding="utf-8") as fh:
                raw = fh.read()
            self.assertNotIn("/home/someone/private", raw)
            rows = [json.loads(line) for line in raw.strip().splitlines()]
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0]["event"], "select")
            self.assertEqual(rows[0]["repo"], "demo-app")
            self.assertEqual(rows[0]["surface"], "subagent")
            self.assertEqual(rows[0]["ui"], True)
            self.assertEqual(rows[0]["provisional"], True)
            self.assertIsNone(rows[0]["outcome"])
            self.assertEqual(rows[1]["event"], "complete")
            self.assertEqual(rows[1]["outcome"], "ok")
            self.assertEqual(rows[1]["findings"], 2)
            self.assertEqual(rows[1]["reviewer"], "claude/claude-opus-5-5@xhigh")

    def test_log_follows_env_assets_override_and_records_surface(self):
        with tempfile.TemporaryDirectory() as tmp:
            assets_path = os.path.join(tmp, "custom-assets.yaml")
            expected_ledger = os.path.join(tmp, "ledger.jsonl")
            args = _Args(
                assets=None,
                ledger=None,
                now="2026-11-20T21:00:00Z",
                event=None,
                complexity="standard",
                risk="low",
                ui=False,
                surface="conversation",
                provider="codex",
                model="gpt-6-2-sol",
                effort="low",
                reviewer=None,
                outcome="rework",
                findings=1,
                repo="sample-repo",
                provisional=False,
            )
            with mock.patch.dict(os.environ, {"AGENT_ORCHESTRATION_ASSETS": assets_path}):
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(orch.log_cmd(args), 0)
            self.assertTrue(os.path.isfile(expected_ledger))
            with open(expected_ledger, encoding="utf-8") as fh:
                row = json.loads(fh.read().strip())
            self.assertEqual(row["outcome"], "rework")
            self.assertEqual(row["surface"], "conversation")


class TestLedgerProviderIdsDuplicatesAndAvailableFile(unittest.TestCase):
    """Verbatim provider IDs in the ledger and the duplicate-`complete` warning."""

    LOG = dict(now="2026-11-20T21:00:00Z", event="select", complexity="hard", risk="low", ui=False, surface="subagent",
               provider="claudeAgent_secondary_01", model="claude-opus-5-5", effort="high", reviewer=None, outcome=None,
               findings=None, repo="demo", provisional=False, ref=None, failure_class=None, role=None, rubric=None,
               requested=None, effective=None)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.assets = os.path.join(self.dir, "assets.yaml")
        self.ledger = os.path.join(self.dir, "ledger.jsonl")
        _write(self.assets, "version: 1\nproviders:\n  - id: claudeAgent_secondary_01\n    status: ok\n  - id: codex\n    status: ok\n")

    def log(self, **kw):
        return _run(orch.log_cmd, _Args(**{**self.LOG, "assets": self.assets, "ledger": self.ledger, "catalog": CATALOG_PATH, **kw}))

    def rows(self):
        with open(self.ledger, encoding="utf-8") as fh:
            return [json.loads(line) for line in fh if line.strip()]

    def cli(self, *args):
        proc = run_cli(ORCH, *args, "--assets", self.assets, "--catalog", CATALOG_PATH, "--now", "2026-11-20T21:00:00Z",
                       capture_output=True, text=True, cwd=self.dir)
        return proc.returncode, proc.stdout

    # ---------- verbatim provider ids ----------
    def test_requested_effective_keep_the_provider_id_verbatim(self):
        rc, out = self.log(requested="  claudeAgent_secondary_01:Claude Opus 5.5@HIGH ", effective="claudeAgent_secondary_01/claude-opus-5-5 @ high")
        self.assertEqual(rc, 0, out)
        self.assertEqual(out.strip().splitlines(), [f"logged select (demo) -> {self.ledger}"])
        row = self.rows()[0]
        self.assertEqual(row["requested"], "claudeAgent_secondary_01:claude-opus-5-5@high")
        self.assertEqual(row["effective"], "claudeAgent_secondary_01:claude-opus-5-5@high")
        self.assertNotIn("mismatch", row)

    def test_mismatch_compares_exact_provider_instances(self):
        rc, out = self.log(requested="claudeAgent_secondary_01:claude-opus-5-5@high", effective="claudeagent-secondary-01:claude-opus-5-5@high")
        self.assertEqual((rc, "warning:" in out), (0, True), out)
        rc, out = self.log(requested="claudeAgent_secondary_01:claude-opus-5-5@high", effective="claudeAgent:claude-opus-5-5@high")
        self.assertIn("warning: effective claudeAgent:claude-opus-5-5@high differs from requested claudeAgent_secondary_01:claude-opus-5-5@high", out)
        self.assertTrue(self.rows()[-1]["mismatch"])

    def test_escalate_rows_keep_the_provider_id_verbatim(self):
        rc, out = _run(orch.escalate_cmd, _Args(
            assets=self.assets, catalog=CATALOG_PATH, now="2026-11-20T21:00:00Z", ledger=self.ledger, role="implementer", ref="PR-7",
            current="Codex:gpt-6-2-sol@medium", cause="rework", available="Codex:gpt-6-2-sol", findings=None, complexity="standard", risk="low",
            coordination=None, implementer=None, dry_run=False, repo="demo", full=False, approved=False, to=None))
        self.assertEqual(rc, 0, out)
        receipt, row = self.rows()
        self.assertEqual((row["from"], row["to"]), ("Codex:gpt-6-2-sol@medium", "Codex:gpt-6-2-sol@high"))
        self.assertEqual((receipt["event"], receipt["rung"]), ("select-receipt", row["to"]))

    def test_history_by_groups_old_lowercase_and_new_verbatim_rows(self):
        sol = {"model": "gpt-6-2-sol", "effort": "medium"}
        with open(self.ledger, "w", encoding="utf-8") as fh:
            for e in ({"event": "select", "ref": "A", "provider": "claudeagent-secondary-01", "model": "claude-opus-5-5", "effort": "high"},
                      {"event": "complete", "ref": "A", "provider": "claudeagent-secondary-01", "model": "claude-opus-5-5", "effort": "high", "outcome": "ok", "findings": 1},
                      {"event": "select", "ref": "B", "provider": "claudeAgent_secondary_01", "model": "claude-opus-5-5", "effort": "high"},
                      {"event": "complete", "ref": "B", "provider": "claudeAgent_secondary_01", "model": "claude-opus-5-5", "effort": "high", "outcome": "rework", "findings": 3},
                      {"event": "escalate", "ref": "B", "role": "implementer", "from": "claudeAgent_secondary_01:claude-opus-5-5@high",
                       "to": "claudeAgent_secondary_01:claude-opus-5-5@xhigh", "cause": "rework"},
                      {"event": "select", "ref": "C", "provider": "codex", **sol}):
                fh.write(json.dumps(e) + "\n")
        rc, out = _run(orch.history_cmd, _Args(ledger=self.ledger, assets=self.assets, catalog=CATALOG_PATH, ref=None, last=None,
                                               full=True, role="implementer", by="model,effort"))
        self.assertEqual(rc, 0, out)
        self.assertEqual(out.splitlines(), [
            "claudeAgent_secondary_01:claude-opus-5-5@high: 2 item(s); rework 50%; findings avg 2.0; escalations 1; cost expensive",
            "codex:gpt-6-2-sol@medium: 1 item(s); rework n/a; findings avg n/a; escalations 0; cost normal",
            "ok: 2 combination(s) for role implementer",
        ])

    # ---------- duplicate complete ----------
    def test_second_complete_for_an_attempt_warns_but_logs(self):
        self.log(ref="PR-9")
        self.assertNotIn("warning:", self.log(ref="PR-9", event="complete", outcome="rework")[1])
        rc, out = self.log(ref="PR-9", event="complete", outcome="ok")
        self.assertEqual(rc, 0, out)
        self.assertEqual(out.splitlines(), [
            "warning: PR-9 (implementer) already has a complete for this attempt (outcome rework); history keeps the latest — "
            "log one complete per attempt, after the review gate",
            f"logged complete (demo) -> {self.ledger}",
        ])
        self.assertEqual(len(self.rows()), 3)
        # a role has its own attempt; a new select starts a new attempt; no --ref means nothing to match
        self.log(ref="PR-9", role="reviewer", requested="codex:gpt-6-2-sol@medium", effective="codex:gpt-6-2-sol@medium")
        self.assertNotIn("warning:", self.log(ref="PR-9", event="complete", outcome="ok", role="reviewer")[1])
        self.log(ref="PR-9")
        self.assertNotIn("warning:", self.log(ref="PR-9", event="complete", outcome="ok")[1])
        self.assertNotIn("warning:", self.log(event="complete", outcome="ok")[1])
        self.assertNotIn("warning:", self.log(event="complete", outcome="ok")[1])

class TestLogInheritWarningsAndCapabilities(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.assets = os.path.join(self.dir, "assets.yaml")
        self.ledger = os.path.join(self.dir, "ledger.jsonl")
        _write(self.assets, "version: 1\nproviders:\n  - id: claudeAgent\n    status: ok\n  - id: codex\n    status: ok\n")

    def cli(self, *args):
        extra = [] if args[0] == "log" else ["--catalog", CATALOG_PATH]
        p = run_cli(ORCH, *args, "--assets", self.assets, *extra, "--now", "2026-11-20T21:00:00Z",
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True, cwd=self.dir)
        return p.returncode, p.stdout

    def rows(self):
        with open(self.ledger, encoding="utf-8") as fh:
            return [json.loads(line) for line in fh if line.strip()]

    def test_complete_inherits_from_select_and_explicit_wins(self):
        rc, out = self.cli("log", "--ledger", self.ledger, "--event", "select", "--ref", "PR-10",
                           "--complexity", "hard", "--risk", "high", "--provider", "codex", "--model", "gpt-6-2-sol",
                           "--effort", "high", "--surface", "conversation", "--repo", "/tmp/my-repo",
                           "--rubric", "size=2,uncertainty=1,deps=1,consequences=2,verification=1,coordination=1",
                           "--requested", "codex:gpt-6-2-sol@high", "--effective", "codex:gpt-6-2-sol@high")
        self.assertEqual(rc, 0, out)
        self.assertNotIn("warning:", out)
        # Compact complete omits note: inherited; explicit --effort overrides select's effort
        rc, out = self.cli("log", "--ledger", self.ledger, "--event", "complete", "--ref", "PR-10",
                           "--outcome", "ok", "--findings", "0", "--effort", "xhigh", "--repo", "my-repo")
        self.assertEqual(rc, 0, out)
        self.assertNotIn("inherited", out)
        self.assertNotIn("warning:", out)
        row = self.rows()[-1]
        self.assertEqual((row["complexity"], row["risk"], row["provider"], row["model"], row["effort"]),
                         ("hard", "high", "codex", "gpt-6-2-sol", "xhigh"))
        self.assertEqual((row["surface"], row["repo"]), ("conversation", "my-repo"))
        self.assertEqual(row["rubric"]["consequences"], 2)
        # --full prints note: inherited ...
        rc, out = self.cli("log", "--ledger", self.ledger, "--event", "select", "--ref", "PR-11",
                           "--complexity", "standard", "--risk", "low", "--provider", "codex", "--model", "gpt-6-2-sol",
                           "--effort", "medium", "--requested", "codex:gpt-6-2-sol@medium", "--effective", "codex:gpt-6-2-sol@medium")
        self.assertEqual(rc, 0, out)
        rc, out = self.cli("log", "--ledger", self.ledger, "--event", "complete", "--ref", "PR-11", "--outcome", "ok", "--full")
        self.assertEqual(rc, 0, out)
        self.assertIn("note: inherited complexity, risk, provider, model, effort, surface from the select of PR-11 (implementer)", out)

    def test_select_missing_flags_errors_and_logs_nothing(self):
        rc, out = self.cli("log", "--ledger", self.ledger, "--event", "select", "--complexity", "standard")
        self.assertEqual(rc, 1, out)
        self.assertIn("action: rerun log with ", out)
        self.assertFalse(os.path.exists(self.ledger))

    def test_incomplete_row_warnings_and_quota_inference(self):
        # A selection receipt can be recorded before the dispatch is observed.
        rc, out = self.cli("log", "--ledger", self.ledger, "--event", "select", "--ref", "W-1",
                           "--complexity", "standard", "--risk", "low", "--provider", "codex", "--model", "gpt-6-2-sol", "--effort", "medium")
        self.assertEqual(rc, 0, out)
        self.assertNotIn("warning: post-dispatch", out)
        # outcome quota without --failure-class infers quota + notes
        rc, out = self.cli("log", "--ledger", self.ledger, "--event", "complete", "--ref", "W-1", "--outcome", "quota")
        self.assertEqual(rc, 0, out)
        self.assertIn("note: inferred --failure-class quota from --outcome quota", out)
        self.assertEqual(self.rows()[-1]["failure_class"], "quota")
        # outcome failed / stall without --failure-class warns
        for outcome in ("failed", "stall"):
            rc, out = self.cli("log", "--ledger", self.ledger, "--event", "complete", "--ref", "W-1", "--outcome", outcome)
            self.assertEqual(rc, 0, out)
            self.assertIn(f'warning: --outcome {outcome} logged without --failure-class; rerun orch.py failure "<error>" --ref W-1 --role implementer --repo <item checkout> for the flags', out)
        # without a select the role is unknown: the suggested command keeps a placeholder, not an invalid role
        rc, out = self.cli("log", "--ledger", self.ledger, "--event", "complete", "--ref", "W-3", "--outcome", "failed")
        self.assertEqual(rc, 0, out)
        self.assertIn('--ref W-3 --role <role> --repo <item checkout> for the flags', out)
        self.assertNotIn("--role unknown", out)
        # complete with all 5 flags but no earlier select warns
        rc, out = self.cli("log", "--ledger", self.ledger, "--event", "complete", "--ref", "W-2", "--outcome", "ok",
                           "--complexity", "standard", "--risk", "low", "--provider", "codex", "--model", "gpt-6-2-sol", "--effort", "medium")
        self.assertEqual(rc, 0, out)
        self.assertIn("warning: complete for W-2 (unknown) has no earlier select", out)

    def test_history_reviewer_unlogged_when_findings_without_reviewer_attempt(self):
        with open(self.ledger, "w", encoding="utf-8") as fh:
            for e in (
                {"event": "select", "ref": "R-1", "role": "implementer", "provider": "codex", "model": "gpt-6-2-sol", "effort": "medium"},
                {"event": "complete", "ref": "R-1", "role": "implementer", "provider": "codex", "model": "gpt-6-2-sol", "effort": "medium", "outcome": "ok", "findings": 3},
                {"event": "select", "ref": "R-2", "role": "implementer", "provider": "codex", "model": "gpt-6-2-sol", "effort": "medium"},
                {"event": "complete", "ref": "R-2", "role": "implementer", "provider": "codex", "model": "gpt-6-2-sol", "effort": "medium", "outcome": "ok", "findings": 0},
            ):
                fh.write(json.dumps(e) + "\n")
        rc, out = self.cli("history", "--ledger", self.ledger)
        self.assertEqual(rc, 0, out)
        self.assertIn("R-1: codex:gpt-6-2-sol @ medium; reviewer unlogged; ok, 3 finding(s)", out)
        self.assertIn("R-2: codex:gpt-6-2-sol @ medium; reviewer none; ok, 0 finding(s)", out)

class TestRetroLoop(unittest.TestCase):
    """log --event friction|retro and retro-check: when to run a retro for a repo (references/improvement.md)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ledger = os.path.join(self.tmp.name, "ledger.jsonl")

    def cli(self, *args):
        p = run_cli(ORCH, *args, "--ledger", self.ledger, capture_output=True, text=True, cwd=self.tmp.name)
        errors = p.stderr
        if args[0] == "retro-check" and errors.startswith("evidence: ") and errors.count("\n") == 1:
            errors = ""
        return p.returncode, p.stdout + errors

    def friction(self, sev="P2", repo="my-app", cat="tool-economy", note="polled gh pr checks"):
        return self.cli("log", "--event", "friction", "--repo", repo, "--ref", "PR-1", "--category", cat, "--severity", sev, "--note", note)

    def rows(self):
        with open(self.ledger, encoding="utf-8") as fh:
            return [json.loads(x) for x in fh]

    def last(self, out):
        return out.strip().splitlines()[-1]

    def test_friction_row_keeps_only_the_contract_fields(self):
        rc, out = self.friction(repo="/home/u/src/my-app", note="read /home/u/.cache/x/run.log\n token ghp_abcdefghijklmnopqr " + "z" * 200)
        self.assertEqual(rc, 0, out)
        self.assertIn("note: --note redacted", out)
        (row,) = self.rows()
        self.assertEqual({k: row[k] for k in ("event", "repo", "ref", "category", "severity")},
                         {"event": "friction", "repo": "my-app", "ref": "PR-1", "category": "tool-economy", "severity": "P2"})
        self.assertNotIn("/home", row["note"])
        self.assertNotIn("ghp_", row["note"])
        self.assertIn("run.log", row["note"])
        self.assertLessEqual(len(row["note"]), orch.NOTE_MAX)

    def test_note_redacts_windows_paths_secret_values_and_prompt_text(self):
        # Review of #46: these three survived into the ledger verbatim.
        note = r"C:\Users\demo\report.log unreadable; DB_PASSWORD=demo-password set; P0/P1 rows; prompt: summarize the plan for user"
        rc, out = self.friction(note=note)
        self.assertEqual(rc, 0, out)
        kept = self.rows()[0]["note"]
        for leaked in ("Users", "demo-password", "summarize", "for user"):
            self.assertNotIn(leaked, kept)
        for shown in ("report.log unreadable", "DB_PASSWORD=<redacted>", "P0/P1 rows", "<prompt redacted>"):
            self.assertIn(shown, kept)
        for raw, want in ((r"see \\host\share\x.txt", "see x.txt"), (r"open .\logs\a.log", "open a.log"),
                          ("ran ~/w/run.sh then /usr/bin/env", "ran run.sh then env"), ("user: do it now", "<prompt redacted>")):
            self.assertEqual(orch._clean_note(raw)[0], want, raw)

    def test_quoted_secret_value_is_redacted_whole(self):
        # Delta review of #46: only the first word of a quoted value was redacted.
        self.friction(note='dotenv: DB_PASSWORD="demo password with spaces" ignored; API_KEY=\'two words\' and token: "unterminated value')
        with open(self.ledger, encoding="utf-8") as fh:
            raw = fh.read()
        for leaked in ("demo", "with spaces", "two words", "unterminated"):
            self.assertNotIn(leaked, raw)
        self.assertIn("DB_PASSWORD=<redacted> ignored; API_KEY=<redacted> and token=<redacted>", self.rows()[0]["note"])

    def test_windows_repo_path_is_keyed_by_its_last_segment(self):
        # Delta review of #46: on Linux a Windows --repo path became the key, hiding a P1 from retro-check --repo example.
        self.friction(repo="C:\\Users\\demo\\work\\example\\", sev="P1")
        rc, out = self.cli("retro-check", "--repo", "example")
        self.assertTrue(self.last(out).startswith("action: run retro for example (1 new friction row(s), 1 P0/P1)"), out)
        self.assertEqual(self.rows()[0]["repo"], "example")

    def test_repos_sharing_a_long_prefix_count_separately(self):
        # Review of #46: names cut at 40 chars shared one count, so a retro on -b hid the P1 of -a.
        a, b = "forty-character-prefix-for-the-same-repository-a", "forty-character-prefix-for-the-same-repository-b"
        self.friction(repo=a, sev="P1")
        rc, out = self.cli("retro-check", "--repo", b)
        self.assertTrue(self.last(out).startswith("ok: no retro"), out)
        self.cli("log", "--event", "retro", "--repo", b)
        rc, out = self.cli("retro-check", "--repo", a)
        self.assertTrue(self.last(out).startswith(f"action: run retro for {a} (1 new"), out)
        self.assertTrue(self.last(out).endswith("(references/improvement.md)"), out)
        self.assertEqual({r["repo"] for r in self.rows()}, {a, b})

    def test_dispatch_cap_holds_the_fourth_group_across_batches(self):
        # Review of #46: two batch closes on one day could dispatch three groups each.
        def dispatch(ref, now="2026-11-30T10:00:00Z"):
            return self.cli("retro-check", "--repo", "my-app", "--dispatch", ref, "--now", now)
        for ref in ("retro-1", "retro-2"):  # first batch
            rc, out = dispatch(ref)
            self.assertTrue(self.last(out).startswith(f"action: dispatch {ref} ("), out)
        rc, out = dispatch("retro-3", "2026-11-30T15:00:00Z")  # second batch, same day
        self.assertIn("(3/3 for my-app in 24 h)", self.last(out))
        rc, out = dispatch("retro-4", "2026-11-30T16:00:00Z")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.last(out), "action: hold retro-4 for the next batch; "
                         "rerun orch.py retro-check --repo my-app --dispatch retro-4 "
                         f"--ledger {self.ledger} after 2026-12-01T10:00:00+00:00; "
                         "filing is still allowed with retro-check --file")
        rc, out = dispatch("retro-2", "2026-11-30T16:00:00Z")
        self.assertTrue(self.last(out).startswith("action: continue retro-2: already counted on 2026-11-30T10:00:00+00:00"), out)
        rc, out = dispatch("retro-1", "2026-11-30T16:00:00Z")  # a group from another repo never counts here
        rc, out = self.cli("retro-check", "--repo", "project-c", "--dispatch", "retro-9", "--now", "2026-11-30T16:00:00Z")
        self.assertTrue(self.last(out).startswith("action: dispatch retro-9 (1/3"), out)
        rc, out = dispatch("retro-4", "2026-12-01T10:30:00Z")  # retro-1 and retro-2 left the 24 h window
        self.assertTrue(self.last(out).startswith("action: dispatch retro-4 (2/3"), out)
        self.assertEqual(sum(r["event"] == "dispatch" for r in self.rows()), 5)

    def test_a_reservation_outside_the_window_rechecks_the_cap(self):
        # Delta review of #46: a group recorded yesterday (a `confirm` awaiting approval) came back as a 4th dispatch today.
        def dispatch(ref, now):
            return self.cli("retro-check", "--repo", "my-app", "--dispatch", ref, "--now", now)
        dispatch("retro-101", "2026-11-29T09:00:00Z")
        for ref in ("retro-1", "retro-2", "retro-3"):
            dispatch(ref, "2026-11-30T10:00:00Z")
        rc, out = dispatch("retro-101", "2026-11-30T11:00:00Z")
        self.assertTrue(self.last(out).startswith("action: hold retro-101 for the next batch"), out)
        rc, out = dispatch("retro-101", "2026-12-01T10:30:00Z")
        self.assertTrue(self.last(out).startswith("action: dispatch retro-101 (1/3"), out)

    def test_friction_requires_ref_and_note_and_suggests_invalid_category(self):
        rc, out = self.cli("log", "--event", "friction", "--repo", "my-app")
        self.assertEqual(rc, 1, out)
        self.assertEqual(self.last(out), "action: rerun log --event friction with --ref, --note")
        self.assertFalse(os.path.exists(self.ledger))
        rc, out = self.friction(cat="tool-econmy")
        self.assertEqual(rc, 1, out)
        self.assertEqual(self.last(out), "action: rerun log with --category tool-economy")
        self.assertFalse(os.path.exists(self.ledger))
        rc, out = self.friction(sev="P4")
        self.assertEqual(rc, 0, out)
        self.assertIn("--severity P3", out)
        self.assertEqual([(row["category"], row["severity"]) for row in self.rows()], [("tool-economy", "P3")])

    def test_retro_check_counts_rows_since_the_last_retro_of_that_repo(self):
        rc, out = self.cli("retro-check", "--repo", "my-app")
        self.assertEqual(self.last(out), "ok: no retro for my-app yet (0 new friction row(s), no P0/P1; a retro starts at 3 or any P0/P1)")
        for _ in range(2):
            self.friction()
        self.friction(repo="project-c", sev="P0")
        rc, out = self.cli("retro-check", "--repo", "my-app")
        self.assertEqual(rc, 0, out)
        self.assertTrue(self.last(out).startswith("ok: no retro for my-app yet (2 new"), out)
        self.friction(cat="navigation", sev="P3")
        rc, out = self.cli("retro-check", "--repo", "my-app")
        self.assertIn("severity: P2 2, P3 1", out)
        self.assertIn("category: tool-economy 2, navigation 1", out)
        self.assertTrue(self.last(out).startswith("action: run retro for my-app (3 new friction row(s)) in a fresh session"), out)
        self.assertTrue(self.last(out).endswith("(references/improvement.md)"), out)
        rc, out = self.cli("log", "--event", "retro", "--repo", "my-app")
        self.assertEqual(rc, 0, out)
        rc, out = self.cli("retro-check", "--repo", "my-app")
        self.assertTrue(self.last(out).startswith("ok: no retro for my-app yet (0 new"), out)
        self.assertIn("since the retro of", out)
        self.friction()
        rc, out = self.cli("retro-check", "--repo", "my-app")
        self.assertIn("1 new row(s)", out)

    def test_one_p0_or_p1_row_calls_for_a_retro(self):
        for sev, want in (("P1", "1 P0/P1"), ("P0", "2 P0/P1")):
            self.friction(repo="project-c", sev=sev)
            rc, out = self.cli("retro-check", "--repo", "project-c")
            self.assertTrue(self.last(out).startswith("action: run retro for project-c ("), out)
            self.assertIn(want, self.last(out))

    def test_retro_start_is_scoped_to_the_repo_and_a_finish_closes_it(self):
        self.friction(sev="P1")
        self.friction(sev="P1", repo="another")
        start = ("log", "--event", "retro", "--phase", "start", "--repo", "my-app",
                 "--now", "2026-11-30T10:00:00Z")
        rc, out = self.cli(*start)
        self.assertEqual(rc, 0, out)
        self.assertTrue(self.last(out).startswith("action: run retro"), out)
        for repo, expected in (("my-app", "action: retro already running (started 2026-11-30T10:00:00+00:00)"),
                               ("another", "action: run retro for another")):
            _, out = self.cli("retro-check", "--repo", repo, "--now", "2026-11-30T10:05:00Z")
            self.assertTrue(self.last(out).startswith(expected), out)
        claim = self.rows()[-1]["claim"]
        self.cli("log", "--event", "retro", "--repo", "my-app", "--claim", claim, "--now", "2026-11-30T10:10:00Z")
        _, out = self.cli("retro-check", "--repo", "my-app", "--now", "2026-11-30T10:15:00Z")
        self.assertTrue(self.last(out).startswith("ok: no retro for my-app yet (0 new"), out)

    def test_retro_start_times_out_without_consuming_the_friction(self):
        self.friction(sev="P1")
        self.cli("log", "--event", "retro", "--phase", "start", "--repo", "my-app", "--now", "2026-11-30T10:00:00Z")
        for now, expected in (("15:59:59", "action: retro already running"), ("16:00:00", "action: run retro for my-app (1 new")):
            _, out = self.cli("retro-check", "--repo", "my-app", "--now", f"2026-11-30T{now}Z")
            self.assertTrue(self.last(out).startswith(expected), out)

    def test_concurrent_retro_starts_claim_the_repo_once(self):
        args = ("log", "--event", "retro", "--phase", "start", "--repo", "my-app", "--now", "2026-11-30T10:00:00Z")
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            outcomes = list(pool.map(lambda _: self.cli(*args), range(4)))
        self.assertTrue(all(rc == 0 for rc, _ in outcomes), outcomes)
        self.assertEqual(sum(self.last(out).startswith("action: run retro") for _, out in outcomes), 1, outcomes)
        self.assertEqual(sum(self.last(out).startswith("action: retro already running") for _, out in outcomes), 3, outcomes)
        (entry,) = self.rows()
        self.assertEqual(entry["phase"], "start")

    def test_late_finish_cannot_close_a_replacement_claim(self):
        intro = ("log", "--event", "retro", "--repo", "example")
        self.cli(*intro, "--phase", "start", "--now", "2026-11-30T10:00:00Z")
        old = self.rows()[-1]["claim"]
        self.cli(*intro, "--phase", "start", "--now", "2026-11-30T16:00:00Z")
        new = self.rows()[-1]["claim"]
        self.assertNotEqual(old, new)
        late = ("--now", "2026-11-30T16:01:00Z")
        rc, out = self.cli(*intro, "--claim", old, *late)
        self.assertEqual((rc, self.last(out)), (0, "ok: retro claim already closed or replaced"))
        rc, _ = self.cli(*intro, *late)
        self.assertEqual(rc, 1)
        self.assertEqual(len(self.rows()), 2)
        _, out = self.cli("retro-check", "--repo", "example", *late)
        self.assertEqual(self.last(out), "action: retro already running (started 2026-11-30T16:00:00+00:00)")
        self.cli(*intro, "--claim", new, *late)
        self.assertEqual(self.rows()[-1]["claim"], new)

    def test_due_claim_rechecks_friction_after_the_winner_finishes(self):
        self.friction(sev="P1", repo="example")
        intro = ("log", "--event", "retro", "--repo", "example", "--now", "2026-11-30T10:00:00Z")
        self.cli(*intro, "--phase", "start", "--if-due")
        claim = self.rows()[-1]["claim"]
        self.cli(*intro, "--claim", claim)
        _, out = self.cli(*intro, "--phase", "start", "--if-due")
        self.assertEqual(self.last(out), "ok: no retro remains due for example")
        self.assertEqual(len(self.rows()), 3)

    def test_finish_keeps_friction_appended_since_the_claim(self):
        ledger_time = ("--repo", "example", "--now", "2026-11-30T10:00:00Z")
        friction = ("log", "--event", "friction", "--category", "tool-economy", *ledger_time)
        retro = ("log", "--event", "retro", *ledger_time)
        self.cli(*friction, "--ref", "before", "--severity", "P1", "--note", "before claim")
        self.cli(*retro, "--phase", "start", "--if-due")
        claim = self.rows()[-1]["claim"]
        self.cli(*friction, "--ref", "during", "--severity", "P0", "--note", "during retro")
        self.cli("log", "--event", "retro", "--repo", "example", "--claim", claim, "--now", "2026-11-30T10:15:00Z")
        rc, out = self.cli("retro-check", "--repo", "example", "--now", "2026-11-30T10:16:00Z", "--full")
        self.assertEqual(rc, 0, out)
        self.assertIn("since the retro of 2026-11-30T10:00:00+00:00", out)
        self.assertIn("during retro", out)
        self.assertNotIn("before claim", out)
        self.assertTrue(self.last(out).startswith("action: run retro for example (1 new friction row(s), 1 P0/P1)"), out)

    def test_windows_lock_failure_reports_one_decision_and_keeps_the_ledger(self):
        args = orch.build_parser().parse_args(["log", "--event", "retro", "--repo", "example", "--phase", "start",
                                               "--ledger", self.ledger])
        msvcrt = mock.Mock(LK_LOCK=1)
        msvcrt.locking.side_effect = OSError("lock unavailable")
        with mock.patch.object(orch.os, "name", "nt"), mock.patch.dict(sys.modules, {"msvcrt": msvcrt}):
            rc, out = _run(orch.log_cmd, args)
        self.assertEqual(rc, 1, out)
        self.assertIn("lock unavailable", out)
        self.assertTrue(self.last(out).startswith("error: 1 problem(s); action: "), out)
        self.assertFalse(os.path.exists(self.ledger))

    def test_friction_and_retro_rows_stay_out_of_history(self):
        _write(self.ledger, '{"event":"friction","repo":"r","ref":"PR-1","category":"no-ops","severity":"P3","note":"n"}\n'
                            '{"event":"retro","repo":"r"}\n{"event":"dispatch","repo":"r","ref":"retro-1"}\n')
        p = run_cli(ORCH, "history", "--ledger", self.ledger, "--assets", os.path.join(self.tmp.name, "none.yaml"),
                    stdout=subprocess.PIPE, universal_newlines=True)
        self.assertEqual(p.stdout.strip(), "ok: 0 ref(s); 0 pending follow-up(s)")


class TestLedgerSelectionLog(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.assets = os.path.join(self.tmp.name, "assets.yaml")
        _write(
            self.assets,
            "version: 1\nproviders:\n"
            "  - id: antigravity\n    policy: normal\n    status: ok\n"
            "  - id: claudeAgent\n    policy: normal\n    status: ok\n"
            "  - id: codex\n    policy: normal\n    status: ok\n",
        )

    def test_log_role_rubric_requested_effective_mismatch_and_history(self):
        ledger = os.path.join(self.tmp.name, "ledger.jsonl")
        base_log = dict(
            assets=self.assets,
            ledger=ledger,
            now="2026-11-20T21:00:00Z",
            event="select",
            complexity="hard",
            risk="medium",
            ui=False,
            surface="conversation",
            provider="antigravity",
            model="gemini-4-neon",
            effort="high",
            reviewer=None,
            outcome=None,
            findings=None,
            repo="demo",
            provisional=False,
            ref="ORCH-1",
            failure_class=None,
        )
        rc, out = _run(
            orch.log_cmd,
            _Args(
                **base_log,
                role="orchestrator",
                rubric="size=2,uncertainty=1,deps=2,consequences=1,verification=1,coordination=2",
                requested="antigravity:gemini-4-argon@high",
                effective="antigravity:gemini-4-neon@high",
            ),
        )
        self.assertEqual(rc, 0, out)
        lines = out.strip().splitlines()
        self.assertEqual(
            lines[0],
            "warning: effective antigravity:gemini-4-neon@high differs from requested antigravity:gemini-4-argon@high; check the thread settings",
        )
        self.assertTrue(lines[1].startswith("logged select"), out)

        with open(ledger, encoding="utf-8") as fh:
            row = json.loads(fh.read().strip())
        self.assertEqual(row["role"], "orchestrator")
        self.assertEqual(
            row["rubric"],
            {"size": 2, "uncertainty": 1, "deps": 2, "consequences": 1, "verification": 1, "coordination": 2},
        )
        self.assertEqual(row["requested"], "antigravity:gemini-4-argon@high")
        self.assertEqual(row["effective"], "antigravity:gemini-4-neon@high")
        self.assertTrue(row["mismatch"])

        rc_h, out_h = _run(orch.history_cmd, _hist(ledger, assets=self.assets))
        self.assertEqual(rc_h, 0, out_h)
        self.assertIn("role orchestrator", out_h)
        self.assertIn("effective differs", out_h)

        # Implementer role with matching requested/effective omits role label and mismatch
        rc_ok, out_ok = _run(
            orch.log_cmd,
            _Args(
                **{**base_log, "ref": "IMPL-1"},
                role="implementer",
                rubric=None,
                requested="antigravity:gemini-4-neon@high",
                effective="antigravity:gemini-4-neon@high",
            ),
        )
        self.assertEqual(rc_ok, 0, out_ok)
        self.assertNotIn("warning:", out_ok)
        rc_h2, out_h2 = _run(orch.history_cmd, _hist(ledger, assets=self.assets, ref="IMPL-1"))
        self.assertEqual(rc_h2, 0, out_h2)
        self.assertNotIn("role implementer", out_h2)
        self.assertNotIn("effective differs", out_h2)

        # Validation failures
        for bad_kw in (
            {"rubric": "size=2,uncertainty=1"},
            {"rubric": "size=3,uncertainty=1,deps=2,consequences=1,verification=1,coordination=2"},
            {"requested": "no-provider@high"},
            {"effective": "codex:gpt-6-2-sol"},
        ):
            rc_b, _ = _run(orch.log_cmd, _Args(**{**base_log, "role": None, "rubric": None, "requested": None, "effective": None, **bad_kw}))
            self.assertEqual(rc_b, 1, bad_kw)

    def test_log_requested_effective_normalization_and_select_format(self):
        ledger = os.path.join(self.tmp.name, "norm-ledger.jsonl")
        rc, out = _run(
            orch.log_cmd,
            _Args(
                assets=self.assets, ledger=ledger, now="2026-11-20T21:00:00Z", event="select",
                complexity="hard", risk="low", ui=False, surface="conversation",
                provider="claudeAgent", model="claude-opus-5-5", effort="high",
                reviewer=None, outcome=None, findings=None, repo="demo", provisional=False,
                ref="NORM-1", failure_class=None, role=None, rubric=None,
                requested="claudeAgent/claude-opus-5-5 @ high",
                effective="ClaudeAgent:Claude Opus 5.5@HIGH",
            ),
        )
        self.assertEqual(rc, 0, out)
        self.assertIn("warning: effective ClaudeAgent:", out)
        with open(ledger, encoding="utf-8") as fh:
            row = json.loads(fh.read().strip())
        self.assertEqual(row["role"], "implementer")
        self.assertEqual(row["requested"], "claudeAgent:claude-opus-5-5@high")  # the provider id stays verbatim
        self.assertEqual(row["effective"], "ClaudeAgent:claude-opus-5-5@high")
        self.assertTrue(row["mismatch"])  # the provider instance is an exact harness ID
