"""Route child approval questions using the existing plan ownership fields."""

import os


def coordinator(core, args):
    assets = core._opt_str(args, "assets") or core.def_assets()
    explicit = core._opt_str(args, "plan")
    if explicit:
        try:
            paths = [core._item_path(args, explicit, assets)]
        except (OSError, ValueError):
            return None
    else:
        thread = core._harness_thread_id(200)
        if not thread:
            return None
        directory = core._plans_dir(args, assets)
        try:
            paths = [path for _, path, _ in core._board_paths(directory, os.listdir(directory)) if path]
        except OSError:
            return None
    matches = []
    for path in paths:
        try:
            plan = core._read_plan(path)
        except (OSError, ValueError):
            continue
        if not plan.get("span") or plan.get("closed"):
            continue
        if not explicit and core._owning_thread(plan, {}, 200) != thread:
            continue
        target = core._sibling_module("orch_child_health")._header(core, plan, "reports to")
        matches.append(target if target and core._thread_id(target, 200) else None)
    return matches[0] if len(matches) == 1 else None


def route_approval(line, target):
    if not target or "ask the user" not in line.lower():
        return line
    lower = line.lower()
    if "provider switch" in lower or "switching the orchestrator's provider" in lower:
        default = "stay on the current provider"
    elif "emergency" in lower or "pay-per-use" in lower:
        default = "continue at the highest tier active grants allow"
    else:
        default = "move to the next item"
    line = line.replace("ask the user", f"ask your coordinator {target}").replace("Ask the user", f"Ask your coordinator {target}")
    return line + f"; meanwhile {default}, record the choice in your plan and keep working; hold only irreversible or outward-facing actions"


def route_lines(core, args, lines):
    target = coordinator(core, args)
    return [route_approval(line, target) for line in lines]
