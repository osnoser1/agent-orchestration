import shlex
import subprocess

from tests._isolation import isolate_module
from tests._orch_test_support import _OrchCliFixture, orch

setUpModule = isolate_module


class TestRetroRequiredChecks(_OrchCliFixture):
    def git(self, *args):
        return subprocess.run(
            ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid", *args],
            cwd=self.root, capture_output=True, text=True, check=True, timeout=10,
        ).stdout.strip()

    def test_dispatch_and_landing_routes(self):
        (self.root / "AGENTS.md").write_text(
            '## Orchestration\n- Repo-name: demo-app\n- Retro lanes: {"default": "direct"}\n'
            '- Retro land: `required-checks`\n', encoding="utf-8",
        )
        self.git("init", "-q")
        self.git("add", "AGENTS.md")
        self.git("commit", "-qm", "Base")
        base = self.git("rev-parse", "HEAD")
        self.git("commit", "--allow-empty", "-qm", "Final")
        head = self.git("rev-parse", "HEAD")
        common = ("--harness", "codex", "retro-check", "--repo", "demo-app", "--repo-dir", str(self.root))
        (self.root / "docs").mkdir()
        (self.root / "docs/a.md").touch()
        dispatch = self.cli(*common, "--dispatch", "#21", "--paths", "docs/a.md")
        self.assertIn("required checks on the final head verify landing; retro-check --landing-lane", dispatch)
        self.assertNotIn("land-check", dispatch)
        landing = self.cli(*common, "--landing-lane", "direct", "--base", base, "--head", head)
        self.assertIn("the forge's required checks are the verifier", landing)
        self.assertNotIn("run `required-checks`", landing)
        adapter = landing.split("land with ", 1)[1].split(";", 1)[0]
        manual = landing.split("without an adapter, preflight with ", 1)[1].split(", then merge", 1)[0]
        for command, has_adapter in ((adapter, True), (manual, False)):
            argv = shlex.split(command)
            self.assertEqual(argv[:3], ["orch.py", "--harness", "codex"])
            self.assertEqual(argv[argv.index("--risk") + 1], "<risk>")
            argv[argv.index("--risk") + 1] = "low"
            parsed = orch.build_parser().parse_args(argv[1:])
            self.assertEqual((parsed.base, parsed.head, parsed.repo), (base, head, str(self.root)))
            self.assertEqual(parsed.ref, "<ref>")
            self.assertEqual(parsed.risk, "low")
            self.assertEqual(parsed.operation, "merge" if has_adapter else None)
            self.assertEqual(parsed.adapter, "<adapter>" if has_adapter else None)
            self.assertEqual(parsed.target, "<target>" if has_adapter else None)
