"""Route child approval questions using the existing plan ownership fields."""

import os


def coordinator(core, args):
    assets = core._opt_str(args, "assets") or core.def_assets()
    explicit = core._opt_str(args, "plan")
    thread = core._harness_thread_id(200)
    if explicit:
        try:
            paths = [core._item_path(args, explicit, assets)]
        except (OSError, ValueError):
            return None
    else:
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
        owner = core._owning_thread(plan, {}, 200)
        if not owner or (thread and owner != thread):
            continue
        target = core._sibling_module("orch_child_health")._header(core, plan, "reports to")
        valid = target and core._thread_id(target, 200) and not (target.startswith("<") and target.endswith(">"))
        matches.append(target if valid and "\ufffd" not in target and target not in (thread, owner) else None)
    return matches[0] if len(matches) == 1 else None



def approval(target, question, default):
    return (f"ask coordinator {target}: {question}; default: {default}; "
            "record in plan; keep working; hold irreversible or outward-facing actions")


def selection(core, args, result):
    kind = result.get("approval_kind")
    target = coordinator(core, args) if kind else None
    if not target:
        return result
    questions = {
        "no-tier": ("resolve the tier mismatch", "move to the next item"),
        "spend": ("approve emergency or pay-per-use spend",
                  "use the highest tier active grants allow, or move to the next item if none"),
        "preferred": ("resolve the preferred model fallback", "move to the next item"),
        "manual-reset": (f"apply the manual reset for {result.get('approval_provider')}", "move to the next item"),
    }
    if kind in questions:
        question, default = questions[kind]
        result["action"] = approval(target, question, default)
        if (index := result.get("approval_detail_index")) is not None:
            result["lines"][index] = f"ASK: resolve the preferred model fallback; ask coordinator {target}"
    return result
