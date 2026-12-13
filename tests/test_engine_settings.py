"""Runtime preferences are recognized before any command changes ownership."""

import os
import subprocess
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from tests._isolation import isolate_module, run_orch
from tests._orch_test_support import ORCH, orch

setUpModule = isolate_module


class EngineSettings(TestCase):
    def check(self, settings="", **overrides):
        home = Path.home()
        argv = ["check"]
        if settings:
            assets = home / "runtime.yaml"
            assets.write_text("preferences:\n  runtime:\n    " + settings + "\n", encoding="utf-8")
            argv.extend(["--assets", str(assets)])
        env = {k: v for k, v in os.environ.items() if k not in ("AO_ENGINE", "AO_NATIVE")}
        return run_orch(orch, ORCH, argv, home, {**env, **overrides})

    def test_python_pin_and_process_rollback(self):
        for settings, env in (("engine: python\n    native: true", {}),
                              ("engine: hybrid\n    native: false", {"AO_ENGINE": "python"})):
            status, output = self.check(settings, **env)
            self.assertEqual(status, 0, output)
            self.assertNotIn("action:", output)

    def test_bad_values_have_specific_repairs_even_under_override(self):
        for setting, repair in (("engine: auto", "preferences.runtime.engine to python"),
                                ("native: 1", "preferences.runtime.native to true"),
                                ("engine: null", "preferences.runtime.engine to python")):
            status, output = self.check(setting, AO_ENGINE="python")
            self.assertEqual(status, 1)
            self.assertIn(repair, output)
        for key in ("AO_ENGINE", "AO_NATIVE"):
            status, output = self.check(**{key: "typo"})
            self.assertEqual(status, 1)
            self.assertIn(f"action: unset {key}", output)

    def test_missing_runtime_warns_once_and_keeps_python(self):
        for settings, env in (("engine: hybrid", {}), ("", {"AO_ENGINE": "ts"})):
            with patch.object(orch._check_module, "source_available", return_value=False):
                status, output = self.check(settings, **env)
            self.assertEqual(status, 0, output)
            self.assertEqual(output.count("action:"), 1, output)
            self.assertIn("AO_ENGINE=python", output)

    def test_source_only_ts_warns_about_hooks(self):
        with patch.object(orch._check_module, "source_available", return_value=True):
            status, output = self.check("engine: ts", AO_NATIVE="0")
        self.assertEqual(status, 0, output)
        self.assertIn("hook", output)
        self.assertIn("AO_ENGINE=python", output)

    def test_development_runtime_requires_source_and_node_26(self):
        root = Path.home()
        scripts = root / "skills/agent-orchestration/scripts"
        scripts.mkdir(parents=True, exist_ok=True)
        with patch.object(orch._check_module, "__file__", str(scripts / "orch_check.py")):
            self.assertFalse(orch._check_module.source_available())
            source = root / "engine/src/cli.ts"
            source.parent.mkdir(parents=True, exist_ok=True)
            source.touch()
            self.assertFalse(orch._check_module.source_available())
            with patch.object(subprocess, "run") as run:
                for version, expected in ((b"v24.17.0", False), (b"v26.15.0", True), (b"unknown", False)):
                    run.return_value.stdout = version
                    self.assertEqual(orch._check_module.source_available(), expected)

    def test_no_typescript_routes(self):
        dispatcher = orch._sibling_module("orch_command_dispatcher")
        self.assertFalse(dispatcher.TS_QUERIES)
        self.assertLessEqual(dispatcher.TS_QUERIES, dispatcher._READ_ONLY)
