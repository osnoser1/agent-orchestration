import argparse
import os
import re
import shlex
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from tests._isolation import isolate_module, run_cli
from tests._orch_test_support import ORCH, orch

setUpModule = isolate_module


class ActionableArgumentsTests(unittest.TestCase):
    def cli(self, *args):
        return run_cli(ORCH, *args, text=True, capture_output=True)

    def test_credentials_do_not_appear_in_argument_errors_or_corrected_examples(self):
        raw = "https://FAKE-TOKEN@forge.test/team/example/pull/7?auth=FAKE-TOKEN"
        clean = "https://forge.test/team/example/pull/7"
        for args in (
            ("revew-round", "--ref", raw),
            ("land-chek", f"--ref={raw}", "--risk", "low"),
            ("review-round", f"--re={raw}"),
            ("review-round", f"--reff={raw}"),
        ):
            with self.subTest(args=args):
                result = self.cli(*args)
                self.assertEqual(result.returncode, 2)
                self.assertNotIn("FAKE-TOKEN", result.stderr + result.stdout)
                if args[0] in ("revew-round", "land-chek"):
                    self.assertIn("corrected example:", result.stderr)
                    self.assertIn(clean, result.stderr)

    def test_invalid_choice_examples_preserve_caller_arguments(self):
        for value, replacement in (("hgh", "high"), ("???", None)):
            with self.subTest(value=value):
                result = self.cli("select", "--risk=" + value, "--ref", "a ref", "--available", "codex:gpt-6-2-sol")
                self.assertEqual(result.returncode, 2)
                self.assertIn("valid values: low|medium|high", result.stderr)
                if replacement is None:
                    self.assertNotIn("corrected example:", result.stderr)
                    continue
                example = result.stderr.split("corrected example: ")[1].splitlines()[0]
                argv = shlex.split(example)
                self.assertEqual(argv[2:], ["select", "--risk=" + replacement, "--ref", "a ref", "--available", "codex:gpt-6-2-sol"])
                self.assertEqual(orch.build_parser().parse_args(argv[2:]).risk, replacement)
                self.assertEqual("did you mean" in result.stderr, value == "hgh")

    def test_unknown_flag_and_item_add(self):
        for args, hint in (
            (("select", "--tier", "low"), "--complexity/--risk"),
            (("select", "--riskk=low", "--available", "codex:gpt-6-2-sol"), "--risk"),
            (("item", "demo", "add", "A title"), "item demo 'A title'"),
            (("item", "demo", "add", "Title"), "item demo Title --new"),
        ):
            with self.subTest(args=args):
                result = self.cli(*args)
                self.assertEqual(result.returncode, 2)
                self.assertIn(hint, result.stderr.split("unrecognized arguments:")[1])

    def test_numeric_choices_only_list_valid_values(self):
        for value in ("10", "12", "22"):
            with self.subTest(value=value):
                result = self.cli("select", "--coordination", value, "--available", "codex:gpt-6-2-sol")
                self.assertIn("valid values: 0|1|2", result.stderr)
                self.assertNotIn("did you mean", result.stderr)
                self.assertNotIn("corrected example:", result.stderr)

    def test_examples_require_a_complete_parse(self):
        for args in (
            ("select", "--risk", "hgh"),
            ("select", "--risk", "hgh", "--help"),
            ("select", "--risk", "hgh", "--complexity", "hadr", "--available", "codex:gpt-6-2-sol"),
            ("select", "--risk", "hgh", "--tire", "--available", "codex:gpt-6-2-sol"),
        ):
            with self.subTest(args=args):
                result = self.cli(*args)
                self.assertEqual(result.returncode, 2)
                self.assertNotIn("corrected example:", result.stderr)

    def test_flag_hints_exclude_weak_matches_and_hidden_options(self):
        for args in (("select", "--tire"), ("log", "--service-tierr")):
            with self.subTest(args=args):
                result = self.cli(*args)
                self.assertNotIn("did you mean", result.stderr)
                self.assertIn("--help", result.stderr)

    def test_documented_enum_values(self):
        for command, flag, choices in (
            ("log", "--event", orch.LOG_EVENTS),
            ("log", "--surface", orch.VALID_SURFACES),
            ("log", "--service-tier", orch.SERVICE_TIERS),
        ):
            with self.subTest(flag=flag):
                help_text = self.cli(command, "--help").stdout
                self.assertIn(f"[{flag} {'|'.join(choices)}]", help_text)

    def test_documented_defaults_match_effective_defaults(self):
        commands = orch.build_parser()._command_parsers
        for command, flag, fallback in (
            ("select", "--role", orch.DEFAULT_SELECT_ROLE),
            ("land-check", "--merge-method", orch.DEFAULT_GITHUB_MERGE_METHOD),
            ("plan", "--outcome", orch.DEFAULT_PLAN_CLOSE_OUTCOME),
            ("review-round", "--result", orch.DEFAULT_REVIEW_RESULT),
            ("escalate", "--cause", None),
        ):
            with self.subTest(command=command, flag=flag):
                action = commands[command]._option_string_actions[flag]
                effective = fallback if action.default is None else action.default
                default = re.search(r"default:\s*(\w+)", action.help)
                self.assertEqual(default.group(1) if default else None, effective)
                if effective is None:
                    self.assertTrue(action.required)
                else:
                    self.assertIn(effective, action.choices)

    def test_choice_suggestions_require_a_unique_best_match(self):
        self.assertIsNone(orch._unique_close_choice("c", ["ca", "cb"]))
        self.assertEqual(orch._unique_close_choice("hgh", ["low", "medium", "high"]), "high")

    def test_enum_help_uses_accepted_values(self):
        parser = orch.build_parser()
        commands = next(action for action in parser._actions if action.dest == "cmd")
        for command, subparser in commands.choices.items():
            for action in subparser._actions:
                if action.choices is None or action.help == argparse.SUPPRESS:
                    continue
                with self.subTest(command=command, argument=action.dest):
                    choices = list(map(str, action.choices))
                    expected = ("choices: " + "|".join(choices) if action.metavar is not None
                                else "{" + ",".join(choices) + "}")
                    self.assertIn(expected, " ".join(subparser.format_help().split()))
                    for choice in action.choices:
                        subparser._check_value(action, choice)


class AssetsDocumentTests(unittest.TestCase):
    def test_accept_empty_and_mapping_assets_with_yaml_headers(self):
        cases = (
            ("\ufeff# comment\nproviders: []\n", {"providers": []}),
            ("\ufeff\nproviders: []\n", {"providers": []}),
            ("\ufeff", {}),
            ("\t# comment\nproviders: []\n", {"providers": []}),
            ("%YAML 1.2\n---\nproviders: []\n", {"providers": []}),
        )
        with tempfile.TemporaryDirectory() as directory:
            assets = Path(directory) / "assets.yaml"
            for contents, expected in cases:
                with self.subTest(contents=contents):
                    assets.write_text(contents, encoding="utf-8")
                    self.assertEqual(orch._assets_at(assets), expected)
                    self.assertEqual(assets.read_bytes(), contents.encode("utf-8"))

    def test_followups_done_removes_entry_from_bom_prefixed_assets(self):
        with tempfile.TemporaryDirectory() as directory:
            assets = Path(directory) / "assets.yaml"
            assets.write_text(
                "\ufefffollowups:\n  - kind: resume\n    ref: old\n    needs: T3\nversion: 1\nproviders: []\n",
                encoding="utf-8",
            )
            result = run_cli(ORCH, "followups", "--done", "old", "--assets", str(assets),
                             text=True, capture_output=True)
            self.assertEqual(result.returncode, 0, result)
            self.assertIn("cleared 1", result.stdout)
            self.assertEqual(orch._assets_at(assets).get("followups", []), [])
            self.assertTrue(assets.read_bytes().startswith(b"\xef\xbb\xbf"))

    def test_status_updates_existing_provider_in_bom_prefixed_assets(self):
        with tempfile.TemporaryDirectory() as directory:
            assets = Path(directory) / "assets.yaml"
            assets.write_text(
                "\ufeffproviders:\n  - id: codex\n    status: ok\n  - id: other\n    status: ok\n",
                encoding="utf-8",
            )
            result = run_cli(ORCH, "status", "codex", "low", "--assets", str(assets),
                             text=True, capture_output=True)
            self.assertEqual(result.returncode, 0, result)
            self.assertEqual(assets.read_text(encoding="utf-8-sig").count("providers:"), 1)
            self.assertEqual(orch._assets_at(assets)["providers"],
                             [{"id": "codex", "status": "low"}, {"id": "other", "status": "ok"}])
            self.assertTrue(assets.read_bytes().startswith(b"\xef\xbb\xbf"))

    def test_reject_non_mapping_assets_with_repair_action(self):
        cases = (
            ("defer", "--user-hold", "--ref", "item", "--needs", "provider:codex/T3"),
            ("followups", "--add", "--kind", "resume", "--ref", "item", "--needs", "provider:codex/T3"),
            ("history", "--last", "5"),
            ("status", "codex", "low"),
            ("exhaust", "codex", "usage limit reached"),
        )
        with tempfile.TemporaryDirectory() as directory:
            assets = Path(directory) / "assets.yaml"
            for contents in ("- unexpected\n", "[unexpected]\n", "unexpected\n"):
                for args in cases:
                    with self.subTest(contents=contents, command=args[0]):
                        assets.write_text(contents, encoding="utf-8")
                        result = run_cli(ORCH, *args, "--assets", str(assets), text=True, capture_output=True)
                        self.assertEqual(result.returncode, 1)
                        self.assertEqual(result.stderr, "", result.stderr)
                        self.assertIn(f"error: {assets}: expected a top-level mapping", result.stdout)
                        self.assertIn(f"action: fix {assets} and rerun", result.stdout)
                        self.assertEqual(assets.read_text(encoding="utf-8"), contents)


if __name__ == "__main__":
    unittest.main()
