"""Checkout option spelling and input errors at the CLI boundary."""

from pathlib import Path
import re
import shlex
import shutil
import tempfile
import unittest

from tests._isolation import isolate_module, run_cli
from tests._orch_test_support import orch
from tests.test_behaviour import behaviour

setUpModule = isolate_module
ORCH = Path(__file__).resolve().parents[1] / "skills/agent-orchestration/scripts/orch.py"


class RepoSelectorTests(unittest.TestCase):
    def test_production_policy_is_enforced_from_subdirectory(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            env = behaviour.fixture_env(root)
            checkout = root / "checkout"
            checkout.mkdir()
            (checkout / "AGENTS.md").write_text("## Orchestration\n\n- Prod: prod.example\n", encoding="utf-8")
            behaviour.fixture_checkout(checkout, env)
            nested = checkout / "nested"
            nested.mkdir()
            args = ("prod-check", "--target", "prod.example", "--now", "2026-11-20T21:00:00Z")
            def invoke(path):
                return run_cli(ORCH, *args, "--repo-dir", str(path), cwd=root, env=env, capture_output=True, text=True)
            direct = invoke(checkout)
            self.assertEqual(direct.returncode, 3, direct.stdout + direct.stderr)
            self.assertIn("wait for the carrying PR", direct.stdout)
            child = invoke(nested)
            self.assertEqual((child.returncode, child.stdout), (direct.returncode, direct.stdout))

            (checkout / "AGENTS.md").unlink()
            missing = invoke(nested)
            # Policy is optional: a repo without one keeps the base defaults.
            self.assertEqual(missing.returncode, 0, missing.stdout + missing.stderr)
            self.assertIn("apply the repository workflow for this target", missing.stdout)
            # A non-UTF-8 AGENTS.md without an orchestration section is still no policy.
            (checkout / "AGENTS.md").write_bytes(b"# Notes caf\xe9\n")
            latin1 = invoke(nested)
            self.assertEqual(latin1.returncode, 0, latin1.stdout + latin1.stderr)
            # A subdirectory's own policy still applies, as it did before root resolution.
            (nested / "AGENTS.md").write_text("## Orchestration\n\n- Prod: deploy.example\n", encoding="utf-8")
            own = run_cli(ORCH, "prod-check", "--target", "deploy.example", "--now", "2026-11-20T21:00:00Z",
                          "--repo-dir", str(nested), cwd=root, env=env, capture_output=True, text=True)
            self.assertEqual(own.returncode, 3, own.stdout + own.stderr)
            (nested / "AGENTS.md").unlink()
            # An existing root policy that cannot be read holds from a subdirectory.
            (checkout / "AGENTS.md").write_text("## Orchestration\n\n- Prod: prod.example\n", encoding="utf-8")
            (checkout / "AGENTS.md").chmod(0)
            try:
                unreadable = invoke(nested)
            finally:
                (checkout / "AGENTS.md").chmod(0o644)
            self.assertEqual(unreadable.returncode, 3, unreadable.stdout + unreadable.stderr)

    def test_policy_check_reports_invalid_subdirectory_override(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            env = behaviour.fixture_env(root)
            checkout = root / "checkout"
            checkout.mkdir()
            (checkout / "AGENTS.md").write_text("## Orchestration\n- Rebalance: suggest\n", encoding="utf-8")
            behaviour.fixture_checkout(checkout, env)
            nested = checkout / "nested"
            nested.mkdir()
            (nested / "AGENTS.md").write_text("## Orchestration\n- Rebalance: bogus\n", encoding="utf-8")
            result = run_cli(ORCH, "policy", "--check", "--repo-dir", str(nested), cwd=root,
                             env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertIn("error: Rebalance: invalid value", result.stdout)

    def test_all_checkout_commands_accept_repo_dir(self):
        parsers = orch.build_parser()._command_parsers
        expected = {
            "board", "correct-identity", "decide", "dispatch-check", "failure", "handback", "item", "land-check", "ledger-check", "log",
            "plan", "policy", "prod-check", "rebalance", "report", "retro-check",
            "review-round", "schedule-codex", "scope", "select", "snapshot", "tick", "usage",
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
                        corrected = result.stderr.splitlines()[-1].removeprefix("action: " if command == "land-check" else "corrected example: ")
                        self.assertEqual(shlex.split(corrected),
                                         ["python3", str(ORCH), *args, *(["--repo-name", bad] if command == "land-check" and option == "--repo" and "--repo-name" not in arguments else []), "--repo-dir", "<checkout>"])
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
                    rejected = run_cli(ORCH, *land, "--repo", wrong_path, cwd=checkout, env=env, capture_output=True, text=True)
                    self.assertEqual(rejected.returncode, 2, rejected.stdout + rejected.stderr)
                    example = rejected.stderr.split("action: ", 1)[1].splitlines()[0]
                    argv = shlex.split(example)[2:]
                    self.assertEqual(argv, [*land, "--repo-name", wrong_path, "--repo-dir", "<checkout>"])
                    self.assertIn("fix the path", rejected.stderr)
                    self.assertNotIn("--repo-dir .", example)

    def test_landing_rejects_override_of_inferred_identity_with_findings(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            env = behaviour.fixture_env(root)
            checkout = root / "checkout"
            checkout.mkdir()
            base, head = behaviour.fixture_checkout(checkout, env)
            behaviour.fixture_git(checkout, env, "remote", "add", "origin", "https://example.test/team/inferred.git")
            behaviour.fixture_git(checkout, env, "update-ref", "refs/remotes/origin/main", base)
            behaviour.fixture_git(checkout, env, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
            common = ("--ref", "EX-351", "--ledger", str(root / "ledger.jsonl"), "--now", "2026-11-20T21:00:00Z")
            def cli(*args):
                return run_cli(ORCH, *args, cwd=checkout, env=env, capture_output=True, text=True)
            review = cli("review-round", *common, "--run-id", "findings", "--result", "findings",
                         "--base", base, "--head", head, "--evidence", "unit:failed")
            self.assertEqual(review.returncode, 0, review.stdout + review.stderr)
            for base_args in ((), ("--base", base)):
                result = cli("land-check", *common, "--risk", "low", "--repo-name", "other", *base_args)
                self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
                self.assertIn("map other to inferred", result.stdout)

    def test_landing_resolves_suspicious_checkout_alias_before_comparison(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            env = behaviour.fixture_env(root)
            checkout = root / "t3-abcdef12"
            checkout.mkdir()
            base, head = behaviour.fixture_checkout(checkout, env)
            behaviour.fixture_git(checkout, env, "update-ref", "refs/remotes/origin/main", base)
            behaviour.fixture_git(checkout, env, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
            (root / "pools.yaml").write_text("preferences: {ledger: {repo_aliases: {t3-abcdef12: app, alternate: app}}}\n")
            common = ("--ledger", str(root / "ledger.jsonl"), "--now", "2026-11-20T21:00:00Z")
            def cli(*args):
                return run_cli(ORCH, *args, *common, cwd=checkout, env=env, capture_output=True, text=True)
            for ref, result in (("EX-351", "findings"), ("EX-clean", "clean")):
                review = cli("review-round", "--ref", ref, "--run-id", ref, "--result", result,
                             "--base", base, "--head", head, "--evidence", "unit:passed")
                self.assertEqual(review.returncode, 0, review.stdout + review.stderr)
            for risk in ("low", "medium", "high"):
                for base_args in ((), ("--base", base)):
                    with self.subTest(risk=risk, base=base_args):
                        blocked = cli("land-check", "--ref", "EX-351", "--risk", risk, "--repo-name", "other", *base_args)
                        self.assertEqual(blocked.returncode, 3, blocked.stdout + blocked.stderr)
                        self.assertIn("map other to app", blocked.stdout)
                        allowed = cli("land-check", "--ref", "EX-clean", "--risk", risk, "--repo-name", "alternate", *base_args)
                        self.assertEqual(allowed.returncode, 0, allowed.stdout + allowed.stderr)
                        self.assertIn("action: land now", allowed.stdout)

    def test_landing_outside_git_requests_checkout_instead_of_alias(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            env = behaviour.fixture_env(root)
            result = run_cli(ORCH, "land-check", "--ref", "EX-351", "--risk", "low", "--repo-name", "other",
                             cwd=root, env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
            self.assertIn("pass a git checkout with --repo-dir", result.stdout)
            self.assertNotIn("repo_aliases", result.stdout)

    def test_landing_with_base_checks_target_repo_name(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            env = behaviour.fixture_env(root)
            checkout = root / "checkout"
            checkout.mkdir()
            base, _ = behaviour.fixture_checkout(checkout, env)
            (checkout / "AGENTS.md").write_text("## Orchestration\n- Repo-name: declared\n")
            behaviour.fixture_target(checkout, env, base)
            result = run_cli(ORCH, "land-check", "--ref", "EX-351", "--risk", "low", "--base", base,
                             "--repo-name", "other", cwd=checkout, env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
            self.assertIn("map other to checkout", result.stdout)

    def test_review_range_uses_target_options_even_with_an_explicit_name(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            env = behaviour.fixture_env(root)
            (root / "AGENTS.md").write_text('## Orchestration\n- Repo-name: local\n- Review-options: {"max_rounds":1}\n')
            base, head = behaviour.fixture_checkout(root, env)
            behaviour.fixture_target(root, env, base)
            result = run_cli(ORCH, "review-round", "--repo", "other", "--ref", "EX-351", "--run-id", "review",
                             "--result", "clean", "--base", base, "--head", head, "--evidence", "unit:passed",
                             "--ledger", str(root / "ledger.jsonl"), cwd=root, env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("round: 1/1", result.stdout)

    def test_review_repo_name_alias_and_wrong_kind_correction(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            env = behaviour.fixture_env(root)
            checkout = root / "checkout with spaces"
            checkout.mkdir()
            base, head = behaviour.fixture_checkout(checkout, env)
            behaviour.fixture_target(checkout, env, base)
            args = ("review-round", "--ref", "EX-450", "--run-id", "review", "--result", "clean",
                    "--base", base, "--head", head, "--evidence", "unit:passed")
            def invoke(*flags):
                return run_cli(ORCH, *args, *flags, cwd=checkout, env=env, capture_output=True, text=True)
            legacy = invoke("--repo", "example", "--ledger", str(root / "legacy"))
            explicit = invoke("--repo-name", "example", "--ledger", str(root / "explicit"))
            self.assertEqual((legacy.returncode, legacy.stdout), (explicit.returncode, explicit.stdout))
            # An existing directory does not change the legacy option's name semantics.
            named = invoke("--repo", checkout.name, "--repo-dir", str(checkout), "--ledger", str(root / "named"))
            explicit_named = invoke("--repo-name", checkout.name, "--repo-dir", str(checkout), "--ledger", str(root / "explicit-named"))
            self.assertEqual((named.returncode, named.stdout), (explicit_named.returncode, explicit_named.stdout))

    def test_landing_recovery_preserves_other_arguments(self):
        with tempfile.TemporaryDirectory() as directory:
            env = behaviour.fixture_env(Path(directory))
            args = ["land-check", "--ref", "PR-42", "--repo-dir", ".", "--risk", "low",
                    "--repo", "other-name", "--ledger", "ledger with spaces"]
            result = run_cli(ORCH, *args, cwd=directory, env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 2, result.stderr)
            command = shlex.split(result.stderr.split("action: ", 1)[1].splitlines()[0])[2:]
            self.assertEqual(command, [*args[:7], "--repo-name", "other-name", "--repo-dir", "<checkout>", *args[9:]])

    def test_landing_recovery_keeps_explicit_repository_name(self):
        with tempfile.TemporaryDirectory() as directory:
            env = behaviour.fixture_env(Path(directory))
            args = ["land-check", "--ref", "PR-42", "--risk", "low", "--repo-name", "Named", "--repo", "nodir"]
            result = run_cli(ORCH, *args, cwd=directory, env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 2, result.stderr)
            command = shlex.split(result.stderr.split("action: ", 1)[1].splitlines()[0])[2:]
            self.assertEqual(command, [*args[:-2], "--repo-dir", "<checkout>"])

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

    def test_checkout_handlers_use_the_directory_that_passed_validation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            env = behaviour.fixture_env(root)
            checkout = Path(env["HOME"]) / "checkout"
            checkout.mkdir()
            (checkout / "AGENTS.md").write_text(
                "## Orchestration\n\n- Repo-name: my-app\n- Prod: prod.example\n"
                "- Owner-language: es\n- Report-acks: true\n- Known failures: /custom fault/ => rerun\n", encoding="utf-8")
            base, _ = behaviour.fixture_checkout(checkout, env)
            nested = checkout / "nested"
            nested.mkdir()
            state_dir = root / "state"
            env["AGENT_ORCHESTRATION_ASSETS"] = str(state_dir / "assets.yaml")
            ledger = state_dir / "ledger.jsonl"
            clock = ("--now", "2026-11-20T21:00:00Z")
            common = ("--ledger", str(ledger), *clock)
            scenarios = (
                (("land-check", "--ref", "PR-42", "--risk", "high", "--entry", "1", *common),
                 "use --entry with --clear-followup"),
                (("land-check", "--ref", "PR-42", "--risk", "high", "--base", base, *common), "hold landing"),
                (("prod-check", "--target", "prod.example", *clock), "wait for the carrying PR"),
                (("report", "--event", "test-event", "--kind", "resource-release", *common), "report once in es"),
                (("scope", "--base", base, "--expect", "src/**"), "index.txt"),
                (("policy", "--check"), "my-app"),
                (("failure", "custom fault", "--ref", "PR-42", "--role", "implementer", "--full", *common), "known:"),
            )

            def invoke(args, selector, path):
                if state_dir.exists():
                    shutil.rmtree(state_dir)
                result = run_cli(ORCH, *args, f"{selector}={path}", cwd=root, env=env, capture_output=True, text=True)
                state = ledger.read_bytes() if ledger.exists() else b""
                state = re.sub(rb'"idempotency_key":"[^"]+"', b'"idempotency_key":"<key>"', state)
                return result.returncode, result.stdout, result.stderr, state

            for args, decision in scenarios:
                with self.subTest(command=args[0], decision=decision):
                    direct = invoke(args, "--repo", checkout)
                    self.assertIn(decision, direct[1])
                    self.assertNotIn(b"checkout-unreadable", direct[3])
                    if args[0] in ("prod-check", "policy", "report", "failure"):
                        nested_result = invoke(args, "--repo-dir", nested)
                        self.assertEqual(nested_result[:3], direct[:3])
                    for option in ("--repo", "--repo-dir"):
                        paths = ("~/checkout",)
                        if args[0] != "land-check":
                            paths += ("home/checkout/nope/..", "~/checkout/nope/..")
                        for path in paths:
                            with self.subTest(option=option, path=path):
                                self.assertEqual(invoke(args, option, path), direct)

            args = ("report", "--event", "test-event", "--kind", "update", *common)
            for path in ("home/checkout", "~/checkout"):
                with self.subTest(report_checkout=path):
                    rc, out, err, _ = invoke(args, "--repo-dir", path)
                    self.assertEqual(rc, 0, out + err)
                    self.assertIn(f"--repo {shlex.quote(path)}", out)

    def test_landing_rejects_untraversable_or_redirected_paths_with_a_clean_review(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            env = behaviour.fixture_env(root)
            base, head = behaviour.fixture_checkout(root, env)
            behaviour.fixture_target(root, env, base)
            other = root / "elsewhere" / "nested"
            other.mkdir(parents=True)
            (root / "link").symlink_to(other, target_is_directory=True)
            (root / "dangling").symlink_to(root / "absent", target_is_directory=True)
            ledger = root / "ledger.jsonl"
            common = ("--ref", "PR-42", "--base", base, "--ledger", str(ledger), "--now", "2026-11-20T21:00:00Z")

            def cli(*args):
                return run_cli(ORCH, *args, cwd=root, env=env, capture_output=True, text=True)

            review = cli("review-round", *common, "--repo-dir", ".", "--head", head, "--run-id", "clean-review",
                         "--result", "clean", "--evidence", "unit:passed")
            self.assertEqual(review.returncode, 0, review.stdout + review.stderr)
            land = ("land-check", *common, "--risk", "low", "--repo-dir")
            direct = cli(*land, ".")
            self.assertEqual(direct.returncode, 0, direct.stdout + direct.stderr)
            self.assertIn("action: land now", direct.stdout)
            before = ledger.read_bytes()
            for path in ("nope/..", "index.txt/..", "link/..", "link/nope/../..",
                         "dangling/..", "nope/../dangling/.."):
                with self.subTest(path=path):
                    rejected = cli(*land, path)
                    self.assertEqual(rejected.returncode, 2, rejected.stdout + rejected.stderr)
                    self.assertIn("fix the path", rejected.stderr)
                    self.assertEqual(ledger.read_bytes(), before)

    def test_empty_checkout_selectors_name_the_flag_used(self):
        with tempfile.TemporaryDirectory() as directory:
            for flag in ("--repo", "--repo-dir"):
                for spelling in ((flag, ""), (f"{flag}= ",)):
                    with self.subTest(spelling=spelling):
                        result = run_cli(ORCH, "policy", *spelling, cwd=directory, capture_output=True, text=True)
                        self.assertEqual(result.returncode, 1)
                        self.assertIn(f"error: {flag} requires a non-empty path", result.stdout)
                        self.assertIn(f"action: supply a non-empty path to {flag};", result.stdout)
