"""Shared ledger and CLI fixture for usage tests."""

import json
from pathlib import Path
import tempfile
from subprocess import PIPE

from tests._isolation import run_cli

ORCH = Path(__file__).resolve().parents[1] / "skills/agent-orchestration/scripts/orch.py"
NOW = "2026-11-20T21:00:00Z"
START = "2026-11-20T20:00:00Z"
END = "2026-11-20T20:01:00Z"

class UsageTestsFixture:
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.assets = self.root / "assets.yaml"
        self.ledger = self.root / "ledger.jsonl"
        self.catalog = self.root / "catalog.yaml"
        self.catalog.write_text(
            "models:\n  - id: engine-a\n    context_window: 1000\n"
            "    usage_usd_per_million: {uncached_input_tokens: 100, cached_input_tokens: 10, output_tokens: 500}\n",
            encoding="utf-8",
        )
        self.configure()

    def configure(self, **options):
        fields = {"usage_enabled": True, **options}
        ledger = "".join(f"    {key}: {json.dumps(value)}\n" for key, value in fields.items())
        self.assets.write_text("preferences:\n  ledger:\n" + ledger, encoding="utf-8")

    def run_cli(self, command, *args):
        catalog = () if command == "ledger-check" else ("--catalog", str(self.catalog))
        result = run_cli(ORCH, command, *args, "--assets", str(self.assets), "--ledger", str(self.ledger),
                         *catalog, "--now", NOW, cwd=self.root, stdout=PIPE, stderr=PIPE, text=True)
        return result.returncode, result.stdout + result.stderr

    def capture(self, source, run, *args, role="orchestrator"):
        return self.run_cli("usage", "--from", source, "--run-id", run, "--role", role, *args)

    def rows(self):
        return [json.loads(line) for line in self.ledger.read_text(encoding="utf-8").splitlines()]
