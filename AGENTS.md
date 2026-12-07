# AGENTS.md
- Keep the skill general across users, harnesses, providers, and subscriptions.
- Editing or reviewing agent-facing text (`skills/*/SKILL.md`, `references/`, `catalog.yaml`, `.agents/skills/`, this file): run [agent-doc-review-loop](.agents/skills/agent-doc-review-loop/SKILL.md).
- Run `python3 skills/agent-orchestration/scripts/orch.py check`.
- Run `python3 tools/repo.py check` and `python3 tools/repo.py check --self-test`.
- Run `python3 tools/repo.py behaviour` and `python3 -m unittest discover -s tests`.
- For change fragments, run `python3 tools/repo.py check --base origin/main` and follow its final line.
- New checks or gates: each must save agent calls or decisions, fail with the exact command that fixes it, block only irreversible or high-risk actions, and degrade to a warning when no harness or forge adapter exists. Prefer automation and advisories over receipts the agent must produce.
- Gate changes: prove the happy path with a `python3 tools/repo.py behaviour` scenario and report growth, including newly required flags, under [Friction](.github/pull_request_template.md#friction).
