# Codex CLI scheduling

Render a user timer with `scripts/orch.py schedule-codex`. Read `runs:` for the command the service will execute and follow the final `action:` line. Rendering is a dry run. Install a timer by running the printed `timer:` command only when authorized. Install persistent user units, cron entries, and `at` jobs only when authorized.

## Resume after quota renewal

Confirm the session is stopped, run `exhaust` or `select`, and follow its action. Use the wakeup time supplied by the quota decision and the original working directory. In the launch spec, list offers for the account that owns the session. Use the block-form providers list from `assets.example.yaml` so the quota probe can update it.

```sh
scripts/orch.py schedule-codex resume worker-quota --at '<reset-with-offset>' --spec task.launch.yaml --session '<uuid>'
```

Before printing the timer command, the scheduler checks:

- Timer inputs: a valid unit name, the original session UUID, a future timestamp with UTC offset, a non-empty single-line continuation, and an existing `--repo` directory (default: the current directory). Use the one-shot resume options and reserve `--calendar`, `--sessions`, `--mine`, and `--publish` for board or tick timers.
- Launch inputs: a readable catalog, block form for any non-empty assets provider list, an existing `--plans-dir` when supplied, and `launch`'s checks for the spec, its brief and any referenced plan.
- Codex workspace: a `root` or `existing_worktree` strategy and an existing resolved directory. Relative spec `repo` paths start at the spec's directory. Relative `worktree_path` values start at the resolved repo or, when the spec omits `repo`, the timer's working directory.

Follow the `action:` line to fix validation errors. For a managed plan outside the default plans directory, pass its existing board root with `--plans-dir DIR`. The scheduler resolves relative `--plans-dir` paths from the directory where you render the timer.

Read `runs:` when rendering the timer to verify its command. When the timer fires, `launch` resolves offer and model compatibility in the timer environment. It also attempts the quota probe, resolves effort and service tier, checks the selected account configuration and confirms the session is still idle after a quota stop. If the rollout is unreadable, verify the stopped session before continuing manually. Pass the original `--codex-profile` for a profiled session. After a manual resume, [remove the timer](#remove).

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

## Remove

- Transient `systemd-run` timer: `systemctl --user stop <unit>.timer`.
- Persistent user timer: `systemctl --user disable --now <unit>.timer`, then remove its unit files.
- Cron entry: remove it with `crontab -e`.
- Pending `at` job: `atrm <job-id>`.

`schedule-codex` renders transient `systemd-run` timers; the other options are manual alternatives.
