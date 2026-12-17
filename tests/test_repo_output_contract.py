"""Compact and full output contracts for repo.py."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = str(Path(__file__).resolve().parents[1])
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from tests._isolation import isolate_module, run_cli  # noqa: E402
from tests._ruff import requires_ruff  # noqa: E402
from tests.test_output_contract import (  # noqa: E402
    CHECK_FINAL, ORCH_FINAL, REPO, REPO_ROOT, Case, assert_contract, assert_help, load_module, run,
)

setUpModule = isolate_module


class RepoContract(unittest.TestCase):
    def setUp(self):
        self.repo = load_module("repo_contract", REPO)

    def fixture(self, mutate=None):
        tmp = tempfile.mkdtemp(prefix="repo-contract-")
        self.addCleanup(shutil.rmtree, tmp, True)
        self.repo.write_fixture(tmp)
        if mutate:
            mutate(tmp)
        return tmp

    def broken(self, root):
        links = "".join("[x](docs/missing%03d.md)\n" % i for i in range(100))
        leaks = "".join("See /home/alice%02d/notes.\n" % i for i in range(30))
        self.repo._append(root, "README.md", "\n" + links + leaks)

    def check_cases(self):
        broken = self.fixture(self.broken)
        clean = self.fixture()
        no_base = self.fixture()
        missing_terms = {"AO_PRIVATE_TERMS": os.path.join(clean, "absent.txt")}
        private = self.fixture(self.repo._git_repo)
        term_path = os.path.join(private, "synthetic-terms.txt")
        self.repo._write(private, "synthetic-terms.txt", "example-private.account\n")
        self.repo._append(private, "README.md", "\n" + "example-private.account\n" * 40)
        return [
            Case(["check", "--root", broken], 25, CHECK_FINAL, rc=1, last="missing099", env=missing_terms),
            Case(["check", "--root", clean], 2, CHECK_FINAL, env=missing_terms,
                 shows=("note: private-terms: scan skipped; configure AO_PRIVATE_TERMS or ~/.config/agent-orchestration/private-terms.txt",)),
            Case(["check", "--root", no_base, "--base", "origin/no-such-ref"], 6, CHECK_FINAL, rc=1, env=missing_terms),
            Case(["check", "--root", private], 12, CHECK_FINAL, rc=1, last="README.md:40:",
                 env={"AO_PRIVATE_TERMS": term_path}, shows=("error: private-terms: README.md:",)),
            Case(["check", "--self-test"], 1, CHECK_FINAL),
        ]

    def check_pr_cases(self):
        clean = self.fixture(self.repo._git_repo)
        skill_pr = self.fixture(self.repo._git_repo)
        self.repo._append(skill_pr, "skills/agent-orchestration/SKILL.md", "\nSkill change\n")
        self.repo._write(skill_pr, self.repo.FIX_FRAGMENT_PATH, self.repo.FIX_FRAGMENT)
        subprocess.run(["git", "add", "-A"], cwd=skill_pr, check=True)
        subprocess.run(["git", *self.repo.GIT_FIXTURE_CFG, "commit", "-qm", "skill change"], cwd=skill_pr, check=True)
        self.repo._write(skill_pr, "body.md", "## Generality\n<!-- Fill in -->\n## Configurability\nTBD\n")
        return [
            Case(["check-pr", "--body-file", "unused.md", "--root", clean, "--base", "HEAD"], 2, CHECK_FINAL),
            Case(["check-pr", "--body-file", "body.md", "--base", "HEAD~1", "--root", skill_pr], 7, CHECK_FINAL,
                 rc=1, cwd=skill_pr, shows=("fill in ## Generality", "fill in ## Configurability",
                                           "expected one ## Determinism", "expected one ## Verification",
                                           "expected one ## Not verified")),
        ]

    def behaviour_case(self, selected=None):
        """Replay once, then render the same decisions in compact and full mode."""
        behaviour = self.repo.load_behaviour()
        root = Path(REPO_ROOT)
        cases = behaviour.load_cases(root)
        workflows = behaviour.load_happy_paths(root)
        counts = behaviour.happy_counts(workflows)
        budgets = behaviour.load_budgets(root, counts.keys())
        results = [(case["id"], "pass") for case in cases]
        outcomes = [(name, count, budgets[name], None, False) for name, count in counts.items()]

        if selected and selected[0] == "case":
            case = next(case for case in cases if case["id"] == selected[1])
            status = behaviour.replay_case(case, root / behaviour.SKILL_PATH,
                                           root / behaviour.FIXTURES / "inputs", run_cli)
            results = [(name, status if name == selected[1] else result) for name, result in results]
        elif selected and selected[0] == "workflow":
            workflow = next(item for item in workflows if selected[1] in item["steps"])
            with patch.object(behaviour, "load_happy_paths", return_value=[workflow]), \
                 patch.object(behaviour, "load_budgets", return_value=budgets):
                actual = {row[0]: row for row in behaviour.replay_happy_paths(root, run_cli)}
            expected = set(workflow["steps"]) if behaviour.workflow_available(root, workflow) else set()
            self.assertEqual(set(actual), expected)
            outcomes = [actual.get(row[0], row) for row in outcomes]

        release = self.repo.release_queue_scenario() if selected is None else "pass"
        recovery = self.repo.pr_recovery_scenario() if selected is None else "pass"

        suite_cpu = self.repo.suite_cpu_warning_scenario() if selected is None else "pass"

        def runner(extra):
            lines = []
            args = self.repo.build_parser().parse_args(["behaviour", *extra])
            with patch.object(behaviour, "replay", return_value=results.copy()), \
                 patch.object(behaviour, "replay_happy_paths", return_value=outcomes), \
                 patch.object(self.repo, "release_queue_scenario", return_value=release), \
                 patch.object(self.repo, "pr_recovery_scenario", return_value=recovery), \
                 patch.object(self.repo, "suite_cpu_warning_scenario", return_value=suite_cpu), \
                 patch.object(self.repo, "load_behaviour", return_value=behaviour):
                rc = self.repo.cmd_behaviour(args, out=lines.append, cli=run_cli)
            return rc, lines

        return Case(["behaviour"], 1, CHECK_FINAL,
                    runner=runner,
                    shows=(f"{len(counts)} happy-path budgets matched",),
                    hides=("happy path: dispatch: 3/3",))

    def golden_diff_case(self, err=False):
        repo = self.repo
        snap = lambda verb: "".join("=== select c%03d\nrc: 0\naction: %s %03d\n" % (i, verb, i) for i in range(60))  # noqa: E731

        def runner(extra):
            lines = []
            root = self.fixture()
            os.makedirs(os.path.join(root, repo.GOLDEN_DIR))
            repo._write(root, repo.GOLDEN_DIR + "/select.txt", snap("new"))
            fake = lambda argv, cwd: ((1, "fatal: bad ref") if err else  # noqa: E731
                                      (0, "tests/fixtures/golden/select.txt\n") if argv[1] == "ls-tree" else (0, snap("old")))
            rc = repo.cmd_golden_diff(root, "origin/main", fake, out=lines.append, full="--full" in extra)
            return rc, lines

        return Case(["golden-diff"], 2 if err else 13, CHECK_FINAL, rc=1 if err else 0, runner=runner,
                    last=None if err else "old 059 -> new 059",
                    shows=("fetch origin && python3 tools/repo.py golden-diff --base origin/main",) if err else ())

    def release_case(self):
        repo = self.repo

        class Fake:
            def __call__(self, argv, cwd):
                if argv[:2] == ["git", "status"]:
                    return 0, " M x\n"
                if argv[:3] == ["git", "rev-parse", "--abbrev-ref"]:
                    return 0, "feature\n"
                return 1, "no network"

        root = self.fixture()

        def runner(extra):
            lines = []
            rc = repo.cmd_release(root, False, Fake(), lambda r: repo.Report(), out=lines.append, full="--full" in extra)
            return rc, lines

        return Case(["release"], 12, CHECK_FINAL, rc=1, runner=runner)

    def test_every_subcommand_has_a_contract_case(self):
        sub = next(a for a in self.repo.build_parser()._actions if a.dest == "cmd")
        contracts = {name.removeprefix("test_").removesuffix("_contract").replace("_", "-")
                     for name in dir(self) if name.startswith("test_") and name.endswith("_contract")}
        if any(name.startswith("test_check_case_") for name in dir(self)):
            contracts.add("check")
        self.assertEqual(contracts, set(sub.choices), "add a contract test for every repo.py subcommand")

    def assert_command_contract(self, *cases):
        for case in cases:
            with self.subTest(argv=case.argv):
                (rc, lines), (rc_full, full) = run(REPO, case)
                assert_contract(self, case, rc, lines, rc_full, full)

    def test_check_cases_count(self):
        self.assertEqual(len(self.check_cases()), 5)

    @requires_ruff
    def test_check_pr_contract(self):
        self.assert_command_contract(*self.check_pr_cases())

    @requires_ruff
    def test_lint_contract(self):
        clean = self.fixture()
        oversized = self.fixture(lambda root: self.repo._write(root, "oversized.py", "\n" * 801))
        self.assert_command_contract(
            Case(["lint", "--root", clean], 1, CHECK_FINAL),
            Case(["lint", "--root", oversized], 2, ORCH_FINAL, rc=1, shows=("split oversized.py (801 > 800)",)),
        )

    def test_load_contract(self):
        root = self.fixture()
        self.repo._write(root, self.repo.LOAD_ROUTES, json.dumps({
            f"workflow {i:02d}": ["references/harnesses.md#harnesses"] for i in range(12)
        }))
        self.assert_command_contract(
            Case(["load", "--root", root], 13, CHECK_FINAL, last="workflow 11:",
                 shows=("… 2 more (rerun with --full)",), hides=("  references/harnesses.md#harnesses",)),
            Case(["load", "--root", self.fixture()], 2, CHECK_FINAL, rc=1),
        )

    def test_behaviour_contract(self):
        self.assert_command_contract(
            self.behaviour_case(),
            Case(["behaviour", "--live"], 1, CHECK_FINAL, rc=1, shows=("supply all live pins and limits",)),
        )

    def test_behaviour_scenario_failure_names_case(self):
        behaviour = self.repo.load_behaviour()
        name = behaviour.load_cases(Path(REPO_ROOT))[0]["id"]
        with patch.object(self.repo, "load_behaviour", return_value=behaviour), \
             patch.object(behaviour, "replay_case", return_value="example failure"):
            rc, lines = self.behaviour_case(("case", name)).runner([])
        self.assertEqual(rc, 1)
        self.assertIn(f"{name}: example failure", "\n".join(lines))

    def test_conformance_contract(self):
        self.assert_command_contract(
            Case(["conformance"], 4, CHECK_FINAL, shows=("replayed 3 harness fixture(s) offline",)),
            Case(["conformance", "--harness", "claude", "--harness-version", "2.1.330"], 2, CHECK_FINAL,
                 shows=("fixture: claude 2.1.330",)),
            Case(["conformance", "--harness", "codex", "--harness-version", "0.0.0"], 2, ORCH_FINAL,
                 shows=("unverified: codex 0.0.0",)),
            Case(["conformance", "--harness-version", "0.0.0"], 1, CHECK_FINAL, rc=1,
                 shows=("pair --harness-version with --harness",)),
        )

    def test_gate_diff_contract(self):
        self.assert_command_contract(Case(["gate-diff", "--base", "no-such-ref"], 2, CHECK_FINAL, rc=1,
                                          shows=("git fetch origin && python3 tools/repo.py gate-diff --base no-such-ref --full",)))

    def test_gate_fuzz_contract(self):
        root = self.fixture(self.repo._git_repo)
        command = (REPO, "gate-fuzz", "--root", root, "--base")
        clean = run_cli(*command, "HEAD", cwd=root, capture_output=True, text=True)
        self.assertEqual((clean.returncode, clean.stdout, clean.stderr),
                         (0, "ok: gate-fuzz: no mapped gate rule changed\n", ""))
        invalid = run_cli(*command, "no-such-ref", cwd=root, capture_output=True, text=True)
        self.assertEqual((invalid.returncode, invalid.stdout), (2, ""))
        self.assertIn("action: ", invalid.stderr)

    def test_golden_diff_contract(self):
        self.assert_command_contract(self.golden_diff_case(), self.golden_diff_case(err=True))

    def test_release_contract(self):
        self.assert_command_contract(self.release_case())

    def test_perf_contract(self):
        self.assert_command_contract(
            Case(["perf", "--runs", "0"], 2, CHECK_FINAL, rc=1, shows=("--runs must be positive",))
        )

    def test_unit_shards_contract(self):
        root = self.fixture(self.repo._git_repo)
        self.repo._append(root, "README.md", "\nDocs change.\n")
        self.repo._write(root, "tools/suite-weights.json", '{"test_example.case": 2}\n')
        self.repo._write(root, "tools/performance.py", 'print(\'["test_example.case"]\')\n')
        subprocess.run(["git", "add", "tools/suite-weights.json", "tools/performance.py"], check=True, cwd=root)
        subprocess.run(["git", *self.repo.GIT_FIXTURE_CFG, "commit", "-qm", "Add suite weights"], check=True, cwd=root)
        command = (REPO, "unit-shards", "--root", root, "--base")
        docs = run_cli(*command, "HEAD", cwd=root, capture_output=True, text=True)
        self.assertEqual((docs.returncode, docs.stdout, docs.stderr), (0, "[]\n", ""))
        invalid = run_cli(*command, "no-such-ref", cwd=root, capture_output=True, text=True)
        self.assertEqual(invalid.returncode, 0)
        self.assertEqual(json.loads(invalid.stdout), [f"{index}/4" for index in range(1, 5)])
        self.assertIn("shard selection failed", invalid.stderr)

    def test_self_test_is_one_line_unless_full(self):
        (rc, lines), (_, full) = run(REPO, Case(["check", "--self-test"], 1, CHECK_FINAL))
        self.assertEqual((rc, len(lines)), (0, 1), lines)
        self.assertGreater(len(full), 20)
        self.assertTrue(all("fired" in l or "pass" in l for l in full[:-1]))

    @requires_ruff
    def test_check_errors_say_what_to_do(self):
        root = self.fixture(lambda r: self.repo._append(r, "README.md", "\n[x](docs/missing.md)\n"))
        (_, lines), _ = run(REPO, Case(["check", "--root", root], 5, CHECK_FINAL, rc=1))
        self.assertIn("fix or remove the broken link", lines[-1])
        (_, lines), _ = run(REPO, Case(["check", "--root", root, "--base", "origin/no-such-ref"], 7, CHECK_FINAL, rc=1))
        self.assertIn("run: git fetch", lines[-1])  # the closing line carries the git hint, not "run bump"
        self.assertNotIn("bump", lines[-1])

    def test_help_is_short_and_has_an_example(self):
        sub = next(a for a in self.repo.build_parser()._actions if a.dest == "cmd")
        assert_help(self, REPO, sub.choices, "repo.py")


def _check_case_test(index):
    def test(self):
        self.assert_command_contract(self.check_cases()[index])
    return test


for _index, _name in enumerate(("broken", "clean", "missing_base", "private_terms", "self_test")):
    _test = _check_case_test(_index)
    setattr(RepoContract, "test_check_case_" + _name, _test if _name == "self_test" else requires_ruff(_test))


def _behaviour_scenario_test(kind, name):
    def test(self):
        self.assert_command_contract(self.behaviour_case((kind, name)))
    return test


_fixture_root = Path(REPO_ROOT) / "tests/fixtures"
for _path in sorted((_fixture_root / "behaviour").glob("*.json")):
    _name = _path.stem
    setattr(RepoContract, "test_behaviour_case_" + _name.replace("-", "_"),
            _behaviour_scenario_test("case", _name))
for _workflow in json.loads((_fixture_root / "happy-paths.json").read_text(encoding="utf-8"))["workflows"]:
    _name = next(iter(_workflow["steps"]))
    setattr(RepoContract, "test_behaviour_workflow_" + _name.replace("-", "_"),
            _behaviour_scenario_test("workflow", _name))
