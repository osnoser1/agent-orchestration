# Codex CLI scheduling

Render a user timer with `scripts/orch.py schedule-codex`. Read `runs:` for the command the service will execute and follow the final `action:` line. Rendering is a dry run. Install by running the printed `timer:` command only when authorized.

## Resume after quota renewal

Confirm the session is stopped, run `exhaust` or `select`, and follow its action. Use the wakeup time it supplies. In the launch spec, list offers for the account that owns the session. Use the block-form providers list from `assets.example.yaml` so the quota probe can update it.

```sh
scripts/orch.py schedule-codex resume worker-quota --at '<reset-with-offset>' --spec task.launch.yaml --session '<uuid>' --repo '<original-working-directory>' --ref '<item>'
```

Render from the original [Codex account](orchestrator.md#codex-account-binding) with the session's `CODEX_HOME` and its original `--codex-profile` when profiled. Check `runs:` and follow `action:`. The wakeup evaluates offers from that account's pool. Rerender existing resume timers after upgrading or changing the native account configuration.

*Done when* an authorized timer has the original session and working directory, or the owner has the wakeup time for a manual resume.

## Reconcile a Codex dispatch

For a pending rollout or mismatch, run the printed `log:` command and follow its `action:`. A completed turn without a native turn ID records its effective settings as unknown.

For a mismatch, confirm the correction is still authorized. Apply it to the original session and rerun the printed `log:` command when fresh settings appear in the rollout. Use a fresh intent after verification. The original observation stays in history. If approval or evidence is missing, report the pending correction to the owner.

For a confirmed no-start or exit before a turn, use a fresh intent. For an unconfirmed start or orphaned output, inspect the original process result and the request's JSONL under `CODEX_HOME/.orch-dispatch-output/` before any resend. Restore missing ledger records and the matching `CODEX_HOME/.orch-dispatch.json` checkpoint before retrying. If the original process exit remains unconfirmed, report the held session. Cancel a quota timer with `systemctl --user stop worker-quota.timer` after manual recovery.

*Done when* the recorded action permits continuation or the owner has the unverified fields and pending action.

## Refresh board and supervise workers

```sh
scripts/orch.py schedule-codex board orchestration-board --calendar hourly --publish board.json
scripts/orch.py schedule-codex tick orchestration-stalls --calendar hourly --mine "$owner_id"
scripts/orch.py schedule-codex tick orchestration-supervision --mine "$owner_id"
```

Set `owner_id` to the owning conversation. The third example uses the configured tick interval after each run. Use a shared normalized snapshot for mixed harness plans. Follow board or tick actions via the journal or the owner-scoped board. Deliver each alert to its recipient separately.

## Timer lifecycle

Install a one-shot timer before its `--at` timestamp. A timer installed after that time never fires. If quota is still exhausted at wakeup, the one-shot timer does not rearm. Read the unit journal and follow its action. If upgrading, inspect the installed command with `systemctl --user cat <unit>.service` and rerender the resume timer.

Use a user systemd manager with `systemd-run` 254+ and run the printed timer command from an authenticated shell with a stable PATH. Read its output with `journalctl --user -u <unit>.service`. The transient timer lasts as long as the user manager. For recurring work that must survive a restart, configure persistent user units or use the printed `runs:` command in cron with an explicit working directory, PATH, and log destination. Cron treats `%` specially, so put the command in a script before referencing it from crontab. Where `at` is installed, it can run that script once. Confirm its timezone and daemon before relying on it.
