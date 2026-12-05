import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest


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
        config = {"limits": limits or {"*.py": 800}, "baseline": baseline or {}, "aggregates": aggregates or {}}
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
        return subprocess.run(
            [sys.executable, "-I", str(REPO), *args, "--root", str(root or self.root)],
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

    def test_new_module_must_comply_with_ruff_function_limits(self):
        body = "".join(f"    print({number})\n" for number in range(76))
        self.set_ruff_exceptions({"legacy.py": ["PLR0915"]})
        self.configure(baseline={"legacy.py": 77})
        self.write("legacy.py", "def existing():\n" + body)
        self.lint(0)
        self.write("fresh.py", "def new():\n" + body)
        errors = self.lint(1)["findings"]
        self.assertEqual(len(errors), 1)
        self.assertIn("fresh.py:1:5: PLR0915", errors[0]["detail"])

    def test_pr_rejects_growth_even_when_recorded_allowance_is_stale(self):
        self.git("init", "-q")
        self.set_ruff_exceptions({"legacy.py": ["F401"]})
        self.configure(baseline={"legacy.py": 5})
        self.write("legacy.py", "import os\n")
        base = self.commit()
        self.write("legacy.py", "import os\n\n")
        self.lint(0)
        self.assertIn("legacy.py (2 > baseline 1", self.lint(1, "--base", base)["decision"])

    def test_pr_rejects_new_ruff_exceptions_and_allows_removals(self):
        self.git("init", "-q")
        self.set_ruff_exceptions({"legacy.py": ["C901"]})
        self.configure(baseline={"legacy.py": 2})
        self.write("legacy.py", "def ready():\n    return True\n")
        old_config = (self.root / "ruff.toml").read_text().replace("==0.15.6", "==0.0.1")
        self.write("ruff.toml", old_config)
        base = self.commit()
        self.set_ruff_exceptions({"legacy.py": ["C901", "F401"]})
        self.assertIn("remove the F401 exception", self.lint(1, "--base", base)["decision"])
        self.set_ruff_exceptions({})
        self.lint(0, "--base", base, "--update-baseline")
        self.assertEqual(json.loads((self.root / LIMITS).read_text())["baseline"], {})

    def test_missing_ruff_reports_one_install_action(self):
        result = self.invoke("lint", root=ROOT, env=dict(os.environ, PATH=str(self.root)))
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(result.stdout.splitlines()[-1], "action: pip install ruff==0.15.6")
        self.assertEqual(result.stdout.count("action: "), 1)

    def test_aggregate_guard_activates_when_fragments_exist(self):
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
        self.assertIn("put the new entry in fixtures/items/", result.stdout.splitlines()[-1])
        self.write("aggregate.json", "[1, 2]\n")
        self.assertIn("fixtures/items/", self.lint(1, "--base", base)["decision"])

    def test_pr_cannot_raise_size_allowances(self):
        self.git("init", "-q")
        self.configure(limits={"*.py": 1}, baseline={"legacy.py": 2})
        self.write("legacy.py", "\n" * 2)
        base = self.commit()
        self.configure(limits={"*.py": 1}, baseline={"legacy.py": 3})
        self.write("legacy.py", "\n" * 3)
        self.assertEqual(self.lint(1, "--base", base)["findings"][0]["rule"], "baseline-growth")

    def test_fixed_fixture_count_is_rejected_in_tests(self):
        suffix = "happy-path budgets matched"
        self.write("tests/test_fixture.py", f"# 8 {suffix}\nassert {suffix!r}\n")
        self.lint(0)
        self.write("tests/test_fixture.py", f"assert '8 {suffix}' in 'output'\n")
        self.assertEqual(self.lint(1)["findings"][0]["rule"], "fixture-count")
        self.assertIn("compute the happy-path fixture count", self.invoke("check").stdout.splitlines()[-1])

    def test_top_level_names_are_reported_as_warnings(self):
        self.write("a.py", "async def duplicate():\n    return 1\n")
        self.write("b.py", "class duplicate:\n    pass\n")
        self.write("c.py", "class Container:\n    def duplicate(self):\n        pass\n")
        result = self.lint(0)
        self.assertEqual(result["warnings"], ["duplicate top-level name duplicate: a.py:1, b.py:1"])

    def test_whole_repo_lint_takes_under_two_seconds_without_cache(self):
        start = time.monotonic()
        self.lint(0, root=ROOT)
        self.assertLess(time.monotonic() - start, 2)


if __name__ == "__main__":
    unittest.main()
