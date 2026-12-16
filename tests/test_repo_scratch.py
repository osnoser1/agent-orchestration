"""Scratch placement and isolation for repository fixtures."""

import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tools import behaviour, test_scratch


class RepoScratchTests(unittest.TestCase):
    def test_private_directory_is_cleaned_after_failure(self):
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ):
            os.environ.pop("TMPDIR", None)
            previous = tempfile.tempdir
            with patch.object(test_scratch, "FAST_TEMP_ROOT", root):
                with self.assertRaisesRegex(RuntimeError, "fixture failed"):
                    with test_scratch.test_scratch():
                        scratch = Path(tempfile.gettempdir())
                        self.assertEqual(scratch.parent, Path(root))
                        self.assertEqual(scratch, Path(os.environ["TMPDIR"]))
                        if os.name == "posix":
                            self.assertFalse(scratch.stat().st_mode & 0o077)
                        (scratch / "fixture").touch()
                        raise RuntimeError("fixture failed")
            self.assertEqual(list(Path(root).iterdir()), [])
            self.assertNotIn("TMPDIR", os.environ)
            self.assertEqual(tempfile.tempdir, previous)

    def test_explicit_override_and_unavailable_root(self):
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ):
            missing = Path(root) / "missing"
            blocked = Path(root) / "file"
            blocked.touch()
            os.environ.pop("TMPDIR", None)
            expected = tempfile.gettempdir()
            for preferred in (missing, blocked):
                with self.subTest(preferred=preferred), patch.object(test_scratch, "FAST_TEMP_ROOT", preferred):
                    with test_scratch.test_scratch():
                        self.assertEqual(tempfile.gettempdir(), expected)
                        self.assertNotIn("TMPDIR", os.environ)
            with patch.object(test_scratch, "FAST_TEMP_ROOT", root), patch.object(tempfile, "tempdir", None):
                os.environ["TMPDIR"] = root
                with test_scratch.test_scratch():
                    self.assertEqual(tempfile.gettempdir(), root)
                    self.assertEqual(os.environ["TMPDIR"], root)
            self.assertEqual(list(Path(root).iterdir()), [blocked])

    def test_checkout_template_has_independent_files_and_refs(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            env = behaviour.fixture_env(root)
            for hook_change in (False, True):
                with self.subTest(hook_change=hook_change):
                    first = root / f"first-{hook_change}"
                    second = root / f"second-{hook_change}"
                    first.mkdir()
                    second.mkdir()
                    if hook_change:
                        for checkout in (first, second):
                            policy = checkout / ".agents/orchestration.md"
                            policy.parent.mkdir()
                            policy.write_text("## Orchestration\n", encoding="utf-8")
                    base, head = behaviour.fixture_checkout(first, env, hook_change=hook_change)
                    behaviour.fixture_git(first, env, "reset", "--hard", base)
                    (first / "untracked").touch()
                    self.assertEqual(behaviour.fixture_checkout(second, env, hook_change=hook_change), (base, head))
                    self.assertEqual(behaviour.fixture_git(second, env, "rev-parse", "HEAD"), head)
                    self.assertEqual(behaviour.fixture_git(second, env, "status", "--porcelain"), "")
                    self.assertEqual((second / ".githooks/pre-commit").is_file(), hook_change)
