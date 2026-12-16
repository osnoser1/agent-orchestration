"""Catalog and assets check command and installed skill age."""

import json, os
from datetime import timedelta, timezone


STALE_INSTALL_DAYS = 7
ENGINE_CLI_SOURCES = (
    "cli.ts",
    "contracts.ts",
    "dispatcher.ts",
    "encode-page.ts",
    "encoding.ts",
    "exit-status.ts",
    "main.ts",
    "parity/regex.ts",
    "review-projection.ts",
    "reviews.ts",
)


def check_install_staleness(core, now, lockfile_override=None):
    notes = []
    if lockfile_override is not None:
        candidates_locks = [(lockfile_override, "global", "-g")]
    else:
        candidates_locks = [
            (os.path.expanduser("~/.agents/.skill-lock.json"), "global", "-g"),
            (os.path.join(os.getcwd(), "skills-lock.json"), "project", "-p"),
        ]

    for path, scope_name, flag in candidates_locks:
        if not os.path.isfile(path):
            continue
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
        except Exception:
            continue
        skill = ((data.get("skills") or {}) if isinstance(data, dict) else {}).get("agent-orchestration")
        if not isinstance(skill, dict):
            continue
        ts = core.parse_time(skill.get("updatedAt") or skill.get("installedAt"), now)
        if ts is None:
            try:
                ts = core.datetime.fromtimestamp(os.path.getmtime(path), timezone.utc)
            except OSError:
                continue
        if (now - ts) > timedelta(days=STALE_INSTALL_DAYS):
            text = (
                f"[note] installed agent-orchestration ({scope_name}) last updated {ts.date().isoformat()} "
                f"(>{STALE_INSTALL_DAYS}d ago); run: npx skills check {flag} && npx skills update agent-orchestration {flag}"
            )
            notes.append((text, "", text))
    return notes


def _check_note_lines(core, items):
    """Lines for check's `(reason, item, text)` notes: grouped by reason (compact) or the original text (--full)."""
    if core._FULL:
        return [text for _, _, text in items]
    groups = {}
    for reason, item, text in items:
        groups.setdefault(reason, []).append(item)
    lines = []
    for reason, members in groups.items():
        if members == [""]:  # a note that carries its own advice: keep its text
            lines.append(next(t for r, _, t in items if r == reason))
        else:
            lines.append(f"note: {reason}: " + ", ".join(core._capped(members)))
    return core._capped(lines)


def source_available():
    """Only a prepared development checkout provides the source and pinned runtime."""
    from pathlib import Path

    engine = Path(__file__).resolve().parent.parent.parent.parent / "engine"
    modules = engine / "node_modules"
    node = modules / ".bin/node"
    package = modules / "node"
    if not node.is_file() or not os.access(node, os.X_OK):
        return False
    if not all((engine / "src" / name).is_file() for name in ENGINE_CLI_SOURCES):
        return False
    try:
        if not node.samefile(package / "bin/node"):
            return False
        metadata = json.loads((package / "package.json").read_text(encoding="utf-8"))
        version = metadata["version"]
        pin = (engine.parent / ".nvmrc").read_text(encoding="utf-8").strip()
        parts = version.split(".") if isinstance(version, str) else []
        return (metadata["name"] == "node" and version == pin and len(parts) == 3
                and all(part.isdecimal() for part in parts) and int(parts[0]) >= 26)
    except (OSError, ValueError, KeyError, TypeError):
        return False


def runtime_settings(core, assets):
    errors = []
    engines = ("python", "hybrid", "ts")
    absent = object()
    engine = core._preference(assets, "runtime.engine", absent)
    native = core._preference(assets, "runtime.native", absent)
    if engine is not absent and engine not in engines:
        errors.append("set preferences.runtime.engine to python, hybrid or ts")
    if native is not absent and not isinstance(native, bool):
        errors.append("set preferences.runtime.native to true or false")
    override = os.environ.get("AO_ENGINE")
    if override and override not in engines:
        errors.append("unset AO_ENGINE or use python, hybrid or ts")
    native_override = os.environ.get("AO_NATIVE")
    if native_override not in (None, "", "0", "1"):
        errors.append("unset AO_NATIVE or use 0 or 1")
    if errors:
        return "python", False, "; ".join(errors) + " and rerun orch.py check", None, None
    pin = None if engine is absent else engine
    requested = "python" if "python" in (pin, override) else override or pin or "python"
    enabled = native is not False and native_override != "0"
    return requested, enabled, None, pin, native if native is not absent else None


def _check_runtime(core, assets):
    requested, _, error, pin, native = runtime_settings(core, assets)
    if error:
        return 1, error, None
    errors = []
    mode = core._preference(assets, "daemon.mode", "off")
    idle = core._preference(assets, "daemon.idle_exit_seconds", 1800)
    port = core._preference(assets, "daemon.http_port")
    delay = core._preference(assets, "daemon.group_commit_ms", 2)
    if type(delay) is not int or not 0 <= delay <= 25:
        errors.append("set preferences.daemon.group_commit_ms to an integer from 0 to 25")
    if core._preference(assets, "daemon.durability", "off") not in ("off", "on"):
        errors.append("set preferences.daemon.durability to off or on")
    capacity = core._preference(assets, "daemon.event_capacity", 4096)
    if type(capacity) is not int or not 1 <= capacity <= 65536:
        errors.append("set preferences.daemon.event_capacity to an integer from 1 to 65536")
    if port is not None and (type(port) is not int or not 0 <= port <= 65535):
        errors.append("set preferences.daemon.http_port to null or an integer from 0 to 65535")
    if mode not in ("off", "auto", "on"):
        errors.append("set preferences.daemon.mode to off, auto or on")
    if type(idle) is not int or not 1 <= idle <= 2147483:
        errors.append("set preferences.daemon.idle_exit_seconds to an integer from 1 to 2147483")
    if errors:
        return 1, "; ".join(errors) + " and rerun orch.py check", None
    override, native_override = os.environ.get("AO_ENGINE"), os.environ.get("AO_NATIVE")
    conflicts = []
    if pin and override and pin != override:
        conflicts.append(f"AO_ENGINE={override} conflicts with preferences.runtime.engine={pin}, "
                         f"using {requested}. Run unset AO_ENGINE in the exporting harness")
    if native is not None and native_override and native != (native_override == "1"):
        conflicts.append(f"AO_NATIVE={native_override} conflicts with preferences.runtime.native={str(native).lower()}, "
                         "using native=false. Run unset AO_NATIVE in the exporting harness")
    if conflicts:
        return 0, ". ".join(conflicts), None
    if requested != "python" and not source_available():
        return 0, None, SOURCE_NOTE
    if requested == "ts":
        return 0, None, "note: Node source hooks can exceed the latency budget. Use AO_ENGINE=python only on the hook command"
    return 0, None, None


SOURCE_NOTE = ("note: Node 26 or TypeScript source unavailable, using Python. "
               "Run scripts/worktree-setup.sh in a development checkout to enable the requested engine")


def check(core, a):
    core._begin(a)
    now = core.get_now(core._opt_str(a, "now"))
    errs, unlisted_approvals, unknown_windows = [], set(), set()
    ap = core._opt_str(a, "assets") or core.def_assets()
    local_ids, coordinator_overrides = set(), set()
    c = core.load_catalog_with_local(core._opt_str(a, "catalog") or core.DEF_CATALOG, ap,
                                     local_ids=local_ids, coordinator_overrides=coordinator_overrides)
    core._assets_check._catalog_quirk_errors(core, c, errs)
    core._assets_check._catalog_model_errors(core, c, errs)
    loaded_assets, harness_notes = {}, []
    diagnostics = []
    no_assets = not os.path.exists(ap)
    if no_assets:
        core._detail(f"[note] no assets file at {ap}: defaults apply (all discovered providers ok, policy normal)")
    else:
        loaded_assets, harness_notes, unlisted_approvals, unknown_windows = core._assets_check._check_assets(core, ap, c, now, errs, diagnostics)
    if core._assets_check.report_retro_cap_preferences(
        core, a, ap, loaded_assets, diagnostics, check_errors=errs,
    ):
        return 1
    if errs:
        return core._assets_check._report_check_errors(core, ap, errs)
    invalid, runtime_action, runtime_note = _check_runtime(core, loaded_assets)
    if invalid:
        core._action(runtime_action)
        return 1
    mapping = {core._repo_key(old): core._repo_key(new)
               for old, new in core._map(core._preference(loaded_assets, "ledger.repo_aliases")).items()
               if core._ledger._valid_repo_alias(old, new)}
    for start in mapping:
        path, current = [], start
        while current in mapping and current not in path:
            path.append(current)
            current = mapping[current]
        if current in path:
            name = min(path[path.index(current):])
            print(f"warning: repo alias cycle; point {name} in preferences.ledger.repo_aliases to a name that is not itself aliased")
            break
    root = core._default_repo_dir()
    policy = core._load_repo_policy(root, check_fs=False)
    core._sibling_module("orch_review_policy").warn_inactive(core, core._asset_view(loaded_assets), policy["parsed"])
    if core._policy_module.report_retro_cap_config(core, a, root, policy, warn_exemption=True):
        return 1
    items = []
    avail_str = core._opt_str(a, "available")
    if avail_str:
        items += core.check_available_notes(c, ap, loaded_assets, avail_str)
    if local_ids:
        offers = [pair.strip() for pair in avail_str.split(",")] if avail_str else None
        offered = core._exposed_review_models(c, loaded_assets, offers)
        for mid in core._capped(sorted(coordinator_overrides)):
            print(f"warning: coordinator override ignored for {mid}; remove coordinator from its entry in catalog.local.yaml")
        core._sibling_module("orch_review_policy").warn_vouching(core, c["models"], local_ids, offered, available_given=bool(offers))
    items += check_install_staleness(core, now, lockfile_override=core._opt_str(a, "lockfile"))
    for line in _check_note_lines(core, items):
        print(line)
    for note in core._capped([*harness_notes, *core._assets_check.model_policy_notes(core, c, loaded_assets, ap)]):
        print("warning: " + note)
    if unlisted_approvals:
        print("warning: approvals reference providers absent from assets: " + ", ".join(core._capped(sorted(unlisted_approvals))))
    if unknown_windows:
        label = "warning: unknown approval reset windows"
        print(f"{label}: " + ", ".join(sorted(unknown_windows)) if core._FULL else core._cap_inline_list(label, sorted(unknown_windows)))
    fast_defaults = core._fast_default_actions(c, core._asset_view(loaded_assets), now)
    if policy.get("glob_errors"):
        for line in core._capped([f"error: {issue}" for issue in policy["glob_errors"]]):
            print(line)
        for action in core._capped(core._policy_module._glob_repair_actions(core, policy["fields"], policy["source_rel"])):
            core._action(action)
        repair = (f"repair policy globs in {policy['source_rel']}: list allowed characters instead of negated classes "
                  "and use normalized repo-relative paths, then rerun check")
        if fast_defaults:
            core._print_tier_actions(fast_defaults, then=repair)
        else:
            core._action(repair)
        return 1
    return _success(core, fast_defaults, no_assets, runtime_action, runtime_note)


def _success(core, fast_defaults, no_assets, runtime_action, runtime_note):
    if not fast_defaults:
        print("ok: catalog and assets valid" + (" (no assets file: defaults apply)" if no_assets else ""))
    if runtime_note:
        print(runtime_note)
    if fast_defaults:
        core._print_tier_actions(fast_defaults, then=runtime_action)
    elif runtime_action:
        core._action(runtime_action)
    return 0
