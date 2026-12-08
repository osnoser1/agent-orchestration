"""Retro cap configuration fails closed before changing the ledger."""

from tests._isolation import isolate_module
from tests._orch_test_support import CLI_NOW, _OrchCliFixture
from tests.test_orch_retro import filing, friction, start

setUpModule = isolate_module


class TestRetroCapConfig(_OrchCliFixture):
    def commands(self):
        read_flags = ("--assets", str(self.assets))
        retro = ("retro-check", "--repo", "demo-app")
        return (
            (("check",), (*read_flags, "--now", CLI_NOW)),
            (("policy", "--check"), read_flags),
            ((*retro, "--file", "critical-group", "--claim", "c1", "--rows", "1", "--severity", "P0"), None),
            ((*retro, "--dispatch", "#10"), None),
        )

    def write_policy(self, retro):
        (self.root / "AGENTS.md").write_text(
            f"## Orchestration\n- Repo-name: demo-app\n- Retro: {retro}\n", encoding="utf-8",
        )

    def seed_at_cap(self):
        self.ledger.unlink(missing_ok=True)
        self.seed(friction(severity="P0"), start(),
                  {**filing("counted", issue="#9"), "rows": [2]},
                  {**filing("critical", hours=30, issue="#10", severity="P0"), "rows": [3]})

    def assert_rejected(self, args, flags, *diagnostic):
        self.seed_at_cap()
        before = self.ledger.read_bytes()
        out = self.cli(*args, flags=flags, want=1)
        actions = [line for line in out.splitlines() if line.startswith("action:")]
        self.assertEqual(len(actions), 1, out)
        for fragment in diagnostic:
            self.assertIn(fragment, actions[0])
        self.assertEqual(self.ledger.read_bytes(), before)

    def test_unknown_key_in_either_source_blocks_all_commands(self):
        for source in ("assets", "policy"):
            with self.subTest(source=source):
                if source == "assets":
                    self.write_assets("  retro: {max_groups_per_day: 1, cap_exempt_severty: off}\n")
                    expected = "preferences.retro"
                else:
                    self.write_assets()
                    self.write_policy('{"max_groups_per_day": 1, "cap_exempt_severty": "off"}')
                    expected = "Retro"
                for args, flags in self.commands():
                    with self.subTest(command=args):
                        self.assert_rejected(args, flags, expected, "'cap_exempt_severty'",
                                             "valid keys", "cap_exempt_severity", "max_groups_per_day")

    def test_invalid_assets_exemption_blocks_even_with_a_valid_policy_override(self):
        self.write_policy('{"cap_exempt_severity": "high"}')
        for value in ("none", "null", "false"):
            self.write_assets(f"  retro: {{max_groups_per_day: 1, cap_exempt_severity: {value}}}\n")
            for args, flags in self.commands():
                with self.subTest(value=value, command=args):
                    self.assert_rejected(args, flags, "preferences.retro.cap_exempt_severity",
                                         "off", "critical", "high")

    def test_unusable_retro_map_cannot_fall_back_to_a_cap_exemption(self):
        for invalid in ("[]", '{"max_groups_per_day": false}'):
            with self.subTest(policy=invalid):
                self.write_policy(invalid)
                for args, flags in self.commands()[2:]:
                    self.assert_rejected(args, flags, "fix the retro policy")


    def test_empty_retro_namespace_is_optional(self):
        for value in ("", " # cadence", " null", " {}"):
            with self.subTest(value=value):
                self.write_assets(f"  retro:{value}\n")
                for args, flags in self.commands()[:2]:
                    self.cli(*args, flags=flags)
                self.cli("retro-check", "--repo", "demo-app")

    def test_overlay_retro_errors_name_the_overlay(self):
        for value, diagnostic in (
            ("{cap_exempt_severty: off}", "'cap_exempt_severty'"),
            ("{cap_exempt_severity: null}", "set harnesses.demo.preferences.retro.cap_exempt_severity"),
            ("[]", "as a map"),
        ):
            with self.subTest(value=value):
                self.write_assets()
                with self.assets.open("a", encoding="utf-8") as fh:
                    fh.write(f"harnesses:\n  demo:\n    preferences:\n      retro: {value}\n")
                for args, flags in self.commands():
                    # Check inspects every overlay, including ones that are not active.
                    scoped = args if args[0] == "check" else ("--harness", "demo", *args)
                    self.assert_rejected(scoped, flags, "harnesses.demo.preferences.retro", diagnostic)

    def test_valid_overlay_cannot_mask_invalid_base(self):
        self.write_assets("  retro: {cap_exempt_severity: null}\n")
        with self.assets.open("a", encoding="utf-8") as fh:
            fh.write("harnesses: {demo: {preferences: {retro: {cap_exempt_severity: critical}}}}\n")
        for args, flags in self.commands()[1:]:
            self.assert_rejected(("--harness", "demo", *args), flags, "set preferences.retro.cap_exempt_severity")

    def test_null_overlay_keeps_base_cap_exemption_off(self):
        for value in ("", " null"):
            with self.subTest(value=value):
                self.write_assets("  retro: {max_groups_per_day: 1, cap_exempt_severity: off}\n")
                with self.assets.open("a", encoding="utf-8") as fh:
                    fh.write(f"harnesses:\n  demo:\n    preferences:\n      retro:{value}\n")
                self.seed_at_cap()
                before = self.ledger.read_bytes()
                args, flags = self.commands()[2]
                out = self.cli("--harness", "demo", *args, flags=flags)
                self.assertIn("action: hold critical-group for the next filing window", out)
                self.assertEqual(self.ledger.read_bytes(), before)
                args, flags = self.commands()[3]
                out = self.cli("--harness", "demo", *args, flags=flags)
                self.assertIn("action: hold #10 for the next batch", out)
                self.assertEqual(self.rows()[-1]["event"], "dispatch-hold")

    def test_registered_upstream_preferences_are_accepted(self):
        self.write_assets("  retro: {upstream_auto: [maintainers/sample-skill]}\n")
        for args, flags in self.commands()[:2]:
            self.cli(*args, flags=flags)
        self.cli("retro-check", "--repo", "demo-app")

    def test_invalid_retro_preference_values_cannot_exempt(self):
        for setting in ("max_groups_per_day: 0", "default_lane: null", "upstream_auto: null"):
            with self.subTest(setting=setting):
                self.write_assets(f"  retro: {{{setting}}}\n")
                for args, flags in self.commands()[2:]:
                    self.assert_rejected(args, flags, "fix preferences.retro." + setting.split(":")[0])

    def test_malformed_retro_policy_cannot_fall_back_to_a_cap_exemption(self):
        for line in ("  - Retro:", "+ Retro:", "Retro:", "| Retro:", "\ufeff- Retro:", "| Retro |"):
            with self.subTest(line=line):
                (self.root / "AGENTS.md").write_text(
                    f'## Orchestration\n{line} {{"cap_exempt_severity": "off"}}\n- Repo-name: demo-app\n',
                    encoding="utf-8",
                )
                args, flags = self.commands()[1]
                self.assertIn("Retro", self.cli(*args, flags=flags, want=1))
                for args, flags in self.commands()[2:]:
                    self.assert_rejected(args, flags, "fix the retro policy")
