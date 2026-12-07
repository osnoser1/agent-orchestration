import os
import tempfile
import unittest

from tests._isolation import isolate_module
from tests._orch_test_support import _Args, _git, _run, orch

setUpModule = isolate_module


def _scope(root, **kw):
    base = dict(repo=root, base="main", max_files=None, max_lines=None, expect=None, full=True)
    base.update(kw)
    rc, out = _run(orch.scope_cmd, _Args(**base))
    lines = out.rstrip("\n").split("\n")
    return rc, {k: v for k, _, v in (ln.partition(": ") for ln in lines)}, lines


class TestScopeCommand(unittest.TestCase):
    """`orch.py scope` compares the diff to the brief's budget and flags manifests and strays."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        _git(self.root, "init", "-q", "-b", "main")
        self.put("src/app.py", "print(1)\n")
        self.put(".gitignore", "ignored/\n")
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-q", "-m", "base")
        _git(self.root, "checkout", "-q", "-b", "feature")

    def put(self, rel, text):
        path = os.path.join(self.root, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)

    def test_compact_output_labels_each_flagged_file_and_caps_the_list(self):
        for rel in ("package.json", "x.orig", "src/ok.py", "other/a.py"):
            self.put(rel, "1\n")
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-q", "-m", "w")
        base = dict(repo=self.root, base="main", max_files=None, max_lines=None, expect=["src/**"], full=False)
        rc, out = _run(orch.scope_cmd, _Args(**base))
        lines = out.rstrip("\n").split("\n")
        self.assertEqual((rc, len(lines)), (0, 1), out)
        self.assertIn("other/a.py (outside)", lines[0])
        self.assertIn("package.json (manifest, outside)", lines[0])
        self.assertIn("x.orig (outside, stray)", lines[0])
        self.assertNotIn("src/ok.py", lines[0])
        self.assertNotIn("more (rerun", lines[0])
        for i in range(8):
            self.put("other/f%d.py" % i, "1\n")
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-q", "-m", "more")
        _, out = _run(orch.scope_cmd, _Args(**base))
        self.assertIn("\u2026 6 more (rerun with --full)", out)

    def test_clean_diff_within_budget_is_ok(self):
        self.put("src/app.py", "print(1)\nprint(2)\n")
        self.put("src/new.py", "a\nb\nc\n")
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-q", "-m", "work")
        rc, f, lines = _scope(self.root, max_files=3, max_lines=10, expect=["src/**"])
        self.assertEqual(rc, 0)
        self.assertEqual((f["files"], f["lines"]), ("2/3", "4/10"))
        self.assertEqual((f["manifests/lockfiles"], f["outside --expect"], f["stray"]), ("none", "none", "none"))
        self.assertEqual(lines[-1], "action: ok")

    def test_counts_committed_staged_unstaged_and_untracked_but_not_ignored(self):
        self.put("src/c.py", "1\n")
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-q", "-m", "w")
        self.put("src/s.py", "1\n2\n")
        _git(self.root, "add", "src/s.py")
        self.put("src/app.py", "print(1)\nprint(3)\n")
        self.put("src/u.py", "x\ny\nz")
        self.put("ignored/skip.py", "nope\n")
        _, f, _ = _scope(self.root)
        self.assertEqual((f["files"], f["lines"]), ("4", "7"))

    def test_manifests_and_lockfiles_are_listed_and_trimmed(self):
        for rel in ("package.json", "web/bun.lock", "bun.lockb", "requirements-dev.txt", "go.sum", "Gemfile.lock", "composer.json", "Cargo.toml"):
            self.put(rel, "{}\n")
        self.put("src/ok.py", "1\n")
        _, f, lines = _scope(self.root)
        self.assertEqual(
            f["manifests/lockfiles"],
            "Cargo.toml, Gemfile.lock, bun.lockb, composer.json, go.sum, package.json, requirements-dev.txt, web/bun.lock",
        )
        self.assertEqual(
            lines[-1],
            "action: trim: ask the implementer to justify or drop: Cargo.toml, Gemfile.lock, bun.lockb, composer.json, "
            "go.sum, package.json, requirements-dev.txt, web/bun.lock",
        )

    def test_files_outside_expect_globs_are_flagged(self):
        self.put("src/app.py", "print(2)\n")
        self.put("src/deep/x.py", "1\n")
        self.put("docs/readme.md", "1\n")
        self.put("top.py", "1\n")
        _, f, lines = _scope(self.root, expect=["src/*.py", "docs/"])
        self.assertEqual(f["outside --expect"], "src/deep/x.py, top.py")
        self.assertEqual(lines[-1], "action: trim: ask the implementer to justify or drop: src/deep/x.py, top.py")
        _, f, lines = _scope(self.root, expect=["src/**", "docs/**", "*.py"])
        self.assertEqual((f["outside --expect"], lines[-1]), ("none", "action: ok"))

    def test_stray_files_are_flagged(self):
        for rel in ("a.orig", "b.rej", "run.log", ".DS_Store", "c.tmp", "scratch/n.py", "pkg/tmp/m.py", "d.bak"):
            self.put(rel, "1\n")
        self.put("src/keep.py", "1\n")
        _, f, lines = _scope(self.root)
        self.assertEqual(f["stray"], ".DS_Store, a.orig, b.rej, c.tmp, d.bak, pkg/tmp/m.py, run.log, scratch/n.py")
        self.assertNotIn("keep.py", lines[-1])
        self.assertTrue(lines[-1].startswith("action: trim: ask the implementer to justify or drop: .DS_Store, a.orig"))

    def test_over_budget_names_the_largest_files(self):
        self.put("src/big.py", "x\n" * 50)
        self.put("src/mid.py", "x\n" * 5)
        self.put("src/small.py", "x\n")
        _, f, lines = _scope(self.root, max_files=2, max_lines=40)
        self.assertEqual((f["files"], f["lines"]), ("3/2", "56/40"))
        self.assertEqual(
            lines[-1],
            "action: trim: ask the implementer to justify or drop: src/big.py, src/mid.py, src/small.py; "
            "over budget: files 3>2, lines 56>40",
        )

    def test_binary_files_count_as_a_file_with_no_lines(self):
        with open(os.path.join(self.root, "img.png"), "wb") as fh:
            fh.write(b"\x89PNG\0\0data\n\n")
        _, f, _ = _scope(self.root)
        self.assertEqual((f["files"], f["lines"]), ("1", "0"))

    def test_pure_rename_is_one_file_with_no_lines(self):
        _git(self.root, "mv", "src/app.py", "src/main.py")
        _, f, lines = _scope(self.root, expect=["src/**"])
        self.assertEqual((f["files"], f["lines"], f["outside --expect"]), ("1", "0", "none"))

    def test_rename_with_an_edit_counts_only_the_edit(self):
        _git(self.root, "mv", "src/app.py", "src/main.py")
        self.put("src/main.py", "print(1)\nprint(2)\n")
        _, f, _ = _scope(self.root)
        self.assertEqual((f["files"], f["lines"]), ("1", "1"))

    def test_bare_expect_path_means_that_file_or_directory(self):
        self.put("src/deep/x.py", "1\n")
        self.put("README.md", "1\n")
        self.put("srcother/y.py", "1\n")
        _, f, _ = _scope(self.root, expect=["src", "README.md"])
        self.assertEqual(f["outside --expect"], "srcother/y.py")

    def test_missing_base_errors_with_an_action(self):
        rc, f, lines = _scope(self.root, base="origin/nope")
        self.assertEqual(rc, 1)
        self.assertIn("cannot find a merge-base with origin/nope", f["error"])
        self.assertEqual(lines[-1], "action: fix the --base or --repo argument and rerun scope")

    def test_not_a_repository_errors(self):
        with tempfile.TemporaryDirectory() as plain:
            rc, _, lines = _scope(plain)
        self.assertEqual(rc, 1)
        self.assertEqual(lines, ["error: not a git repository", "action: run scope inside the target repo"])
