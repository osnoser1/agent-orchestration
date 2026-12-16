- Implement: follow [AGENTS.md](../AGENTS.md) for maintainer checks, tests, and change fragments.
  For implementation probes of `orch.py`, set `AGENT_ORCHESTRATION_ASSETS` to an assets file path inside a temporary directory.
- Review: Check Generality, Configurability (keys/defaults), Determinism (scripts) against diff. Cross-family for ordinary changes. Mechanical releases use `python3 tools/repo.py check-pr` as the review. [Output tests](../tests/test_output_contract.py), [doc loop](skills/agent-doc-review-loop/SKILL.md).
  For review probes of `orch.py`, set `AGENT_ORCHESTRATION_ASSETS` to an assets file path inside a temporary directory.
- PR: use the [PR template](../.github/pull_request_template.md), including Verification and Not verified. Squash merge.
- Land: after checks pass, run the [landing adapter](../skills/agent-orchestration/references/repo-policy.md#landing-adapter) with `--adapter github` and follow its `action:` line.
- Retro lanes: {"default": "reviewed-pr", ".github/workflows/**": "owner-decision", "tools/pinned-rules.json": "owner-decision", "tools/repo.py": "owner-decision", "skills/agent-orchestration/catalog.yaml": "owner-decision", "skills/agent-orchestration/scripts/orch_dispatch_*.py": "owner-decision", ".agents/orchestration.md": "owner-decision",
  "tools/repo_checks.py": "owner-decision",
  "tools/repo_common.py": "owner-decision",
  "tools/repo_golden.py": "owner-decision",
  "tools/repo_markdown.py": "owner-decision",
  "tools/repo_pr.py": "owner-decision",
  "tools/repo_release.py": "owner-decision",
  "tools/repo_self_test.py": "owner-decision",
  "tools/repo_versions.py": "owner-decision",
  "skills/agent-orchestration/scripts/orch_core.py": "owner-decision",
  "skills/agent-orchestration/scripts/orch_failure.py": "owner-decision",
  "skills/agent-orchestration/scripts/orch_landing_check.py": "owner-decision",
  "skills/agent-orchestration/scripts/orch_landing_preflight.py": "owner-decision",
  "skills/agent-orchestration/scripts/orch_exhaust.py": "owner-decision",
  "skills/agent-orchestration/scripts/orch_approvals.py": "owner-decision",
  "skills/agent-orchestration/scripts/orch_quota_probes.py": "owner-decision",
  "skills/agent-orchestration/scripts/orch_probe.py": "owner-decision",
  "skills/agent-orchestration/scripts/orch_reset.py": "owner-decision",
  "skills/agent-orchestration/scripts/orch_escalation.py": "owner-decision",
  "skills/agent-orchestration/scripts/orch_gate_defer.py": "owner-decision",
  "skills/agent-orchestration/scripts/orch_tick.py": "owner-decision",
  "skills/agent-orchestration/scripts/orch_retro.py": "owner-decision",
  "skills/agent-orchestration/scripts/orch_policy*.py": "owner-decision",
  "skills/agent-orchestration/references/harnesses.md": "owner-decision",
  "skills/agent-orchestration/references/selection.md": "owner-decision",
  "skills/agent-orchestration/references/fallbacks.md": "owner-decision",
  "skills/agent-orchestration/references/quota-errors.md": "owner-decision"}
- Priority: {"default_reach": "skill"}
- Retro: {"max_groups_per_day": 8}
- Retro land: `orch.py land-check --ref ITEM --risk LEVEL --target ITEM --adapter github --write-receipt FILE`
- Review-options: {"changelog_fragment_dir": "changes", "followup_target": "#861"}
- High risk: .github/workflows/**; tools/pinned-rules.json; class:release publishing; class:changes to quota or selection rules
