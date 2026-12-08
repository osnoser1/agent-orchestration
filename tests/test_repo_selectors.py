"""Checkout option spelling and input errors at the CLI boundary."""

from pathlib import Path
import shlex
import tempfile
import unittest

from tests._isolation import isolate_module, run_cli
from tests._orch_test_support import orch

setUpModule = isolate_module
ORCH = Path(__file__).resolve().parents[1] / "skills/agent-orchestration/scripts/orch.py"


class RepoSelectorTests(unittest.TestCase):
    def test_all_checkout_commands_accept_repo_dir(self):
        parsers = orch.build_parser()._command_parsers
        expected = {
            "board", "decide", "failure", "item", "land-check", "ledger-check", "log",
            "plan", "policy", "prod-check", "rebalance", "report", "retro-check",
            "review-round", "schedule-codex", "scope", "snapshot", "tick", "usage",
        }
        self.assertEqual({name for name, parser in parsers.items()
                          if "--repo-dir" in parser._option_string_actions}, expected)

    def test_bad_checkout_reprints_full_command_without_gate_state(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            ledger = root / "ledger.jsonl"
            assets = root / "assets.yaml"
            ledger.write_bytes(b'{"event":"friction"}\n')
            bad = "team/project name"
            for command, arguments, name in (
                ("land-check", ["--ref", "PR-42", "--risk", "low", "--ledger", str(ledger)], ["--repo-name", bad]),
                ("land-check", ["--ref", "PR-42", "--risk", "low", "--repo-name", "existing"], []),
                ("scope", ["--base", "main"], []),
                ("prod-check", ["--target", "prod.example"], []),
            ):
                for option in ("--repo", "--repo-dir"):
                    with self.subTest(command=command, option=option, arguments=arguments):
                        args = [command, *arguments, "--assets", str(assets)]
                        result = run_cli(ORCH, *args, f"{option}={bad}", cwd=root, capture_output=True, text=True)
                        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                        self.assertEqual(result.stdout, "")
                        corrected = result.stderr.splitlines()[-1].removeprefix("corrected example: ")
                        self.assertEqual(shlex.split(corrected),
                                         ["python3", str(ORCH), *args, *name, "--repo-dir", "<checkout>"])
                        self.assertEqual(ledger.read_bytes(), b'{"event":"friction"}\n')
                        self.assertEqual(list(root.iterdir()), [ledger])

    def test_legacy_abbreviation_and_last_option_win(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            args = ("land-check", "--ref", "PR-42", "--risk", "low")
            result = run_cli(ORCH, *args, "--repo-n=example", "--repo", "missing",
                             "--repo-dir", ".", cwd=root, capture_output=True, text=True)
            legacy = run_cli(ORCH, *args, "--repo-n=example", "--repo", ".",
                             cwd=root, capture_output=True, text=True)
            self.assertEqual((result.returncode, result.stdout, result.stderr),
                             (legacy.returncode, legacy.stdout, legacy.stderr))
            policy = run_cli(ORCH, "policy", "--rep", ".", cwd=root, capture_output=True, text=True)
            self.assertEqual(policy.returncode, 0, policy.stdout + policy.stderr)
