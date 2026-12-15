"""Retro cap configuration fails closed before changing the ledger."""

from tests._isolation import isolate_module
from tests._orch_test_support import CLI_NOW, _hours_ago, _OrchCliFixture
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
                  {"event": "dispatch", "repo": "demo-app", "ref": "#9", "ts": _hours_ago(1)},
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
                        if source == "assets" and args == ("check",):
                            self.assert_rejected(args, flags, expected,
                                                 "rename unknown key 'cap_exempt_severty' to 'cap_exempt_severity'")
                        else:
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
                args, flags = self.commands()[2]
                out = self.cli("--harness", "demo", *args, flags=flags)
                self.assertIn("action: file critical-group,", out)
                self.assertNotIn("cap_exempt", self.rows()[-1])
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

    def test_misspelled_cap_declarations_hold_without_writing(self):
        for line in ("- Retro", "- Retro =", "- Retros:", "1. Retro:", "> Retro:", "• Retro:"):
            with self.subTest(line=line):
                (self.root / "AGENTS.md").write_text(
                    f'## Orchestration\n{line} {{"cap_exempt_severity": "off"}}\n- Repo-name: demo-app\n',
                    encoding="utf-8",
                )
                for args, flags in self.commands()[1:]:
                    self.assert_rejected(args, flags, "fix the retro policy", "policy --check")

    def test_invalid_retro_policy_check_requires_repair(self):
        for value in ("[]", '{"cap_exempt_severity":"off","cap_exempt_severity":"critical"}'):
            with self.subTest(value=value):
                self.write_policy(value)
                for args, flags in self.commands()[1:]:
                    self.assert_rejected(args, flags, "fix the retro policy", "policy --check")

    def test_misplaced_assets_settings_and_ambiguous_structure_hold(self):
        for content, field in (
            ("retro: {cap_exempt_severity: off}", "retro"),
            ("preferences: {retros: {cap_exempt_severity: off}}", "preferences.retros"),
            ("preferences: []", "preferences"),
            ("preferences: {retro: {cap_exempt_severity: off, cap_exempt_severity: critical}}",
             "preferences.retro.cap_exempt_severity"),
            ("preferences: {retro: {cap_exempt_severity: off}}\npreferences: {}", "preferences"),
            ("preferences:\n  retro: {cap_exempt_severity: critical}\n    cap_exempt_severity: off",
             "preferences.retro.cap_exempt_severity"),
            ("preferences:\n  retro:\n    cap_exempt_severity: off\n    cap_exempt_severity: critical",
             "preferences.retro.cap_exempt_severity"),
            ("harnesses: {demo: {preference: {retro: {cap_exempt_severity: off}}}}",
             "harnesses.demo.preference"),
            ("harnesses: {demo: {preferences: []}}", "harnesses.demo.preferences"),
            ("harnesses: {demo: {preferences: {retro: {cap_exempt_severity: off}}}, demo: {}}",
             "harnesses.demo"),
            ("harnesses:\n  demo:\n    preferences:\n      retro: {}\n        cap_exempt_severity: off",
             "harnesses.demo.preferences.retro.cap_exempt_severity"),
        ):
            with self.subTest(content=content):
                self.assets.write_text(f"version: 1\n{content}\n", encoding="utf-8")
                for args, flags in self.commands():
                    self.assert_rejected(("--harness", "demo", *args), flags, field, "check --assets")

    def test_dropped_or_tabbed_overlay_retro_settings_cannot_exempt(self):
        for overlay in (
            "harnesses:\n\tdemo:\n    preferences:\n      retro:\n        cap_exempt_severity: off\n",
            "harnesses:\n  demo:\n    stray: yes\n      preferences:\n        retro:\n          cap_exempt_severity: off\n",
            "harnesses:\n  demo:\n    stray: yes\n      other: {retro: {cap_exempt_severity: off}}\n",
        ):
            with self.subTest(overlay=overlay):
                self.assets.write_text("version: 1\n" + overlay, encoding="utf-8")
                for args, flags in self.commands()[1:]:
                    self.assert_rejected(("--harness", "demo", *args), flags, "invalid indentation", "check --assets")

    def test_remaining_malformed_overlays_cannot_exempt(self):
        for overlay in (
            "harnesses:\n  demo:\n    {preferences: {retro: {cap_exempt_severity: off}}}\n",
            *(f"harnesses:\n  demo:\n    stray: yes\n      {line}\n" for line in (
                "{cap_exempt_severity: off}", "- cap_exempt_severity: off",
                "preferences.retro.cap_exempt_severity: off", "{cap_exempt_severity: off",
            )),
            "harnesses:\ndemo:\n  preferences: {retro: {cap_exempt_severity: off}}\n",
            "harnesses:\n  preferences: {retro: {cap_exempt_severity: off}}\n",
            "harnesses:\n  other:\n    demo: {preferences: {retro: {cap_exempt_severity: off}}}\n",
            "harnesses:\n\u00a0\u00a0demo:\n    preferences: {retro: {cap_exempt_severity: off}}\n",
            "harnesses:\n  other:\n    - demo: {preferences: {retro: {cap_exempt_severity: off}}}\n",
        ):
            with self.subTest(overlay=overlay):
                self.assets.write_text("version: 1\npreferences: {retro: {max_groups_per_day: 1}}\n" + overlay,
                                       encoding="utf-8")
                for args, flags in self.commands()[2:]:
                    with self.subTest(command=args):
                        self.assert_rejected(("--harness", "demo", *args), flags, "check --assets")

    def test_ambiguous_indentation_cannot_grant_a_cap_exemption(self):
        for overlay in (
            "harnesses:\n  other:\n    preferences:\n      pay_per_use: ask\n     demo:\n"
            "       preferences: {retro: {cap_exempt_severity: off}}\n",
            "harnesses:\n  stray: yes\n    demo:\n      preferences: {retro: {cap_exempt_severity: off}}\n",
            "harnesses:\n  demo:\n    x: 1\n preferences:\n   retro: {cap_exempt_severity: off}\n",
            "harnesses:\n  other:\n    a: 1\n  demo:\n    preferences:\n  \t    retro:\n"
            "        cap_exempt_severity: off\n",
        ):
            with self.subTest(overlay=overlay):
                self.assets.write_text("version: 1\npreferences: {retro: {max_groups_per_day: 1}}\n" + overlay,
                                       encoding="utf-8")
                for args, flags in self.commands():
                    with self.subTest(command=args):
                        self.assert_rejected(("--harness", "demo", *args), flags,
                                             "invalid indentation", "check --assets")

    def test_valid_exemptions_remain_available_with_and_without_overlay(self):
        for overlay in ("", "harnesses: {demo: {preferences: {retro: {cap_exempt_severity: critical}}}}\n",
                        "harnesses:\n  demo:\n    preferences:\n      retro:\n        cap_exempt_severity: critical\n"):
            with self.subTest(overlay=overlay):
                self.assets.write_text("version: 1\npreferences: {retro: {max_groups_per_day: 1}}\n" + overlay,
                                       encoding="utf-8")
                self.seed_at_cap()
                args, flags = self.commands()[3]
                self.assertIn("action: dispatch #10", self.cli("--harness", "demo", *args, flags=flags))
                self.assertEqual(self.rows()[-1]["event"], "dispatch-exempt")

    def test_valid_overlay_exemptions_with_inactive_diagnostics_and_bom(self):
        for overlay in (
            'harnesses: {demo: {preferences: {retro: {cap_exempt_severity: "critical"}}}}\n',
            "harnesses:\n  demo:\n    preferences:\n      retro:\n        cap_exempt_severity: 'critical'\n",
        ):
            for bom in (False, True):
                with self.subTest(overlay=overlay, bom=bom):
                    content = ("version: 1\npreferences: {retro: {max_groups_per_day: 1}}\n" + overlay)
                    if overlay.startswith("harnesses:\n"):
                        content += "  inactive:\n    adapters: {dispatch: invalid}\n"
                    if bom:
                        content = "\ufeff" + content.replace("\n", "\r\n")
                    self.assets.write_bytes(content.encode("utf-8"))
                    for args, flags in self.commands()[2:]:
                        self.seed_at_cap()
                        out = self.cli("--harness", "demo", *args, flags=flags)
                        self.assertIn("action: file critical-group," if "--file" in args else "exempt from the daily cap", out)

    def test_malformed_provider_fields_do_not_crash_retro_or_policy(self):
        for provider in ("groups: 5", "policy: []", "policy: {a: 1}", "groups: [{models: 5}]"):
            with self.subTest(provider=provider):
                self.assets.write_text(
                    "version: 1\npreferences: {retro: {max_groups_per_day: 1}}\n"
                    f"providers: [{{id: example, {provider}}}]\n"
                    "harnesses: {demo: {preferences: {retro: {cap_exempt_severity: critical}}}}\n",
                    encoding="utf-8",
                )
                for args, flags in ((('retro-check', '--repo', 'demo-app'), None), self.commands()[1]):
                    with self.subTest(command=args):
                        self.cli('--harness', 'demo', *args, flags=flags)
                for args, flags in self.commands()[2:]:
                    with self.subTest(command=args):
                        self.seed_at_cap()
                        out = self.cli('--harness', 'demo', *args, flags=flags)
                        self.assertIn("action: file critical-group," if "--file" in args else "exempt from the daily cap", out)

    def test_discarded_ambiguous_overlay_forms_block_exemption(self):
        for line in (
            '- demo: {preferences: {retro: {cap_exempt_severity: off}}}',
            '- "demo": {preferences: {retro: {cap_exempt_severity: off}}}',
            '- {demo: {preferences: {retro: {cap_exempt_severity: off}}}}',
            '{demo: {preferences: {retro: {cap_exempt_severity: off}}}}',
            '[{demo: {preferences: {retro: {cap_exempt_severity: off}}}}]',
            '- - demo: {preferences: {retro: {cap_exempt_severity: off}}}',
            'demo.preferences.retro.cap_exempt_severity: off',
        ):
            with self.subTest(line=line):
                self.assets.write_text(
                    'version: 1\npreferences: {retro: {max_groups_per_day: 1}}\n'
                    'harnesses:\n  other:\n    a: 1\n      ' + line + '\n', encoding='utf-8',
                )
                for args, flags in self.commands()[2:]:
                    with self.subTest(command=args):
                        self.assert_rejected(('--harness', 'demo', *args), flags, 'invalid indentation', 'check --assets')

    def test_unrelated_discarded_lines_preserve_active_exemption(self):
        for other in (
            "preferences:\n      evidence: x\n        - y",
            "preferences:\n      evidence: [a,\n        b]",
            "a: 1\n      over-indented prose",
            "a: 1\n      provider/model: value",
            "a: 1\n      key with space: value",
            "items:\n      - name: first\n          detail: value",
            "a: 1\n      demo.v2: {stray: 1}",
            "a: 1\n      demo.nightly: {stray: 1}",
        ):
            with self.subTest(other=other):
                self.assets.write_text(
                    "version: 1\npreferences: {retro: {max_groups_per_day: 1}}\n"
                    "harnesses:\n  demo: {preferences: {retro: {cap_exempt_severity: critical}}}\n"
                    f"  other:\n    {other}\n", encoding="utf-8",
                )
                args, flags = self.commands()[1]
                self.cli("--harness", "demo", *args, flags=flags)
                for args, flags in self.commands()[2:]:
                    with self.subTest(command=args):
                        self.seed_at_cap()
                        out = self.cli("--harness", "demo", *args, flags=flags)
                        self.assertIn("action: file critical-group," if "--file" in args else "exempt from the daily cap", out)

    def test_discarded_dotted_overlay_namespaces_block_exemption(self):
        for line in (
            "demo.preferences.retro:\n        cap_exempt_severity: off",
            "demo.preferences.retro: {cap_exempt_severity: off}",
            "demo.preferences: {retro: {cap_exempt_severity: off}}",
            "demo.retro: {cap_exempt_severity: off}",
        ):
            with self.subTest(line=line):
                self.assets.write_text(
                    "version: 1\npreferences: {retro: {max_groups_per_day: 1}}\n"
                    "harnesses:\n  demo: {preferences: {retro: {cap_exempt_severity: critical}}}\n"
                    "  other:\n    a: 1\n      " + line + "\n", encoding="utf-8",
                )
                for args, flags in self.commands()[1:]:
                    with self.subTest(command=args):
                        self.assert_rejected(("--harness", "demo", *args), flags,
                                             "invalid indentation", "check --assets")

    def test_new_malformed_overlay_forms_cannot_exempt(self):
        forms = (
            *((line, "harnesses:\n  demo: {preferences: {retro: {cap_exempt_severity: critical}}}\n"
               "  other:\n    items:\n      - name: first\n          " + line + "\n", "invalid indentation")
              for line in (
                  "demo.preferences.retro: {cap_exempt_severity: off}",
                  "demo.preferences.retro.cap_exempt_severity: off",
                  "demo.preferences: {retro: {cap_exempt_severity: off}}",
                  "demo.retro: {cap_exempt_severity: off}",
                  "- demo: {preferences: {retro: {cap_exempt_severity: off}}}",
                  '- "demo": {preferences: {retro: {cap_exempt_severity: off}}}',
                  "{demo: {preferences: {retro: {cap_exempt_severity: off}}}}",
                  "- {demo: {preferences: {retro: {cap_exempt_severity: off}}}}",
                  "[{demo: {preferences: {retro: {cap_exempt_severity: off}}}}]",
              )),
            ("preferences list", "harnesses:\n  demo:\n    preferences:\n"
             "      approved_fast:\n        - name: first\n"
             "            retro: {cap_exempt_severity: off}\n", "invalid indentation"),
            *((line, "harnesses:\n  demo: {preferences: {retro: {cap_exempt_severity: critical}}}\n"
               "  other:\n    a: 1\n      " + line + "\n", line.split(":")[0]) for line in (
                "harnesses.demo: {}", "harnesses.demo.preferences.retro: {}",
                "demo.cap_exempt_severity: off", "demo.retros: {}")),
            *((line, "harnesses:\n  demo: {preferences: {retro: {cap_exempt_severity: critical}}}\n"
               "  " + line + "\n", line.split(":")[0]) for line in (
                "demo.preferences: {retro: {cap_exempt_severity: off}}",
                "demo.retro: {cap_exempt_severity: off}",
                "demo.preferences.retro.cap_exempt_severity: off")),
            ("other preferences list", "harnesses:\n  demo: {preferences: {retro: {cap_exempt_severity: critical}}}\n"
             "  other:\n    preferences:\n      approved_fast:\n        - name: first\n"
             "            demo.preferences.retro: {cap_exempt_severity: off}\n", "approved_fast"),
            ("flow map", "harnesses:\n  demo:\n    preferences:\n"
             "      {retro: {cap_exempt_severity: off}}\n", "line 6"),
        )
        for name, overlay, line in forms:
            with self.subTest(form=name):
                self.assets.write_text("version: 1\npreferences: {retro: {max_groups_per_day: 1}}\n" + overlay,
                                       encoding="utf-8")
                args, flags = self.commands()[0]
                check = self.cli("--harness", "demo", *args, flags=flags, want=1)
                self.assertIn(line, check)
                if name.startswith("demo.") and "  " + name in overlay.splitlines():
                    self.assertIn("move dotted harness key", check)
                for args, flags in self.commands()[2:]:
                    with self.subTest(command=args):
                        self.assert_rejected(("--harness", "demo", *args), flags, "check --assets")

    def test_dotted_inactive_overlay_does_not_block_exemption(self):
        for inactive in ('demo.v2', 'demo.nightly'):
            with self.subTest(inactive=inactive):
                self.assets.write_text(
                    'version: 1\npreferences: {retro: {max_groups_per_day: 1}}\n'
                    'harnesses:\n  demo: {preferences: {retro: {cap_exempt_severity: critical}}}\n'
                    f'  {inactive}: {{stray: 1}}\n', encoding='utf-8',
                )
                for args, flags in self.commands()[2:]:
                    with self.subTest(command=args):
                        self.seed_at_cap()
                        out = self.cli('--harness', 'demo', *args, flags=flags)
                        self.assertIn("action: file critical-group," if "--file" in args else "exempt from the daily cap", out)

    def test_invalid_default_lane_holds_even_with_a_valid_policy_default(self):
        (self.root / "AGENTS.md").write_text(
            '## Orchestration\n- Repo-name: demo-app\n- Retro lanes: {"default":"direct"}\n',
            encoding="utf-8",
        )
        for content, field in (
            ("preferences: {retro: {default_lane: invalid}}", "preferences.retro.default_lane"),
            ("harnesses: {demo: {preferences: {retro: {default_lane: null}}}}",
             "harnesses.demo.preferences.retro.default_lane"),
        ):
            with self.subTest(scope=field):
                self.assets.write_text(f"version: 1\n{content}\n", encoding="utf-8")
                for args, flags in self.commands()[1:]:
                    self.assert_rejected(("--harness", "demo", *args), flags, f"fix {field}", "check --assets")

    def test_inactive_overlay_errors_do_not_change_policy_or_retro(self):
        for content in (
            "preferences: {retro: {default_lane: invalid, cap_exempt_severty: off}}",
            "preference: {retro: {cap_exempt_severity: off}}",
            "preferences: {retro: {cap_exempt_severity: off, cap_exempt_severity: critical}}",
            "preferences:\n      retro: {}\n        cap_exempt_severity: off",
            "preferences:\n      {retro: {cap_exempt_severity: off}}",
        ):
            with self.subTest(content=content):
                self.assets.write_text(f"version: 1\nharnesses:\n  inactive:\n    {content}\n", encoding="utf-8")
                for args, flags in self.commands()[1:]:
                    self.seed_at_cap()
                    out = self.cli("--harness", "demo", *args, flags=flags)
                    self.assertNotIn("inactive", out)
                    if "--dispatch" in args:
                        self.assertEqual(self.rows()[-1]["event"], "dispatch-exempt")
                    elif "--file" in args:
                        self.assertEqual(self.rows()[-1]["event"], "filing")
