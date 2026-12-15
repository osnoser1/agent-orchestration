# TypeScript development

The TypeScript workspace is opt-in. Python commands and tests run without installing the workspace. The TypeScript workflow runs on changes to `engine/`, its toolchain files, its workflow, the hook settings or the command guard fixture.

From a TypeScript worktree, run `scripts/worktree-setup.sh` with pnpm on `PATH`. The workspace lives in `engine/`. The script uses the lockfile in offline mode, then retries with `--prefer-offline` after any failure. The first run may need network access, including when pnpm on `PATH` differs from the pinned version. The worktree gets its own `node_modules`. By default, `virtualStoreType: global` in `pnpm-workspace.yaml` lets pnpm share packages through its store. Set it to `project` for a local virtual store, or use pnpm's `storeDir` setting to choose a different store.

From `engine/`, use `pnpm check:runtime`, `pnpm lint`, `pnpm typecheck`, `pnpm format:check`, and `pnpm test` for the same checks as CI. Use `pnpm format` to apply formatting. Tests run directly from `**/*.test.ts` with Node's test runner. Use fast-check for properties. The workspace installs tooling as development dependencies.

pnpm reads its exact version from `engine/package.json#devEngines.packageManager.version`. The pinned pnpm can also be bootstrapped in a user-writable prefix with `npm install --prefix <prefix> @pnpm/exe@<version>` and `<prefix>/node_modules/.bin` on `PATH`. Node is selected from `.nvmrc` in CI. For pnpm scripts, `devEngines.runtime` downloads the same version when needed. Local hooks that run Node directly can use `engine/node_modules/.bin/node` from the repo root after setup. The pnpm release-age policy uses pnpm's defaults.

To change the project pins, update `devEngines.packageManager.version` for pnpm. For Node, update `.nvmrc`, `devEngines.runtime.version`, the matching `allowBuilds` key in `pnpm-workspace.yaml`, and the minimum and next-major bound in `engines.node`. Keep `engineStrict: true` to enforce the range on install. Regenerate `pnpm-lock.yaml` with the pinned pnpm and run the checks above. Lint rules and formatter defaults live in `.oxlintrc.json` and `.oxfmtrc.json`. Source-mode compiler settings live in `tsconfig.json`.

CI runs `swarmready-config-ratchet --base <target-ref> --config engine/.oxlintrc.json` on committed changes. A reviewer from a different model family than the implementer must review each new `.swarmready/config-ratchet/` exception fragment as a gate change. The job summary lists new ratchet and nested-config fragments; listing does not approve or reject them (provisional pending [swarmready#306](https://github.com/swarm-ax/swarmready/issues/306)).

`pnpm -C engine check:oxlint-config` also requires `typeAware` and `typeCheck` to remain enabled and rejects nested Oxlint configs. An intentional nested config needs a reviewed `.swarmready/oxlint-nested/*.json` fragment containing its repo-relative `path`, exact lowercase SHA-256 `sha256`, and nonempty `reason`; changes to that config require a new digest and cross-family review. These checks are provisional pending [swarmready#304](https://github.com/swarm-ax/swarmready/issues/304) and [swarmready#305](https://github.com/swarm-ax/swarmready/issues/305).

## Project command guard

The project settings register a PreToolUse hook for Bash and Monitor in Claude Code and Bash in Codex. Other harnesses can pipe the same JSON event to `sh engine/tooling/guard/run.sh` from the repository root. The launcher prefers the worktree Node and falls back to `node` on PATH. Use the pinned version. The compile cache lives under `$XDG_CACHE_HOME/agent-orchestration/node` (default cache root `~/.cache`).

Codex loads project `.codex/` hooks only for trusted projects. Inspect the checkout before accepting the project trust prompt. Open `/hooks` in the Codex CLI, review the PreToolUse command and the scripts it calls, then trust the hook if you approve them. Review changes there again when prompted.

Both [Codex](../.codex/config.toml) and [Claude Code](../.claude/settings.json) set the command's `timeout` to 15 seconds. Edit that field in the corresponding project file to change the limit. If the launcher or Node is missing, the command exits 0 and the guard offers no protection.

Run `pnpm -C engine test` to check both the command corpus and hook exit codes without running the example commands.

The guard defaults to on. Set `AO_CMD_GUARD=0` in the harness environment before launch to disable it. Exit 2 stops a risky command. Exit 0 leaves normal permission checks in place. The hook inspects common shell forms without executing them. It cannot prove PID ownership or follow arbitrary shell expansion, aliases or external scripts.

- For cleanup, record `pid=$!` immediately after starting the background process. Use `kill -TERM "$pid"` while you still own it.
- For PR progress, use the harness watch or read once with `gh pr checks`. The poll override `AO_GITHUB_POLL` is unset by default. When the user requests polling, prefix that command with `export AO_GITHUB_POLL=user-requested;`. Setting the same key in the harness environment applies to all its calls. Process protection stays active.

## File sizes

`pnpm -C engine lint` warns above 400 physical lines for source or 600 for tests. Change `limits.source` or `limits.test` in [max-lines.ts](../engine/tooling/max-lines.ts) to tune the defaults. A legacy file can have a reviewed integer ceiling at `engine/tooling/max-lines-baseline/<engine-relative-path>.max-lines`. Run `pnpm -C engine baseline` to lower ceilings, resolve numeric conflicts to the smaller bound and remove obsolete fragments. It never grants a new exception.
