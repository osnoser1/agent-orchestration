# Codex CLI scheduling

Render a user timer with `scripts/orch.py schedule-codex`. Read `runs:` for the command the service will execute and follow the final `action:` line. Rendering is a dry run. Install by running the printed `timer:` command only when authorized.

## Resume after quota renewal

Confirm the session is stopped, run `exhaust` or `select`, and follow its action. Use the wakeup time supplied by the quota decision and the original working directory. In the launch spec, list offers for the account that owns the session. Use the block-form providers list from `assets.example.yaml` so the quota probe can update it.

```sh
scripts/orch.py schedule-codex resume worker-quota --at '<reset-with-offset>' --spec task.launch.yaml --session '<uuid>'
```

Before printing the timer command, the scheduler validates the launch spec and any plan it names using the same checks as `launch`. Follow the `action:` line to fix validation errors. For a managed plan outside the default plans directory, pass its existing board root with `--plans-dir DIR`. The scheduler resolves relative `--plans-dir` paths from the directory where you render the timer.

Follow the scheduled launch output for the resolved model, effort and service tier. Read `runs:` when rendering the timer to verify its command. If the rollout is unreadable, verify the stopped session before continuing manually. Pass the original `--codex-profile` for a profiled session. Cancel the timer with `systemctl --user stop worker-quota.timer` after a manual resume.

## Refresh board and supervise workers

```sh
scripts/orch.py schedule-codex board orchestration-board --calendar hourly --publish board.json
scripts/orch.py schedule-codex tick orchestration-stalls --calendar hourly --mine "$owner_id"
scripts/orch.py schedule-codex tick orchestration-supervision --mine "$owner_id"
```

Set `owner_id` to the owning conversation. The third example uses the configured tick interval after each run. Use a shared normalized snapshot for mixed harness plans. Follow board or tick actions via the journal or the owner-scoped board. Deliver each alert to its recipient separately.

## Timer lifecycle

Install a one-shot timer before its `--at` timestamp. A timer installed after that time never fires. If quota is still exhausted at wakeup, the one-shot timer does not rearm. Read the unit journal and follow the supervision tick or render a new timer.

Use a user systemd manager with `systemd-run` 254+ and run the printed timer command from an authenticated shell with a stable PATH. Read its output with `journalctl --user -u <unit>.service`. The transient timer lasts as long as the user manager. For recurring work that must survive a restart, configure persistent user units or use the printed `runs:` command in cron with an explicit working directory, PATH, and log destination. Cron treats `%` specially, so put the command in a script before referencing it from crontab. Where `at` is installed, it can run that script once. Confirm its timezone and daemon before relying on it.
