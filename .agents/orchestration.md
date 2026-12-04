Repository policy for the agent-orchestration skill; it overrides the skill's defaults here.
- Implement: follow [AGENTS.md](../AGENTS.md) for maintainer checks, tests, and change fragments.
- Review: Check Generality, Configurability (keys/defaults), Determinism (scripts) against diff. Cross-family for ordinary changes. Mechanical releases use `python3 tools/repo.py check-pr` as the review. [Output tests](../tests/test_output_contract.py), [doc loop](skills/agent-doc-review-loop/SKILL.md).
- release.mode: commit
- PR: use the [PR template](../.github/pull_request_template.md), including Verification and Not verified. Squash merge.
- Land: squash merge once checks are green
- High risk: .github/workflows/**; tools/pinned-rules.json; class:release publishing; class:changes to quota or selection rules
- Known failures: /Failed to check for deleted skills/ => rerun
