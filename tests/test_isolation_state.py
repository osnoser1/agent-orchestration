"""Regression coverage for state shared by in-process command tests."""

from contextlib import ExitStack
import os
import unittest
from unittest.mock import patch

from tests._isolation import isolate_module, run_orch
from tests._orch_test_support import ORCH, REPO_ROOT, orch

setUpModule = isolate_module


class TestIsolationState(unittest.TestCase):
    def test_module_isolation_removes_inherited_thread_markers_and_restores_them(self):
        markers = {key: "inherited" for key in ("CODEX_THREAD_ID", "T3CODE_THREAD_ID", "T3CODE_SESSION_ID")}
        with patch.dict(os.environ, markers):
            with ExitStack() as stack:
                with patch.object(unittest, "addModuleCleanup", side_effect=stack.callback):
                    isolate_module()
                for key in markers:
                    self.assertNotIn(key, os.environ)
            for key in markers:
                self.assertEqual(os.environ[key], "inherited")

    def test_in_process_command_restores_harness_for_later_quota_tests(self):
        with patch.object(orch, "_CURRENT_HARNESS", None):
            rc, _ = run_orch(orch, ORCH, ["--harness", "codex", "classify", "--size", "0", "--uncertainty", "0",
                                         "--deps", "0", "--consequences", "0", "--verification", "0",
                                         "--coordination", "0"], REPO_ROOT, dict(os.environ))
            self.assertEqual(rc, 0)
            self.assertIsNone(orch._CURRENT_HARNESS)
