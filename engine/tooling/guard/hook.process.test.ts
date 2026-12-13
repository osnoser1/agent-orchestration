import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { readFileSync } from "node:fs";
import test from "node:test";
import { fileURLToPath } from "node:url";

const hook = fileURLToPath(new URL("./run.sh", import.meta.url));
function invoke(command: string, tool_name = "Bash", env: NodeJS.ProcessEnv = {}) {
  return spawnSync("sh", [hook], {
    input: JSON.stringify({ tool_name, tool_input: { command } }),
    encoding: "utf8",
    env: { ...process.env, AO_CMD_GUARD: "1", AO_GITHUB_POLL: "", ...env },
  });
}
await test("replay the behaviour scenario through stdin, including its regression", () => {
  const scenario = JSON.parse(
    readFileSync(
      new URL("../../../tests/fixtures/behaviour/command-guard.json", import.meta.url),
      "utf8",
    ),
  );
  for (const { call } of scenario.replay) assert.equal(invoke(call.command, call.action).status, 0);
  const result = invoke(scenario.regression.insert.command);
  assert.equal(result.status, 2);
  assert.match(result.stderr, /kill -TERM/u);
});
await test("Monitor, opt-in, unrelated events and kill switch", () => {
  assert.equal(invoke("gh run watch", "Monitor").status, 2);
  assert.equal(invoke("gh run watch", "Monitor", { AO_GITHUB_POLL: "user-requested" }).status, 0);
  assert.equal(invoke("pkill node", "Bash", { AO_GITHUB_POLL: "user-requested" }).status, 2);
  assert.equal(invoke("pkill node", "Edit").status, 0);
  assert.equal(invoke("pkill node", "Bash", { AO_CMD_GUARD: "0" }).status, 0);
});
