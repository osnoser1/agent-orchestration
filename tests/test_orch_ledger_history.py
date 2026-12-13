import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)
from tests._isolation import isolate_module, run_cli  # noqa: E402
from tests._orch_test_support import ORCH, _Args, _hist, _run, _write, orch  # noqa: E402

setUpModule = isolate_module


class TestHistoryCommand(unittest.TestCase):
    """`orch.py history` answers which-model / which-reviewer / outcome / follow-up questions from the ledger and assets."""

    ENTRIES = [
        {"event": "select", "ref": "PR-1", "provider": "claude", "model": "claude-opus-5-5", "effort": "high", "reviewer": None, "provisional": True},
        {"event": "select", "provider": "codex", "model": "gpt-6-2-sol", "effort": "low"},  # no ref: not listed, counted
        {"event": "complete", "ref": "PR-1", "provider": "claude", "model": "claude-opus-5-5", "effort": "high",
         "reviewer": "codex:gpt-6-2-sol", "outcome": "ok", "findings": 2},
        {"event": "select", "ref": "PR-2", "provider": "codex", "model": "gpt-6-2-sol", "effort": "high", "reviewer": None},
        {"event": "complete", "ref": "PR-2", "provider": "codex", "model": "gpt-6-2-sol", "effort": "high", "outcome": "failed",
         "failure_class": "context-cap"},
    ]

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ledger = os.path.join(tmp.name, "ledger.jsonl")
        self.assets = os.path.join(tmp.name, "assets.yaml")
        self.write_ledger(self.ENTRIES)
        _write(self.assets, "version: 1\nproviders:\n  - id: claude\nfollowups:\n  - kind: resume\n    ref: PR-2\n    needs: T3\n"
                            "  - kind: ui-review\n    ref: PR-9\n    needs: any\n")

    def write_ledger(self, entries):
        _write(self.ledger, "".join(json.dumps(e) + "\n" for e in entries) + "not json\n[1]\n")

    def history(self, **kw):
        rc, out = _run(orch.history_cmd, _hist(self.ledger, **{"assets": self.assets, **kw}))
        return rc, out.rstrip("\n").split("\n")

    def test_one_line_per_ref_most_recent_first_with_a_summary(self):
        rc, lines = self.history()
        self.assertEqual(rc, 0)
        self.assertEqual(lines, [
            "PR-2: codex:gpt-6-2-sol @ high; reviewer none; failed (context-cap); pending resume",
            "PR-1: claude:claude-opus-5-5 @ high; reviewer codex:gpt-6-2-sol; ok, 2 finding(s); provisional",
            "PR-9: no ledger entry; pending ui-review",
            "ok: 3 ref(s); 2 pending follow-up(s); 1 ledger entry has no ref (log with --ref to track them)",
        ])

    def test_history_groups_new_and_archived_legacy_rows_by_skill_version(self):
        self.write_ledger([{"event": "gate", "ref": "PR-1"}])
        os.replace(self.ledger, self.ledger + ".archive-0000000000000001")
        orch._append_ledger(self.ledger, {"event": "gate", "ref": "PR-1"})
        with open(Path(ORCH).parents[1] / "SKILL.md", encoding="utf-8") as skill:
            version = next(line.split('"')[1] for line in skill if line.startswith("  version:"))
        result = run_cli(ORCH, "history", "--by-skill-version", "--assets", self.assets,
                         text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), [
            f"{version}: 1 event(s)",
            "unknown: 1 event(s)",
            "ok: 2 event(s) across 2 skill version(s)",
        ])

    def test_history_sorts_skill_versions_numerically_with_unknown_last(self):
        self.write_ledger([{"event": "gate", "skill_version": version} for version in ("0.100.0", "invalid", "0.82.3")])
        result = run_cli(ORCH, "history", "--by-skill-version", "--ledger", self.ledger,
                         text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), [
            "0.82.3: 1 event(s)",
            "0.100.0: 1 event(s)",
            "unknown: 1 event(s)",
            "ok: 3 event(s) across 3 skill version(s)",
        ])

    def test_other_role_select_keeps_the_implementer_attempt(self):
        self.write_ledger([
            {"event": "select", "ref": "PR-42", "provider": "claude", "model": "claude-opus-5-5", "effort": "high"},
            {"event": "complete", "ref": "PR-42", "provider": "claude", "model": "claude-opus-5-5", "effort": "high",
             "outcome": "ok", "findings": 1},
            {"event": "select", "ref": "PR-42", "role": "reviewer", "provider": "codex", "model": "gpt-6-2-sol", "effort": "high"},
        ])
        _, lines = self.history(ref="PR-42")
        self.assertEqual(lines, [
            "PR-42: codex:gpt-6-2-sol @ high; reviewer none; open; role reviewer",
            "PR-42: claude:claude-opus-5-5 @ high; reviewer none; ok, 1 finding(s)",
            "ok: 1 ref(s); 0 pending follow-up(s)",
        ])
        _, lines = self.history(ref="PR-42", role="implementer")
        self.assertEqual(lines[0], "PR-42: claude:claude-opus-5-5 @ high; reviewer none; ok, 1 finding(s)")
        self.assertEqual(lines[-1], "ok: 1 ref(s); 0 pending follow-up(s)")

    def test_last_counts_refs_not_role_lines(self):
        self.write_ledger([
            {"event": "select", "ref": "PR-41", "provider": "codex", "model": "gpt-6-2-sol", "effort": "low"},
            {"event": "select", "ref": "PR-42", "provider": "claude", "model": "claude-opus-5-5", "effort": "high"},
            {"event": "select", "ref": "PR-42", "role": "reviewer", "provider": "codex", "model": "gpt-6-2-sol", "effort": "high"},
        ])
        _, lines = self.history(last=1)
        self.assertEqual([l.split(";")[0] for l in lines[:-1]], ["PR-42: codex:gpt-6-2-sol @ high", "PR-42: claude:claude-opus-5-5 @ high"])
        self.assertTrue(lines[-1].startswith("ok: 1 ref(s);"))
        _, lines = self.history(last=2)
        self.assertEqual(len(lines) - 1, 3)
        self.assertTrue(lines[-1].startswith("ok: 2 ref(s);"))

    def test_ref_filter_and_last(self):
        _, lines = self.history(ref="PR-1")
        self.assertEqual([l.split(":")[0] for l in lines], ["PR-1", "ok"])
        self.assertEqual(lines[-1], "ok: 1 ref(s); 0 pending follow-up(s)")
        _, lines = self.history(last=1)
        self.assertEqual(lines[0].split(":")[0], "PR-2")
        self.assertEqual(lines[-1].split(";")[0], "ok: 1 ref(s)")

    def test_open_item_has_no_outcome_yet(self):
        self.write_ledger(self.ENTRIES[:1])
        _, lines = self.history()
        self.assertEqual(lines[0], "PR-1: claude:claude-opus-5-5 @ high; reviewer none; open; provisional")

    def test_a_new_select_starts_a_clean_attempt(self):
        retry = {"event": "select", "ref": "PR-2", "provider": "claude", "model": "claude-sonnet-5-5", "effort": "low"}
        self.write_ledger(self.ENTRIES + [retry])
        _, lines = self.history(ref="PR-2")
        self.assertEqual(lines[0], "PR-2: claude:claude-sonnet-5-5 @ low; reviewer none; open; pending resume")
        self.write_ledger(self.ENTRIES + [dict(retry, reviewer="codex:gpt-6-2-sol")])  # a select may carry its own reviewer
        self.assertIn("reviewer codex:gpt-6-2-sol; open", self.history(ref="PR-2")[1][0])

    def test_last_counts_pending_follow_ups_only_for_the_shown_refs(self):
        _, lines = self.history(last=1)  # PR-2 only; PR-9's follow-up is not shown
        self.assertEqual(lines[-1], "ok: 1 ref(s); 1 pending follow-up(s); 1 ledger entry has no ref (log with --ref to track them)")

    def test_ledger_refs_are_cleaned_when_read(self):
        self.write_ledger([{"event": "select", "ref": "/home/someone/work/PR-1", "provider": "p", "model": "m", "effort": "high"}])
        _, lines = self.history()
        self.assertTrue(lines[0].startswith("PR-1: p:m @ high"), lines)
        self.assertNotIn("/home", "\n".join(lines))

    def test_provisional_flag_help_says_when_to_use_it(self):
        sub = next(a for a in orch.build_parser()._actions if a.dest == "cmd").choices["log"]
        text = next(a.help for a in sub._actions if "--provisional" in a.option_strings)
        self.assertIn("below the required tier", text)

    def test_unknown_ref_is_an_error_with_an_action(self):
        rc, lines = self.history(ref="PR-404")
        self.assertEqual(rc, 1)
        self.assertEqual(lines[0], "error: no ledger entry or follow-up for ref PR-404")
        self.assertRegex(lines[-1], r"^error: 1 problem\(s\); action: ")

    def test_missing_ledger_and_assets_is_an_empty_ok(self):
        with tempfile.TemporaryDirectory() as tmp:
            rc, out = _run(orch.history_cmd, _hist(os.path.join(tmp, "none.jsonl"), assets=os.path.join(tmp, "none.yaml")))
        self.assertEqual((rc, out), (0, "ok: 0 ref(s); 0 pending follow-up(s)\n"))

    def test_compact_caps_the_list_and_full_shows_all(self):
        self.write_ledger([{"event": "select", "ref": "item-%02d" % i, "provider": "p", "model": "m", "effort": "high"} for i in range(25)])
        _, lines = self.history(full=False)
        self.assertEqual(len(lines), 12)  # 10 refs, the `… N more` line, the summary
        self.assertEqual(lines[10], "… 17 more (rerun with --full)")
        _, lines = self.history(full=True)
        self.assertEqual(len(lines), 28)  # 25 refs, the PR-2 and PR-9 follow-ups (no ledger entry), then the summary

    def test_ledger_privacy_paths_in_refs_are_already_stripped(self):
        self.write_ledger([{"event": "select", "ref": "PR-1", "provider": "p", "model": "m", "effort": "high"}])
        _, lines = self.history(ref="/home/someone/work/PR-1")
        self.assertTrue(lines[0].startswith("PR-1: "), lines)


class TestLedgerQualityHistory(unittest.TestCase):
    PROVIDERS = (
        "providers:\n"
        "  - id: antigravity\n    status: ok\n"
        "  - id: claude\n    status: ok\n"
        "  - id: claudeAgent\n    status: ok\n"
        "  - id: codex\n    status: ok\n"
    )

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.assets = os.path.join(self.dir, "assets.yaml")
        self.ledger = os.path.join(self.dir, "ledger.jsonl")
        _write(self.assets, "version: 1\n" + self.PROVIDERS)

    def rows(self):
        if not os.path.exists(self.ledger):
            return []
        with open(self.ledger, encoding="utf-8") as fh:
            return [json.loads(line) for line in fh if line.strip()]

    def seed(self, *entries):
        with open(self.ledger, "a", encoding="utf-8") as fh:
            for e in entries:
                fh.write(json.dumps(e) + "\n")

    def by(self, role="implementer", by="model,effort", full=False, **kw):
        rc, out = _run(orch.history_cmd, _Args(ledger=self.ledger, assets=self.assets, ref=None, last=None, now="2026-11-20T21:00:00Z",
                                               full=full, role=role, by=by, **kw))
        return rc, out.rstrip("\n").split("\n")

    def test_log_records_unflagged_only_when_given(self):
        args = dict(assets=self.assets, ledger=self.ledger, now="2026-11-20T21:00:00Z", event=None, complexity="hard", risk="high",
                    ui=False, provider="codex", model="gpt-6-2-sol", effort="high", reviewer=None, outcome="ok", findings=4,
                    repo="demo", provisional=False, role="orchestrator", rubric=None, requested=None, effective=None)
        self.assertEqual(_run(orch.log_cmd, _Args(**args, unflagged=3))[0], 0)
        self.assertEqual(_run(orch.log_cmd, _Args(**args))[0], 0)
        rows = self.rows()
        self.assertEqual(rows[0]["unflagged"], 3)
        self.assertNotIn("unflagged", rows[1])

    def test_history_by_model_effort_aggregates_attempts(self):
        sol = {"provider": "codex", "model": "gpt-6-2-sol"}
        self.seed(
            {"event": "select", "ref": "PR-1", **sol, "effort": "medium"},
            {"event": "complete", "ref": "PR-1", **sol, "effort": "medium", "outcome": "rework", "findings": 4},
            {"event": "escalate", "ref": "PR-1", "role": "implementer", "from": "codex:gpt-6-2-sol@medium", "to": "codex:gpt-6-2-sol@high", "cause": "rework"},
            {"event": "select", "ref": "PR-1", **sol, "effort": "high"},
            {"event": "complete", "ref": "PR-1", **sol, "effort": "high", "outcome": "ok", "findings": 1},
            {"event": "select", "ref": "PR-2", **sol, "effort": "medium", "role": "implementer"},
            {"event": "complete", "ref": "PR-2", **sol, "effort": "medium", "outcome": "ok", "findings": 0},
            {"event": "select", "ref": "PR-3", "provider": "claude", "model": "Claude Opus 5.5", "effort": "high"},
            {"event": "complete", "ref": "PR-3", "provider": "claude", "model": "claude-opus-5-5", "effort": "high", "outcome": "ok", "findings": 2},
            {"event": "select", "ref": "PR-1", "role": "reviewer", "provider": "claude", "model": "claude-opus-5-5", "effort": "high"},
            {"event": "select", "ref": "PR-1", "role": "orchestrator", "provider": "antigravity", "model": "gemini-4-neon", "effort": "medium"},
            {"event": "complete", "ref": "PR-1", "role": "orchestrator", "provider": "antigravity", "model": "gemini-4-neon", "effort": "medium",
             "outcome": "ok", "findings": 3, "unflagged": 1},
            {"event": "complete", "ref": "PR-4", "provider": "mystery", "model": "m1", "effort": "low", "outcome": "rework"},
        )
        rc, lines = self.by()
        self.assertEqual(rc, 0, lines)
        self.assertEqual(lines, [
            "codex:gpt-6-2-sol@medium: 2 item(s); rework 50%; findings avg 2.0; escalations 1; cost normal",
            "claude:claude-opus-5-5@high: 1 item(s); rework 0%; findings avg 2.0; escalations 0; cost expensive",
            "codex:gpt-6-2-sol@high: 1 item(s); rework 0%; findings avg 1.0; escalations 0; cost normal",
            "mystery:m1@low: 1 item(s); rework 100%; findings avg n/a; escalations 0; cost ?",
            "ok: 4 combination(s) for role implementer",
        ])
        rc, lines = self.by(role="orchestrator")
        self.assertEqual(lines, [
            "antigravity:gemini-4-neon@medium: 1 item(s); rework 0%; findings avg 3.0; unflagged avg 1.0; escalations 0; cost normal",
            "ok: 1 combination(s) for role orchestrator",
        ])

    def test_history_by_caps_and_validates(self):
        self.seed(*({"event": "select", "ref": "item-%02d" % i, "provider": "claude", "model": "m%02d" % i, "effort": "high"} for i in range(15)))
        rc, lines = self.by()
        self.assertEqual(rc, 0, lines)
        self.assertEqual(len(lines), 12)
        self.assertEqual(lines[-2:], ["… 5 more (rerun with --full)", "ok: 15 combination(s) for role implementer"])
        self.assertEqual(len(self.by(full=True)[1]), 16)
        rc, lines = self.by(role=None)
        self.assertEqual(rc, 1, lines)
        self.assertTrue(lines[-1].startswith("error: 1 problem(s); action: rerun history with --role"), lines)
        rc, lines = self.by(by="model")
        self.assertEqual(rc, 1, lines)

    def test_history_by_rework_rate_effortless_rows_and_catalog(self):
        cat = os.path.join(self.dir, "cat.yaml")
        _write(cat, "index_versions: {aa: 1}\nemergency_efforts: [max]\nmodels:\n"
                    "  - {id: m1, name: M1, family: x, cost: cheap, rating: rated, source: aa, scores: {low: 30}}\n")
        self.seed(
            {"event": "complete", "ref": "PR-1", "provider": "p", "model": "m1", "effort": "low", "outcome": "rework"},
            {"event": "select", "ref": "PR-2", "provider": "p", "model": "m1", "effort": "low"},
            {"event": "complete", "ref": "PR-2", "provider": "p", "model": "m1", "effort": "low", "outcome": "failed"},
            {"event": "complete", "ref": "PR-3", "provider": "p", "model": "m1", "effort": "low", "outcome": "ok"},
            {"event": "select", "ref": "PR-4", "provider": "p", "model": "m1"},
        )
        rc, lines = self.by(catalog=cat)
        self.assertEqual(rc, 0, lines)
        self.assertEqual(lines, [
            "p:m1@low: 3 item(s); rework 50%; findings avg n/a; escalations 0; cost cheap",
            "p:m1@?: 1 item(s); rework n/a; findings avg n/a; escalations 0; cost cheap",
            "ok: 2 combination(s) for role implementer",
        ])


class TestLedgerLegacyHistory(unittest.TestCase):
    NOW = "2026-11-20T21:00:00Z"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.assets = os.path.join(self.dir, "assets.yaml")
        self.ledger = os.path.join(self.dir, "ledger.jsonl")
        _write(self.assets, "version: 1\nproviders:\n  - id: antigravity\n    status: ok\n  - id: claude\n    status: ok\n  - id: codex\n    status: ok\n")

    def test_f5_history_by_merges_effortless_provider_and_model_spellings(self):
        with open(self.ledger, "w", encoding="utf-8") as fh:
            for row in ({"event": "select", "ref": "PR-1", "provider": "claudeAgent", "model": "Claude Opus 5.5"},
                        {"event": "select", "ref": "PR-2", "provider": "claudeagent", "model": "claude-opus-5-5"}):
                fh.write(json.dumps(row) + "\n")
        rc, out = _run(orch.history_cmd, _Args(ledger=self.ledger, assets=self.assets, ref=None, last=None, now=self.NOW,
                                               full=False, role="implementer", by="model,effort"))
        self.assertEqual(rc, 0, out)
        self.assertIn("claudeagent:claude-opus-5-5@?: 2 item(s)", out)
        self.assertIn("ok: 1 combination(s) for role implementer", out)


class TestLedgerHistoryWithInvalidAssets(unittest.TestCase):
    def cli(self, *args):
        return run_cli(ORCH, *args, text=True, capture_output=True)

    def test_history_tolerates_invalid_assets(self):
        with tempfile.TemporaryDirectory() as tmp:
            assets = Path(tmp, "assets.yaml")
            assets.write_text("providers: [{id: example, policy: low}]\n")
            result = self.cli("history", "--assets", str(assets))
            self.assertEqual(result.returncode, 0, result.stdout)
            self.assertIn("providers[example].policy", result.stdout)
            self.assertIn(f"fix {assets} and rerun", result.stdout)
            result = self.cli("history", "--ref", "missing", "--assets", str(assets))
            self.assertEqual(result.returncode, 1)
            self.assertEqual(result.stdout.count("action:"), 1)
            self.assertIn("rerun history without --ref", result.stdout.splitlines()[-1])
