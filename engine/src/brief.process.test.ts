import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { test } from "node:test";

void test("replay the compiled dispatch through launch and dispatch-check", () => {
  const script = [
    "from pathlib import Path",
    "from unittest.mock import patch",
    "from tools import behaviour",
    "root = Path.cwd()",
    "cases = [case for case in behaviour.load_happy_paths(root) if case.get('requires_pinned_engine')]",
    "with patch.object(behaviour, 'load_happy_paths', return_value=cases):",
    "    with patch.object(behaviour, 'load_budgets', side_effect=lambda root, names: dict.fromkeys(names, 2)):",

    "        results = behaviour.replay_happy_paths(root)",
    "assert results and all(failure is None for _, _, _, failure, _ in results), results",
  ].join("\n");
  const result = spawnSync("python3", ["-c", script], {
    cwd: new URL("../../", import.meta.url),
    encoding: "utf8",
  });
  assert.equal(result.status, 0, result.stderr);
});

void test("round-trip compiled briefs through the native and plain payloads", () => {
  const result = spawnSync("python3", ["-m", "unittest", "tests.test_launch_brief"], {
    cwd: new URL("../../", import.meta.url),
    encoding: "utf8",
  });
  assert.equal(result.status, 0, result.stderr);
});
