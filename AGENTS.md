# AGENTS.md

- **Generality**: the skill serves any user and any mix of providers and subscriptions. Keep personal account names, plans, prices, and preferences in the user's `assets.yaml` or repo policy. Use placeholders in code and docs. State the general rule behind a finding or brief, and test changes with one pool, several pools of one family, and missing usage data.
- **Configurability**: every new threshold, limit, cadence or on/off behavior ships with a documented default and an override key. Name the override beside the value in references.
- Editing or reviewing agent-facing text (`skills/*/SKILL.md`, `references/`, `catalog.yaml`, `.agents/skills/`, this file): run [agent-doc-review-loop](.agents/skills/agent-doc-review-loop/SKILL.md).
- **Tooling first**: before writing a rule, check whether a script can decide it from known inputs. Put user-facing decisions behind `skills/agent-orchestration/scripts/orch.py` and maintainer checks in `tools/repo.py`, with unit tests. Docs say "run X and follow its `action:` line" and keep judgment and fallbacks for environments without Python.
- Output contract: `tests/test_output_contract.py` is the source of truth. Group repeated notes by reason, and end each command with one decision line.
- Regenerate golden snapshots with `GOLDEN_UPDATE=1 python3 -m unittest tests.test_golden` only when the PR intends to change output, and paste the `python3 tools/repo.py golden-diff` output in the PR body; fix the code for any other snapshot diff. A new `orch.py` subcommand gets a matrix entry in `tests/test_golden.py`.
- Harness parity: give every supported harness equal weight.
- Validate before pushing (each exits 0): `agentskills validate skills/agent-orchestration` (from `pip install skills-ref`), `python3 skills/agent-orchestration/scripts/orch.py check`, `python3 tools/repo.py check` (add `--base origin/main` for the change-fragment rule), `python3 tools/repo.py check --self-test`, `python3 tools/repo.py behaviour` (offline), `python3 -m unittest discover -s tests`, and `npx skills add . --list` (lists only `agent-orchestration`).
- Keep private terms in `~/.config/agent-orchestration/private-terms.txt` or set `AO_PRIVATE_TERMS` to another file outside git. Use one term per line. Replace reported terms with placeholders.
- Update vendored skills under `.agents/skills/` only with `npx skills update` (tracked in `skills-lock.json`); mark repo-local maintainer skills under `.agents/skills/` with `metadata.internal: "true"` so `npx skills add . --list` exposes only `agent-orchestration`.
- Choose the change-fragment bump by impact: patch for fixes or wording, minor for new behavior, major for breaking changes.
- Run `python3 tools/repo.py release` and show the steps to the owner. Use `--publish` when the owner requests or has authorized publication. Set `release.mode` to `commit` in `tools/versions.json` only for an unprotected default branch.
- When intentionally changing a pinned rule, update its entry in `tools/pinned-rules.json`.
- Orchestrating work in this repo: follow [.agents/orchestration.md](.agents/orchestration.md).
