import contextlib
import concurrent.futures
import io
import json
import os
import tempfile
import threading
import unittest
from unittest import mock

from tests._isolation import isolate_module, run_cli
from tests._orch_test_support import CATALOG_PATH, ORCH, _write, orch

setUpModule = isolate_module


class TestManualResetAndApprovedEmergency(unittest.TestCase):
    SOL = "codex:gpt-6-2-sol"
    OPUS = "claudeAgent:claude-opus-5-5"
    NOW = "2026-11-20T21:00:00Z"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.assets = os.path.join(tmp.name, "assets.yaml")
        self.catalog = orch.load_file(CATALOG_PATH)
        self.config = {
            "preferences": {},
            "providers": [
                {"id": "codex", "status": "low", "used_percent": 93},
                {"id": "claudeAgent", "policy": "preserve", "used_percent": 25},
            ],
        }

    def write_config(self):
        lines = [f"preferences: {json.dumps(self.config['preferences'])}", "providers:"]
        for provider in self.config["providers"]:
            lines.append(f"  - id: {provider['id']}")
            for key, value in provider.items():
                if key != "id":
                    lines.append(f"    {key}: {json.dumps(value)}")
        _write(self.assets, "\n".join(lines) + "\n")

    def cli(self, command, *args):
        self.write_config()
        proc = run_cli(
            ORCH, command, "--assets", self.assets, "--now", self.NOW, *args,
            capture_output=True, text=True,
        )
        self.assertEqual(proc.stderr, "")
        return proc.returncode, proc.stdout

    def selection(self, complexity, *args, command="select"):
        return self.cli(command, "--role", "implementer", "--available", f"{self.SOL},{self.OPUS}",
                        "--complexity", complexity, "--risk", "medium", *args)

    def test_escalate_excludes_avoided_group(self):
        self.config["providers"][0]["groups"] = [{"name": "blocked", "models": ["gpt-6-2-sol"], "policy": "avoid"}]
        rc, out = self.selection("frontier", "--current", self.SOL + "@xhigh", "--cause", "rework", "--ref", "PR-1", "--dry-run", command="escalate")
        self.assertNotIn("dispatch codex/", out)
        self.assertIn("claudeAgent/", out)

    def test_low_manual_reset_pool_ranks_as_normal_but_keeps_status(self):
        rc, out = self.selection("hard")
        self.assertEqual(rc, 0, out)
        self.assertIn("dispatch claudeAgent/", out)
        self.config["providers"][0]["manual_reset"] = True
        rc, out = self.selection("hard", "--full")
        self.assertEqual(rc, 0, out)
        self.assertIn("dispatch codex/", out)
        self.assertIn("status low", out)
        rc, out = self.selection("hard", "--fail-on-low")
        self.assertEqual(rc, 0, out)
        self.assertIn("dispatch claudeAgent/", out)

    def test_manual_reset_select_names_fallback(self):
        self.config["providers"][0].update(status="exhausted", manual_reset=True)
        rc, out = self.selection("hard")
        self.assertEqual(rc, 3, out)
        self.assertIn("manual reset for codex", out)
        self.assertIn("orch.py status codex ok", out)
        self.assertIn("dispatch claudeAgent/", out)
        self.assertEqual(sum(line.startswith("action:") for line in out.splitlines()), 1)

    def test_select_skips_reset_if_anthropic_wins_ui_or_family_preference(self):
        self.config["providers"][0].update(status="exhausted", manual_reset=True)
        available = f"{self.SOL},{self.OPUS},claudeAgent:claude-sonnet-5-5"
        for preference in (("--ui",), ("--prefer-family", "anthropic")):
            with self.subTest(preference=preference):
                rc, out = self.cli("select", "--role", "implementer",
                                   "--complexity", "standard", "--risk", "medium",
                                   "--available", available, *preference)
                self.assertEqual(rc, 0, out)
                self.assertIn("dispatch claudeAgent/", out)
                self.assertNotIn("manual reset", out)

    def test_select_skips_reset_if_cross_family_reviewer_wins(self):
        self.config["providers"][0].update(status="exhausted", manual_reset=True)
        rc, out = self.cli(
            "select", "--role", "reviewer", "--implementer", "gpt-6-2-sol",
            "--complexity", "standard", "--risk", "medium",
            "--available", f"{self.SOL},{self.OPUS},claudeAgent:claude-sonnet-5-5",
        )
        self.assertEqual(rc, 0, out)
        self.assertIn("dispatch reviewer claudeAgent/", out)
        self.assertNotIn("manual reset", out)

    def test_select_asks_only_if_reset_provider_has_no_usable_tier_model(self):
        self.config["providers"][0].update(status="ok", manual_reset=True, groups=[
            {"name": "sol", "models": ["gpt-6-2-sol"], "status": "exhausted"},
        ])
        rc, out = self.selection("hard")
        self.assertEqual(rc, 3, out)
        self.assertIn("clear the reset group's or model's exhaustion", out)
        rc, out = self.cli("select", "--complexity", "hard", "--risk", "medium",
                           "--available", f"{self.SOL},codex:claude-opus-5-5,{self.OPUS}")
        self.assertEqual(rc, 0, out)
        self.assertIn("dispatch codex/", out)

    def test_exhaust_manual_reset_names_fallback(self):
        self.config["providers"][0]["manual_reset"] = True
        rc, out = self.selection("hard", "codex", "limit reached", command="exhaust")
        self.assertEqual(rc, 3, out)
        self.assertIn("manual reset for codex", out)
        self.assertIn("if the user declines or does not respond, dispatch claudeAgent/", out)
        self.assertEqual(orch.load_file(self.assets)["providers"][0]["status"], "exhausted")
        self.assertEqual(sum(line.startswith("action:") for line in out.splitlines()), 1)

    def test_approved_effort_meets_t4_and_respects_caps_and_model_gate(self):
        self.config["providers"][0]["manual_reset"] = True
        rc, out = self.selection("frontier")
        self.assertEqual(rc, 0, out)
        self.assertIn("dispatch claudeAgent/", out)
        self.config["preferences"]["approved_emergency"] = ["gpt-6-2-sol@max", "gpt-6-2-astra@max"]
        rc, out = self.selection("frontier")
        self.assertEqual(rc, 0, out)
        self.assertIn("dispatch codex/gpt-6-2-sol @ max", out)
        rows, _, _ = orch.candidates(
            catalog=self.catalog, assets=self.config, available=[self.SOL, "codex:gpt-6-2-astra"], floor=57,
            floors=orch.FLOORS, now=orch.get_now(self.NOW), max_effort="xhigh",
        )
        self.assertEqual(rows, [])
        astra = next(m for m in self.catalog["models"] if m["id"] == "gpt-6-2-astra")
        astra.update(rating="rated", scores={"max": 100})
        rows, _, _ = orch.candidates(catalog=self.catalog, assets=self.config, available=["codex:gpt-6-2-astra"],
                                     floor=0, floors=orch.FLOORS, now=orch.get_now(self.NOW))
        self.assertEqual(rows, [])

    def test_reviewer_uses_approved_tier_meeting_effort(self):
        args = ("--role", "reviewer", "--complexity", "frontier", "--risk", "medium",
                "--implementer", "claude-sonnet-5-5", "--available", f"{self.SOL},{self.OPUS}")
        rc, out = self.cli("select", *args)
        self.assertEqual(rc, 0, out)
        self.assertIn("dispatch reviewer claudeAgent/", out)
        self.config["preferences"]["approved_emergency"] = ["gpt-6-2-sol@max"]
        rc, out = self.cli("select", *args)
        self.assertEqual(rc, 0, out)
        self.assertIn("dispatch reviewer codex/gpt-6-2-sol @ max", out)

    def test_escalate_approved_effort_dispatches_without_asking(self):
        args = ("--current", self.SOL + "@xhigh", "--cause", "rework", "--ref", "PR-1", "--dry-run")
        rc, out = self.selection("frontier", *args, command="escalate")
        self.assertEqual(rc, 0, out)
        self.assertIn("claudeAgent/claude-opus-5-5 @ xhigh", out)
        self.config["preferences"]["approved_emergency"] = ["gpt-6-2-sol@max"]
        rc, out = self.selection("frontier", *args, command="escalate")
        self.assertEqual(rc, 0, out)
        self.assertIn("-> codex/gpt-6-2-sol @ max", out)
        self.assertNotIn("ask the user once", out)

    def test_conditional_emergency_grant_in_select_and_escalate(self):
        self.config["providers"][0]["manual_reset"] = True
        target = "gpt-6-2-sol@max"
        self.config["preferences"]["approved_emergency"] = [
            {"target": target, "when": {"complexity": ["hard", "frontier"], "risk": ["high"], "role": ["implementer"]}},
        ]
        for command, args, selected in (
            ("select", (), "dispatch codex/gpt-6-2-sol @ max"),
            ("escalate", ("--role", "implementer", "--current", self.SOL + "@xhigh", "--cause", "rework", "--ref", "PR-1", "--dry-run"),
             "-> codex/gpt-6-2-sol @ max"),
        ):
            base = ("--available", f"{self.SOL},{self.OPUS}", *args)
            for complexity, risk, reason in (
                ("hard", "high", None), ("frontier", "medium", "risk medium not in [high]"),
                ("standard", "high", "complexity standard not in [hard, frontier]"),
            ):
                with self.subTest(command=command, complexity=complexity, risk=risk):
                    rc, out = self.cli(command, *base, "--complexity", complexity, "--risk", risk)
                    if reason:
                        self.assertIn(f"note: grant for {target} skipped: {reason}", out)
                        self.assertNotIn(selected, out)
                    else:
                        self.assertEqual(rc, 0, out)
                        self.assertIn(selected, out)
                    self.assertEqual(sum(line.startswith("action:") for line in out.splitlines()), 1)

        _, out = self.cli("select", "--available", f"{self.SOL},{self.OPUS}", "--complexity", "hard",
                          "--risk", "high", "--implementer", "claude-sonnet-5-5")
        self.assertIn(f"note: grant for {target} skipped: role reviewer not in [implementer]", out)

    def test_fast_grant_uses_tightest_standard_window(self):
        pool = self.config["providers"][0]
        pool.update(service_tier="fast-when-approved", windows=[
            {"window": "5h", "used_percent": 30},
            {"window": "7d", "used_percent": 70},
            {"window": "monthly", "used_percent": 99, "informational": True},
        ])
        grant = {"target": "codex", "when": {"min_headroom": 30, "role": ["implementer"]},
                 "until": "2026-11-20T22:00:00Z"}
        self.config["preferences"]["approved_fast"] = [grant]
        base = ("--available", self.SOL, "--complexity", "standard", "--risk", "low")
        for command, args in (
            ("select", base),
            ("escalate", (*base, "--role", "implementer", "--current", self.SOL + "@medium",
                          "--cause", "rework", "--ref", "PR-1", "--dry-run")),
        ):
            for used, tier, note in (
                (70, "fast", None), (71, "default", "min_headroom 29% below 30%"),
                (None, "default", "min_headroom 30% requires known quota usage"),
            ):
                with self.subTest(command=command, used=used):
                    pool["windows"][1]["used_percent"] = used
                    rc, out = self.cli(command, *args)
                    self.assertEqual(rc, 0, out)
                    self.assertIn(f"service_tier={tier}", out.splitlines()[-1])
                    if note:
                        self.assertIn(f"note: grant for codex skipped: {note}", out)
        pool["windows"][1]["used_percent"] = 70
        grant["until"] = self.NOW
        self.assertIn("service_tier=default", self.cli("select", *base)[1].splitlines()[-1])

    def test_model_grants_read_each_offered_provider_pool(self):
        self.config["providers"] = [
            {"id": "pool-a", "windows": [{"window": "5h", "used_percent": 80}]},
            {"id": "pool-b", "groups": [
                {"name": "sol", "models": ["gpt-6-2-sol"], "windows": [{"window": "5h", "used_percent": 50}]},
                {"name": "other", "models": ["claude-opus-5-5"], "windows": [{"window": "7d", "used_percent": 68}]},
            ]},
        ]
        self.config["preferences"]["approved_emergency"] = [{"target": "gpt-6-2-sol@max", "when": {"min_headroom": 30}}]
        rc, out = self.cli("select", "--available", "pool-a:gpt-6-2-sol,pool-b:gpt-6-2-sol", "--complexity", "hard", "--risk", "high")
        self.assertEqual(rc, 0, out)
        self.assertIn("dispatch pool-b/gpt-6-2-sol @ max", out)
        self.assertIn("min_headroom 20% below 30%", out)

    def test_check_names_invalid_when_values(self):
        cases = [
            (None, "when"), ({"extra": "value"}, "when.extra"),
            ({"complexity": "hard"}, "when.complexity"), ({"risk": ["critical"]}, "'critical'"),
            ({"role": [[]]}, "[]"), ({"min_headroom": True}, "True"), ({"min_headroom": 101}, "101"), ({"risk": []}, "when.risk"),
        ]
        for when, expected in cases:
            with self.subTest(when=when):
                self.config["preferences"]["approved_fast"] = [{"target": "codex", "when": when}]
                rc, out = self.cli("check")
                self.assertNotEqual(rc, 0, out)
                self.assertIn(expected, out)
                if when == {"risk": []}:
                    self.assertIn("omit the key to match any value", out.splitlines()[-1])
                self.assertEqual(sum(line.startswith("action:") for line in out.splitlines()), 1)

    def test_check_rejects_unknown_model_and_non_emergency_effort(self):
        self.config["preferences"]["approved_emergency"] = ["unknown@max", "gpt-6-2-sol@high"]
        rc, out = self.cli("check")
        self.assertNotEqual(rc, 0, out)
        self.assertIn("unknown@max", out)
        self.assertIn("gpt-6-2-sol@high", out)

    def test_model_and_provider_approvals_unlock_rated_models_in_scope(self):
        astra = next(m for m in self.catalog["models"] if m["id"] == "gpt-6-2-astra")
        astra.update(rating="rated", scores={"high": 80, "max": 100})
        self.config["providers"].append({"id": "codex-other", "family": "openai"})
        pairs = ["codex:gpt-6-2-astra", "codex-other:gpt-6-2-astra"]
        now = orch.get_now(self.NOW)
        for grant, expected in (("codex:*", pairs[:1]), ("gpt-6-2-astra", pairs)):
            self.config["preferences"]["approved_emergency"] = [grant]
            rows, _, _ = orch.candidates(
                catalog=self.catalog, assets=self.config, available=pairs, floor=90, floors=orch.FLOORS, now=now,
            )
            self.assertEqual([row["pair"] for row in rows], expected)
            self.assertTrue(all(row["effort"] == "max" for row in rows))
        astra["rating"] = "unrated"
        rows, notes, _ = orch.candidates(
            catalog=self.catalog, assets=self.config, available=pairs, floor=0, floors=orch.FLOORS, now=now,
        )
        self.assertEqual(rows, [])
        self.assertIn("unrated -> research once", notes[0])

    def test_offset_approvals_expire_at_the_boundary_and_probe_prunes_them(self):
        self.config["providers"] = [{"id": "pool", "family": "openai"}]
        grants = ["gpt-6-2-sol@max", {"target": "pool:*", "until": "2026-11-20T16:00:00-05:00"}]
        self.config["preferences"].update(approved_emergency=grants, below_tier="wait")
        rc, out = self.cli("probe")
        self.assertEqual(rc, 0, out)
        self.assertIn("expired approval: approved_emergency pool:*", out)
        prefs = orch.load_file(self.assets)["preferences"]
        self.assertEqual(prefs, {"approved_emergency": grants[:1], "below_tier": "wait"})
        self.assertTrue(out.splitlines()[-1].startswith("action:"))

    def test_reset_approval_is_pinned_before_probe_replaces_the_sample(self):
        self.config["providers"] = [{"id": "codex", "probe": {"kind": "codex"}}]
        self.config["preferences"]["approved_emergency"] = [{"target": "codex:*", "until": "reset"}]
        args = ("--complexity", "frontier", "--risk", "medium", "--available", self.SOL)
        rc, out = self.cli("select", *args)
        self.assertNotIn(" @ max ", out)
        self.assertIn("note: approved_emergency codex:* (reset) is pending; run probe", out)
        first = "2026-11-20T22:00:00+00:00"
        second = "2026-11-21T03:00:00+00:00"

        def run_probe(reset, now):
            with mock.patch.object(orch, "probe_codex", return_value=(
                {"used_percent": 10, "window": "5h", "resets_at": reset}, None,
            )), contextlib.redirect_stdout(io.StringIO()) as output:
                rc = orch.probe(orch.build_parser().parse_args(["probe", "--assets", self.assets, "--now", now]))
            self.assertEqual(rc, 0, output.getvalue())
            return output.getvalue()

        run_probe(first, self.NOW)
        prefs = orch.load_file(self.assets)["preferences"]
        self.assertEqual(prefs["approved_emergency"][0]["until"], first)
        # The CLI fixture rewrites its input between calls. Use the recorded sample for this selection.
        self.config = orch.load_file(self.assets)
        rc, out = self.cli("select", *args)
        self.assertEqual(rc, 0, out)
        self.assertIn(" @ max ", out)
        self.assertNotIn("is pending", out)
        self.assertIn("expired approval: approved_emergency codex:*", run_probe(second, first))
        self.assertEqual(orch.load_file(self.assets)["preferences"]["approved_emergency"], [])

    def test_group_resets_scope_model_approvals_and_provider_wildcards(self):
        near = "2026-11-20T21:10:00+00:00"
        far = "2026-11-20T22:00:00+00:00"
        self.config["providers"] = [{"id": "relay", "groups": [
            {"name": "A", "models": ["gpt-6-2-sol"], "windows": [{"resets_at": far}]},
            {"name": "B", "models": ["claude-opus-5-5"], "resets_at": near},
        ]}]
        now = orch.get_now("2026-11-20T21:30:00Z")
        for target, expected in (("gpt-6-2-sol@max", 1), ("relay:*", 0)):
            self.config["preferences"]["approved_emergency"] = [{"target": target, "until": "reset"}]
            rc, out = self.cli("probe")
            self.assertEqual(rc, 0, out)
            saved = orch.load_file(self.assets)
            rows, _, _ = orch.candidates(catalog=self.catalog, assets=saved, available=["relay:gpt-6-2-sol"],
                                         floor=57, floors=orch.FLOORS, now=now)
            self.assertEqual(len(rows), expected)

    def test_probe_binds_new_grants_after_replacing_stale_observations(self):
        self.config["providers"][0].update(
            service_tier="fast-when-approved", resets_at="2026-11-20T20:00:00Z", window="5h",
        )
        self.config["preferences"].update(
            approved_emergency=[{"target": "codex:*", "until": "reset"}],
            approved_fast=[{"target": "codex", "until": "reset:7d", "when": {"risk": ["low"]}}],
        )
        args = ("--complexity", "frontier", "--risk", "low", "--available", self.SOL)
        rc, out = self.cli("select", *args)
        self.assertNotIn("dispatch codex/", out)
        soon = "2026-11-20T22:00:00+00:00"
        later = "2026-11-21T03:00:00+00:00"
        windows = [{"used_percent": 10, "window": label, "resets_at": deadline}
                   for label, deadline in (("5h", soon), ("7d", later))]
        with mock.patch.object(orch, "probe_codex", return_value=({**windows[0], "windows": windows}, None)):
            with contextlib.redirect_stdout(io.StringIO()) as output:
                rc = orch.probe(orch.build_parser().parse_args(["probe", "--assets", self.assets, "--now", self.NOW]))
        self.assertEqual(rc, 0, output.getvalue())
        self.assertNotIn("expired approval", output.getvalue())
        self.config = orch.load_file(self.assets)
        prefs = self.config["preferences"]
        self.assertEqual(prefs["approved_emergency"][0]["until"], soon)
        self.assertEqual(prefs["approved_fast"][0]["until"], later)
        self.assertEqual(prefs["approved_fast"][0]["when"], {"risk": ["low"]})
        rc, out = self.cli("select", *args)
        self.assertEqual(rc, 0, out)
        self.assertIn("service_tier=fast", out)
        # The short-window expiry must not move to the still-future weekly boundary.
        res = orch.candidates(
            catalog=self.catalog, assets=self.config, available=[self.SOL], floor=57, floors=orch.FLOORS,
            now=orch.get_now(soon),
        )
        self.assertEqual(res[0], [])

    def test_next_reset_probe_and_service_tier(self):
        self.config["providers"] = [{"id": "codex", "service_tier": "fast-when-approved"}]
        self.config["preferences"].update(
            approved_emergency=[{"target": "codex:*", "until": "next-reset"}],
            approved_fast=[{"target": "codex", "until": "next-reset", "tier": "ultrafast",
                            "backstop": "2026-11-21T04:00:00Z", "when": {"risk": ["low"]}}],
        )
        args = ("--complexity", "standard", "--risk", "low", "--available", self.SOL)
        self.assertIn("service_tier=default", self.cli("select", *args)[1])
        now = orch.get_now(self.NOW)
        self.assertFalse(orch._active_approvals(self.catalog, self.config, "approved_emergency", now))

        def probe(reset, used):
            sample = {"window": "5h", "resets_at": reset, "used_percent": used}
            with mock.patch.object(orch, "probe_codex", return_value=(sample, None)), contextlib.redirect_stdout(io.StringIO()) as output:
                orch.probe(orch.build_parser().parse_args(["probe", "--assets", self.assets, "--now", self.NOW]))
            self.config = orch.load_file(self.assets)
            return output.getvalue()

        reset = "2026-11-21T02:00:00Z"
        probe(reset, 60)
        self.assertEqual(orch._active_approvals(self.catalog, self.config, "approved_emergency", now), {"codex:*"})
        self.assertEqual(self.cli("check")[0], 0)
        out = self.cli("select", *args)[1]
        self.assertIn("service_tier=default", out.splitlines()[-1])
        self.assertIn("advisory: codex/gpt-6-2-sol does not expose ultrafast", out)
        astra = next(m for m in self.catalog["models"] if m["id"] == "gpt-6-2-astra")
        catalog = os.path.join(os.path.dirname(self.assets), "catalog.local.yaml")
        _write(catalog, "models: " + json.dumps([{**astra, "rating": "estimated", "scores": {"high": 60}}]))
        out = self.cli("select", *args[:-1], "codex:gpt-6-2-astra")[1]
        self.assertIn("service_tier=ultrafast", out.splitlines()[-1])
        self.config["preferences"]["approved_fast"][0]["backstop"] = self.NOW
        self.assertIn("service_tier=default", self.cli("select", *args[:-1], "codex:gpt-6-2-astra")[1].splitlines()[-1])
        self.config["preferences"]["approved_fast"][0]["backstop"] = "2026-11-21T04:00:00Z"
        self.write_config()
        self.assertNotIn("ended", probe(reset, 41))
        out = probe("2026-11-21T03:00:00Z", 50)
        for target in ("codex", "codex:*"):
            self.assertIn(f"advisory: grant {target} ended at observed reset 2026-", out)
        self.assertEqual(self.config["preferences"]["approved_fast"], [])

    def test_drop_margin_and_backstop(self):
        now = orch.get_now(self.NOW)
        for margin, drop, expected in ((20, 20, False), (25, 20, True), (25, 25, False)):
            grant = {"target": "pool", "until": "next-reset", "backstop": "2026-11-20T22:00:00Z"}
            prefs = {"approved_fast": [grant]}
            if margin != 20:
                prefs["approvals"] = {"reset_drop_margin": margin}
            self.config = {"preferences": prefs, "providers": [{"id": "pool", "used_percent": 80}]}
            self.cli("check")
            orch._refresh_approvals(self.assets, self.catalog, now, bind_resets=True)
            self.config = orch.load_file(self.assets)
            self.config["providers"][0]["used_percent"] -= drop
            self.cli("check")
            orch._refresh_approvals(self.assets, self.catalog, now, bind_resets=True)
            assets = orch.load_file(self.assets)
            self.assertEqual(bool(orch._active_approvals(self.catalog, assets, "approved_fast", now)), expected)
            end = orch.get_now(grant["backstop"])
            self.assertFalse(orch._active_approvals(self.catalog, assets, "approved_fast", end))
            orch._refresh_approvals(self.assets, self.catalog, end)
            self.assertEqual(orch.load_file(self.assets)["preferences"]["approved_fast"], [])

    def test_unavailable_tier_and_grant_validation(self):
        self.config["providers"][1]["service_tier"] = "fast-when-approved"
        grant = {"target": "claudeAgent", "tier": "ultrafast"}
        self.config["preferences"]["approved_fast"] = [grant]
        _, out = self.cli("select", "--complexity", "standard", "--risk", "low", "--available", self.OPUS)
        self.assertIn("service_tier=default", out)
        self.assertIn("advisory:", out)
        self.assertIn("ultrafast", out)
        for fields in ({"tier": "turbo"}, {"unexpected": 1}, {"backstop": self.NOW},
                       {"until": "next-reset", "backstop": "2026-01-01"}, {"until": "next-reset", "bound": {}}):
            self.config["preferences"]["approved_fast"] = [{"target": "codex", **fields}]
            rc, out = self.cli("check")
            self.assertNotEqual(rc, 0, out)
            self.assertIn("approved_fast", out)

    def test_failed_probe_does_not_bind_stale_readings(self):
        self.config["providers"] = [{"id": "codex", "used_percent": 80}]
        self.config["preferences"]["approved_fast"] = [{"target": "codex", "until": "next-reset"}]
        self.cli("check")
        with mock.patch.object(orch, "probe_codex", return_value=(None, "offline")), contextlib.redirect_stdout(io.StringIO()):
            orch.probe(orch.build_parser().parse_args(["probe", "--assets", self.assets, "--now", self.NOW]))
        self.assertNotIn("bound", orch.load_file(self.assets)["preferences"]["approved_fast"][0])

    def refresh_sample(self, now, windows, observed=("pool",)):
        self.config["providers"] = [{"id": "pool", "windows": windows}]
        self.write_config()
        notes = orch._refresh_approvals(self.assets, self.catalog, orch.get_now(now), bind_resets=True, observed=observed)
        self.config = orch.load_file(self.assets)
        return notes

    def test_next_reset_ignores_informational_weekly_spend(self):
        self.config["providers"] = [{"id": "claudeAgent", "probe": {"kind": "claude"}}]
        self.config["preferences"] = {"approved_fast": [{"target": "claudeAgent", "until": "next-reset"}]}
        self.write_config()
        now = orch.get_now(self.NOW)
        for quota, spend in ((60, 80), (60, 5), (40, 5)):
            windows = [
                {"window": "5h", "used_percent": 30, "resets_at": "2026-11-21T02:00:00Z"},
                {"window": "7d", "used_percent": quota, "resets_at": "2026-11-27T21:00:00Z"},
                {"window": "weekly", "used_percent": spend, "informational": True},
            ]
            result = {**windows[1], "windows": windows}
            with mock.patch.object(orch, "probe_claude", return_value=(result, None)), contextlib.redirect_stdout(io.StringIO()) as out:
                orch.probe(orch.build_parser().parse_args(["probe", "--assets", self.assets, "--now", self.NOW]))
            self.config = orch.load_file(self.assets)
            grants = self.config["preferences"]["approved_fast"]
            if quota == 40:
                self.assertEqual(grants, [])
                self.assertIn("grant claudeAgent ended at observed reset", out.getvalue())
            else:
                rc, check = self.cli("check")
                self.assertEqual(rc, 0, check)
                self.assertEqual(len(grants[0]["bound"]), 2)
                self.assertEqual(orch._active_approvals(self.catalog, self.config, "approved_fast", now), {"claudeAgent"})

    def test_next_reset_distinguishes_real_windows_with_the_same_duration(self):
        self.config["preferences"] = {"approved_emergency": [{"target": "pool:*", "until": "next-reset"}]}
        seven_day = {"window": "7d", "used_percent": 80}
        weekly = {"window": "weekly", "used_percent": 10}
        self.refresh_sample(self.NOW, [seven_day, weekly])
        rc, out = self.cli("check")
        self.assertEqual(rc, 0, out)
        bound = self.config["preferences"]["approved_emergency"][0]["bound"]
        self.assertEqual({row["scope"] for row in bound}, {repr(("pool", None, w)) for w in ("7d", "weekly")})
        self.assertFalse(self.refresh_sample(self.NOW, [weekly, seven_day]))
        self.assertTrue(self.refresh_sample(self.NOW, [weekly, {**seven_day, "used_percent": 60}]))
        self.assertEqual(self.config["preferences"]["approved_emergency"], [])

    def test_synthetic_reset_from_codex_probe(self):
        self.config["providers"] = [{"id": "codex"}]
        self.config["preferences"] = {"approved_emergency": [{"target": "codex:*", "until": "next-reset"}]}
        self.write_config()
        deadline = "2026-11-20T22:00:00Z"
        samples = [({"window": "5h", "used_percent": 10, "resets_at": deadline}, None),
                   ({"window": "reset", "used_percent": 0}, None)]
        with mock.patch.object(orch, "probe_codex", side_effect=samples), contextlib.redirect_stdout(io.StringIO()) as output:
            for stamp in (self.NOW, deadline):
                orch.probe(orch.build_parser().parse_args(["probe", "--assets", self.assets, "--now", stamp]))
        self.assertIn("advisory: grant codex:* ended at observed reset", output.getvalue())
        self.assertEqual(orch.load_file(self.assets)["preferences"]["approved_emergency"], [])

    def test_reset_signals_after_bound_deadline(self):
        deadline = "2026-11-20T22:00:00Z"
        short = {"window": "5h", "used_percent": 10, "resets_at": deadline}
        long = {"window": "7d", "used_percent": 50, "resets_at": "2026-11-24T22:00:00Z"}
        for current in ([short, long, {"window": "reset", "used_percent": 0}], [{"window": "5h", "used_percent": 0}],
                        [{"window": "5h", "used_percent": 10}], [{**short, "used_percent": 9}], [long]):
            with self.subTest(current=current):
                self.config["preferences"] = {"approved_fast": [{"target": "pool", "until": "next-reset"}]}
                self.refresh_sample(self.NOW, [short, long])
                self.assertFalse(self.refresh_sample(self.NOW, [long]))
                self.assertFalse(self.refresh_sample(deadline, current, observed=("other",)))
                self.assertFalse(self.refresh_sample(deadline, [short, long]))
                notes = self.refresh_sample(deadline, current)
                self.assertEqual(self.config["preferences"]["approved_fast"], [])
                self.assertIn("ended at observed reset", notes[0])

    def test_noise_does_not_move_the_baseline(self):
        self.config["preferences"] = {"approved_fast": [{"target": "pool", "until": "next-reset"}]}
        for stamp in ("22:00:00", "22:00:01", "22:01:00", "22:01:01"):
            notes = self.refresh_sample(self.NOW, [{"window": "5h", "resets_at": f"2026-11-20T{stamp}Z"}])
            self.assertEqual(bool(notes), stamp == "22:01:01", stamp)

    def test_observed_pool_without_any_matching_scope_revokes_grant(self):
        self.config["preferences"] = {"approved_fast": [{"target": "pool", "until": "next-reset"}]}
        self.refresh_sample(self.NOW, [{"window": "5h", "used_percent": 20}])
        self.refresh_sample(self.NOW, [{"window": "7d", "used_percent": 20}])
        self.assertEqual(self.config["preferences"]["approved_fast"], [])

    def test_invalid_binding_never_reauthorizes(self):
        for bound in ([], [{"scope": "bogus", "used_percent": 10}],
                      [{"scope": "('other', None, 18000)", "used_percent": 10}],
                      [{"scope": "('pool', None, 18000)", "resets_at": "invalid"}]):
            with self.subTest(bound=bound):
                self.config["preferences"] = {"approved_fast": [{"target": "pool", "until": "next-reset", "bound": bound}]}
                self.config["providers"] = [{"id": "pool", "window": "5h", "used_percent": 2}]
                rc, out = self.cli("check")
                self.assertEqual(rc, 1, out)
                self.assertIn("remove the grant and ask the owner for a new approval", out.splitlines()[-1])
                self.assertNotIn("remove bound", out)
                self.assertFalse(orch._active_approvals(self.catalog, self.config, "approved_fast", orch.get_now(self.NOW)))
                self.refresh_sample(self.NOW, [{"window": "5h", "used_percent": 2}])
                self.assertFalse(orch._active_approvals(self.catalog, self.config, "approved_fast", orch.get_now(self.NOW)))

    def test_next_reset_compares_matching_windows_only(self):
        now = orch.get_now(self.NOW)
        self.config = {
            "preferences": {"approved_emergency": [{"target": "pool:*", "until": "next-reset"}]},
            "providers": [{"id": "pool", "windows": [
                {"window": "5h", "used_percent": 90}, {"window": "7d", "used_percent": 10},
            ]}],
        }
        self.cli("check")
        orch._refresh_approvals(self.assets, self.catalog, now, bind_resets=True)
        self.config = orch.load_file(self.assets)
        windows = self.config["providers"][0]["windows"]
        windows.reverse()
        self.cli("check")
        self.assertFalse(orch._refresh_approvals(self.assets, self.catalog, now, bind_resets=True))
        windows[1]["used_percent"] = 70
        self.cli("check")
        self.assertTrue(orch._refresh_approvals(self.assets, self.catalog, now, bind_resets=True))

    def test_model_can_restrict_tiers_and_invalid_margin_fails_closed(self):
        self.config["providers"][0]["service_tier"] = "fast-when-approved"
        self.config["preferences"]["approved_fast"] = [{"target": "codex", "tier": "ultrafast"}]
        model = {"id": "example", "service_tiers": ["fast"]}
        notes = []
        tier, _ = orch._service_tier(self.catalog, self.config, "codex", orch.get_now(self.NOW), model, notes)
        self.assertEqual(tier, "default")
        self.assertIn("codex/example", notes[0])
        self.config["preferences"]["approvals"] = {"reset_drop_margin": -1}
        rc, out = self.cli("check")
        self.assertEqual(rc, 1, out)
        self.assertIn("reset_drop_margin", out.splitlines()[-1])
        self.assertIn("orch.py check --assets", out.splitlines()[-1])

    def test_named_reset_waits_for_its_window(self):
        self.config["providers"] = [{"id": "pool", "window": "5h", "resets_at": "2026-11-20T22:00:00Z"}]
        grants = [{"target": "pool:*", "until": "reset:7d"}]
        self.config["preferences"]["approved_emergency"] = grants
        rc, out = self.cli("probe")
        self.assertEqual(rc, 0, out)
        self.assertEqual(orch.load_file(self.assets)["preferences"]["approved_emergency"], grants)

    def test_check_warns_about_unlisted_provider_approval_targets(self):
        self.config["preferences"].update(approved_emergency=["missing:*", "codex:*"],
                                         approved_fast=[{"target": "missing", "until": "reset:7d"}])
        rc, out = self.cli("check")
        self.assertEqual(rc, 0, out)
        self.assertIn("warning:", out)
        self.assertIn("missing", out)
        self.assertNotIn("codex", out)
        self.assertTrue(out.splitlines()[-1].startswith("ok:"))

    def test_check_warns_only_about_unknown_windows_for_the_grants_scope(self):
        self.config["providers"] = [
            {"id": "pool-a", "groups": [
                {"name": "one", "models": ["gpt-6-2-sol"], "windows": [{"window": "2h"}]},
                {"name": "two", "models": ["claude-opus-5-5"], "windows": [{"window": "3h"}]},
            ]},
            {"id": "pool-b", "windows": [{"window": "4h"}]},
        ]
        self.config["preferences"].update(
            approved_emergency=[{"target": "gpt-6-2-sol@max", "until": until}
                                for until in ("reset:weekly", "reset:120m", "reset:3h")],
            approved_fast=[{"target": "pool-a", "until": until}
                           for until in ("reset:3h", "reset:4h", "reset:7days")],
        )
        rc, out = self.cli("check")
        self.assertEqual(rc, 0, out)
        warnings = [line for line in out.splitlines() if line.startswith("warning: unknown approval reset")]
        self.assertEqual(len(warnings), 1, out)
        for label in ("approved_emergency gpt-6-2-sol@max (reset:3h)",
                      "approved_fast pool-a (reset:4h)", "approved_fast pool-a (reset:7days)"):
            self.assertIn(label, warnings[0])
        self.assertEqual(warnings[0].count("(reset:"), 3, out)

    def test_select_reports_only_pending_grants_that_change_its_decision(self):
        catalog = os.path.join(os.path.dirname(self.assets), "catalog.yaml")
        with open(CATALOG_PATH, encoding="utf-8") as original:
            _write(catalog, original.read().replace("codex: {fast_quota_multiplier: 2.5, standard_service_tiers: [default, standard, flex, auto], t3_tier_option: serviceTier}",
                                                   "pool-a: {fast_quota_multiplier: 2.5}\n  pool-b: {fast_quota_multiplier: 2.5}"))
        self.config["providers"] = [
            {"id": "pool-a", "service_tier": "fast-when-approved", "policy": "normal"},
            {"id": "pool-b", "service_tier": "fast-when-approved", "policy": "preserve"},
            {"id": "pool-c", "pay_per_use": True},
        ]
        self.config["preferences"].update(
            approved_fast=[{"target": "pool-a", "until": "reset:5h", "when": {"risk": ["high"]}},
                           *({"target": pool, "until": "reset:5h", "when": {"risk": ["low"]}}
                             for pool in ("pool-a", "pool-b"))],
            approved_emergency=[{"target": "pool-c:*", "until": "reset"}],
        )
        rc, out = self.cli("select", "--catalog", catalog, "--complexity", "standard", "--risk", "low",
                           "--available", "pool-a:gpt-6-2-sol,pool-b:gpt-6-2-sol,pool-c:gpt-6-2-astra")
        self.assertEqual(rc, 0, out)
        self.assertEqual(out.count("is pending; run probe"), 1, out)
        self.assertIn("note: approved_fast pool-a (reset:5h) is pending", out)
        self.assertIn("dispatch pool-a/gpt-6-2-sol", out.splitlines()[-1])
        self.assertIn("service_tier=default", out.splitlines()[-1])
        self.assertEqual(orch.load_file(self.assets)["preferences"], self.config["preferences"])

    def test_custom_pool_multiplier_is_used_by_select_and_log(self):
        catalog = os.path.join(os.path.dirname(self.assets), "catalog.yaml")
        with open(CATALOG_PATH, encoding="utf-8") as original:
            _write(catalog, original.read().replace("codex: {fast_quota_multiplier: 2.5, standard_service_tiers: [default, standard, flex, auto], t3_tier_option: serviceTier}",
                                                    "pool-a: {fast_quota_multiplier: 3.2}"))
        self.config["providers"] = [
            {"id": "pool-a", "family": "openai", "service_tier": "fast-when-approved",
             "resets_at": "2026-11-20T22:00:00Z"},
            {"id": "pool-b", "family": "openai", "service_tier": "fast-when-approved",
             "resets_at": "2026-11-20T23:00:00Z"},
        ]
        self.config["preferences"]["approved_fast"] = [
            {"target": "pool-a", "until": "reset"},
        ]
        rc, out = self.cli("probe", "--catalog", catalog)
        self.assertEqual(rc, 0, out)
        self.config = orch.load_file(self.assets)
        for provider, tier in (("pool-a", "fast, quota_multiplier=3.2"), ("pool-b", "default")):
            rc, out = self.cli("select", "--catalog", catalog, "--complexity", "standard", "--risk", "low",
                               "--available", f"{provider}:gpt-6-2-sol")
            self.assertEqual(rc, 0, out)
            self.assertIn(f"(service_tier={tier})", out.splitlines()[-1])
        ledger = os.path.join(os.path.dirname(self.assets), "decision.jsonl")
        rc, out = self.cli("log", "--catalog", catalog, "--ledger", ledger, "--event", "select", "--repo", "demo",
                           "--complexity", "standard", "--risk", "low", "--provider", "pool-b",
                           "--model", "gpt-6-2-sol", "--effort", "low", "--effective", "pool-a:gpt-6-2-sol@low",
                           "--service-tier", "fast")
        self.assertEqual(rc, 0, out)
        with open(ledger, encoding="utf-8") as fh:
            self.assertEqual(json.load(fh)["quota_multiplier"], 3.2)

    def test_probe_expires_both_grant_types_in_block_yaml_and_keeps_siblings(self):
        deadline = "2026-11-20T16:00:00-05:00"
        _write(self.assets, f"""version: 1
preferences:
  approved_emergency: # owner approvals
  - gpt-6-2-sol@max
  # A one-time grant.
  - target: "pool:*"
    until: {deadline}
  # Keep this separator.
  below_tier: wait # keep this setting
  approved_fast: [{{target: pool, until: {deadline}}}]
providers:
  - id: pool
    service_tier: fast-when-approved
""")
        p = run_cli(ORCH, "probe", "--assets", self.assets, "--now", self.NOW, capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(p.stdout.count("expired approval:"), 2)
        self.assertEqual(orch.load_file(self.assets)["preferences"],
                         {"approved_emergency": ["gpt-6-2-sol@max"], "below_tier": "wait", "approved_fast": []})
        with open(self.assets, encoding="utf-8") as fh:
            source = fh.read()
        self.assertIn("approved_emergency: # owner approvals", source)
        self.assertIn("  # Keep this separator.\n  below_tier: wait # keep this setting", source)

    def test_expiry_write_keeps_a_concurrent_provider_update(self):
        _write(self.assets, """preferences:
  approved_emergency: [{target: "pool:*", until: 2026-11-20T20:00:00Z}]
providers:
  - id: pool
    status: ok
""")
        now = orch.get_now(self.NOW)
        writing, proceed = threading.Event(), threading.Event()
        atomic_text = orch._atomic_text

        def hold_expiry_write(path, source):
            if "approved_emergency: []" in source and not writing.is_set():
                writing.set()
                if not proceed.wait(5):
                    raise TimeoutError("test did not release the expiry write")
            atomic_text(path, source)

        with mock.patch.object(orch, "_atomic_text", side_effect=hold_expiry_write):
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
                expiry = executor.submit(orch._refresh_approvals, self.assets, self.catalog, now)
                self.assertTrue(writing.wait(5))
                status = executor.submit(orch.edit_provider, self.assets, "pool", {"status": "low"}, now)
                try:
                    status.result(timeout=0.5)
                except concurrent.futures.TimeoutError:
                    pass
                finally:
                    proceed.set()
                status.result()
                expiry.result()
        config = orch.load_file(self.assets)
        self.assertEqual(config["providers"][0]["status"], "low")
        self.assertEqual(config["preferences"]["approved_emergency"], [])

    def test_check_validates_approval_shape_deadline_and_service_tier(self):
        self.config["providers"][0]["service_tier"] = "turbo"
        self.config["preferences"].update(
            approved_emergency=[{"target": "codex:*", "until": "2026-11-20T22:00:00"},
                                {"target": "codex:*", "expiry": "reset"}, "missing:**",
                                {"target": "codex:*", "until": "reset:"}],
            approved_fast=[{"target": "codex", "until": None}],
        )
        rc, out = self.cli("check")
        self.assertEqual(rc, 1, out)
        for detail in ("ISO 8601", "expiry", "missing:**", "approved_fast", "service_tier"):
            self.assertIn(detail, out)
        self.assertTrue(out.splitlines()[-1].startswith("error:"))

    def test_fast_dispatch_and_ledger_keep_effective_tier_and_multiplier(self):
        self.config["providers"][0]["service_tier"] = "fast-when-approved"
        self.config["preferences"]["approved_fast"] = [{"target": "codex", "until": "2026-11-20T22:00:00Z"}]
        args = ("--complexity", "standard", "--risk", "low", "--available", self.SOL)
        rc, out = self.cli("select", *args)
        self.assertEqual(rc, 0, out)
        self.assertIn("service_tier=fast", out.splitlines()[-1])
        self.assertIn("quota_multiplier=2.5", out.splitlines()[-1])

        ledger = os.path.join(os.path.dirname(self.assets), "decision.jsonl")
        common = ("--repo", "demo", "--ref", "work", "--ledger", ledger)
        rc, out = self.cli("log", "--event", "select", *common, "--complexity", "standard", "--risk", "low",
                           "--provider", "codex", "--model", "gpt-6-2-sol", "--effort", "medium", "--service-tier", "fast")
        self.assertEqual(rc, 0, out)
        rc, out = self.cli("log", "--event", "complete", *common, "--outcome", "ok")
        self.assertEqual(rc, 0, out)
        with open(ledger, encoding="utf-8") as fh:
            rows = [json.loads(line) for line in fh]
        self.assertEqual([(row["service_tier"], row["quota_multiplier"]) for row in rows], [("fast", 2.5)] * 2)

        self.config["preferences"]["approved_fast"][0]["until"] = self.NOW
        rc, out = self.cli("select", *args)
        self.assertEqual(rc, 0, out)
        self.assertIn("service_tier=default", out.splitlines()[-1])
        self.config["providers"][0]["service_tier"] = "fast"
        rc, out = self.cli("select", *args)
        self.assertEqual(rc, 0, out)
        self.assertIn("service_tier=fast", out.splitlines()[-1])
