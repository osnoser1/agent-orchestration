Repository policy for the agent-orchestration skill; it overrides the skill's defaults here.
- Implement: follow [AGENTS.md](../AGENTS.md) (deterministic logic in scripts with tests, output contract, and version bump via `python3 tools/repo.py bump`)
- Review: Check Generality, Configurability, and Determinism against the diff. Require documented keys for tunable values and tooling for mechanical rules. Use cross-family review, [output contract tests](../tests/test_output_contract.py), and [agent-doc-review-loop](skills/agent-doc-review-loop/SKILL.md) for agent-facing docs.
- PR: use the [PR template](../.github/pull_request_template.md), including Verification and Not verified. Squash merge.
- Land: squash merge once checks are green
- High risk: .github/workflows/**; tools/pinned-rules.json; class:release publishing; class:changes to quota or selection rules
- Known failures: /Failed to check for deleted skills/ => rerun
