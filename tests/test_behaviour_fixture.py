"""The synthetic Git history behind behaviour fixtures never starts background maintenance."""

from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from tests.test_behaviour import behaviour


def config(repo, env, key):
    return subprocess.run(["git", "config", "--get", key], cwd=repo, env=env, capture_output=True, text=True).stdout.strip()


class FixtureMaintenanceTests(unittest.TestCase):
    def test_template_repo_disables_background_maintenance(self):
        for extra in ({}, {"GIT_EDITOR": "true"}):
            with self.subTest(extra=extra), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                env = {**behaviour.fixture_env(root), **extra}
                checkout = root / "checkout"
                checkout.mkdir()
                behaviour.fixture_checkout(checkout, env)
                self.assertEqual(config(checkout, env, "maintenance.auto"), "false")
                self.assertEqual(config(checkout, env, "gc.auto"), "0")

    def test_snapshot_skips_a_lock_that_disappears(self):
        with tempfile.TemporaryDirectory() as directory:
            checkout = Path(directory)
            (checkout / "index.txt").write_text("kept\n", encoding="utf-8")
            real_rglob = Path.rglob

            def listing_with_vanished_lock(path, pattern):
                yield from real_rglob(path, pattern)
                yield path / ".git/objects/maintenance.lock"

            with patch.object(Path, "rglob", listing_with_vanished_lock):
                archive = behaviour._snapshot_checkout(checkout)
            with ZipFile(behaviour.BytesIO(archive)) as template:
                self.assertEqual(template.namelist(), ["index.txt"])


if __name__ == "__main__":
    unittest.main()
