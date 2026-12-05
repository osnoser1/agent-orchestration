# AGENTS.md
- Keep the skill general across users, harnesses, providers, and subscriptions.
- Editing or reviewing agent-facing text (`skills/*/SKILL.md`, `references/`, `catalog.yaml`, `.agents/skills/`, this file): run [agent-doc-review-loop](.agents/skills/agent-doc-review-loop/SKILL.md).
- Run `python3 skills/agent-orchestration/scripts/orch.py check`.
- Run `python3 tools/repo.py check` and `python3 tools/repo.py check --self-test`.
- Run `python3 tools/repo.py behaviour` and `python3 -m unittest discover -s tests`.
- For change fragments, run `python3 tools/repo.py check --base origin/main` and follow its final line.
- Gate changes: keep the happy path within its command budget with a `python3 tools/repo.py behaviour` scenario.
