# Codex CLI scheduling

Render a user timer with `scripts/orch.py schedule-codex`. Read `runs:` for the command the service will execute and follow the final `action:` line. Rendering is a dry run. Install by running the printed `timer:` command only when authorized.

## Resume after quota renewal

Confirm the session is stopped, run `exhaust` or `select`, and follow its action. Use the wakeup time supplied by the quota decision and the original working directory. In the launch spec, list offers for the account that owns the session. Use the block-form providers list from `assets.example.yaml` so the quota probe can update it.

```sh
scripts/orch.py schedule-codex resume worker-quota --at "$resume_at" --spec worker.launch.yaml --session "$session_id"
```

The timer runs the printed launch command. At wakeup, launch probes and selects again. It resumes only if the local rollout still shows a stopped quota turn. For a session without a readable rollout, verify the stop and continue manually. Codex receives `codex exec resume --json --model <model> -c 'model_reasoning_effort="<effort>"' -- <uuid> '<prompt>'` with the selected values. Launch adds `-c 'service_tier="fast"'` only for a selected fast tier. Pass the original `--codex-profile` when the session uses a profile. The default prompt is “Continue the assigned work and report the outcome.” Use `--prompt` to override it. Cancel the timer with `systemctl --user stop worker-quota.timer` after a manual resume.

## Refresh board and supervise workers

```sh
scripts/orch.py schedule-codex board orchestration-board --calendar hourly --publish board.json
scripts/orch.py schedule-codex tick orchestration-stalls --calendar hourly --mine "$owner_id"
scripts/orch.py schedule-codex tick orchestration-supervision --mine "$owner_id"
```

Board runs `orch.py board --reconcile`. Tick runs `orch.py tick --from codex <sessions>` against the configured Codex home, or the input directory passed with `--sessions`. Supply `--plans-dir`, `--assets`, and `--repo` for a different plan or policy workspace. For mixed harness plans, schedule collection into a shared normalized snapshot and run `tick --snapshot` on that snapshot. The third command uses `preferences.tick.interval_minutes` (default 30, override `Tick.interval_minutes`) after each service exit. Pass `--calendar` to set a wall-clock schedule. Follow tick actions via the journal or the owner-scoped board. Sending an alert into a conversation requires a separate delivery step.

## Timer lifecycle

Install a one-shot timer before its `--at` timestamp. A timer installed after that time never fires. If quota is still exhausted at wakeup, the one-shot timer does not rearm. Read the unit journal and follow the supervision tick or render a new timer.

Use a user systemd manager with `systemd-run` 254+ and run the printed timer command from an authenticated shell with a stable PATH. Read its output with `journalctl --user -u <unit>.service`. The transient timer lasts as long as the user manager. For recurring work that must survive a restart, configure persistent user units or use the printed `runs:` command in cron with an explicit working directory, PATH, and log destination. Cron treats `%` specially, so put the command in a script before referencing it from crontab. Where `at` is installed, it can run that script once. Confirm its timezone and daemon before relying on it.
