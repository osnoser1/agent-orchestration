# TypeScript development

The TypeScript workspace is opt-in. Python commands and tests run without installing the workspace. The TypeScript workflow runs on changes to `engine/`, its toolchain files, or its workflow.

From a TypeScript worktree, run `scripts/worktree-setup.sh` with pnpm on `PATH`. The workspace lives in `engine/`. The script uses the lockfile in offline mode, then retries with `--prefer-offline` after any failure. The first run may need network access, including when pnpm on `PATH` differs from the pinned version. The worktree gets its own `node_modules`. By default, `virtualStoreType: global` in `pnpm-workspace.yaml` lets pnpm share packages through its store. Set it to `project` for a local virtual store, or use pnpm's `storeDir` setting to choose a different store.

From `engine/`, use `pnpm check:runtime`, `pnpm lint`, `pnpm typecheck`, `pnpm format:check`, and `pnpm test` for the same checks as CI. Use `pnpm format` to apply formatting. Tests run directly from `**/*.test.ts` with Node's test runner. Use fast-check for properties. The workspace installs tooling as development dependencies.

pnpm reads its exact version from `engine/package.json#devEngines.packageManager.version`. The pinned pnpm can also be bootstrapped in a user-writable prefix with `npm install --prefix <prefix> @pnpm/exe@<version>` and `<prefix>/node_modules/.bin` on `PATH`. Node is selected from `.nvmrc` in CI. For pnpm scripts, `devEngines.runtime` downloads the same version when needed. Local hooks that run Node directly can use `engine/node_modules/.bin/node` from the repo root after setup. The pnpm release-age policy uses pnpm's defaults.

To change the project pins, update `devEngines.packageManager.version` for pnpm. For Node, update `.nvmrc`, `devEngines.runtime.version`, the matching `allowBuilds` key in `pnpm-workspace.yaml`, and the minimum and next-major bound in `engines.node`. Keep `engineStrict: true` to enforce the range on install. Regenerate `pnpm-lock.yaml` with the pinned pnpm and run the checks above. Lint rules and formatter defaults live in `.oxlintrc.json` and `.oxfmtrc.json`. Source-mode compiler settings live in `tsconfig.json`.
