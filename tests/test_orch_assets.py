"""Harness assets and catalog tests."""

import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path

from tests._isolation import isolate_module, run_cli
from tests._output_contract import Case, ORCH_FINAL, assert_contract, run
from tests._orch_test_support import CATALOG_PATH, ORCH, _Args, _run, _write, orch

setUpModule = isolate_module


class TestCheckExtensions(unittest.TestCase):
    def test_unknown_preference_keys_report_a_single_repair(self):
        cases = (
            ("preferences: {low_treshold: 85}", "preferences", "low_treshold", "low_threshold"),
            ("preferences: {select: {early_handback_limt: 2}}",
             "preferences.select", "early_handback_limt", "early_handback_limit"),
            ("harnesses: {local: {preferences: {select: {count_design_block: true}}}}",
             "harnesses.local.preferences.select", "count_design_block", "count_design_blocks"),
            ("preferences: {select: {measured_cost: {min_item: 5}}}",
             "preferences.select.measured_cost", "min_item", "min_items"),
            ("preferences: {retro: {min_gap_hour: 6}}",
             "preferences.retro", "min_gap_hour", "min_gap_hours"),
        )
        with tempfile.TemporaryDirectory() as tmp:
            assets = Path(tmp) / "assets.yaml"
            for contents, namespace, key, correction in cases:
                with self.subTest(key=key):
                    assets.write_text(contents + "\n", encoding="utf-8")
                    result = run_cli(ORCH, "check", "--assets", str(assets), capture_output=True, text=True)
                    self.assertEqual(result.returncode, 1, result)
                    actions = [line for line in result.stdout.splitlines() if line.startswith("action:")]
                    self.assertEqual(actions, [result.stdout.splitlines()[-1]])
                    self.assertIn(f"rename unknown key {key!r} to {correction!r} under {namespace} in {assets}",
                                  actions[0])
                    assets.write_text(contents.replace(key, correction) + "\n", encoding="utf-8")
                    repaired = run_cli(ORCH, "check", "--assets", str(assets), capture_output=True, text=True)
                    self.assertEqual(repaired.returncode, 0, repaired)

    def test_unknown_preferences_preserve_registered_values_and_free_form_keys(self):
        with tempfile.TemporaryDirectory() as tmp:
            assets = Path(tmp) / "assets.yaml"
            contents = (
                "preferences:\n"
                "  ledger: {repo_aliases: {old-worktree: example/project}}\n"
                "  select: {early_handback_limit: 3, early_handback_limt: 2}\n"
            )
            assets.write_text(contents, encoding="utf-8")
            result = run_cli(ORCH, "check", "--assets", str(assets), capture_output=True, text=True)
            self.assertEqual(result.returncode, 1, result)
            action = result.stdout.splitlines()[-1]
            self.assertIn("reconcile key 'early_handback_limt' under preferences.select", action)
            self.assertIn("'early_handback_limit' already exists", action)
            assets.write_text(contents.replace(", early_handback_limt: 2", ""), encoding="utf-8")
            repaired = run_cli(ORCH, "check", "--assets", str(assets), capture_output=True, text=True)
            self.assertEqual(repaired.returncode, 0, repaired)

    def test_misplaced_and_ambiguous_preferences_preserve_values(self):
        cases = (
            ("max_rounds", "move key 'max_rounds' to preferences.review"),
            ("count_design_blocks", "move key 'count_design_blocks' to preferences.select"),
            ("usage_enabled", "move key 'usage_enabled' to preferences.ledger"),
            ("review.max_rounds", "move key 'review.max_rounds' to preferences.review"),
            ("approved", "approved_emergency, approved_fast"),
            ("language", "board.language, owner_language"),
            ("threshold", "exhausted_threshold, low_threshold"),
            ("xyz", "valid keys:"),
        )
        with tempfile.TemporaryDirectory() as tmp:
            assets = Path(tmp) / "assets.yaml"
            for key, repair in cases:
                with self.subTest(key=key):
                    assets.write_text(f"preferences: {{{key!r}: 3}}\n", encoding="utf-8")
                    result = run_cli(ORCH, "check", "--assets", str(assets), capture_output=True, text=True)
                    self.assertEqual(result.returncode, 1, result)
                    action = result.stdout.splitlines()[-1]
                    self.assertIn(repair, action)
                    if key != "xyz":
                        self.assertNotIn("remove", action)
                    else:
                        self.assertIn("remove unknown key 'xyz'", action)

    def test_two_typos_for_one_preference_do_not_suggest_overwriting(self):
        with tempfile.TemporaryDirectory() as tmp:
            assets = Path(tmp) / "assets.yaml"
            assets.write_text(
                "preferences: {select: {count_design_block: true, count_design_bloks: false}}\n",
                encoding="utf-8",
            )
            result = run_cli(ORCH, "check", "--assets", assets.name, cwd=tmp, capture_output=True, text=True)
            self.assertEqual(result.returncode, 1, result)
            action = result.stdout.splitlines()[-1]
            self.assertIn("rename unknown key 'count_design_block' to 'count_design_blocks'", action)
            self.assertIn("reconcile key 'count_design_bloks' under preferences.select", action)

    def test_unknown_preference_action_is_bounded_and_shows_value_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            assets = Path(tmp) / "assets.yaml"
            oversized_key = "aaa" + "x" * 4000
            assets.write_text(
                f"preferences: {{{oversized_key}: 1, bbb: 1, ccc: 1, ddd: 1, low_threshold: -1}}\n",
                encoding="utf-8",
            )
            case = Case(["check", "--assets", str(assets)], 3, ORCH_FINAL, rc=1,
                        shows=("error: assets preferences.low_threshold:", "…", "(+"))
            compact, full = run(ORCH, case)
            assert_contract(self, case, *compact, *full)
            self.assertNotIn(oversized_key, compact[1][-1])
            self.assertIn("more; rerun orch.py check)", compact[1][-1])

    def test_invalid_provider_shapes_report_paths_and_action(self):
        cases = (
            ("{foo: {}}", ("providers: expected a list",)),
            ("invalid", ("providers: expected a list",)),
            ('[invalid, {id: example, status: ok}, 42]',
             ("providers[0]: expected a mapping", "providers[2]: expected a mapping")),
        )
        with tempfile.TemporaryDirectory() as tmp:
            assets = Path(tmp) / "assets.yaml"
            for providers, diagnostics in cases:
                assets.write_text(f"version: 1\nproviders: {providers}\n", encoding="utf-8")
                for command, flags in (("check", ()), ("select", ("--available", "codex:gpt-6-2-sol", "--complexity", "standard", "--risk", "low"))):
                    with self.subTest(providers=providers, command=command):
                        result = run_cli(ORCH, command, "--assets", str(assets), *flags,
                                         capture_output=True, text=True)
                        self.assertNotIn("Traceback", result.stderr)
                        self.assertEqual(result.returncode, 1)
                        for diagnostic in diagnostics:
                            self.assertIn(f"{assets}: {diagnostic}", result.stdout)
                        self.assertIn(
                            f'action: in {assets}, write providers as a list of mappings ("- id: <provider>") and rerun',
                            result.stdout,
                        )

    def test_provider_shape_is_validated_before_harness_offer_filtering(self):
        with tempfile.TemporaryDirectory() as tmp:
            assets = Path(tmp) / "assets.yaml"
            assets.write_text(
                "version: 1\nproviders: invalid\nharnesses:\n  local:\n    providers: {example: {}}\n",
                encoding="utf-8",
            )
            brief = Path(tmp) / "brief.md"
            brief.write_text("GOAL: verify discovery.\n", encoding="utf-8")
            spec = Path(tmp) / "task.launch.yaml"
            spec.write_text(
                "version: 1\nrole: orchestrator\ntitle: Test\nrepo: example/project\nbrief: brief.md\n"
                "rubric: {size: 2, uncertainty: 1, deps: 2, consequences: 1, verification: 1, coordination: 2}\n"
                "ladder: auto\nworkspace: {strategy: worktree, base: origin/main, children: shared}\n",
                encoding="utf-8",
            )
            task_flags = ("--complexity", "standard", "--risk", "low")
            for command in (
                ("select", *task_flags),
                ("launch", str(spec), "--no-probe"),
                ("defer", "--ref", "demo", *task_flags),
            ):
                with self.subTest(command=command[0]):
                    result = run_cli(
                        ORCH, "--harness", "local", *command, "--assets", str(assets),
                        "--available", "codex:gpt-6-2-sol", capture_output=True, text=True,
                    )
                    self.assertEqual(result.returncode, 1, result)
                    self.assertIn(f"{assets}: providers: expected a list", result.stdout)

    def test_empty_provider_mapping_is_accepted(self):
        with tempfile.TemporaryDirectory() as tmp:
            assets = Path(tmp) / "assets.yaml"
            assets.write_text("version: 1\nproviders: {}\n", encoding="utf-8")
            result = run_cli(ORCH, "check", "--assets", str(assets), capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result)

    def test_failure_reports_invalid_provider_shape(self):
        with tempfile.TemporaryDirectory() as tmp:
            assets = Path(tmp) / "assets.yaml"
            assets.write_text("version: 1\nproviders: [invalid]\n", encoding="utf-8")
            result = run_cli(
                ORCH, "failure", "context length exceeded", "--ref", "demo", "--role", "implementer",
                "--assets", str(assets), "--provider", "codex", "--dry-run",
                capture_output=True, text=True,
            )
            self.assertEqual(result.returncode, 1, result)
            self.assertIn(f"{assets}: providers[0]: expected a mapping", result.stdout)
            self.assertEqual(result.stderr, "")

    def test_failure_preserves_recovery_with_invalid_provider_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            assets = Path(tmp) / "assets.yaml"
            assets.write_text("version: 1\nproviders: [{id: codex, status: paused}]\n", encoding="utf-8")
            result = run_cli(
                ORCH, "failure", "context length exceeded", "--ref", "demo", "--role", "implementer",
                "--assets", str(assets), "--provider", "codex", "--dry-run",
                capture_output=True, text=True,
            )
            self.assertEqual(result.returncode, 0, result)
            self.assertIn("action: confirm the old child stopped", result.stdout)

    def test_check_validates_ui_fallback_new_conversations_and_followups(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = os.path.join(tmp, "bad.yaml")
            with open(bad, "w", encoding="utf-8") as fh:
                fh.write(
                    "version: 1\n"
                    "preferences:\n"
                    "  ui_fallback: maybe\n"
                    "  new_conversations: always\n"
                    "providers: []\n"
                )
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = orch.check(_Args(assets=bad, catalog=CATALOG_PATH, now="2026-11-20T21:00:00Z", lockfile=""))
            self.assertEqual(rc, 1)
            self.assertIn("ui_fallback", buf.getvalue())
            self.assertIn("new_conversations", buf.getvalue())

            good = os.path.join(tmp, "good.yaml")
            with open(good, "w", encoding="utf-8") as fh:
                fh.write(
                    "version: 1\n"
                    "preferences:\n"
                    "  ui_fallback: ask\n"
                    "  new_conversations: allow\n"
                    "providers: []\n"
                    "followups:\n"
                    "  - kind: ui-review\n"
                    '    ref: "PR #1"\n'
                    "    needs: ui-ux-review\n"
                    "    after: 2026-11-23T08:00:00+00:00\n"
                )
            buf2 = io.StringIO()
            with contextlib.redirect_stdout(buf2):
                rc2 = orch.check(_Args(assets=good, catalog=CATALOG_PATH, now="2026-11-20T21:00:00Z", lockfile=""))
            self.assertEqual(rc2, 0)

    def test_check_suggests_update_when_lockfile_stale(self):
        with tempfile.TemporaryDirectory() as tmp:
            assets_path = os.path.join(tmp, "assets.yaml")
            with open(assets_path, "w", encoding="utf-8") as fh:
                fh.write("version: 1\nproviders: []\n")
            lock_path = os.path.join(tmp, ".skill-lock.json")
            with open(lock_path, "w", encoding="utf-8") as fh:
                json.dump(
                    {
                        "version": 3,
                        "skills": {
                            "agent-orchestration": {
                                "source": "swarm-ax/agent-orchestration",
                                "updatedAt": "2026-11-01T12:00:00Z",
                            }
                        },
                    },
                    fh,
                )
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = orch.check(
                    _Args(assets=assets_path, catalog=CATALOG_PATH, now="2026-11-20T21:00:00Z", lockfile=lock_path)
                )
            self.assertEqual(rc, 0)
            self.assertIn("npx skills update agent-orchestration", buf.getvalue())

            # Fresh lockfile -> no update suggestion
            with open(lock_path, "w", encoding="utf-8") as fh:
                json.dump(
                    {
                        "version": 3,
                        "skills": {
                            "agent-orchestration": {
                                "source": "swarm-ax/agent-orchestration",
                                "updatedAt": "2026-11-19T12:00:00Z",
                            }
                        },
                    },
                    fh,
                )
            buf_fresh = io.StringIO()
            with contextlib.redirect_stdout(buf_fresh):
                rc_fresh = orch.check(
                    _Args(assets=assets_path, catalog=CATALOG_PATH, now="2026-11-20T21:00:00Z", lockfile=lock_path)
                )
            self.assertEqual(rc_fresh, 0)
            self.assertNotIn("npx skills update", buf_fresh.getvalue())

    def test_check_validates_catalog_aliases_and_rejects_bare_provider_followup(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad_cat = os.path.join(tmp, "bad_catalog.yaml")
            with open(bad_cat, "w", encoding="utf-8") as fh:
                fh.write(
                    "version: 1\n"
                    "models:\n"
                    "  - id: test-model\n"
                    "    name: Test Model\n"
                    "    family: google\n"
                    "    cost: normal\n"
                    "    rating: unrated\n"
                    "    aliases: not-a-list\n"
                )
            bad_assets = os.path.join(tmp, "bad_assets.yaml")
            with open(bad_assets, "w", encoding="utf-8") as fh:
                fh.write(
                    "version: 1\n"
                    "providers: []\n"
                    "followups:\n"
                    "  - kind: resume\n"
                    '    ref: "b1"\n'
                    "    needs: provider:claude-extra\n"
                )
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = orch.check(_Args(assets=bad_assets, catalog=bad_cat, now="2026-11-20T21:00:00Z", lockfile=""))
            self.assertEqual(rc, 1)
            self.assertIn("aliases", buf.getvalue())
            self.assertIn("provider:claude-extra", buf.getvalue())

    def test_check_validates_design_checkpoints_and_evidence_preferences(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = os.path.join(tmp, "bad.yaml")
            with open(bad, "w", encoding="utf-8") as fh:
                fh.write(
                    "version: 1\n"
                    "preferences:\n"
                    "  design_checkpoints: auto\n"
                    "  evidence: true\n"
                    "providers: []\n"
                )
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = orch.check(_Args(assets=bad, catalog=CATALOG_PATH, now="2026-11-20T21:00:00Z", lockfile=""))
            self.assertEqual(rc, 1)
            self.assertIn("design_checkpoints", buf.getvalue())
            self.assertIn("evidence", buf.getvalue())

            good = os.path.join(tmp, "good.yaml")
            with open(good, "w", encoding="utf-8") as fh:
                fh.write(
                    "version: 1\n"
                    "preferences:\n"
                    "  design_checkpoints: delegate\n"
                    '  evidence: "red-green tests; skip recordings unless UI task"\n'
                    "providers: []\n"
                )
            buf2 = io.StringIO()
            with contextlib.redirect_stdout(buf2):
                rc2 = orch.check(_Args(assets=good, catalog=CATALOG_PATH, now="2026-11-20T21:00:00Z", lockfile=""))
            self.assertEqual(rc2, 0)

    def test_check_validates_below_tier_preference(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = os.path.join(tmp, "bad.yaml")
            with open(bad, "w", encoding="utf-8") as fh:
                fh.write("version: 1\npreferences:\n  below_tier: skip\nproviders: []\n")
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = orch.check(_Args(assets=bad, catalog=CATALOG_PATH, now="2026-11-20T21:00:00Z", lockfile=""))
            self.assertEqual(rc, 1)
            self.assertIn("preferences.below_tier", buf.getvalue())

            for valid in ("stage", "wait", "proceed"):
                good = os.path.join(tmp, f"good-{valid}.yaml")
                with open(good, "w", encoding="utf-8") as fh:
                    fh.write(f"version: 1\npreferences:\n  below_tier: {valid}\nproviders: []\n")
                buf_ok = io.StringIO()
                with contextlib.redirect_stdout(buf_ok):
                    rc_ok = orch.check(
                        _Args(assets=good, catalog=CATALOG_PATH, now="2026-11-20T21:00:00Z", lockfile="")
                    )
                self.assertEqual(rc_ok, 0)

    def test_f3_check_handles_missing_assets_and_validates_pay_per_use(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = os.path.join(tmp, "missing.yaml")
            rc, out = _run(orch.check, _Args(assets=missing, catalog=CATALOG_PATH, now="2026-11-20T21:00:00Z", lockfile=""))
            self.assertEqual(rc, 0, out)
            self.assertIn("no assets file", out)
            bad = os.path.join(tmp, "bad.yaml")
            _write(bad, "version: 1\npreferences:\n  pay_per_use: bogus\nproviders: []\n")
            rc_bad, out_bad = _run(orch.check, _Args(assets=bad, catalog=CATALOG_PATH, now="2026-11-20T21:00:00Z", lockfile=""))
            self.assertEqual(rc_bad, 1)
            self.assertIn("preferences.pay_per_use", out_bad)
            _write(bad, "version: 1\npreferences:\n  usage_cache_ttl_seconds: -1\nproviders: []\n")
            rc_ttl, out_ttl = _run(orch.check, _Args(assets=bad, catalog=CATALOG_PATH, now="2026-11-20T21:00:00Z", lockfile=""))
            self.assertEqual(rc_ttl, 1)
            self.assertIn("preferences.usage_cache_ttl_seconds", out_ttl)

    def test_f4_check_requires_numeric_scores_for_estimated_rating(self):
        with tempfile.TemporaryDirectory() as tmp:
            cat = orch.load_file(CATALOG_PATH)
            ap = os.path.join(tmp, "assets.yaml")
            _write(ap, "version: 1\nproviders: []\n")
            _write(
                os.path.join(tmp, "catalog.local.yaml"),
                "models:\n  - id: new-model-x\n    name: New Model X\n    family: openai\n    cost: normal\n    rating: estimated\n",
            )
            rc, out = _run(orch.check, _Args(assets=ap, catalog=CATALOG_PATH, now="2026-11-20T21:00:00Z", lockfile=""))
            self.assertEqual(rc, 1, out)
            self.assertIn("new-model-x: estimated needs numeric scores", out)
            self.assertTrue(cat["models"])

    def test_check_validates_orchestrator_prefs_and_catalog_coordinator(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        good = os.path.join(tmp.name, "good-orch.yaml")
        _write(
            good,
            "version: 1\n"
            "preferences:\n"
            "  orchestrator:\n"
            "    tiers: {0: T1, 1: T2, 2: T3}\n"
            "    max_effort: high\n"
            "    defaults: {codex: medium, claude: high}\n"
            "    ladder: auto\n"
            "    max_escalations: 2\n"
            "providers: []\n",
        )
        rc, out = _run(orch.check, _Args(assets=good, catalog=CATALOG_PATH, now="2026-11-20T21:00:00Z", lockfile=""))
        self.assertEqual(rc, 0, out)

        bad = os.path.join(tmp.name, "bad-orch.yaml")
        _write(
            bad,
            "version: 1\n"
            "preferences:\n"
            "  orchestrator:\n"
            "    tiers: {3: T9}\n"
            "    max_effort: xhigh\n"
            "    defaults: {codex: xhigh}\n"
            "    ladder: [bad-entry]\n"
            "    max_escalations: 5\n"
            "providers: []\n",
        )
        rc2, out2 = _run(orch.check, _Args(assets=bad, catalog=CATALOG_PATH, now="2026-11-20T21:00:00Z", lockfile=""))
        self.assertEqual(rc2, 1, out2)
        for token in ("tiers", "max_effort", "defaults", "ladder", "max_escalations"):
            self.assertIn(token, out2)

        bad_cat = os.path.join(tmp.name, "bad-cat.yaml")
        _write(
            bad_cat,
            "version: 1\nmodels:\n  - id: m1\n    name: M1\n    family: f\n    cost: normal\n    rating: unrated\n    coordinator: nope\n",
        )
        rc3, out3 = _run(orch.check, _Args(assets=good, catalog=bad_cat, now="2026-11-20T21:00:00Z", lockfile=""))
        self.assertEqual(rc3, 1, out3)
        self.assertIn("coordinator", out3)

    def test_check_rejects_removed_compat_key(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        assets = os.path.join(tmp.name, "assets.yaml")
        _write(assets, "version: 1\ncompat:\n  legacy_orchestration_policy: true\n")
        rc, out = _run(
            orch.check,
            _Args(assets=assets, catalog=CATALOG_PATH, now="2026-11-20T21:00:00Z", lockfile="", available=None, full=True),
        )
        self.assertEqual(rc, 1)
        self.assertIn("error: assets compat: removed in 0.14.0", out)
        self.assertIn("delete the key", out)

    def test_check_validates_the_configured_implementer_family(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        assets = os.path.join(tmp.name, "assets.yaml")
        args = _Args(assets=assets, catalog=CATALOG_PATH, now="2026-11-23T14:00:00Z", lockfile="", full=False)
        for value, expected in (("null", 0), ("OpenAI", 0), ("absent-family", 1), ("true", 1)):
            with self.subTest(value=value):
                _write(assets, f"preferences: {{implementer_family: {value}}}\nproviders: []\n")
                rc, out = _run(orch.check, args)
                self.assertEqual(rc, expected, out)
                if expected:
                    self.assertIn("preferences.implementer_family", out)


class TestCheckAvailable(unittest.TestCase):
    ASSETS = (
        "version: 1\n"
        "providers:\n"
        "  - id: claude\n"
        "  - id: codex\n"
        "  - id: antigravity\n"
        "followups:\n"
        "  - kind: resume\n"
        '    ref: "batch-a"\n'
        "    needs: provider:codex/hard\n"
        "  - kind: resume\n"
        '    ref: "batch-b"\n'
        "    needs: provider:claude/claude-sonnet-5-5\n"
        "  - kind: resume\n"
        '    ref: "batch-c"\n'
        "    needs: hard\n"
    )
    LOCAL = (
        "models:\n"
        "  - id: local-model-x\n"
        "    name: Local X\n"
        "    family: local\n"
        "    cost: cheap\n"
        "    rating: unrated\n"
    )

    def _check(self, tmp, **kw):
        assets = os.path.join(tmp, "assets.yaml")
        _write(assets, self.ASSETS)
        _write(os.path.join(tmp, "catalog.local.yaml"), self.LOCAL)
        args = _Args(assets=assets, catalog=CATALOG_PATH, now="2026-11-20T21:00:00Z", lockfile="", **kw)
        return _run(orch.check, args)

    def test_notes_unavailable_providers_local_models_and_followup_needs(self):
        with tempfile.TemporaryDirectory() as tmp:
            rc, out = self._check(tmp, available="claude:claude-opus-5-5")
        self.assertEqual(rc, 0)
        self.assertIn("ok: catalog and assets valid", out)
        self.assertIn("[note] assets provider codex has no available model", out)
        self.assertIn("[note] assets provider antigravity has no available model", out)
        self.assertNotIn("assets provider claude has no", out)
        self.assertIn("[note] catalog.local.yaml model local-model-x is not in the available list", out)
        self.assertIn("[note] followup batch-a needs provider:codex/hard", out)
        self.assertIn("[note] followup batch-b needs provider:claude/claude-sonnet-5-5", out)
        self.assertNotIn("followup batch-c", out)

    def test_no_notes_when_everything_is_available(self):
        with tempfile.TemporaryDirectory() as tmp:
            rc, out = self._check(
                tmp,
                available="claude:claude-sonnet-5-5, codex:gpt-6-2-sol,antigravity:gemini-4-neon,x:local-model-x",
            )
        self.assertEqual(rc, 0)
        self.assertNotIn("[note] assets provider", out)
        self.assertNotIn("catalog.local.yaml model", out)
        self.assertNotIn("add review_distinct", out)
        self.assertNotIn("[note] followup", out)

    def test_three_part_group_needs(self):
        with tempfile.TemporaryDirectory() as tmp:
            assets = os.path.join(tmp, "assets.yaml")
            _write(
                assets,
                "version: 1\nproviders:\n  - id: antigravity\n  - id: claude\nfollowups:\n"
                '  - {kind: resume, ref: "g-missing", needs: "provider:antigravity/Gemini Models/hard"}\n'
                '  - {kind: resume, ref: "g-present", needs: "provider:claude/Pool/hard"}\n'
                '  - {kind: resume, ref: "g-model", needs: "provider:claude/Pool/claude-opus-5-5"}\n',
            )
            args = _Args(
                assets=assets, catalog=CATALOG_PATH, now="2026-11-20T21:00:00Z", lockfile="",
                available="claude:claude-sonnet-5-5",
            )
            rc, out = _run(orch.check, args)
        self.assertEqual(rc, 0)
        self.assertIn("[note] followup g-missing needs provider:antigravity/Gemini Models/hard", out)
        self.assertNotIn("g-present", out)
        self.assertIn("[note] followup g-model needs provider:claude/Pool/claude-opus-5-5", out)

    def test_aliases_and_display_names_resolve(self):
        with tempfile.TemporaryDirectory() as tmp:
            assets = os.path.join(tmp, "assets.yaml")
            _write(
                assets,
                "version: 1\nproviders:\n  - id: antigravity\nfollowups:\n"
                '  - {kind: resume, ref: "by-id", needs: "provider:antigravity/gemini-pro-orchestrator-neon"}\n'
                '  - {kind: resume, ref: "bare", needs: "gemini-pro-orchestrator-neon"}\n',
            )
            _write(
                os.path.join(tmp, "catalog.local.yaml"),
                "models:\n  - id: gemini-pro-orchestrator-neon\n    name: Orchestrator (Neon)\n"
                "    aliases: [gemini-4-orchestrator-neon]\n    family: google\n    cost: normal\n    rating: unrated\n",
            )
            args = _Args(
                assets=assets, catalog=CATALOG_PATH, now="2026-11-20T21:00:00Z", lockfile="",
                available="antigravity:gemini-4-orchestrator-neon",
            )
            rc, out = _run(orch.check, args)
        self.assertEqual(rc, 0)
        self.assertNotIn("[note]", out)

    def test_malformed_pair_is_noted_and_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            rc, out = self._check(tmp, available="claude-opus-5-5,claude:claude-opus-5-5,:x")
        self.assertEqual(rc, 0)
        self.assertIn("[note] --available entry claude-opus-5-5 is not provider:model; ignored", out)
        self.assertIn("[note] --available entry :x is not provider:model; ignored", out)
        self.assertNotIn("assets provider claude has no", out)

    def test_missing_assets_file_still_notes_malformed_pairs(self):
        with tempfile.TemporaryDirectory() as tmp:
            args = _Args(
                assets=os.path.join(tmp, "absent.yaml"), catalog=CATALOG_PATH, now="2026-11-20T21:00:00Z",
                lockfile="", available="oops",
            )
            rc, out = _run(orch.check, args)
        self.assertEqual(rc, 0)
        self.assertIn("no assets file", out)
        self.assertIn("[note] --available entry oops is not provider:model; ignored", out)

    def test_without_offers_only_summarizes_unvouched_entries(self):
        with tempfile.TemporaryDirectory() as tmp:
            rc, out = self._check(tmp)
        self.assertEqual(rc, 0)
        self.assertIn("1 local entry excluded from same-family review", out)
        self.assertIn("or run orch.py check --available <provider:model,...>", out)
        self.assertNotIn("add review_distinct", out)
        self.assertEqual(out.splitlines()[-1], "ok: catalog and assets valid")


class TestCatalogLookup(unittest.TestCase):
    def setUp(self):
        self.catalog = orch.load_file(CATALOG_PATH)

    def test_catalog_includes_antigravity_orchestrator_neon_and_argon_unrated(self):
        by_id = {m["id"]: m for m in self.catalog.get("models") or []}
        self.assertIn("gemini-pro-orchestrator-neon", by_id)
        self.assertIn("gemini-pro-orchestrator-g1-pro", by_id)

        neon = by_id["gemini-pro-orchestrator-neon"]
        self.assertEqual(neon["name"], "Orchestrator (Neon)")
        self.assertEqual(neon["family"], "google")
        self.assertEqual(neon["rating"], "unrated")
        self.assertIn("subagents", neon.get("notes", ""))
        self.assertIn("Orchestrator (Neon)", neon.get("aliases") or [])

        argon = by_id["gemini-pro-orchestrator-g1-pro"]
        self.assertEqual(argon["name"], "Orchestrator (Argon)")
        self.assertEqual(argon["family"], "google")
        self.assertEqual(argon["rating"], "unrated")
        self.assertIn("subagents", argon.get("notes", ""))
        self.assertIn("Orchestrator (Argon)", argon.get("aliases") or [])

        name_map = orch._catalog_name_map(self.catalog)
        self.assertEqual(name_map.get(orch.norm("Orchestrator (Neon)")), "gemini-pro-orchestrator-neon")
        self.assertEqual(name_map.get(orch.norm("Orchestrator (Argon)")), "gemini-pro-orchestrator-g1-pro")
        self.assertEqual(name_map.get(orch.norm("gemini-pro-orchestrator-argon")), "gemini-pro-orchestrator-g1-pro")

    def test_resolve_implementer_forms(self):
        for given in ("gpt-6.2-sol", "gpt-6-2-sol", "codex:gpt-6.2-sol", "codex/gpt-6-2-sol @ medium", "GPT-6.2 Sol",
                      "gpt-6-2-sol@medium", "codex:gpt-6.2-sol@xhigh"):
            m = orch.resolve_implementer(self.catalog, given)
            self.assertIsNotNone(m, given)
            self.assertEqual(m["id"], "gpt-6-2-sol", given)
        self.assertIsNone(orch.resolve_implementer(self.catalog, "no-such-model"))
        for given in ("codex_provider_b/openai-apikey/gpt-6-luna", "codex_provider_b:openai-apikey/gpt-6-luna"):
            self.assertEqual(orch.resolve_implementer(self.catalog, given)["id"], "gpt-6-luna", given)
        self.assertEqual(orch.resolve_implementer(self.catalog, "antigravity:Orchestrator (Neon) @ high")["id"], "gemini-pro-orchestrator-neon")

    def test_ambiguous_model_alias_stays_unresolved_at_each_suffix(self):
        for m in self.catalog["models"]:
            if m["id"] in ("gpt-6-2-sol", "gemini-4-neon"):
                m["aliases"] = ["shared-model"]
        now = orch.get_now("2026-11-23T14:00:00Z")
        for raw in ("shared-model", "vendor/shared-model"):
            with self.subTest(raw=raw):
                pair = f"pool-a:{raw}"
                self.assertIsNone(orch.resolve_implementer(self.catalog, raw))
                rows, notes, _ = orch.candidates(catalog=self.catalog, assets={}, available=[pair], floor=40, floors=orch.FLOORS, now=now)
                self.assertEqual(rows, [])
                self.assertEqual(notes, [f"{pair}: ambiguous catalog model; use an unambiguous catalog id or alias"])
        self.assertEqual(orch.resolve_implementer(self.catalog, "gpt-6-2-sol")["id"], "gpt-6-2-sol")

    def test_catalog_prefers_the_exact_qualified_id_to_its_suffix(self):
        base = next(m for m in self.catalog["models"] if m["id"] == "gpt-6-2-sol")
        self.catalog["models"].append({**base, "id": "vendor/gpt-6-2-sol", "family": "example", "name": "Vendor model"})
        rc = orch.resolve_implementer(self.catalog, "pool-a:vendor/gpt-6-2-sol")
        self.assertEqual(rc["family"], "example")

    def test_bad_available_entries(self):
        good = ["codex:gpt-6.2-sol", "codex: gpt-6.2-sol", "claudeAgent_secondary_01:claude-sonnet-5-5",
                "codex_provider_b:openai-apikey/gpt-6-luna", "ollama:llama3:8b", "antigravity:Orchestrator (Neon)"]
        bad = ["claude-sonnet-5-5", "a:b c:d", ":x", "p:", "claudeAgent:claude-opus-5-5 claude-sonnet-5-5",
               "claudeAgent:claude-opus-5-5;codex:gpt-6.2-sol", "claudeAgent:claude-opus-5-5\ncodex:gpt-6.2-sol",
               "pool-a :vendor/gpt-6-2-sol"]
        self.assertEqual(orch.bad_available_entries(good + bad, self.catalog), bad)

    def test_check_flags_the_same_entries_as_select(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        assets = os.path.join(tmp.name, "assets.yaml")
        notes = orch.check_available_notes(self.catalog, assets, None, "claudeAgent:claude-sonnet-5-5 claudeAgent:claude-opus-5-5")
        self.assertIn("--available entry is not provider:model; ignored", [n[0] for n in notes])


class TestAssetsChoices(unittest.TestCase):
    def cli(self, *args):
        return run_cli(ORCH, *args, text=True, capture_output=True)

    def test_non_selection_commands_tolerate_provider_enum_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            assets = Path(tmp, "assets.yaml")
            for command in ("surface", "followups"):
                with self.subTest(command=command):
                    assets.write_text("providers: [{id: example, policy: normal}]\n")
                    baseline = self.cli(command, "--assets", str(assets))
                    self.assertEqual(baseline.returncode, 0, baseline.stdout + baseline.stderr)
                    assets.write_text("providers: [{id: example, policy: low}]\n")
                    result = self.cli(command, "--assets", str(assets))
                    self.assertEqual(result.returncode, baseline.returncode, result.stdout + result.stderr)

    def test_invalid_assets_policy_names_file_key_and_choices(self):
        with tempfile.TemporaryDirectory() as tmp:
            assets = Path(tmp, "custom.yaml")
            assets.write_text("providers: [{id: example, policy: low, status: invalid}]\n")
            for command in ("check", "select"):
                with self.subTest(command=command):
                    result = self.cli(command, "--assets", str(assets), "--available", "codex:gpt-6-2-sol")
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(
                        f"{assets}: providers[example].policy: 'low' not in ending|spend-first|normal|preserve|avoid",
                        result.stdout,
                    )
                    self.assertIn("providers[example].status: 'invalid' not in ok|low|exhausted", result.stdout)
                    if command == "select":
                        self.assertTrue(result.stdout.rstrip().endswith(f"action: fix {assets} and rerun"))
