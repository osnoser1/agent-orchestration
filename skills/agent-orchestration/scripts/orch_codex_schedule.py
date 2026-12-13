"""Codex resume and supervision timer commands."""

import os, re, subprocess, sys
import shlex
from datetime import timezone


def _validate_scheduled_codex_assets(core, path):
    if os.path.isfile(path):
        assets = core._assets_at(path)
        with open(path, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
        if core._providers_span(lines)[0] is None and assets.get("providers"):
            raise ValueError("use the block-form providers list from assets.example.yaml for a writable quota probe")


def _run_scheduled_codex_resume(core, thread_id, payload):
    env = os.environ.copy()
    if home := payload.get("codexHome"):
        env["CODEX_HOME"] = home
    sessions = os.path.join(home or "~/.codex", "sessions")
    try:
        rows, _, _ = core._adapt_listings("codex", [sessions], len(thread_id), {thread_id})
        row = rows.get(thread_id, {})
        if (row.get("status"), row.get("last_run_outcome")) != ("idle", "quota"):
            core._action("check the session's current status before manually continuing it")
            return 0
        argv = payload["argv"]
        print("run: " + shlex.join(argv[:-1]) + " '<continuation>'", flush=True)
        try:
            sys.stdout.fileno()
            sys.stderr.fileno()
            capture = {}
        except (AttributeError, OSError):
            # Embedded dispatch captures Python streams without changing the host's file descriptors.
            capture = {"capture_output": True, "text": True, "errors": "replace"}
        result = subprocess.run(argv, cwd=payload["cwd"], env=env, stdin=subprocess.DEVNULL, **capture)
        if capture:
            sys.stdout.write(result.stdout)
            sys.stderr.write(result.stderr)
    except (OSError, ValueError):
        core._action("check Codex availability and the session's local rollout before manually continuing it")
        return 1
    if result.returncode:
        core._action("read the Codex result and run exhaust or failure for the reported error")
        return result.returncode
    core._action("verify model, effort and service tier in the resumed session's rollout")
    return 0


def _codex_timer_argv(command, *, unit, workdir, at=None, calendar=None, interval_minutes=None,
                     codex_home=None):
    """Return the systemd-run argument vector. Creating the timer is a separate step."""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", unit) or unit.endswith((".service", ".timer")):
        raise ValueError("pass a timer unit name without the .service or .timer suffix")
    if sum(trigger is not None for trigger in (at, calendar, interval_minutes)) != 1:
        raise ValueError("pass exactly one of an absolute time, a calendar, or a tick interval")
    if at is not None:
        if at.utcoffset() is None:
            raise ValueError("pass a time with a UTC offset")
        instant = at.astimezone(timezone.utc)
        stamp = instant.isoformat(sep=" ").removesuffix("+00:00")
        trigger_args = [f"--on-calendar={stamp} UTC", "--timer-property=RemainAfterElapse=no"]
    elif calendar is not None:
        if not calendar.strip():
            raise ValueError("pass a systemd calendar expression, such as hourly")
        trigger_args = [f"--on-calendar={calendar}"]
    else:
        if type(interval_minutes) is not int or interval_minutes <= 0:
            raise ValueError("pass a positive tick interval in minutes")
        interval = f"{interval_minutes}m"
        trigger_args = [f"--on-active={interval}", f"--on-unit-inactive={interval}"]

    # Transient ExecStart takes literal argv via D-Bus. Disable its separate dollar expansion.
    args = [
        "systemd-run", "--user", "--expand-environment=no", "--service-type=exec",
        f"--unit={unit}", f"--working-directory={os.path.abspath(os.path.expanduser(workdir))}",
        *trigger_args,
    ]
    if codex_home is not None:
        args.append(f"--setenv=CODEX_HOME={os.path.abspath(os.path.expanduser(codex_home))}")
    if "PATH" in os.environ:
        args.append("--setenv=PATH")
    return [*args, "--", *command]


def schedule_codex_cmd(core, a):
    core._begin(a)
    try:
        schedule = _codex_schedule(core, a)
        if schedule is None:
            return 1
        command, workdir, trigger, codex_home = schedule
        timer = _codex_timer_argv(command, unit=a.unit, workdir=workdir, codex_home=codex_home, **trigger)
    except core._harness_config().DuplicateProviderId:
        raise
    except (ValueError, OSError) as exc:
        message = str(exc) if type(exc) is ValueError else "provide a readable launch payload and working directory"
        print("error: 1 problem(s); action: " + message)
        return 1
    lines = core._conversation_command("runs: ", shlex.join(command)) + core._conversation_command("timer: ", shlex.join(timer))
    if not core._FULL and any(len(line) > core.PLAN_LINE_MAX for line in lines):
        core._action("rerun with --full to render a timer command with long arguments")
        return 0
    for line in lines:
        print(line)
    if a.job == "resume":
        print("note: cancel the timer if the same session resumes before it fires")
    core._action("review the timer command and run it only when installation is authorized")
    return 0


def _resume_plans_dir(path):
    if path is None:
        return None
    path = os.path.expanduser(path)
    if not os.path.isdir(path):
        raise ValueError("pass an existing directory in --plans-dir")
    absolute = os.path.abspath(path)
    if os.pardir in path.split(os.sep):
        resolved = os.path.realpath(path)
        if resolved != os.path.realpath(absolute):
            return resolved
    return absolute


def _check_resume_spec(core, a, spec_path, assets, catalog_path, workdir):
    launch = core._dispatch_launch_module
    try:
        catalog = core.load_catalog_with_local(catalog_path, assets)
    except (OSError, UnicodeError) as exc:
        unreadable = getattr(exc, "filename", None) or catalog_path
        raise ValueError(f"pass a readable catalog in --catalog ({core._show_entry(unreadable)} is unreadable)") from exc
    errs, parsed = launch._validate_launch_spec(core, spec_path, None, catalog)
    if errs:
        launch._report_launch_spec_errors(core, errs, spec_path, "schedule-codex")
        return False
    if parsed["plan"]:
        plan_path = launch._launch_plan_path(spec_path, parsed["plan"])
        if not core._check_managed_plan(a, plan_path, assets, parsed["multi_item"],
                                        error_summary="managed plan failed validation for the scheduled resume"):
            return False
    repo_dir = launch._launch_repo_dir(spec_path, parsed["repo"])
    launch._codex_workdir(parsed["workspace"], repo_dir or workdir)
    return True


def _codex_schedule(core, a):
    codex_home = os.environ.get("CODEX_HOME")
    ap = os.path.abspath(os.path.expanduser(a.assets or core.def_assets()))
    workdir = os.path.abspath(os.path.expanduser(a.repo or os.getcwd()))
    if not os.path.isdir(workdir):
        raise ValueError("pass an existing working directory in --repo")
    if a.job == "resume":
        if not a.spec or not a.at or not core._codex_session_id(a.session or "") or any((a.calendar, a.sessions, a.mine, a.publish)):
            raise ValueError("pass --at, --spec, and the original UUID in --session for a one-shot resume")
        at = core._ts({"ts": a.at}, require_offset=True)
        if at is None or at <= core.get_now(a.now):
            raise ValueError("pass a future --at timestamp with a UTC offset")
        spec = os.path.abspath(os.path.expanduser(a.spec))
        if not os.path.isfile(spec):
            raise ValueError("pass a readable launch spec in --spec")
        _validate_scheduled_codex_assets(core, ap)
        plans_dir = _resume_plans_dir(a.plans_dir)
        catalog = os.path.abspath(os.path.expanduser(a.catalog)) if a.catalog else None
        if not _check_resume_spec(core, a, spec, ap, catalog or core.DEF_CATALOG, workdir):
            return None
        prompt = a.prompt if a.prompt is not None else shlex.split(core._CONTINUE_WORK)[0]
        if not prompt.strip() or any(ord(char) < 32 for char in prompt):
            raise ValueError("pass a non-empty single-line --prompt for the scheduled continuation")
        command = [sys.executable, os.path.join(core.HERE, "orch.py"), "launch", spec, "--harness", "codex",
                   "--resume", a.session, "--assets", ap, "--run-resume=" + prompt]
        if a.codex_profile is not None:
            command.extend(("--codex-profile", a.codex_profile))
        if catalog:
            command.extend(("--catalog", catalog))
        if plans_dir is not None:
            command.extend(("--plans-dir", plans_dir))
        return command, workdir, {"at": at}, codex_home

    if a.catalog:
        raise ValueError("use --catalog with resume only")
    if (a.at or a.spec or a.session or a.codex_profile or a.prompt is not None
            or (a.job == "board" and a.sessions) or (a.job == "tick" and a.publish)):
        raise ValueError("use --at, --spec, and --session for resume, --sessions for tick, or --publish for board")
    if a.job == "board" and not a.calendar:
        raise ValueError("pass an explicit --calendar expression for board refresh, such as hourly")
    command = [sys.executable, os.path.join(core.HERE, "orch.py"), a.job, "--assets", ap, "--repo", workdir]
    if a.job == "board":
        command.append("--reconcile")
    else:
        core._assets_at(ap)
        sessions = a.sessions or os.path.join(codex_home or "~/.codex", "sessions")
        command.extend(("--from", "codex", os.path.abspath(os.path.expanduser(sessions))))
    if a.mine:
        command.extend(("--mine", a.mine))
    for option, path in (("--plans-dir", a.plans_dir), ("--publish", a.publish)):
        if path:
            command.extend((option, os.path.abspath(os.path.expanduser(path))))
    trigger = {"calendar": a.calendar} if a.calendar is not None else {
        "interval_minutes": core._tick_options(core._assets_at(ap), core._project_options(workdir))["interval"],
    }
    return command, workdir, trigger, codex_home
