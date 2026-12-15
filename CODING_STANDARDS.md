# Coding standards

Prefer names, types and tests to explanatory comments. When a comment is requested, record the request in `tools/added-comments/<repository-relative-path>.json`, for example `{"path":"engine/src/example.ts","request":"#123"}`. Use the issue, PR or owner request that asked for it. Each fragment authorizes the named file; review changes to it alongside the code.

The advisory checks compare normalized comment text and occurrence counts with the merge base, following Git-detected renames. The Python check runs only when `--base` is provided; the TypeScript check defaults to `origin/main`. They exempt shebangs, license identifiers and lint, type and coverage directives. Run `python3 tools/repo.py check --base origin/main` for Python and `pnpm -C engine comments -- origin/main` for TypeScript under `engine/`. Change the base argument to compare another branch. Files of other types are outside this check. The TypeScript scanner is lexical; review ambiguous syntax and its warnings alongside the diff.

## Fail-closed admission

Require a complete, valid sample before admitting an action. Deny admission
on partial or blank samples, duplicate IDs, and sampling errors. Validate
policy before any retry. Apply this rule to gates such as `select`,
`land-check`, reservations, and the recovery workflow.
