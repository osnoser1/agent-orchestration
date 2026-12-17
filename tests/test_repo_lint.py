import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

from tests._isolation import isolate_module, run_cli
from tests._ruff import requires_ruff
from tools import repo, repo_lint

setUpModule = isolate_module


ROOT = Path(__file__).resolve().parents[1]
REPO = ROOT / "tools/repo.py"
LIMITS = "tools/lint-limits.json"


class RepoLintTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.set_ruff_exceptions({})
        self.configure()

    def write(self, rel, text):
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def configure(self, *, limits=None, baseline=None, aggregates=None):
        config = {"limits": {"*.py": 800} if limits is None else limits, "baseline": baseline or {}, "aggregates": aggregates or {}}
        self.write(LIMITS, json.dumps(config))

    def set_ruff_exceptions(self, exceptions):
        config = (ROOT / "ruff.toml").read_text(encoding="utf-8").split("[lint.per-file-ignores]", 1)[0]
        rows = [f'{json.dumps("./" + rel)} = {json.dumps(rules)}\n' for rel, rules in exceptions.items()]
        self.write("ruff.toml", config + "[lint.per-file-ignores]\n" + "".join(rows))

    def git(self, *args):
        result = subprocess.run(
            ["git", "-c", "user.name=Example", "-c", "user.email=test@example.invalid", *args],
            cwd=self.root, capture_output=True, text=True, check=True,
        )
        return result.stdout.strip()

    def invoke(self, *args, root=None, env=None):
        return run_cli(
            REPO, *args, "--root", str(root or self.root),
            capture_output=True, text=True, env=env, timeout=10,
        )

    def lint(self, expected, *args, **kwargs):
        result = self.invoke("lint", "--json", *args, **kwargs)
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        return json.loads(result.stdout)

    def commit(self):
        self.git("add", "-A")
        self.git("commit", "-qm", "fixture")
        return self.git("rev-parse", "HEAD")

    @requires_ruff
    def test_file_size_and_monotonic_update(self):
        self.configure(limits={"*.py": 5}, baseline={"legacy.py": 8})
        source = "def useful():\n    return True\n"
        self.write("fresh.py", source + "\n" * 4)
        self.write("legacy.py", source + "\n" * 7)
        failures = self.lint(1, "--update-baseline")
        self.assertEqual([f["rule"] for f in failures["findings"]], ["file-size", "file-size"])
        self.assertIn("split fresh.py (6 > 5); largest blocks: useful (2)", failures["decision"])
        self.assertIn("legacy.py (9 > baseline 8, limit 5)", failures["findings"][1]["action"])
        self.assertEqual(json.loads((self.root / LIMITS).read_text())["baseline"], {"legacy.py": 8})

        (self.root / "fresh.py").unlink()
        self.write("legacy.py", source + "\n" * 4)
        self.lint(0)
        self.lint(0, "--update-baseline")
        self.assertEqual(json.loads((self.root / LIMITS).read_text())["baseline"], {"legacy.py": 6})
        self.write("legacy.py", source)
        self.lint(0, "--update-baseline")
        self.assertEqual(json.loads((self.root / LIMITS).read_text())["baseline"], {})

    @requires_ruff
    def test_new_module_must_comply_with_ruff_function_limits(self):
        body = "".join(f"    print({number})\n" for number in range(76))
        self.set_ruff_exceptions({"src/legacy.py": ["PLR0915"]})
        self.write("src/legacy.py", "def existing():\n" + body)
        self.lint(0)
        self.write("fresh.py", "def new():\n" + body)
        errors = self.lint(1)["findings"]
        self.assertEqual(len(errors), 1)
        self.assertIn("fresh.py:1:5: PLR0915", errors[0]["detail"])

    @requires_ruff
    def test_pr_rejects_growth_even_when_recorded_allowance_is_stale(self):
        self.git("init", "-q")
        self.configure(limits={"*.py": 1}, baseline={"legacy.py": 5})
        self.write("legacy.py", "\n" * 2)
        base = self.commit()
        self.write("legacy.py", "\n" * 3)
        self.lint(0)
        self.assertIn("legacy.py (3 > baseline 2", self.lint(1, "--base", base)["decision"])

    @requires_ruff
    def test_pr_rejects_new_ruff_exceptions_and_allows_removals(self):
        self.git("init", "-q")
        self.set_ruff_exceptions({"src/legacy.py": ["C901"]})
        self.configure(baseline={"src/legacy.py": 2})
        self.write("src/legacy.py", "def ready():\n    return True\n")
        old_config = (self.root / "ruff.toml").read_text().replace("==0.15.6", "==0.0.1")
        self.write("ruff.toml", old_config)
        base = self.commit()
        self.set_ruff_exceptions({"src/legacy.py": ["C901", "F401"]})
        self.assertIn("remove F401 from", self.lint(1, "--base", base)["decision"])
        self.set_ruff_exceptions({})
        self.lint(0, "--base", base, "--update-baseline")
        self.assertEqual(json.loads((self.root / LIMITS).read_text())["baseline"], {})

    def test_missing_ruff_reports_venv_install(self):
        with patch.object(repo_lint, "__file__", self.root / "tools/repo_lint.py"), patch.dict(os.environ, PATH=str(self.root)):
            findings, _, _ = repo_lint.run_lint(self.root)
        finding, = findings
        self.assertEqual(finding.action, "python3 -m venv .venv && .venv/bin/pip install ruff==0.15.6")

    def test_ruff_prefers_target_then_checkout_then_path(self):
        checkout = self.root / "checkout"
        target = self.root / "target"
        fallback = "/path/bin/ruff"
        with patch.object(repo_lint, "__file__", checkout / "tools/repo_lint.py"), patch.object(
            repo_lint.shutil, "which", return_value=fallback
        ):
            self.assertEqual(repo_lint.find_ruff(target), fallback)
            for directory in (checkout, target):
                rel = directory.relative_to(self.root) / ".venv/bin/ruff"
                self.write(rel, "")
                self.assertEqual(repo_lint.find_ruff(target), str(directory / ".venv/bin/ruff"))

    @requires_ruff
    def test_force_added_gitignored_python_is_linted(self):
        self.git("init", "-q")
        self.write(".gitignore", "ignored.py\n")
        self.write("ignored.py", "print(undefined_name)\n")
        self.git("add", "-f", "ignored.py")
        self.assertIn("F821", self.lint(1)["decision"])

    @requires_ruff
    def test_untracked_gitignored_python_is_skipped(self):
        self.git("init", "-q")
        self.write(".gitignore", "scratch/\n")
        self.write("scratch/example.py", "print(undefined_name)\n")
        self.lint(0)

    @requires_ruff
    def test_unused_setup_module_import_keeps_isolation_action(self):
        self.write("tests/test_example.py", "from tests.test_land_receipts import setUpModule\n")
        findings = self.lint(1)["findings"]
        action, = [finding["action"] for finding in findings if "F401" in finding["detail"]]
        self.assertEqual(action, 'replace the setUpModule import with "from tests._isolation import isolate_module"'
                                 " and assign setUpModule = isolate_module in tests/test_example.py")

    def test_check_pr_reports_lint_and_body_errors(self):
        with patch.object(repo, "cmd_lint", return_value=1), patch.object(repo, "cmd_check_pr", return_value=2) as check:
            self.assertEqual(repo.main(["check-pr", "--base", "HEAD", "--body-file", "body.md"]), 3)
        check.assert_called_once()

    @requires_ruff
    def test_aggregate_guard_activates_when_fragments_exist(self):
        repo.write_fixture(self.root)
        self.git("init", "-q")
        self.configure(aggregates={"aggregate.json": "fixtures/items"})
        self.write("aggregate.json", "[\n  1\n]\n")
        base = self.commit()
        self.write("aggregate.json", "[\n  1,\n  2\n]\n")
        self.lint(0, "--base", base)
        self.write("fixtures/items/one.json", "1\n")
        self.commit()
        self.assertIn("fixtures/items/", self.lint(1, "--base", base)["decision"])
        result = self.invoke("check-pr", "--base", base, "--body-file", "unused.md")
        self.assertEqual(result.returncode, 1)
        self.assertIn("action: put the new entry in fixtures/items/", result.stdout.splitlines()[-1])
        self.assertNotIn("ok:", result.stdout)
        self.write("aggregate.json", "[1, 2]\n")
        self.assertIn("fixtures/items/", self.lint(1, "--base", base)["decision"])

    @requires_ruff
    def test_pr_cannot_raise_size_allowances(self):
        self.git("init", "-q")
        self.configure(limits={"*.py": 1}, baseline={"legacy.py": 2})
        self.write("legacy.py", "\n" * 2)
        base = self.commit()
        self.configure(limits={"*.py": 1}, baseline={"legacy.py": 3})
        self.write("legacy.py", "\n" * 3)
        self.assertEqual(self.lint(1, "--base", base)["findings"][0]["rule"], "baseline-growth")

    @requires_ruff
    def test_unittest_isolation_convention_and_noqa(self):
        path = "tests/test_isolated.py"
        self.write(path, "from tests._isolation import isolate_module as setUpModule  # noqa: F401\n")
        finding, = self.lint(1)["findings"]
        self.assertIn("assign setUpModule = isolate_module", finding["action"])
        self.write(path, "from tests._isolation import isolate_module\n\nsetUpModule = isolate_module\n")
        self.lint(0)

    @requires_ruff
    def test_under_limit_ruff_exception_does_not_freeze_file(self):
        self.set_ruff_exceptions({"src/legacy.py": ["F401"]})
        self.configure(baseline={"src/legacy.py": 1})
        self.write("src/legacy.py", "import os\n\n")
        self.lint(0, "--update-baseline")
        self.assertEqual(json.loads((self.root / LIMITS).read_text())["baseline"], {})
        self.lint(0)

    @requires_ruff
    def test_deleted_excepted_file_names_both_entries_to_remove(self):
        self.git("init", "-q")
        path = "src/legacy.py"
        self.set_ruff_exceptions({path: ["F401"]})
        self.configure(limits={"*.py": 1}, baseline={path: 2})
        self.write(path, "import os\n\n")
        base = self.commit()
        (self.root / path).unlink()
        finding, = self.lint(1, "--base", base, "--update-baseline")["findings"]
        self.assertEqual(finding["rule"], "stale-exception")
        self.assertIn(f"delete the {path!r} baseline entry in {LIMITS}", finding["action"])
        self.assertIn(f"delete the {path!r} per-file-ignores entry in ruff.toml", finding["action"])
        self.set_ruff_exceptions({})
        self.configure(limits={"*.py": 1})
        self.lint(0, "--base", base, "--update-baseline")
        self.lint(0, "--base", base)

    @requires_ruff
    def test_base_exception_without_a_file_cannot_be_reused(self):
        self.git("init", "-q")
        path = "src/new.py"
        self.set_ruff_exceptions({path: ["F401"]})
        self.configure(limits={"*.py": 1}, baseline={path: 2})
        base = self.commit()
        self.write(path, "import os\n\n")
        rules = {finding["rule"] for finding in self.lint(1, "--base", base)["findings"]}
        self.assertEqual(rules, {"baseline-growth", "ruff-exception"})

    @requires_ruff
    def test_line_limit_ratchet_includes_globs_and_deletions(self):
        self.git("init", "-q")
        self.configure(limits={"src/*": 10, "*.py": 20})
        self.write("src/module.py", "pass\n")
        base = self.commit()
        for limits in ({"src/*": 11, "*.py": 20}, {"*.py": 20},
                       {"*.py": 20, "src/*": 10}, {"src/*": 10},
                       {"future*": 30, "src/*": 10, "*.py": 20}):
            with self.subTest(limits=limits):
                self.configure(limits=limits)
                self.assertIn("line-limit", {finding["rule"] for finding in self.lint(1, "--base", base)["findings"]})
        self.configure(limits={"src/*": 9, "*.py": 20})
        self.lint(0, "--base", base)

    @requires_ruff
    def test_aggregate_config_cannot_be_removed_or_redirected(self):
        self.git("init", "-q")
        self.configure(aggregates={"aggregate.json": "fixtures/items"})
        base = self.commit()
        for aggregates in ({}, {"aggregate.json": "elsewhere"}):
            with self.subTest(aggregates=aggregates):
                self.configure(aggregates=aggregates)
                finding, = self.lint(1, "--base", base)["findings"]
                self.assertEqual(finding["rule"], "aggregate-config")
                self.assertIn("set aggregates['aggregate.json'] to 'fixtures/items'", finding["action"])

    @requires_ruff
    def test_ruff_settings_ratchet_rejects_relaxations(self):
        self.git("init", "-q")
        path = "ruff.toml"
        original = (self.root / path).read_text()
        base = self.commit()
        for before, after, action in (
            ('"B006", ', "", "re-enable B006"),
            ("[lint]\n", 'builtins = ["nope"]\n\n[lint]\n', "remove nope in builtins"),
            ("[lint]\n", '[lint]\nignore = ["F"]\n', "re-enable"),
            ("[lint]\n", 'extend-exclude = ["src/*"]\n\n[lint]\n', "remove src/* in extend-exclude"),
            ("[lint]\n", 'exclude = ["src/*"]\n\n[lint]\n', "remove src/* in exclude"),
            ("[lint]\n", 'include = ["*.py"]\n\n[lint]\n', "restore"),
            ("max-statements = 75", "max-statements = 76", "set lint.pylint.max-statements"),
            ("max-complexity = 20", "max-complexity = 21", "set lint.mccabe.max-complexity"),
        ):
            with self.subTest(after=after):
                self.write(path, original.replace(before, after, 1))
                findings = self.lint(1, "--base", base)["findings"]
                self.assertTrue(all(item["rule"] == "ruff-settings" for item in findings), findings)
                self.assertTrue(any(action in item["action"] for item in findings), findings)
        raised = original.replace("max-complexity = 20", "max-complexity = 21")
        self.write(path, raised.replace("max-statements = 75", "max-statements = 76"))
        result = self.invoke("lint", "--base", base)
        self.assertIn("action: set lint.mccabe.max-complexity", result.stdout)
        self.assertIn("action: set lint.pylint.max-statements", result.stdout)
        self.write(path, original.replace("max-complexity = 20", "max-complexity = 19"))
        self.lint(0, "--base", base)

    @requires_ruff
    def test_version_config_and_base_failures_have_specific_actions(self):
        self.git("init", "-q")
        path = "ruff.toml"
        original = (self.root / path).read_text()
        self.commit()
        self.write(path, original.replace("==0.15.6", "==0.0.1"))
        self.assertIn("action: set required-version in ruff.toml", self.invoke("lint").stdout)
        self.write(path, "bogus = [\n")
        self.assertIn("action: correct the key and line reported above in ruff.toml", self.invoke("lint").stdout)
        self.write(path, original)
        self.assertIn("action: run git fetch origin", self.invoke("lint", "--base", "missing").stdout)

    @requires_ruff
    def test_check_base_runs_both_checks_and_lint(self):
        repo.write_fixture(str(self.root))
        self.git("init", "-q")
        self.configure(limits={"*.py": 10})
        base = self.commit()
        self.configure(limits={"*.py": 20})
        self.write("README.md", "[broken](missing.md)\n")
        result = self.invoke("check", "--base", base)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("error: line-limit:", result.stdout)
        self.assertIn("error: links:", result.stdout)
        self.assertNotIn("ok: all checks passed", result.stdout)

    @requires_ruff
    def test_only_new_duplicate_names_outside_tests_and_entry_points_warn(self):
        self.git("init", "-q")
        names = "class old: pass\ndef main(): pass\ndef build_parser(): pass\ndef run(): pass\n"
        self.write("a.py", names + "async def duplicate(): pass\n")
        self.write("b.py", names)
        base = self.commit()
        self.write("b.py", "\n" + names.replace("class old: pass\n", "# moved old\n") + "class duplicate: pass\n")
        self.write("renamed.py", "class old: pass\n")
        self.write("tests/test_duplicate.py", "class duplicate: pass\n")
        self.write("c.py", "class Container:\n    def duplicate(self): pass\n")
        warning, = self.lint(0, "--base", base)["warnings"]
        self.assertEqual(warning["detail"], "duplicate top-level name duplicate: a.py:5, b.py:6")
        self.assertEqual(warning["action"], "rename duplicate at b.py:6")
        self.assertIn("action: rename duplicate at b.py:6", self.invoke("lint", "--base", base).stdout)
        self.assertEqual(self.lint(0)["warnings"], [])

    @requires_ruff
    def test_whole_repo_lint_takes_under_two_seconds_without_cache(self):
        start = time.monotonic()
        self.lint(0, root=ROOT)
        self.assertLess(time.monotonic() - start, 2)


if __name__ == "__main__":
    unittest.main()
