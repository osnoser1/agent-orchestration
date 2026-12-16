import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from tools.behaviour import fixture_checkout, fixture_env, fixture_target

from tests._isolation import isolate_module, run_cli
from tests._orch_test_support import CATALOG_PATH, ORCH, _Args, _run, _write, orch

setUpModule = isolate_module


class TestLandCheck(unittest.TestCase):
    NOW = "2026-11-20T21:00:00Z"
    AVAIL = "claude:claude-opus-5-5,antigravity:gemini-4-neon"
    FU = "  - kind: preferred-review\n    ref: PR-37\n    needs: '!anthropic/T4'\n"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.assets = os.path.join(self.tmp.name, "assets.yaml")

    def set_target(self):
        checkout = Path(self.tmp.name)
        self.env = env = fixture_env(checkout)
        base, _ = fixture_checkout(checkout, env)
        fixture_target(checkout, env, base)

    def publish_policy(self):
        root = Path(self.tmp.name)
        if not (root / ".git").exists():
            self.set_target()
        else:
            from tools.behaviour import fixture_git
            env = self.env
            fixture_git(root, env, "add", "-A")
            fixture_git(root, env, "commit", "--allow-empty", "-qm", "Update policy")
            fixture_target(root, env, "HEAD")
            fixture_git(root, env, "commit", "--allow-empty", "-qm", "Change")

    def run_lc(self, ref="PR-37", risk="high", available=AVAIL, now=NOW, assets=None):
        return _run(orch.land_check_cmd, _Args(ref=ref, risk=risk, available=available, assets=assets or self.assets,
                                               catalog=CATALOG_PATH, now=now, full=False, repo=self.tmp.name))

    def write_assets(self, providers, followups=FU, prefs=""):
        _write(self.assets, "version: 1\n" + (f"preferences:\n{prefs}" if prefs else "")
               + f"providers:\n{providers}" + (f"followups:\n{followups}" if followups else ""))

    def test_invalid_repo_gate_fields_hold_even_with_permissive_assets(self):
        self.write_assets("  - id: pool\n", followups="", prefs="  review: {signal: none}\n")
        policy = os.path.join(self.tmp.name, "AGENTS.md")
        for key, fields in (
            ("Review-options", '- Review-options:\n  {"max_rounds": 3}\n'),
            ("Review-options", '- Review-options: {"max_rounds": "three"}\n'),
            ("Review-signal", "- Review-signal: none\n- review-signal: status:cross-review\n"),
            ("Review-attest", "- Review-attest: reviewer\n- Review-attest: reviewer\n"),
            ("Review-signal", "- **Review-signal** status:cross-review\n"),
            ("Review-signal", "+ Review-signal: status:cross-review\n"),
            ("Review-signal", "- Land: apply policy\n  Review-signal: status:cross-review\n"),
            ("Review-attest", "Review-attest: reviewer\n"),
            ("Review-attest", "- Land: apply policy\n  - Review-attest: reviewer\n"),
        ):
            with self.subTest(fields=fields):
                _write(policy, f"## Orchestration\n{fields}")
                self.publish_policy()
                rc, out = self.run_lc(risk="low")
                self.assertEqual(rc, 3, out)
                self.assertIn(f"warning: repair {key} in repo policy", out)
                self.assertIn("action: hold landing; record scope --base", out)

    def test_rejected_gate_spellings_block_both_policy_locations(self):
        self.write_assets("  - id: pool\n", followups="", prefs="  review: {signal: none}\n")
        cases = (
            ("Review-signal", "- *Review-signal*: status:ci\n"),
            ("Review-signal", "- _Review-signal_: status:ci\n"),
            ("Review-signal", "- *Review-signal* status:ci\n"),
            ("Review-signal", "- Review signal: status:ci\n"),
            ("Review-signal", "- Review_signal: status:ci\n"),
            ("Review-signal", "- Land: apply policy\n| Review-signal | status:ci |\n"),
            ("Review-signal", "*Review-signal*: status:ci\n"),
            ("Review-attest", "| _Review attest_ | reviewer |\n"),
            ("Review-options", "- Land: apply policy\n  Review_options: {}\n"),
        )
        os.mkdir(os.path.join(self.tmp.name, ".agents"))
        for location, intro in (("AGENTS.md", "## Orchestration\n"), (".agents/orchestration.md", "")):
            policy = os.path.join(self.tmp.name, location)
            for key, line in cases:
                with self.subTest(location=location, line=line):
                    _write(policy, intro + line)
                    self.publish_policy()
                    rc, out = _run(orch.policy_cmd, _Args(repo=self.tmp.name, assets=self.assets, catalog=CATALOG_PATH))
                    self.assertEqual(rc, 1, out)
                    rc, out = self.run_lc(risk="low")
                    self.assertEqual(rc, 3, out)
                    self.assertIn(f"warning: repair {key} in repo policy", out)
                    self.assertIn("action: hold landing; record scope --base", out)
            os.unlink(policy)

    def test_unreadable_repo_policy_holds_even_with_permissive_assets(self):
        self.write_assets("  - id: pool\n", followups="")
        policy = os.path.join(self.tmp.name, ".agents", "orchestration.md")
        os.makedirs(os.path.dirname(policy))
        with open(policy, "wb") as fh:
            fh.write(b"- Review-signal: status:cross-review\xff\n")
        self.publish_policy()
        rc, out = self.run_lc(risk="low")
        self.assertEqual(rc, 3, out)
        self.assertIn("warning: repair live base policy: cannot read .agents/orchestration.md: expected UTF-8 policy text", out)
        self.assertIn("action: hold landing; record scope --base", out)
        os.unlink(policy)
        os.mkdir(policy)
        Path(policy, "child").touch()
        self.publish_policy()
        rc, out = self.run_lc(risk="low")
        self.assertEqual(rc, 3, out)
        self.assertIn("warning: repair live base policy: cannot read .agents/orchestration.md: expected a regular committed policy file", out)
        self.assertIn("action: hold landing; record scope --base", out)

    def test_unrelated_policy_error_does_not_change_the_gate(self):
        _write(os.path.join(self.tmp.name, "AGENTS.md"), "## Orchestration\n- Land:\n- Review-signal: none\n")
        rc, out = self.run_lc(risk="low")
        self.assertEqual(rc, 3, out)
        self.assertIn("determine the target tip", out)

    def test_low_medium_risk_and_ref_filtering(self):
        self.set_target()
        self.write_assets("  - id: antigravity\n    status: ok\n", self.FU
                          + "  - kind: preferred-review\n    ref: PR-99\n    needs: '!anthropic/T4'\n"
                          + "  - kind: ui-review\n    ref: PR-38\n    needs: ui-ux-review\n"
                          + "  - kind: resume\n    ref: PR-38\n    needs: T4\n")
        expected = (0, "advisory: run git fetch origin immediately before land-check to verify the current target\naction: land now\n")
        for ref, risk in (("PR-37", "low"), ("PR-37", "medium"), ("PR-38", "high"), ("PR-404", "high")):
            self.assertEqual(self.run_lc(ref=ref, risk=risk), expected)
        self.assertEqual(self.run_lc(assets=os.path.join(self.tmp.name, "missing.yaml")), expected)

    def test_usable_now_available_assets_and_resume_bang(self):
        self.set_target()
        self.write_assets("  - id: claude\n    status: ok\n  - id: antigravity\n    status: ok\n    probe: {kind: antigravity}\n",
                          self.FU + "  - kind: resume\n    ref: PR-38\n    needs: '!openai/T4'\n")
        for avail in (self.AVAIL, None):
            rc, out = self.run_lc(available=avail)
            self.assertEqual(rc, 3, out)
            self.assertIn("followup: preferred-review PR-37 needs !anthropic/T4 — usable now", out)
            self.assertLessEqual(len(out.splitlines()), 3, out)
            self.assertIn("orch.py select --role reviewer --ref PR-37", out)
            if avail is None:
                self.assertIn("fill <available> with discovered provider:model pairs", out)
            self.assertIn("followups --done PR-37 --assets", out)
        rc, out = self.run_lc(ref="PR-38", available="claude:claude-opus-5-5")
        self.assertEqual(rc, 3, out)
        self.assertIn("followup: resume PR-38 needs another family at T4 — usable now", out)
        self.assertNotIn("openai", out)

    def test_group_reset_within_beyond_and_land_hold_hours(self):
        self.set_target()
        grp = ("  - id: antigravity\n    status: ok\n    probe: {kind: antigravity}\n    groups:\n"
               "      - name: Gemini Models\n        models: [gemini-4-neon, gemini-4-hydrogen]\n"
               "        status: exhausted\n        window: 7d\n        resets_at: %s\n")
        self.write_assets(grp % "2026-11-20T21:30:00+00:00")
        for avail in (self.AVAIL, None):
            rc, out = self.run_lc(available=avail)
            self.assertEqual(rc, 3, out)
            self.assertIn("renews 2026-11-20T21:30:00+00:00", out)
            self.assertIn("action: hold landing until 2026-11-20T21:32:00+00:00; schedule a wakeup, run the cross-family review, then land; at the wakeup, rerun land-check", out)
        # land_hold_hours: 0 disables future-reset holds; 10h reset lands with scheduled wakeup under 4h and holds under 12h
        self.write_assets(grp % "2026-11-20T21:30:00+00:00", prefs="  land_hold_hours: 0\n")
        self.assertEqual(self.run_lc()[0], 0)
        self.write_assets(grp % "2026-11-21T07:00:00+00:00")
        rc, out = self.run_lc()
        self.assertEqual(rc, 0, out)
        self.assertIn("action: land now; schedule a wakeup at 2026-11-21T07:02:00+00:00", out)
        self.assertIn("followups --done PR-37 --assets", out)
        self.write_assets(grp % "2026-11-21T07:00:00+00:00", prefs="  land_hold_hours: 12\n")
        rc, out = self.run_lc()
        self.assertEqual(rc, 3, out)
        self.assertIn("action: hold landing until 2026-11-21T07:02:00+00:00;", out)

    def test_individual_model_lock_and_provider_exhausted(self):
        self.set_target()
        for body in (
            "  - id: antigravity\n    status: ok\n    probe: {kind: antigravity}\n    groups:\n"
            "      - name: Gemini Models\n        models: [gemini-4-neon, gemini-4-hydrogen]\n        status: ok\n        window: 7d\n"
            '        exhausted_models: {"gemini-4-neon": 2026-11-20T21:30:00+00:00}\n',
            "  - id: antigravity\n    status: ok\n    probe: {kind: antigravity}\n    groups:\n"
            '      - name: gemini-4-neon\n        models: [gemini-4-neon]\n        exhausted_models: {"gemini-4-neon": 2026-11-20T21:30:00+00:00}\n',
        ):
            self.write_assets(body)
            rc, out = self.run_lc()
            self.assertEqual(rc, 3, out)
            self.assertIn("hold landing until 2026-11-20T21:32:00+00:00", out)
        self.write_assets("  - id: claude\n    status: exhausted\n    exhausted_until: 2026-11-20T22:00:00+00:00\n",
                          "  - kind: preferred-review\n    ref: PR-37\n    needs: '!google/T4'\n")
        rc, out = self.run_lc(available="claude:claude-opus-5-5")
        self.assertEqual(rc, 3, out)
        self.assertIn("hold landing until 2026-11-20T22:02:00+00:00", out)

    def test_unknown_reset_not_offered_at_file_and_check_validation(self):
        self.set_target()
        self.write_assets("  - id: antigravity\n    status: exhausted\n")
        rc, out = self.run_lc()
        self.assertEqual(rc, 0, out)
        self.assertIn("renews unknown", out)
        self.assertIn("the next probe/followups --due shows it as due; run it then and fix forward", out)
        # Cadence-only reset (session / 5h / weekly) is treated as unknown, not a moving future timestamp
        for cad in ("session", "5h", "weekly"):
            self.write_assets(f"  - id: antigravity\n    status: exhausted\n    resets: {cad}\n")
            rc, out = self.run_lc()
            self.assertEqual(rc, 0, f"cadence={cad}: {out}")
            self.assertIn("renews unknown", out, f"cadence={cad}: {out}")
        rc, out = self.run_lc(available="claude:claude-opus-5-5")
        self.assertEqual(rc, 0, out)
        self.assertEqual(out.strip(), "advisory: run git fetch origin immediately before land-check to verify the current target\naction: land now")
        avail_file = os.path.join(self.tmp.name, "avail.txt")
        _write(avail_file, "claude:claude-opus-5-5\nantigravity:gemini-4-neon\n")
        self.write_assets("  - id: antigravity\n    status: ok\n")
        p = run_cli(ORCH, "land-check", "--ref", "PR-37", "--risk", "high", "--available", "@" + avail_file,
                    "--assets", self.assets, "--catalog", CATALOG_PATH, "--now", self.NOW,
                    cwd=self.tmp.name, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
        self.assertEqual(p.returncode, 3, p.stdout)
        self.assertIn("usable now", p.stdout)
        for val, want in (("0", 0), ("4", 0), ("2.5", 0), ("-1", 1), ("true", 1), ("nope", 1)):
            _write(self.assets, f"version: 1\npreferences:\n  land_hold_hours: {val}\nproviders: []\n")
            rc, out = _run(orch.check, _Args(assets=self.assets, catalog=CATALOG_PATH, now=self.NOW, lockfile="", full=False))
            self.assertEqual(rc, want, f"land_hold_hours={val}: {out}")
            if want == 1:
                self.assertIn("preferences.land_hold_hours", out)

    def test_usable_review_names_only_matching_refs_to_clear(self):
        self.set_target()
        fus = ("  - kind: preferred-review\n    ref: current-task\n    needs: '!anthropic/T4'\n"
               "  - kind: preferred-review\n    ref: PR-37\n    needs: '!anthropic/T4'\n"
               "  - kind: preferred-review\n    ref: bob's fix\n    needs: '!anthropic/T4'\n")
        self.write_assets("  - id: antigravity\n    status: ok\n", fus)
        rc, out = self.run_lc(ref="PR-37")
        self.assertEqual(rc, 3, out)
        self.assertLessEqual(len(out.splitlines()), 3, out)
        self.assertIn("orch.py followups --done current-task --assets", out)
        self.assertNotIn("orch.py followups --done PR-37 --assets", out)
        self.write_assets("  - id: antigravity\n    status: ok\n",
                          "  - kind: preferred-review\n    ref: bob's fix\n    needs: '!anthropic/T4'\n")
        rc, out = self.run_lc(ref="bob's fix")
        self.assertIn("""followups --done 'bob'"'"'s fix'""", out)

    def test_ref_normalization_current_task_mixed_kinds_and_dedup(self):
        self.set_target()
        ex30 = "  - id: antigravity\n    status: exhausted\n    exhausted_until: 2026-11-20T21:30:00+00:00\n"
        self.write_assets(ex30, "  - kind: preferred-review\n    ref: current-task\n    needs: '!anthropic/T4'\n")
        rc, out = self.run_lc(ref="PR-37")
        self.assertEqual(rc, 3, out)
        self.assertIn("re-record the follow-up under its verified item", out)
        self.assertIn("followups --done current-task", out)
        rc, out = self.run_lc(ref="current-task")
        self.assertEqual(rc, 3, out)
        self.assertIn("hold landing until 2026-11-20T21:32:00+00:00", out)
        self.assertIn("followups --done current-task", out)
        # Normalized ref matching ("PR #37" and " PR-37" match --ref PR-37) and stored ref quoted in --done
        for stored in ("PR #37", " PR-37"):
            self.write_assets("  - id: antigravity\n    status: ok\n", f"  - kind: preferred-review\n    ref: '{stored}'\n    needs: '!anthropic/T4'\n")
            rc, out = self.run_lc(ref="PR-37")
            self.assertEqual(rc, 3, f"stored={stored!r}: {out}")
            self.assertIn(f"followups --done '{stored}'", out)
        # Mixed follow-up kinds for same ref: warns instead of suggesting bare --done
        mixed = self.FU + "  - kind: ui-review\n    ref: PR-37\n    needs: ui-ux-review\n"
        self.write_assets("  - id: antigravity\n    status: ok\n", mixed)
        rc, out = self.run_lc()
        self.assertEqual(rc, 3, out)
        self.assertIn("remove only the review entry of PR-37 (also has ui-review) in assets.yaml", out)
        self.assertNotIn("then clear it with followups --done PR-37", out)
        self.write_assets("  - id: antigravity\n    status: exhausted\n    exhausted_until: 2026-11-21T07:00:00+00:00\n", mixed)
        rc, out = self.run_lc()
        self.assertEqual(rc, 0, out)
        self.assertIn("(also has ui-review)", out)
        # Duplicate identical follow-ups group as (×2)
        self.write_assets(ex30, self.FU + self.FU)
        rc, out = self.run_lc()
        self.assertEqual(rc, 3, out)
        self.assertEqual(len([l for l in out.splitlines() if l.startswith("followup:")]), 1, out)
        self.assertIn("(×2)", out)
