import assert from "node:assert/strict";
import { execFileSync, spawnSync } from "node:child_process";
import { copyFileSync, mkdirSync, mkdtempSync, readFileSync, rmSync, symlinkSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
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
  assert.match(result.stderr, /pgrep -af <pattern>.*kill <literal PID you recorded>/u);
  assert.match(result.stderr, /AO_CMD_GUARD=0/u);
});
const claude = JSON.parse(
  readFileSync(new URL("../../../.claude/settings.json", import.meta.url), "utf8"),
);
const codex = readFileSync(new URL("../../../.codex/config.toml", import.meta.url), "utf8");
const entries = {
  Claude: claude.hooks.PreToolUse[0].hooks[0].command as string,
  Codex: /^command = '([^']+)'$/mu.exec(codex)?.[1],
};
for (const [name, entry] of Object.entries(entries)) {
  await test(name + " runs the configured command and allows missing prerequisites", (t) => {
    assert.ok(entry);
    const commandEntry = entry;
    const outside = mkdtempSync(join(tmpdir(), "guard-"));
    t.after(() => rmSync(outside, { recursive: true, force: true }));
    const repo = join(outside, "project with spaces");
    execFileSync("git", ["init", "-q", repo]);
    const bin = join(outside, "bin");
    mkdirSync(bin);
    for (const tool of ["sh", "git", "dirname"]) {
      const path = execFileSync("sh", ["-c", 'command -v "$1"', "sh", tool], { encoding: "utf8" });
      symlinkSync(path.trim(), join(bin, tool));
    }
    function status(cwd: string, command: string, env: NodeJS.ProcessEnv = {}) {
      const result = spawnSync("sh", ["-c", commandEntry], {
        cwd,
        input: JSON.stringify({ tool_name: "Bash", tool_input: { command } }),
        encoding: "utf8",
        env: {
          ...process.env,
          CLAUDE_PROJECT_DIR: cwd,
          GIT_CEILING_DIRECTORIES: outside,
          AO_CMD_GUARD: "1",
          ...env,
        },
      });
      // Early exits can close stdin before spawnSync writes the event.
      if (result.status === null) assert.ifError(result.error);
      return result.status;
    }
    const disabled = { AO_CMD_GUARD: "0" };
    const missing = status(repo, "git status");
    const missingDisabled = status(repo, "git status", disabled);
    const dir = join(repo, "engine/tooling/guard");
    mkdirSync(dir, { recursive: true });
    for (const file of ["run.sh", "pre-tool-use.mjs", "command.ts", "shell.ts"])
      copyFileSync(new URL(file, import.meta.url), join(dir, file));
    assert.deepEqual(
      {
        missing,
        missingDisabled,
        outside: status(outside, "git status"),
        noNode: status(repo, "git status", { PATH: bin }),
        safe: status(repo, "git status"),
        blocked: status(repo, "pkill node"),
        disabled: status(repo, "pkill node", disabled),
      },
      { missing: 0, missingDisabled: 0, outside: 0, noNode: 0, safe: 0, blocked: 2, disabled: 0 },
    );
  });
}
await test("both PreToolUse commands have a short timeout", () => {
  assert.equal(claude.hooks.PreToolUse[0].hooks[0].timeout, 15);
  assert.match(codex, /^timeout = 15$/mu);
});
await test("Monitor, opt-in, unrelated events and kill switch", () => {
  assert.equal(invoke("gh run watch", "Monitor").status, 2);
  assert.equal(invoke("gh run watch", "Monitor", { AO_GITHUB_POLL: "user-requested" }).status, 0);
  assert.equal(invoke("pkill node", "Bash", { AO_GITHUB_POLL: "user-requested" }).status, 2);
  assert.equal(invoke("pkill node", "Edit").status, 0);
  assert.equal(invoke("pkill node", "Bash", { AO_CMD_GUARD: "0" }).status, 0);
});
