# AGENTS.md
- Keep the skill general across users, harnesses, providers, and subscriptions.
- Adding or changing a lifecycle/state enum or admission gate: read [State machines](docs/agents/state-machines.md).
- Editing or reviewing agent-facing text (`skills/*/SKILL.md`, `references/`, `catalog.yaml`, `.agents/skills/`, this file): run [agent-doc-review-loop](.agents/skills/agent-doc-review-loop/SKILL.md).
- Run `python3 skills/agent-orchestration/scripts/orch.py check`.
- Run `python3 tools/repo.py check` and `python3 tools/repo.py check --self-test`.
- Run `python3 tools/repo.py behaviour` and `python3 -m unittest discover -s tests`.
- For change fragments, run `python3 tools/repo.py check --base origin/main` and follow its final line.
- New `orch.py` checks and gates: each saves more agent calls or decisions than it adds, or guards an irreversible or high-risk action (report added calls under Friction). Only such guards hold; other checks warn. Every hold or warning names the exact next command or edit. Without a harness or forge adapter, advisories still warn and guards still hold, naming the manual route. Prefer automation and advisories over receipts the agent must produce.
- Gate changes: prove the happy path with a `python3 tools/repo.py behaviour` scenario and report growth, including newly required flags, under [Friction](.github/pull_request_template.md#friction).
