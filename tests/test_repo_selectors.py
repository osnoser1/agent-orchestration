"""Checkout option spelling and input errors at the CLI boundary."""

from pathlib import Path
import shlex
import tempfile
import unittest

from tests._isolation import isolate_module, run_cli
from tests._orch_test_support import orch
from tests.test_behaviour import behaviour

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
        for name in sorted(expected):
            with self.subTest(command=name):
                self.assertIn("--repo-dir ", parsers[name].format_help())

    def test_bad_checkout_reprints_full_command_without_gate_state(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            ledger = root / "ledger.jsonl"
            assets = root / "assets.yaml"
            ledger.write_bytes(b'{"event":"friction"}\n')
            bad = "team/project name"
            for command, arguments in (
                ("land-check", ["--ref", "PR-42", "--risk", "low", "--ledger", str(ledger)]),
                ("land-check", ["--ref", "PR-42", "--risk", "low", "--repo-name", "existing"]),
                ("scope", ["--base", "main"]),
                ("prod-check", ["--target", "prod.example"]),
            ):
                for option in ("--repo", "--repo-dir"):
                    with self.subTest(command=command, option=option, arguments=arguments):
                        args = [command, *arguments, "--assets", str(assets)]
                        result = run_cli(ORCH, *args, f"{option}={bad}", cwd=root, capture_output=True, text=True)
                        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                        self.assertEqual(result.stdout, "")
                        corrected = result.stderr.splitlines()[-1].removeprefix("corrected example: ")
                        self.assertEqual(shlex.split(corrected),
                                         ["python3", str(ORCH), *args, "--repo-dir", "<checkout>"])
                        self.assertEqual(ledger.read_bytes(), b'{"event":"friction"}\n')
                        self.assertEqual(list(root.iterdir()), [ledger])

    def test_replaying_corrected_checkout_preserves_recorded_findings(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            checkout = root / "checkout with spaces"
            checkout.mkdir()
            env = behaviour.fixture_env(root)
            (checkout / "AGENTS.md").write_text("## Orchestration\n\n- Repo-name: my-app\n", encoding="utf-8")
            base, head = behaviour.fixture_checkout(checkout, env)
            behaviour.fixture_git(checkout, env, "update-ref", "refs/remotes/origin/main", base)
            behaviour.fixture_git(checkout, env, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
            args = ("--ref", "EX-1", "--ledger", str(root / "ledger.jsonl"),
                    "--now", "2026-11-20T21:00:00Z")

            def cli(*flags):
                return run_cli(ORCH, *flags, cwd=root, env=env, capture_output=True, text=True)

            review = cli("review-round", *args, "--repo-dir", str(checkout), "--run-id", "findings",
                         "--result", "findings", "--base", base, "--head", head, "--evidence", "unit:failed")
            self.assertEqual(review.returncode, 0, review.stdout + review.stderr)
            land = ("land-check", *args, "--risk", "low")
            baseline = cli(*land, "--repo", str(checkout))
            self.assertEqual(baseline.returncode, 3, baseline.stdout + baseline.stderr)
            self.assertIn("follow review-round for the findings", baseline.stdout)

            other_repo = cli("log", "--event", "friction", "--repo", "agent-orchestration",
                             "--ref", "EX-1", "--ledger", str(root / "ledger.jsonl"), "--note", "other repo")
            self.assertEqual(other_repo.returncode, 0, other_repo.stdout + other_repo.stderr)
            for wrong_path in ("wt-1234", "agent-orchestration", "team/project name", "~/missing"):
                with self.subTest(wrong_path=wrong_path):
                    rejected = cli(*land, "--repo", wrong_path)
                    self.assertEqual(rejected.returncode, 2, rejected.stdout + rejected.stderr)
                    example = rejected.stderr.split("corrected example: ", 1)[1].splitlines()[0]
                    argv = shlex.split(example)[2:]
                    replay = cli(*(str(checkout) if arg == "<checkout>" else arg for arg in argv))
                    self.assertEqual(replay.returncode, baseline.returncode, replay.stdout + replay.stderr)
                    self.assertEqual(replay.stdout, baseline.stdout)
                    self.assertEqual(argv, [*land, "--repo-dir", "<checkout>"])

    def test_legacy_abbreviation_and_last_option_win(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            args = ("land-check", "--ref", "PR-42", "--risk", "low")
            result = run_cli(ORCH, *args, "--repo-n=example", "--repo", "missing",
                             "--repo-d", ".", cwd=root, capture_output=True, text=True)
            legacy = run_cli(ORCH, *args, "--repo-n=example", "--repo", ".",
                             cwd=root, capture_output=True, text=True)
            self.assertEqual((result.returncode, result.stdout, result.stderr),
                             (legacy.returncode, legacy.stdout, legacy.stderr))
            policy = run_cli(ORCH, "policy", "--rep", ".", cwd=root, capture_output=True, text=True)
            self.assertEqual(policy.returncode, 0, policy.stdout + policy.stderr)

    def test_policy_validation_accepts_paths_that_normalize_to_a_checkout(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            direct = run_cli(ORCH, "policy", "--repo", ".", cwd=root, capture_output=True)
            self.assertEqual(direct.returncode, 0, direct.stdout + direct.stderr)
            for flag in ("--repo", "--repo-dir"):
                with self.subTest(flag=flag):
                    normalized = run_cli(ORCH, "policy", flag, "nope/..", cwd=root, capture_output=True)
                    self.assertEqual((normalized.returncode, normalized.stdout, normalized.stderr),
                                     (direct.returncode, direct.stdout, direct.stderr))
