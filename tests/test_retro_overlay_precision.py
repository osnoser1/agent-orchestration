"""CLI coverage for malformed harness overlay diagnostics and cap exemptions."""

from pathlib import Path
import subprocess
from unittest.mock import patch
import sys

from tests import test_retro_cap_config as cap_config
from tests._isolation import isolate_module
from tests._orch_test_support import _OrchCliFixture, run_orch_in_process, smoke_each_command
from tests.test_orch_retro import filing, friction, start

setUpModule = isolate_module


class TestRetroOverlayPrecision(_OrchCliFixture):
    commands = cap_config.TestRetroCapConfig.commands
    seed_at_cap = cap_config.TestRetroCapConfig.seed_at_cap
    assert_rejected = cap_config.TestRetroCapConfig.assert_rejected

    def test_many_unclosed_nested_flow_starts_complete(self):
        parser = (Path(__file__).resolve().parents[1] / "skills/agent-orchestration/scripts/orch_assets_yaml.py")
        program = (
            "import importlib.util, sys\n"
            "spec = importlib.util.spec_from_file_location('assets_yaml', sys.argv[1])\n"
            "module = importlib.util.module_from_spec(spec)\n"
            "spec.loader.exec_module(module)\n"
            "text = ''.join(' ' * i + 'k: [x,\\n' for i in range(2000))\n"
            "assert module.parse_assets_yaml(text) == {'k': '[x,'}\n"
            "value = module.parse_assets_yaml('x: ' + '[' * 600 + '0' + ']' * 600)['x']\n"
            "for _ in range(600): value = value[0]\n"
            "assert value == 0\n"
        )
        subprocess.run([sys.executable, "-c", program, str(parser)], check=True, timeout=30)

    def test_continued_flow_key_properties_aliases_and_dotted_keys_hold(self):
        setting = "{preferences: {retro: {cap_exempt_severity: off}}}"
        forms = (
            f"items: [first,\n      {{!!str demo: {setting}}}]",
            f"{{first: 1,\n      &k demo: {setting}}}",
            f"{{first: 1,\n      ? demo\n      : {setting}}}",
            f"items: [first,\n      ? demo : {setting}]",
            f"x: &s {setting}\n    items: [first,\n      {{demo: *s}}]",
            "x: &r {retro: {cap_exempt_severity: off}}\n    items: [first,\n"
            "      {demo: {preferences: *r}}]",
            f"x: &s {setting}\n    items: [first,\n      {{demo: {{<<: *s}}}}]",
            f"x: &s {setting}\n    items: [first,\n      {{demo: [*s]}}]",
            "items: [first,\n      {demo: {preferences.retro.cap_exempt_severity: off}}]",
            "items: [first,\n      {demo.preferences: {retro: {cap_exempt_severity: off}}}]",
            f"items: [first,\n      {{harnesses.demo: {setting}}}]",
            f"{{first: 1,\n      harnesses.demo: {setting}}}",
            f"items:\n      - demo: {setting}",
            f"items: [first, {{demo: {setting}}}]",
            "preferences:\n      models: {demo: {retro: x}}",
        )
        with patch.object(self, "cli_runner", smoke_each_command()):
            for form in forms:
                self.assets.write_text(
                    "version: 1\npreferences: {retro: {max_groups_per_day: 1}}\n"
                    "harnesses:\n  demo: {preferences: {retro: {cap_exempt_severity: critical}}}\n"
                    f"  other:\n    {form}\n", encoding="utf-8",
                )
                for at_cap in (True, False):
                    for args, flags in self.commands()[1:]:
                        with self.subTest(form=form, at_cap=at_cap, command=args):
                            self.seed_at_cap()
                            if not at_cap:
                                self.ledger.unlink()
                                self.seed(friction(severity="P0"), start(),
                                          {**filing("critical", hours=30, issue="#10", severity="P0"), "rows": [3]})
                            before = self.ledger.read_bytes()
                            out = self.cli("--harness", "demo", *args, flags=flags, want=1)
                            self.assertIn("check --assets", out)
                            self.assertEqual(self.ledger.read_bytes(), before)

    def test_continued_own_line_overlay_list_cannot_exempt(self):
        self.assets.write_text(
            "version: 1\npreferences: {retro: {max_groups_per_day: 1}}\n"
            "harnesses:\n  demo: {preferences: {retro: {cap_exempt_severity: critical}}}\n"
            "  other:\n    [first,\n      {demo: {preferences: {retro: {cap_exempt_severity: off}}}}]\n",
            encoding="utf-8",
        )
        for args, flags in self.commands():
            with self.subTest(command=args):
                self.assert_rejected(("--harness", "demo", *args), flags, "check --assets")

    def test_continued_flow_overlay_entries_hold_at_and_below_cap(self):
        setting = "{preferences: {retro: {cap_exempt_severity: off}}}"
        forms = (
            f"[first,\n      {{demo: {setting}}}]",
            f"items:\n      [first,\n        demo: {setting}]",
            f"{{first: 1,\n      demo: {setting}}}",
            f"&a [first,\n      {{demo: {setting}}}]",
            f"!!seq [first,\n      {{demo: {setting}}}]",
            f"&a {{first: 1,\n      demo: {setting}}}",
            f"!!map {{first: 1,\n      demo: {setting}}}",
            f"- [first,\n        {{demo: {setting}}}]",
        )
        for form in forms:
            self.assets.write_text(
                "version: 1\npreferences: {retro: {max_groups_per_day: 1}}\n"
                "harnesses:\n  demo: {preferences: {retro: {cap_exempt_severity: critical}}}\n"
                f"  other:\n    {form}\n", encoding="utf-8",
            )
            for at_cap in (True, False):
                for args, flags in self.commands():
                    with self.subTest(form=form, at_cap=at_cap, command=args):
                        self.seed_at_cap()
                        if not at_cap:
                            self.ledger.unlink()
                            self.seed(friction(severity="P0"), start(),
                                      {**filing("critical", hours=30, issue="#10", severity="P0"), "rows": [3]})
                        before = self.ledger.read_bytes()
                        out = self.cli("--harness", "demo", *args, flags=flags, want=1)
                        self.assertIn("check --assets", out)
                        self.assertEqual(self.ledger.read_bytes(), before)

    def test_continued_unrelated_flows_preserve_active_exemption(self):
        values = (
            '["demo: harmless text",\n      ordinary]',
            "['demo: it''s text',\n      ordinary]",
            '[!!str "demo: x",\n      ordinary]',
            '["say \\\"demo: x\\\"",\n      ordinary]',
            '[ordinary, demo: x,\n      ordinary]',
            '[{a: [b, demo: x]},\n      ordinary]',
            '[{demo: x, retro: unrelated},\n      ordinary]',
            "['a'', [',\n      x]",
            "['a'', ]',\n      x]",
            "[{a: 'b'', }'},\n      x]",
        )
        run_subprocess = self.cli_runner
        for index, value in enumerate(values):
            self.assets.write_text(
                "version: 1\npreferences: {retro: {max_groups_per_day: 1}}\n"
                "harnesses:\n  demo: {preferences: {retro: {cap_exempt_severity: critical}}}\n"
                f"  other:\n    topics: {value}\n", encoding="utf-8",
            )
            # Smoke all four invocations at both cap states through the script.
            # The runner reuses imports for the remaining YAML forms.
            runner = run_subprocess if index == 0 else run_orch_in_process
            with patch.object(self, "cli_runner", runner):
                for at_cap in (True, False):
                    for args, flags in self.commands():
                        with self.subTest(value=value, at_cap=at_cap, command=args):
                            self.seed_at_cap()
                            if not at_cap:
                                self.ledger.unlink()
                                self.seed(friction(severity="P0"), start(),
                                          {**filing("critical", hours=30, issue="#10", severity="P0"), "rows": [3]})
                            if args[0] == "check":
                                out = self.cli("--harness", "demo", *args, flags=flags, want=1)
                                self.assertIn("unknown key 'topics'", out)
                                self.assertNotIn("check --assets", out)
                            else:
                                out = self.cli("--harness", "demo", *args, flags=flags)
                                if args[0] == "retro-check" and at_cap:
                                    self.assertIn("action: file critical-group," if "--file" in args else "exempt from the daily cap", out)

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
                        out = self.cli("--harness", "demo", *args, flags=flags)
                        if "--file" in args:
                            self.assertIn("action: file critical-group,", out)
                            self.assertNotIn("cap_exempt", self.rows()[-1])
                        else:
                            self.assertIn("exempt from the daily cap", out)
                            self.assertEqual(self.rows()[-1]["event"], "dispatch-exempt")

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

    def test_split_overlay_keys_cannot_exempt(self):
        setting = "{preferences: {retro: {cap_exempt_severity: off}}}"
        forms = (
            f"a: 1\n      demo\n      : {setting}",
            f"a: 1\n      ?\n      demo: {setting}",
            f"items:\n      demo\n      : {setting}",
            f"items:\n      - demo\n        : {setting}",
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

    def _check_unrelated_flow_and_plain_scalars(self, group):
        overlays = (
            *(f"  demo:\n    preferences:\n      retro: {{cap_exempt_severity: critical}}\n"
              f"      evidence:\n        note: {value}\n      owner_language: en\n" for value in (
                  "see [section", "use {name", "[don't, stop]", '[5" pipe, x]',
                  "[the '90s, music]", "[rock 'n roll, x]", "{a: say 'tis}", "['a'', [', x]", "['a'', ]', x]", "{a: 'b'', }'}",
                  "['it''s [', x]")),
            "  demo: {preferences: {retro: {cap_exempt_severity: critical}}}\n"
            "  other:\n    topics: [don't]\n    models: {demo: 1}\n",
            *("  demo: {preferences: {retro: {cap_exempt_severity: critical}}}\n"
              f"  other:\n    topics: [{value},\n      ordinary]\n" for value in (
                  '"demo: harmless text"', "ordinary, demo: x", "{a: [b, demo: x]}", "'demo: it''s text'", '!!str "demo: x"', '"say \\"demo: x\\""')),
            "  demo: {preferences: {retro: {cap_exempt_severity: critical}}}\n"
            "  other: {preferences: {topics: [don't]}}\n  third: {preferences: {language: en}}\n",
            "  demo: {preferences: {retro: {cap_exempt_severity: critical}}}\n"
            "  other: {preferences: {language: en,\n      tone: x}}\n",
        )
        for overlay in overlays[group::4]:
            with self.subTest(overlay=overlay):
                self.assets.write_text("version: 1\npreferences: {retro: {max_groups_per_day: 1}}\n"
                                       "harnesses:\n" + overlay, encoding="utf-8")
                commands = self.commands() if overlay.startswith("  demo:\n") else self.commands()[1:]
                for args, flags in commands:
                    with self.subTest(command=args):
                        self.seed_at_cap()
                        out = self.cli("--harness", "demo", *args, flags=flags)
                        if args[0] == "retro-check":
                            self.assertIn("action: file critical-group," if "--file" in args else "exempt from the daily cap", out)

    def test_unrelated_flow_and_plain_scalars_group_0(self):
        self._check_unrelated_flow_and_plain_scalars(0)

    def test_unrelated_flow_and_plain_scalars_group_1(self):
        self._check_unrelated_flow_and_plain_scalars(1)

    def test_unrelated_flow_and_plain_scalars_group_2(self):
        self._check_unrelated_flow_and_plain_scalars(2)

    def test_unrelated_flow_and_plain_scalars_group_3(self):
        self._check_unrelated_flow_and_plain_scalars(3)
