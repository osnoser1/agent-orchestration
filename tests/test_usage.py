"""Usage configuration, attribution, and ledger options."""

import unittest
from subprocess import PIPE

from tests._isolation import isolate_module, run_cli
from tests._usage_fixture import UsageTestsFixture, ORCH

setUpModule = isolate_module


class UsageTests(UsageTestsFixture, unittest.TestCase):
    def test_old_ledger_input_has_a_read_only_recovery_command(self):
        self.configure(layout="split", retention_enabled=True)
        (self.root / "old ledger").write_bytes(b'{"event":"usage","run_key":"old"}\n')
        rc, out = self.capture("codex", "turn-a", "--input", "old ledger")
        self.assertEqual(rc, 1)
        self.assertIn("old-layout ledger imports", out)
        self.assertIn("orch.py history --ledger 'old ledger'", out)
        self.assertFalse(self.ledger.exists())

    def test_empty_ledger_is_rejected_before_access(self):
        for command in ("usage", "history", "log"):
            for value in ("", "  "):
                with self.subTest(command=command, value=value):
                    args = ("--from", "manual") if command == "usage" else ()
                    result = run_cli(ORCH, command, *args, "--ledger", value, cwd=self.root,
                                     stdout=PIPE, stderr=PIPE, text=True)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("error:", result.stdout)
                    self.assertIn("action:", result.stdout)
                    self.assertIn("--ledger", result.stdout)
                    self.assertFalse(self.ledger.exists())

    def test_empty_file_and_directory_options(self):
        for args, flag in (
            (("usage", "--from", "claude", "--sessions", " "), "--sessions"),
            (("usage", "--from", "claude", "--map-from", "t3", ""), "--map-from"),
            (("usage", "--from", "claude", "--repo= "), "--repo"),
            (("usage", "--from", "manual", "--ledger", "", "--ledger", str(self.ledger)), "--ledger"),
            (("snapshot", "--from", "t3", "fixture.json", "--out", ""), "--out"),
            (("board", "--publish", " "), "--publish"),
            (("log", "--repo-dir", ""), "--repo-dir"),
            (("log", "--event", "friction", "--repo-dir", " "), "--repo-dir"),
        ):
            with self.subTest(flag=flag):
                result = run_cli(ORCH, *args, cwd=self.root, stdout=PIPE, stderr=PIPE, text=True)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn(f"error: {flag}", result.stdout)
                self.assertIn("action:", result.stdout.splitlines()[-1])

    def test_opt_in_and_legacy_history(self):
        self.configure(usage_enabled=False)
        rc, out = self.capture("codex", "turn-a", "--input", "missing-file")
        self.assertEqual(rc, 0, out)
        self.assertIn("disabled", out)
        self.assertFalse(self.ledger.exists())
        self.configure()
        self.ledger.write_text('{"event":"complete","repo":"example","ref":"PR-1","outcome":"ok"}\n', encoding="utf-8")
        rc, out = self.capture("manual", "turn-a")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.rows()[-1]["usage"]["input_tokens"], {"provenance": "unknown"})
        rc, out = self.run_cli("history")
        self.assertEqual(rc, 0, out)
        self.assertIn("PR-1", out)
        self.assertNotIn("unreferenced", out)
        rc, out = self.run_cli("ledger-check")
        self.assertEqual(rc, 0, out)
        self.assertNotIn("suspicious repo", out)

    def test_explicit_attribution_and_refresh_source_error(self):
        rc, out = self.capture("manual", "after", "--refresh-from", "typo:before")
        self.assertEqual(rc, 1, out)
        self.assertIn("--refresh-from source must be codex, manual, or t3", out)
        for missing in ("codex", "codex:", ""):
            with self.subTest(missing=missing):
                rc, out = self.capture("manual", "after", "--refresh-from", missing)
                self.assertEqual(rc, 1, out)
                self.assertIn("--refresh-from SOURCE:ID", out)
        rc, out = self.capture("manual", "before", "--ref", "PR-3", "--model", "engine-a")
        self.assertEqual(rc, 0, out)
        entry, = self.rows()
        self.assertEqual((entry["ref"], entry["model"]), ("PR-3", "engine-a"))

    def test_project_can_restrict_user_opt_in(self):
        policy = self.root / "AGENTS.md"
        policy.write_text('## Orchestration\n- Ledger: {"usage_enabled": true}\n', encoding="utf-8")
        self.configure(usage_enabled=False)
        rc, out = self.capture("manual", "turn-a")
        self.assertEqual(rc, 0, out)
        self.assertIn("disabled", out)
        self.assertFalse(self.ledger.exists())

        policy.write_text('## Orchestration\n- Ledger: {"usage_enabled": false}\n', encoding="utf-8")
        self.configure()
        rc, out = self.capture("manual", "turn-a")
        self.assertEqual(rc, 0, out)
        self.assertIn("repo Ledger policy", out)
        self.assertFalse(self.ledger.exists())

        policy.write_text('## Orchestration\n- Ledger: {"usage_max_rows": 1}\n', encoding="utf-8")
        self.assertEqual(self.capture("manual", "turn-a")[0], 0)
        self.assertEqual(self.capture("manual", "turn-b")[0], 1)
        self.assertEqual(len(self.rows()), 1)

    def test_bounds_and_duplicate_across_archives(self):
        self.configure(usage_max_rows=1, usage_source_bytes=8)
        path = self.root / "oversize.json"
        path.write_text('{"recentRuns":[]}', encoding="utf-8")
        rc, out = self.capture("t3", "turn-a", "--input", str(path))
        self.assertEqual(rc, 1, out)
        self.assertIn("usage_source_bytes", out)
        self.assertNotIn(str(path), out)
        self.assertFalse(self.ledger.exists())
        self.assertEqual(self.capture("manual", "turn-a")[0], 0)
        self.ledger.rename(str(self.ledger) + ".archive-0000000000000001")
        self.assertEqual(self.capture("manual", "turn-a")[0], 0)
        rc, out = self.capture("manual", "turn-b")
        self.assertEqual(rc, 1, out)
        self.assertIn("usage_max_rows", out)
        self.assertFalse(self.ledger.exists())
