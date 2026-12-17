import contextlib
import io
import os
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

from tests import test_repo
from tests._isolation import isolate_module
from tests._ruff import requires_ruff

setUpModule = isolate_module
repo = test_repo.repo


class TestReleaseUnreadableFiles(unittest.TestCase):
    """Unreadable or non-UTF-8 files stop `check` and `release` with a named file (#403)."""

    prepare = test_repo.TestRelease.prepare
    run_release = test_repo.TestRelease.run_release

    def test_unreadable_markdown_blocks_check_and_release(self):
        for failure in ("permission", "encoding"):
            with self.subTest(failure=failure):
                root, _ = self.prepare(fragments=((repo.FIX_FRAGMENT_PATH, repo.FIX_FRAGMENT),))
                path = Path(root, "AGENTS.md")
                if failure == "encoding":
                    path.write_bytes(b"\xff")
                original_open = open

                def guarded_open(file, *args, failure=failure, path=path, original_open=original_open, **kwargs):
                    if failure == "permission" and os.fspath(file) == str(path):
                        raise PermissionError(13, "Permission denied", str(path))
                    return original_open(file, *args, **kwargs)

                with patch("builtins.open", side_effect=guarded_open):
                    lines = []
                    self.assertEqual(repo.cmd_check(root, None, out=lines.append), 1)
                    output = "\n".join(lines)
                    self.assertIn("AGENTS.md", output)
                    self.assertIn("action:", output)
                    rc, lines, calls = self.run_release(root, publish=True)
                self.assertEqual(rc, 1, lines)
                output = "\n".join(lines)
                self.assertIn("error: release:", output)
                self.assertIn("AGENTS.md", output)
                self.assertIn("action:", output)
                self.assertFalse(any(call[:2] in (("git", "commit"), ("git", "push"), ("git", "tag"),
                                                  ("gh", "release")) for call in calls))

    def test_non_utf8_version_file_is_named_by_check_and_release(self):
        root, _ = self.prepare(fragments=((repo.FIX_FRAGMENT_PATH, repo.FIX_FRAGMENT),))
        Path(root, ".claude-plugin/plugin.json").write_bytes(b"\xff")
        lines = []
        self.assertEqual(repo.cmd_check(root, None, out=lines.append), 1)
        output = "\n".join(lines)
        self.assertIn(".claude-plugin/plugin.json cannot be read as UTF-8", output)
        self.assertNotIn("action: read,", output)
        rc, lines, calls = self.run_release(root, publish=True)
        self.assertEqual(rc, 1, lines)
        self.assertIn(".claude-plugin/plugin.json cannot be read as UTF-8", "\n".join(lines))
        self.assertFalse(any(call[:2] in (("git", "commit"), ("git", "push"), ("git", "tag"),
                                          ("gh", "release")) for call in calls))

    @requires_ruff
    def test_non_utf8_skill_scripts_block_check_and_release(self):
        for rel in (repo.ORCH_ENTRY, repo.ORCH_SCRIPTS + "orch_core.py", "tools/repo.py"):
            with self.subTest(path=rel):
                root, _ = self.prepare(fragments=((repo.FIX_FRAGMENT_PATH, repo.FIX_FRAGMENT),))
                Path(root, rel).write_bytes(b"\xff")
                subprocess.run(["git", "add", "-A"], cwd=root, check=True)
                subprocess.run(["git", "commit", "-qm", "corrupt"], cwd=root, check=True)
                stdout = io.StringIO()
                with contextlib.redirect_stdout(stdout):
                    rc = repo.main(["check", "--root", root])
                self.assertEqual(rc, 1, stdout.getvalue())
                self.assertIn(rel, stdout.getvalue())
                self.assertIn("action:", stdout.getvalue())
                self.assertNotIn("Traceback", stdout.getvalue())
                rc, lines, calls = self.run_release(root, publish=True)
                self.assertNotIn("working tree is not clean", "\n".join(lines))
                self.assertEqual(rc, 1, lines)
                self.assertIn(rel, "\n".join(lines))
                self.assertIn("action:", "\n".join(lines))
                self.assertFalse(any(call[:2] in (("git", "commit"), ("git", "push"), ("git", "tag"),
                                                  ("gh", "release")) for call in calls))


class TestPythonFloor(unittest.TestCase):
    def test_python_floor_rejects_new_syntax_in_helper_modules(self):
        root = Path(test_repo.fixture_dir(self))
        script = root / repo.ORCH_SCRIPTS / "new_helper.py"
        script.write_text("def identity[T](value: T) -> T: return value\n", encoding="utf-8")
        self.assertTrue(any("new_helper.py" in message and "Python 3.10" in message
                            for message in repo.run_checks(root).errors))

    def test_python_floor_rejects_stale_declarations(self):
        for relative, current, stale in (
            ("README.md", "Python 3.10+", "Python 3.9+"),
            (repo.SKILL_PATH + "SKILL.md", "Python 3.10+", "Python 3.9+"),
            (repo.ORCH_SCRIPTS + "orch_cli.py", "Python 3.10+", "Python 3.9+"),
            ("ruff.toml", '"py310"', '"py39"'),
        ):
            with self.subTest(relative=relative):
                root = Path(test_repo.fixture_dir(self))
                path = root / relative
                path.write_text(path.read_text(encoding="utf-8").replace(current, stale), encoding="utf-8")
                self.assertTrue(any(relative in message and "Python 3.10" in message
                                    for message in repo.run_checks(root).errors))
