- Implement: follow [AGENTS.md](../AGENTS.md) for maintainer checks, tests, and change fragments.
- Review: Check Generality, Configurability (keys/defaults), Determinism (scripts) against diff. Cross-family for ordinary changes. Mechanical releases use `python3 tools/repo.py check-pr` as the review. [Output tests](../tests/test_output_contract.py), [doc loop](skills/agent-doc-review-loop/SKILL.md).
- PR: use the [PR template](../.github/pull_request_template.md), including Verification and Not verified. Squash merge.
- Land: after checks pass, run the [landing adapter](../skills/agent-orchestration/references/repo-policy.md#landing-adapter) with `--adapter github` and follow its `action:` line.
- High risk: .github/workflows/**; tools/pinned-rules.json; class:release publishing; class:changes to quota or selection rules

- When probing `orch.py` during implementation or review, set `AGENT_ORCHESTRATION_ASSETS` to an assets file path inside a temporary directory.
