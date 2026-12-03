# Harness conformance fixtures

Run `python3 tools/repo.py conformance` for offline replay. To check coverage for a particular installation, pass `--harness codex` or `--harness t3` and `--harness-version VERSION` with the exact installed version. Follow the final line. A version mismatch reports `unverified` and exits zero without replaying a different version.

The manifests contain reduced, sanitized samples for Codex CLI and T3 Code. IDs, models, instance names, and timestamps are placeholders. `schema` versions the fixture layout and `version` identifies the harness runtime whose response shape the fixture represents. Keep the dispatch, effective-selection, cancellation, terminal-state, and listing records coherent after sanitizing them. A cancellation acknowledgement by itself is insufficient evidence of a stop.

- **Codex CLI**. Use App Server `model/list` for discovery. Capture the `thread.started` event from a disposable `codex exec --json` run, its rollout `turn_context`, and its terminal event after an interrupt. Preserve related session and turn IDs across records. For the listing sample, keep the rollout records needed to reconstruct current state.
- **T3 Code**. Use `orchestrator_capabilities` for discovery. Capture the `delegate_task` result, effective fields (including `executedModel` when exposed), `task_cancel` and its terminal `task_status`, and `t3_thread_list` pages. Preserve task and child IDs across records and include each request cursor in its page file.

Live capture is manual and opt-in. Use a disposable workspace and an approved provider. Check the harness version first, then capture the five surfaces above. Remove user data, credentials, internal names, prompt text, and paths before staging the fixture. Run `python3 tools/repo.py check` with the private-terms file available, then replay the fixture with the version you captured. CI runs the offline unittest suite and makes no harness or provider calls for conformance.
