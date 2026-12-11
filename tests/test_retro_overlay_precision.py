"""CLI coverage for malformed harness overlay diagnostics and cap exemptions."""

from tests import test_retro_cap_config as cap_config
from tests._isolation import isolate_module
from tests._orch_test_support import _OrchCliFixture

setUpModule = isolate_module


class TestRetroOverlayPrecision(_OrchCliFixture):
    commands = cap_config.TestRetroCapConfig.commands
    seed_at_cap = cap_config.TestRetroCapConfig.seed_at_cap
    assert_rejected = cap_config.TestRetroCapConfig.assert_rejected

    def test_discarded_yaml_key_properties_and_complex_key_cannot_exempt(self):
        setting = "{preferences: {retro: {cap_exempt_severity: off}}}"
        for form in (f"- &p demo: {setting}", f"!!map demo: {setting}", "? demo",
                     f"! demo: {setting}", f"? &p demo\n      : {setting}",
                     f"? !!str demo\n      : {setting}", f"? demo.retro\n      : {setting}",
                     f'? "demo.preferences"\n      : {setting}', f"{{? &p demo: {setting}}}"):
            with self.subTest(form=form):
                self.assets.write_text(
                    "version: 1\npreferences: {retro: {max_groups_per_day: 1}}\n"
                    "harnesses:\n  demo: {preferences: {retro: {cap_exempt_severity: critical}}}\n"
                    f"  other:\n    a: 1\n      {form}\n", encoding="utf-8")
                for args, flags in self.commands()[2:]:
                    with self.subTest(command=args):
                        self.assert_rejected(("--harness", "demo", *args), flags, "check --assets")

    def test_unrelated_discarded_lines_keep_exemption(self):
        for other in ("a: 1\n      measured with demo today", "a: 1\n      vendor/demo: value",
                      "items: [first,\n      demo]", "items: [first,\n      {a: 1}]",
                      "a: 1\n      &demo another: value", "a: 1\n      !demo another: value",
                      "a: 1\n      &p another: value", "a: 1\n      !!str another: value"):
            with self.subTest(other=other):
                self.assets.write_text(
                    "version: 1\npreferences: {retro: {max_groups_per_day: 1}}\n"
                    "harnesses:\n  demo: {preferences: {retro: {cap_exempt_severity: critical}}}\n"
                    f"  other:\n    {other}\n", encoding="utf-8")
                for args, flags in self.commands()[2:]:
                    with self.subTest(command=args):
                        self.seed_at_cap()
                        self.assertIn("exempt from the daily cap", self.cli("--harness", "demo", *args, flags=flags))
                        row = self.rows()[-1]
                        if "--file" in args:
                            self.assertEqual(row["event"], "filing")
                            self.assertTrue(row["cap_exempt"])
                        else:
                            self.assertEqual(row["event"], "dispatch-exempt")

    def test_prefixed_harness_key_is_reported_and_cannot_exempt(self):
        for key in ("harnesses.demo", "harnesses.demo.preferences.retro"):
            value = ("{preferences: {retro: {cap_exempt_severity: off}}}"
                     if key == "harnesses.demo" else "{cap_exempt_severity: off}")
            with self.subTest(key=key):
                self.assets.write_text(
                    "version: 1\npreferences: {retro: {max_groups_per_day: 1}}\n"
                    "harnesses:\n  demo: {preferences: {retro: {cap_exempt_severity: critical}}}\n"
                    f"  {key}: {value}\n", encoding="utf-8")
                args, flags = self.commands()[0]
                repair = f"drop the harnesses. prefix from harness key {key}"
                if key != "harnesses.demo":
                    repair += " and move the key into nested mappings"
                self.assertIn(repair, self.cli("--harness", "demo", *args, flags=flags, want=1))
                for args, flags in self.commands()[2:]:
                    self.assert_rejected(("--harness", "demo", *args), flags, "check --assets")

    def test_flow_diagnostic_uses_path_and_original_line_number(self):
        for flow in ("{retro: {cap_exempt_severity: off}}", "{retro:\n        {cap_exempt_severity: off}}"):
            with self.subTest(flow=flow):
                self.assets.write_text(
                    "version: 1\n\npreferences: {retro: {max_groups_per_day: 1}}\n"
                    "harnesses:\n  demo:\n    preferences:\n      " + flow + "\n", encoding="utf-8")
                args, flags = self.commands()[0]
                out = self.cli("--harness", "demo", *args, flags=flags, want=1)
                self.assertIn("harnesses.demo.preferences", out)
                self.assertIn("line 7", out)
                self.assertNotIn("harnesses.demo.preferences.{", out)
                for args, flags in self.commands()[2:]:
                    self.assert_rejected(("--harness", "demo", *args), flags, "check --assets")

    def test_dotted_key_repair_without_harness(self):
        self.assets.write_text("version: 1\nharnesses:\n  demo.retro: {}\n", encoding="utf-8")
        args, flags = self.commands()[0]
        out = self.cli(*args, flags=flags, want=1)
        self.assertIn("move dotted harness key harnesses.demo.retro", out)
        self.assertNotIn("demo.retro.preferences.retro", out)

    def test_discarded_flows_with_active_harness_cannot_exempt(self):
        setting = "{preferences: {retro: {cap_exempt_severity: off}}}"
        forms = (
            f"{{x: 1, demo: {setting}}}",
            f"- {{x: 1, demo: {setting}}}",
            f"[x, {{demo: {setting}}}]",
            f"[{{x: 1}}, {{demo: {setting}}}]",
            "{x: 1, demo.retro: {cap_exempt_severity: off}}",
            f"items: [first,\n      {{x: 1, demo: {setting}}}]",
            '- "demo.retro": {cap_exempt_severity: off}',
            "- 'demo.preferences': {retro: {cap_exempt_severity: off}}",
            '- "demo.cap_exempt_severity": off',
            '{"demo.retro": {cap_exempt_severity: off}}',
            '[{"demo.retro": {cap_exempt_severity: off}}]',
        )
        for form in forms:
            for parent in ("a: 1\n      ", "items:\n      - name: first\n          "):
                with self.subTest(form=form, parent=parent):
                    self.assets.write_text(
                        "version: 1\npreferences: {retro: {max_groups_per_day: 1}}\n"
                        "harnesses:\n  demo: {preferences: {retro: {cap_exempt_severity: critical}}}\n"
                        f"  other:\n    {parent}{form}\n", encoding="utf-8")
                    for args, flags in self.commands()[2:]:
                        with self.subTest(command=args):
                            self.assert_rejected(("--harness", "demo", *args), flags, "check --assets")

    def test_discarded_multiline_flow_continuations_cannot_exempt(self):
        setting = "{preferences: {retro: {cap_exempt_severity: off}}}"
        lines = (
            f"{{y: 1, demo: {setting}}},\n{{indent}}last]",
            f"x, {{demo: {setting}}}]",
            "x, {demo.retro: {cap_exempt_severity: off}}]",
            f"{{x: 1}}, {{demo: {setting}}}]",
            f"[x, {{demo: {setting}}}]]",
        )
        for line in lines:
            for parent, indent in (("a: 1\n      ", "        "),
                                   ("items:\n      - name: first\n          ", "            ")):
                with self.subTest(line=line, parent=parent):
                    content = line.replace("{indent}", indent)
                    self.assets.write_text(
                        "version: 1\npreferences: {retro: {max_groups_per_day: 1}}\n"
                        "harnesses:\n  demo: {preferences: {retro: {cap_exempt_severity: critical}}}\n"
                        f"  other:\n    {parent}items: [first,\n{indent}{content}\n", encoding="utf-8")
                    for args, flags in self.commands()[2:]:
                        with self.subTest(command=args):
                            self.assert_rejected(("--harness", "demo", *args), flags, "check --assets")

    def test_discarded_overlay_forms_at_cap_cannot_exempt(self):
        setting = "{preferences: {retro: {cap_exempt_severity: off}}}"
        for other in (
            f"a: 1\n      - - {{x: 1, demo: {setting}}}",
            f"items: {{first: 1,\n      x: 1, demo: {setting}}}",
            f"a: 1\n    items: [first,\n      {{x: 1, demo: {setting}}}]",
        ):
            with self.subTest(other=other):
                self.assets.write_text(
                    "version: 1\npreferences: {retro: {max_groups_per_day: 1}}\n"
                    "harnesses:\n  demo: {preferences: {retro: {cap_exempt_severity: critical}}}\n"
                    f"  other:\n    {other}\n", encoding="utf-8")
                for args, flags in self.commands()[2:]:
                    with self.subTest(command=args):
                        self.assert_rejected(("--harness", "demo", *args), flags, "check --assets")

    def test_unreadable_overlay_continuations_cannot_exempt(self):
        setting = "{preferences: {retro: {cap_exempt_severity: off}}}"
        forms = (
            f"items:\n      [first,\n        x, demo: {setting}]",
            f"items:\n      [\n        x, demo: {setting}]",
            f"items: {{first: 1,\n    x: 1, demo: {setting}}}",
            f"items: [first,\n      demo\n      : {setting}]",
            f"items: [first,\n      ?\n      demo: {setting}]",
            f"a: 1\n      demo\n      : {setting}",
            f"a: 1\n      ?\n      demo: {setting}",
            f"items:\n      demo\n      : {setting}",
            f"items:\n      - demo\n        : {setting}",
            f"items:\n      &a [first,\n        x, demo: {setting}]",
            f"items:\n      !!seq [first,\n        x, demo: {setting}]",
        )
        for form in forms:
            with self.subTest(form=form):
                self.assets.write_text(
                    "version: 1\npreferences: {retro: {max_groups_per_day: 1}}\n"
                    "harnesses:\n  demo: {preferences: {retro: {cap_exempt_severity: critical}}}\n"
                    f"  other:\n    {form}\n", encoding="utf-8")
                for args, flags in self.commands()[2:]:
                    with self.subTest(command=args):
                        self.assert_rejected(("--harness", "demo", *args), flags, "check --assets")

    def test_unrelated_flow_and_plain_scalars_keep_exemption(self):
        overlays = (
            *(f"  demo:\n    preferences:\n      retro: {{cap_exempt_severity: critical}}\n"
              f"      note: {value}\n      language: en\n" for value in (
                  "see [section", "use {name", "[don't, stop]", '[5" pipe, x]',
                  "[the '90s, music]", "[rock 'n roll, x]", "{a: say 'tis}", "['a'', [', x]", "['a'', ]', x]", "{a: 'b'', }'}",
                  "['it''s [', x]")),
            "  demo: {preferences: {retro: {cap_exempt_severity: critical}}}\n"
            "  other:\n    topics: [don't]\n    models: {demo: 1}\n",
            *("  demo: {preferences: {retro: {cap_exempt_severity: critical}}}\n"
              f"  other:\n    topics: [{value},\n      ordinary]\n" for value in (
                  '"demo: harmless text"', "'demo: it''s text'", '!!str "demo: x"', '"say \\"demo: x\\""')),
            "  demo: {preferences: {retro: {cap_exempt_severity: critical}}}\n"
            "  other: {preferences: {topics: [don't]}}\n  third: {preferences: {language: en}}\n",
            "  demo: {preferences: {retro: {cap_exempt_severity: critical}}}\n"
            "  other: {preferences: {language: en,\n      tone: x}}\n",
        )
        for overlay in overlays:
            with self.subTest(overlay=overlay):
                self.assets.write_text("version: 1\npreferences: {retro: {max_groups_per_day: 1}}\n"
                                       "harnesses:\n" + overlay, encoding="utf-8")
                commands = self.commands() if overlay.startswith("  demo:\n") else self.commands()[1:]
                for args, flags in commands:
                    with self.subTest(command=args):
                        self.seed_at_cap()
                        out = self.cli("--harness", "demo", *args, flags=flags)
                        if args[0] == "retro-check":
                            self.assertIn("exempt from the daily cap", out)
