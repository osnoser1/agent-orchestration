"""Resolve prospective slice routes without changing runtime dispatch."""


def resolve_slices(overrides, node_slices, native_available, slices):
    """Return (decisions, warnings); slices is the complete known slice list."""
    known = set(slices)
    warnings = []
    valid = {}
    if overrides is None:
        overrides = {}
    if not isinstance(overrides, dict):
        warnings.append("remove preferences.runtime.slice_overrides (expected a map)")
    else:
        for key, value in sorted(overrides.items(), key=lambda item: str(item[0])):
            if key not in known or value not in ("native", "node"):
                warnings.append(f"remove preferences.runtime.slice_overrides[{key!r}] (invalid entry)")
            else:
                valid[key] = value
    excluded = set(node_slices or [])
    decisions = {}
    for name in slices:
        if not native_available:
            runtime, reason = "node", "native target unavailable"
        elif name in excluded:
            runtime, reason = "node", "release node_slices exclusion"
        elif name in valid:
            runtime, reason = valid[name], "explicit override"
        else:
            runtime, reason = "native", "default native preference"
        decisions[name] = {"runtime": runtime, "reason": reason}
    return decisions, warnings


if __name__ == "__main__":
    import json
    import sys
    import orch_assets

    request = json.load(sys.stdin)
    routes, notes = resolve_slices(orch_assets._preference(request.get("assets", {}), "runtime.slice_overrides", {}),
                                   request.get("node_slices", []),
                                   request["native_available"], request["slices"])
    json.dump({"decisions": routes, "warnings": notes}, sys.stdout, sort_keys=True)
    print()
