"""Diagnose misplaced and invalid preference settings."""

from difflib import get_close_matches
import re


def _print_check_errors(core, errors):
    lines = ["error: " + error for error in errors]
    for line in core._capped(lines):
        print(line if core._FULL else core._shown(line, core.PLAN_LINE_MAX))


def _retro_setting_key(key):
    return isinstance(key, str) and (key in ("retro", "retros", "cap_exempt_severity") or key.startswith("retro."))


def _retro_asset_path(path):
    if path == ("harnesses",):
        return True
    if path[0] == "harnesses":
        path = path[2:]
        if not path:
            return True
    if path[0] == "preferences":
        return len(path) == 1 or any(_retro_setting_key(key) for key in path[1:])
    return path[0] == "preference" or _retro_setting_key(path[0])


def _misplaced_retro_setting(mapping, prefix, *, preferences=False):
    target = prefix if preferences else f"{prefix}preferences."
    for key in mapping:
        if not _retro_setting_key(key) or (key == "retro" and preferences):
            continue
        if key.startswith("retro."):
            return f"move the dotted key {prefix}{key!r} into nested mappings under {target}retro"
        setting = "retro" if key in ("retros", "retro") else f"retro.{key}"
        return f"move or rename {prefix}{key} to {target}{setting}"
    return None


def _ambiguous_retro_key(key):
    return isinstance(key, str) and (key == "<<" or any(
        _retro_setting_key(segment) for segment in key.split(".")
    ))


def _contains_retro_setting(value, *, include_ambiguous=False):
    matches_key = _ambiguous_retro_key if include_ambiguous else _retro_setting_key
    pending = [value]
    while pending:
        current = pending.pop()
        if isinstance(current, dict):
            if any(matches_key(key) for key in current):
                return True
            pending.extend(current.values())
        elif isinstance(current, list):
            pending.extend(current)
        elif include_ambiguous and isinstance(current, str) and current.startswith("*"):
            return True
    return False


def _diagnostic_subtree(assets, path):
    value = assets
    for key in path:
        if isinstance(value, dict):
            value = value.get(key)
        elif isinstance(value, list) and isinstance(key, int) and 0 <= key < len(value):
            value = value[key]
        else:
            return None
    return value


def _overlay_key_kind(name, key):
    if not isinstance(name, str):
        return None
    bare = name.removeprefix("harnesses.")
    if bare == key:
        return "prefixed" if name != bare else "exact"
    return "dotted" if bare.startswith(key + ".") else None


def _nested_overlay_contains_retro(value, key):
    pending = [value]
    while pending:
        current = pending.pop()
        if isinstance(current, dict):
            for name, child in current.items():
                kind = _overlay_key_kind(name, key)
                if kind and (kind != "exact" or _contains_retro_setting(child, include_ambiguous=True)):
                    return True
                pending.append(child)
        elif isinstance(current, list):
            pending.extend(current)
    return False


def _overlay_contains_key(value, key):
    if isinstance(value, dict):
        return any(_overlay_key_kind(name, key) for name in value) or any(
            _nested_overlay_contains_retro(child, key) for child in value.values())
    if isinstance(value, list):
        return any(_overlay_contains_key(child, key) for child in value)
    return False


def _discarded_overlay_key(assets, path):
    value = assets
    for key in path:
        if isinstance(value, list) and isinstance(key, int) and 0 <= key < len(value):
            value = value[key]
            continue
        if not isinstance(value, dict) or key not in value:
            return key
        value = value[key]
    return path[-1]


def _unrelated_split_key(split_line, ambiguous, path, current):
    return split_line and not ambiguous and not (len(path) > 2 and path[:2] == ("harnesses", current))


def _retro_asset_structure(core, assets, diagnostics, *, active_only):
    names = (core._CURRENT_HARNESS,) if active_only else core._map(assets.get("harnesses"))
    for issue, path in diagnostics:
        split_line = issue == "split key"
        raw_line = issue in ("discarded line", "split key")
        discarded = path[-1] if raw_line else _discarded_overlay_key(assets, path)
        if raw_line:
            issue = "invalid indentation"
        ambiguous = (issue == "invalid indentation" and path[0] == "harnesses"
                     and isinstance(discarded, str)
                     and any(name and (re.search(
                         r"(?:^|[\[{,]\s*|-\s+)(?:\?\s+)?(?:(?:&\S+|!\S*)\s+)*[\"']?(?:harnesses\.)?" + re.escape(name)
                         + r"(?:[\"']?\s*:|\.(?:preferences|retro|retros|cap_exempt_severity)\b)"
                         + r"|(?:^|[\[{,]\s*|-\s+)\?\s+(?:(?:&\S+|!\S*)\s+)*[\"']?(?:harnesses\.)?" + re.escape(name)
                         + r"[\"']?(?:\s*(?::|$))", discarded)
                         if raw_line else re.match(
                             r"^(?:-\s*|[\[{]\s*)*[\"']?(?:harnesses\.)?" + re.escape(name)
                             + r"(?:[\"']?$|\.(?:preferences|retro|retros|cap_exempt_severity)(?:\.|[\"']?$))", discarded))
                             for name in names if isinstance(name, str)))
        if (_unrelated_split_key(split_line, ambiguous, path, core._CURRENT_HARNESS) or
                (active_only and path[0] == "harnesses" and len(path) > 1 and path[1] != core._CURRENT_HARNESS
                and not (issue == "invalid indentation" and (
                    not isinstance(_diagnostic_subtree(assets, path[:2]), dict) or path[1] == "preferences"
                    or ambiguous
                    or _retro_setting_key(path[1]) or core._CURRENT_HARNESS in path[2:])))):
            continue
        if (ambiguous or (path[0] == "harnesses" and len(path) > 1 and path[1] == core._CURRENT_HARNESS)
                or _retro_asset_path(path) or (issue == "unsupported flow map" and
                _contains_retro_setting(_diagnostic_subtree(assets, path[:-1]))) or (issue == "invalid indentation" and
                (any(_retro_setting_key(key) for key in path) or
                 _contains_retro_setting(_diagnostic_subtree(assets, path))))):
            field = ".".join(map(str, path[:-1] if issue == "unsupported flow map" else path))
            location = f" at {path[-1]}" if issue == "unsupported flow map" else ""
            return f"fix {issue} at {field}{location}"
    if (harnesses := assets.get("harnesses")) is not None and not isinstance(harnesses, dict):
        return "write harnesses as a map"
    current = core._CURRENT_HARNESS
    for name in core._map(harnesses):
        if not isinstance(name, str):
            continue
        bare = name.removeprefix("harnesses.")
        parts = bare.split(".")
        prefixed = name.startswith("harnesses.")
        dotted = len(parts) > 1 and parts[1] in ("preferences", "retro", "retros", "cap_exempt_severity")
        if (prefixed or dotted) and (not active_only or parts[0] == current):
            if prefixed:
                suffix = " and move the key into nested mappings" if dotted else ""
                return f"drop the harnesses. prefix from harness key {name}{suffix}"
            return f"move dotted harness key harnesses.{name} into nested mappings"
    if current and "harnesses" in assets:
        if current in assets or any(
            name != current and _overlay_contains_key(scope, current) for name, scope in core._map(harnesses).items()
        ):
            return f"place {current} directly under harnesses"
        if any(name == "preferences" and _misplaced_retro_setting(core._map(scope), "harnesses.preferences.")
               for name, scope in core._map(harnesses).items()):
            return "place preferences under a harness"
    scopes = [("", assets)]
    scopes.extend((f"harnesses.{name}.", overlay) for name, overlay in core._map(harnesses).items()
                  if not active_only or name == core._CURRENT_HARNESS)
    for prefix, scope in scopes:
        if not isinstance(scope, dict):
            return f"write {prefix.rstrip('.')} as a map"
        if (preferences := core._assets._preference_container(scope)) is not None and not isinstance(preferences, dict):
            return f"write {prefix}preferences as a map"
        if "preference" in scope:
            return f"rename {prefix}preference to {prefix}preferences"
        if repair := (_misplaced_retro_setting(scope, prefix)
                      or _misplaced_retro_setting(core._map(preferences), f"{prefix}preferences.", preferences=True)):
            return repair
    if active_only and current in core._map(harnesses):
        harness = core._harness_config()
        provider_ids = {pool["id"] for pool in harness._pool_rows(assets)}
        errors = harness.overlay_issues({"harnesses": {current: harnesses[current]}}, provider_ids)
        if errors:
            return f"fix {errors[0]}"
    return None


def _preference_repair_matches(key, path, valid, registered):
    if "." in key and key in registered:
        return [key]
    # A complete leaf or a partial sibling name can express intent without a typo.
    exact = {name for name in registered if name.rsplit(".", 1)[-1] == key}
    partial = {name for name in valid if name.startswith(key + "_") or name.endswith("_" + key)}
    candidates = exact | {f"{path}.{name}" if path else name for name in partial}
    if candidates:
        return sorted(candidates)
    return sorted(f"{path}.{name}" if path else name
                  for name in get_close_matches(key, sorted(valid), n=len(valid), cutoff=0.75))


def _unknown_preference_repairs(core, assets, prefix):
    registered = core._assets.PREFERENCE_KEYS
    proposed = set()
    for path, unknown, valid in core._assets._unknown_preference_keys(assets):
        namespace = core._shown(f"{prefix}.{path}" if path else prefix, 75)
        for key in sorted(unknown, key=repr):
            shown = core._shown(repr(core._shown(str(key), 40)), 45)
            matches = _preference_repair_matches(str(key), path, valid, registered)
            if not matches:
                keys = ", ".join(sorted(valid)[:3])
                if len(valid) > 3:
                    keys += f", +{len(valid) - 3} more"
                yield f"remove unknown key {shown} under {namespace} (valid keys: {keys})"
                continue
            if len(matches) > 1:
                yield f"resolve key {shown} under {namespace} (candidates: {', '.join(matches)})"
                continue
            match = matches[0]
            parent, _, leaf = match.rpartition(".")
            target = core._shown(f"{prefix}.{parent}" if parent else prefix, 75)
            _, _, destination = core._assets._preference_namespace_keys(assets, parent)
            if leaf in core._map(destination) or match in proposed:
                reason = "already exists" if match not in proposed else "is another repair's target"
                yield f"reconcile key {shown} under {namespace} ({leaf!r} {reason})"
            elif parent != path or str(key) == match:
                yield f"move key {shown} to {target} as {leaf!r} (from {namespace})"
                proposed.add(match)
            elif get_close_matches(str(key), [leaf], cutoff=0.75):
                yield f"rename unknown key {shown} to {leaf!r} under {namespace}"
                proposed.add(match)
            else:
                yield f"resolve key {shown} under {namespace} (candidate: {leaf!r})"


def _report_unknown_preferences(core, a, path, assets, errors):
    repairs = list(_unknown_preference_repairs(core, assets, "preferences"))
    for harness, scope in core._map(assets.get("harnesses")).items():
        repairs.extend(_unknown_preference_repairs(core, scope, f"harnesses.{harness}.preferences"))
    if not repairs:
        return False
    _print_check_errors(core, errors)
    command = core._orch_command(a, "check", "--assets", path)
    shown_path = core._shown(str(path), 80)
    for count in range(min(len(repairs), 3), 0, -1):
        summary = "; ".join(repairs[:count])
        if count < len(repairs):
            action = f"{summary} in {shown_path} (+{len(repairs) - count} more; rerun orch.py check)"
        else:
            action = f"{summary} in {path} and run {command}"
        if len("action: " + action) <= core.PLAN_LINE_MAX:
            break
    else:
        suffix = f" in {shown_path} (+{len(repairs) - 1} more; rerun orch.py check)" if len(repairs) > 1 else (
            f" in {shown_path} and rerun orch.py check with the same arguments")
        action = core._shown(repairs[0], core.PLAN_LINE_MAX - len("action: " + suffix)) + suffix
    core._action(action)
    return True


def report_retro_cap_preferences(core, a, path, assets, diagnostics, *,
                                 active_only=False, validate_values=False, check_errors=None):
    if repair := _retro_asset_structure(core, assets, diagnostics, active_only=active_only):
        command = core._orch_command(a, "check", "--assets", path)
        core._action(f"{repair} in {path} and run {command}")
        return True
    if check_errors is not None and _report_unknown_preferences(core, a, path, assets, check_errors):
        return True
    if _report_retro_preferences(core, a, path, assets, "preferences.retro", validate_values=validate_values):
        return True
    overlays = core._map(assets.get("harnesses"))
    harnesses = (core._CURRENT_HARNESS,) if active_only else overlays
    return any(
        _report_retro_preferences(
            core, a, path, core._map(overlays[harness]), f"harnesses.{harness}.preferences.retro",
            validate_values=validate_values,
        )
        for harness in harnesses if harness in overlays
    )


def _invalid_retro_values(core, assets):
    values = {
        "bypass_severity": core._preference(assets, "retro.bypass_severity"),
        "gate_manual_clear_ratio": core._preference(assets, "retro.gate_manual_clear_ratio"),
        "gate_min_resolved": core._preference(assets, "retro.gate_min_resolved"),
        "max_groups_per_day": core._preference(assets, "retro.max_groups_per_day"),
        "min_gap_hours": core._preference(assets, "retro.min_gap_hours"),
    }
    validators = core._PROCESS_MAPS["Retro"]
    invalid = [key for key, value in values.items() if value is not None and not validators[key](value)]
    if core._sibling_module("orch_retro_upstream").configured_repos(core, assets) is None:
        invalid.append("upstream_auto")
    return sorted(invalid)


def _report_retro_preferences(core, a, path, assets, namespace, *, validate_values):
    unknown, valid_keys, _ = core._assets._preference_namespace_keys(assets, "retro")
    if unknown is None:
        repair = f"write {namespace} as a map"
    elif unknown:
        keys = ", ".join(sorted(repr(key) for key in unknown))
        repair = f"remove or correct unknown keys {keys} in {namespace} (valid keys: {', '.join(sorted(valid_keys))})"
    elif core._preference(assets, "retro.cap_exempt_severity", core.RETRO_CAP_EXEMPT_DEFAULT) not in core.RETRO_CAP_EXEMPT:
        field = f"{namespace}.cap_exempt_severity"
        choices = ", ".join(core.RETRO_CAP_EXEMPT)
        print(f"error: {field}: expected {choices}")
        repair = f"set {field} to one of {choices}"
    elif core._preference(assets, "retro.default_lane", core.RETRO_DEFAULT_LANE) not in core.RETRO_LANES:
        repair = f"fix {namespace}.default_lane"
    elif validate_values and (invalid := _invalid_retro_values(core, assets)):
        fields = ", ".join(f"{namespace}.{key}" for key in invalid)
        repair = f"fix {fields}"
    else:
        return False
    command = core._orch_command(a, "check", "--assets", path)
    core._action(f"{repair} in {path} and run {command}")
    return True


