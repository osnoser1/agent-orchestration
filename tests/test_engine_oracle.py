"""Exercise both oracle routes with an external executable and disposable state."""

from functools import cache
import os
from pathlib import Path
import subprocess
import sys
import unittest
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from tests._engine_sandbox import sandbox_program
from tests._isolation import isolate_module, run_cli, run_orch


setUpModule = isolate_module


@cache
def sandbox_works():
    program = sandbox_program()
    if not program:
        return False
    if sys.platform == "linux":
        flags = ["--unshare-pid", "--ro-bind", "/", "/", "--proc", "/proc", "--"]
    else:
        flags = ["-p", "(version 1) (allow default)"]
    return subprocess.run([program, *flags, "/bin/true"], capture_output=True).returncode == 0


class TestEngineOracle(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory(prefix="ao-oracle-")))
        self.script = self.root / "orch.py"
        self.script.write_text("print('reference')\n", encoding="utf-8")
        self.binary = self.root / "fake orch"
        self.binary.write_text(
            "#!/bin/sh\n"
            "case \"$1\" in\n"
            "  probe) cat \"$2/token\"; printf 'changed' > \"$2/token\"; "
            "printf 'changed' > \"$2/new\"; exit 0;;\n"
            "  *) printf '%s\\n' \"$1\"; printf 'diagnostic\\n' >&2; exit 7;;\n"
            "esac\n",
            encoding="utf-8",
        )
        self.binary.chmod(0o700)

    def require_sandbox(self):
        if sandbox_works():
            return
        if sys.platform == "linux" and os.environ.get("AO_REQUIRE_ENGINE_SANDBOX") == "1":
            self.fail("external oracle sandbox unavailable; install bubblewrap and enable user namespaces")
        self.skipTest("external oracle sandbox unavailable")

    def test_external_cli_and_in_process_fixture_use_same_binary(self):
        self.require_sandbox()
        with patch.dict(os.environ, ORCH_BIN=str(self.binary)):
            result = run_cli(self.script, "literal * ;", cwd=self.root, capture_output=True, text=True)
            self.assertEqual((result.returncode, result.stdout, result.stderr), (7, "literal * ;\n", "diagnostic\n"))
            self.assertEqual(run_orch(None, str(self.script), ["literal * ;"], self.root, dict(os.environ)),
                             (7, "literal * ;\ndiagnostic\n"))

    def test_external_child_cannot_read_or_write_sentinel_home_state(self):
        self.require_sandbox()
        config = self.root / "sentinel-home" / ".config"
        config.mkdir(parents=True)
        token = config / "token"
        token.write_text("sentinel secret", encoding="utf-8")
        before = token.stat()
        alias = self.root / "alias"
        alias.symlink_to(config, target_is_directory=True)
        # Simulate an account home that differs from the isolated child HOME.
        account = SimpleNamespace(pw_dir=str(config.parent))
        with (patch("pwd.getpwuid", return_value=account),
              patch.dict(os.environ, ORCH_BIN=str(self.binary))):
            result = run_cli(self.script, "probe", str(alias), capture_output=True, text=True)
        self.assertEqual((result.returncode, result.stdout), (0, ""))
        self.assertIn("token", result.stderr)
        after = token.stat()
        self.assertEqual((after.st_size, after.st_atime_ns, after.st_mtime_ns, after.st_ctime_ns),
                         (before.st_size, before.st_atime_ns, before.st_mtime_ns, before.st_ctime_ns))
        self.assertEqual(token.read_text(encoding="utf-8"), "sentinel secret")
        self.assertFalse((config / "new").exists())

    def test_external_mode_requires_a_sandbox(self):
        with (patch.dict(os.environ, ORCH_BIN=str(self.binary)),
              patch("tests._engine_sandbox.sandbox_program", return_value=None)):
            with self.assertRaisesRegex(AssertionError, "ORCH_BIN requires"):
                run_cli(self.script, "literal")

    def test_repo_tool_stays_on_python(self):
        script = self.root / "repo.py"
        script.write_text("print('repo tool')\n", encoding="utf-8")
        with patch.dict(os.environ, ORCH_BIN=str(self.root / "missing")):
            result = run_cli(script, check=True, stdout=subprocess.PIPE, text=True)
        self.assertEqual(result.stdout, "repo tool\n")
