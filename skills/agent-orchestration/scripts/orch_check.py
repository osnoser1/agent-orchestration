"""Catalog and assets check command and installed skill age."""

import json, os
from datetime import timedelta, timezone


STALE_INSTALL_DAYS = 7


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
    import subprocess

    scripts = Path(__file__).resolve().parent
    root = scripts.parent.parent.parent
    if scripts != root / "skills/agent-orchestration/scripts":
        return False
    engine = root / "engine"
    if not (engine / "src/cli.ts").is_file():
        return False
    try:
        version = subprocess.run([engine / "node_modules/.bin/node", "--version"], capture_output=True,
                                 timeout=5, check=True, env={}).stdout
        return int(version.removeprefix(b"v").split(b".", 1)[0]) >= 26
    except (OSError, ValueError, subprocess.SubprocessError):
        return False


def _check_runtime(core, assets):
    errors = []
    engines = ("python", "hybrid", "ts")
    engine = core._preference(assets, "runtime.engine", "python")
    native = core._preference(assets, "runtime.native", True)
    if engine not in engines:
        errors.append("set preferences.runtime.engine to python, hybrid or ts")
    if not isinstance(native, bool):
        errors.append("set preferences.runtime.native to true or false")
    requested = os.environ.get("AO_ENGINE", engine)
    if "AO_ENGINE" in os.environ and requested not in engines:
        errors.append("unset AO_ENGINE or use python, hybrid or ts")
    if os.environ.get("AO_NATIVE", "1") not in ("0", "1"):
        errors.append("unset AO_NATIVE or use 0 or 1")
    if errors:
        core._action("; ".join(errors) + " and rerun orch.py check")
        return 1
    if requested == "python":
        return 0
    if not source_available():
        core._action("Node 26+ or TypeScript source unavailable, using Python. "
                     "Set AO_ENGINE=python or run scripts/worktree-setup.sh in a development checkout")
    elif requested == "ts":
        core._action("Node source hooks can exceed the latency budget. Set AO_ENGINE=python for hooks")
    return 0


def check(core, a):
    core._begin(a)
    now = core.get_now(core._opt_str(a, "now"))
    errs, unlisted_approvals, unknown_windows = [], set(), set()
    ap = core._opt_str(a, "assets") or core.def_assets()
    c = core.load_catalog_with_local(core._opt_str(a, "catalog") or core.DEF_CATALOG, ap)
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
    if _check_runtime(core, loaded_assets):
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
    if core._policy_module.report_retro_cap_config(core, a, root, policy, warn_exemption=True):
        return 1
    items = []
    avail_str = core._opt_str(a, "available")
    if avail_str:
        items += core.check_available_notes(c, ap, loaded_assets, avail_str)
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
    if fast_defaults:
        core._print_tier_actions(fast_defaults)
    else:
        print("ok: catalog and assets valid" + (" (no assets file: defaults apply)" if no_assets else ""))
    return 0
