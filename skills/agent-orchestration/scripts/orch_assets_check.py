"""Validate the catalog and assets used by the check command."""

from difflib import get_close_matches
import re
import shlex


def _catalog_quirk_errors(core, c, errs):
    if "quirks" in c:
        if not isinstance(c["quirks"], dict):
            errs.append("catalog quirks: must be a map of provider instance IDs or backends")
        else:
            for key, values in c["quirks"].items():
                if not core.POOL_ID.fullmatch(key) or not isinstance(values, dict):
                    errs.append(f"catalog quirks.{key}: expected a provider instance or backend map")
                else:
                    if "fast_quota_multiplier" in values and not core._valid_fast_multiplier(values["fast_quota_multiplier"]):
                        errs.append(f"catalog quirks.{key}.fast_quota_multiplier: must be a positive finite number")
                    if "standard_service_tiers" in values:
                        names = values["standard_service_tiers"]
                        if not isinstance(names, list) or not all(
                                isinstance(name, str) and core._usage_module().TIER_ID.fullmatch(name) for name in names):
                            errs.append(f"catalog quirks.{key}.standard_service_tiers: must be a list of tier names")
                    if "t3_tier_option" in values:
                        option = values["t3_tier_option"]
                        if not isinstance(option, str) or not core._usage_module().TIER_ID.fullmatch(option):
                            errs.append(f"catalog quirks.{key}.t3_tier_option: must be an option ID")
    for key in ("refusal_patterns", "refusal_text_patterns"):
        if key in c and not core._valid_refusal_patterns(c[key]):
            errs.append(f"catalog {key}: expected a map of selectors to non-empty regex lists")


def _catalog_model_errors(core, c, errs):
    ids = set()
    for m in c.get("models", []):
        for k in ("id", "name", "family", "cost", "rating"):
            if k not in m:
                errs.append(f"model {m.get('id')}: missing {k}")
        if "service_tiers" in m and (not isinstance(m["service_tiers"], list)
                                     or any(tier not in core.SERVICE_TIERS for tier in m["service_tiers"])):
            errs.append(f"model {m.get('id')}: service_tiers must list default, fast or ultrafast")
        if m.get("id") in ids:
            errs.append(f"duplicate {m['id']}")
        ids.add(m.get("id"))
        if m.get("cost") not in core.COST:
            errs.append(f"{m.get('id')}: bad cost {m.get('cost')}")
        if m.get("rating") == "rated" and not (
            m.get("scores") and m.get("source") in (c.get("index_versions") or {})
        ):
            errs.append(f"{m['id']}: rated needs scores + known source")
        if m.get("rating") == "estimated":
            sc = m.get("scores")
            if not isinstance(sc, dict) or not sc or any(
                isinstance(v, bool) or not isinstance(v, (int, float)) for v in sc.values()
            ):
                errs.append(f"{m.get('id')}: estimated needs numeric scores (references/research-unrated.md)")
        aliases = m.get("aliases")
        if aliases is not None and (
            not isinstance(aliases, list)
            or not aliases
            or any(not isinstance(x, str) or not x.strip() for x in aliases)
        ):
            errs.append(f"{m.get('id')}: aliases must be a non-empty list of strings")
        if "context_window" in m and not core._POSITIVE_INT(m["context_window"]):
            errs.append(f"{m.get('id')}: context_window must be a positive integer")
        if "usage_usd_per_million" in m and not core._usage_module().valid_prices(m["usage_usd_per_million"]):
            errs.append(f"{m.get('id')}: usage_usd_per_million must have non-negative uncached, cached, and output rates")
        coord = m.get("coordinator")
        if coord is not None and not isinstance(coord, bool):
            errs.append(f"{m.get('id')}: coordinator must be true or false")


def _harness_issues(core, loaded_assets, errs):
    harness_errors, harness_notes = core._harness_config().configuration_issues(loaded_assets)
    errs.extend(harness_errors)
    if core._has_scoped_legacy_item_refs(loaded_assets):
        errs.append(f"assets: {core._LEGACY_REFS_BASE_ONLY}")
    if not harness_errors:
        for harness in core._map(loaded_assets.get("harnesses")):
            scoped = core._harness_config().effective_assets(loaded_assets, harness)
            for path in core._invalid_preference_namespaces(scoped):
                errs.append(f"assets harnesses.{harness}.preferences.{path}: must be a map")
            overlay = core._map(core._map(loaded_assets.get("harnesses")).get(harness))
            overlay_errors = _process_preference_errors(core, overlay)
            scale_errors = [error for error in overlay_errors if error.startswith("assets preferences.severity_scale:")]
            errors = [error for error in _process_preference_errors(core, scoped)
                      if not (scale_errors and error.startswith("assets preferences.severity_scale:"))]
            for error in (*errors, *scale_errors):
                errs.append(error.replace("assets preferences.", f"assets harnesses.{harness}.preferences.", 1))
    return harness_notes


def _approval_issues(core, c, loaded_assets, errs):
    if core._reset_margin(loaded_assets) is None:
        errs.append("assets preferences.approvals.reset_drop_margin: expected a number above 0 and at most 100")
    unlisted_approvals, unknown_windows = set(), set()
    provider_ids = {
        p["id"] for p in loaded_assets.get("providers") or []
        if isinstance(p, dict) and isinstance(p.get("id"), str)
    }
    for key, entries in core._approval_lists(loaded_assets).items():
        for _, target, until, detail in core._approval_entries(c, key, entries, assets=loaded_assets):
            if target is None:
                errs.append(f"assets preferences.{key}: {detail}")
                continue
            if key == "approved_fast" or target.endswith(":*"):
                provider = target.removesuffix(":*")
                if provider not in provider_ids:
                    unlisted_approvals.add(provider)
            if isinstance(until, str) and (window := until.partition(":")[2]):
                if not core._known_approval_window(loaded_assets, target, detail, window):
                    unknown_windows.add(f"{key} {target} ({until})")
    return unlisted_approvals, unknown_windows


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
    elif core._preference(assets, "retro.cap_exempt_severity", "critical") not in core.RETRO_CAP_EXEMPT:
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


def _preference_errors(core, c, loaded_assets, errs):
    uif = core._preference(loaded_assets, "ui_fallback")
    if uif is not None and uif not in core.VALID_UI_FALLBACK:
        errs.append(f"assets preferences.ui_fallback: bad value {uif} (expected {'|'.join(core.VALID_UI_FALLBACK)})")
    ppu = core._preference(loaded_assets, "pay_per_use")
    if ppu is not None and ppu not in core.VALID_PAY_PER_USE:
        errs.append(f"assets preferences.pay_per_use: bad value {ppu} (expected {'|'.join(core.VALID_PAY_PER_USE)})")
    bt = core._preference(loaded_assets, "below_tier")
    if bt is not None and bt not in core.VALID_BELOW_TIER:
        errs.append(f"assets preferences.below_tier: bad value {bt} (expected {'|'.join(core.VALID_BELOW_TIER)})")
    nc = core._preference(loaded_assets, "new_conversations")
    if nc is not None and nc not in core.VALID_NEW_CONVERSATIONS:
        errs.append(
            f"assets preferences.new_conversations: bad value {nc} (expected {'|'.join(core.VALID_NEW_CONVERSATIONS)})"
        )
    dc = core._preference(loaded_assets, "design_checkpoints")
    if dc is not None and dc not in core.VALID_DESIGN_CHECKPOINTS:
        errs.append(
            f"assets preferences.design_checkpoints: bad value {dc} "
            f"(expected {'|'.join(core.VALID_DESIGN_CHECKPOINTS)})"
        )
    family = core._preference(loaded_assets, "implementer_family")
    if family is not None and not core._catalog_family(c, family):
        errs.append("assets preferences.implementer_family: expected a catalog family or null")
    ev = core._preference(loaded_assets, "evidence")
    if ev is not None and (
        isinstance(ev, bool)
        or not isinstance(ev, (str, list, dict))
        or (isinstance(ev, str) and not ev.strip())
        or (isinstance(ev, (list, dict)) and not ev)
    ):
        errs.append(
            f"assets preferences.evidence: bad value {ev} (expected non-empty string, list, or map)"
        )
    uct = core._preference(loaded_assets, "usage_cache_ttl_seconds")
    if uct is not None and (isinstance(uct, bool) or not isinstance(uct, (int, float)) or uct < 0):
        errs.append(f"assets preferences.usage_cache_ttl_seconds: bad value {uct} (expected number >= 0)")
    lhh = core._preference(loaded_assets, "land_hold_hours")
    if lhh is not None and (isinstance(lhh, bool) or not isinstance(lhh, (int, float)) or lhh < 0):
        errs.append(f"assets preferences.land_hold_hours: bad value {lhh} (expected number >= 0)")
    lt = core._preference(loaded_assets, "low_threshold")
    if lt is not None and (isinstance(lt, bool) or not isinstance(lt, (int, float)) or not (0 < lt <= 100)):
        errs.append(f"assets preferences.low_threshold: bad value {lt} (expected number in (0, 100])")
    et = core._preference(loaded_assets, "exhausted_threshold")
    if et is not None and (isinstance(et, bool) or not isinstance(et, (int, float)) or not (0 < et <= 100)):
        errs.append(f"assets preferences.exhausted_threshold: bad value {et} (expected number in (0, 100])")
    if (
        isinstance(lt, (int, float))
        and not isinstance(lt, bool)
        and isinstance(et, (int, float))
        and not isinstance(et, bool)
        and lt > et
    ):
        errs.append(
            f"assets preferences: low_threshold ({lt}) must not exceed exhausted_threshold ({et})"
        )
    for path in core._invalid_preference_namespaces(loaded_assets):
        errs.append(f"assets preferences.{path}: must be a map")
    errs.extend(_process_preference_errors(core, loaded_assets))


def _orchestrator_preference_errors(core, loaded_assets, errs):
    ot = core._preference(loaded_assets, "orchestrator.tiers")
    ome = core._preference(loaded_assets, "orchestrator.max_effort")
    od = core._preference(loaded_assets, "orchestrator.defaults")
    oe = core._preference(loaded_assets, "orchestrator.max_escalations")
    ol = core._preference(loaded_assets, "orchestrator.ladder")
    if ot is not None and not isinstance(ot, dict):
        errs.append("assets preferences.orchestrator.tiers: must be a map")
    elif isinstance(ot, dict):
        for k, v in ot.items():
            if core._parse_orch_tier_key(k) is None:
                errs.append(f"assets preferences.orchestrator.tiers: bad key {k} (expected 0|1|2)")
            if not (isinstance(v, str) and v in core.FLOORS):
                errs.append(f"assets preferences.orchestrator.tiers[{k}]: bad tier {v} (expected T1|T2|T3|T4)")
    if ome is not None and not (isinstance(ome, str) and ome in core.ORCH_EFFORTS):
        errs.append(f"assets preferences.orchestrator.max_effort: bad value {ome} (expected {'|'.join(core.ORCH_EFFORTS)})")
    if od is not None and not isinstance(od, dict):
        errs.append("assets preferences.orchestrator.defaults: must be a map")
    elif isinstance(od, dict):
        for k, v in od.items():
            if not isinstance(k, str) or not k.strip():
                errs.append(f"assets preferences.orchestrator.defaults: bad provider key {k!r}")
            if not (isinstance(v, str) and v in core.ORCH_EFFORTS):
                errs.append(f"assets preferences.orchestrator.defaults[{k}]: bad effort {v} (expected {'|'.join(core.ORCH_EFFORTS)})")
    if oe is not None and (isinstance(oe, bool) or not isinstance(oe, int) or not (0 <= oe <= 3)):
        errs.append(f"assets preferences.orchestrator.max_escalations: bad value {oe} (expected int 0..3)")
    if ol is not None and ol != "auto":
        if not isinstance(ol, list) or not ol:
            errs.append(f"assets preferences.orchestrator.ladder: bad value {ol} (expected auto or list of provider:model@effort)")
        else:
            for idx, item in enumerate(ol):
                if not core._parse_pme(item):
                    errs.append(f"assets preferences.orchestrator.ladder[{idx}]: bad value {item} (expected provider:model@effort)")


def _phase_and_escalation_errors(core, loaded_assets, errs):
    warn = core._preference(loaded_assets, "plans.warn_blocked_without_friction")
    if warn is not None and not isinstance(warn, bool):
        errs.append(f"assets preferences.plans.warn_blocked_without_friction: bad value {warn} (expected true|false)")
    ouf, ope = core._preference(loaded_assets, "orchestrator.unflagged_findings"), core._preference(loaded_assets, "orchestrator.phase_effort")
    if ouf is not None and not (core._is_int(ouf) and ouf >= 1):
        errs.append(f"assets preferences.orchestrator.unflagged_findings: bad value {ouf} (expected int >= 1)")
    if ope is not None and ope not in ("on", "off"):
        errs.append(f"assets preferences.orchestrator.phase_effort: bad value {ope} (expected on|off)")
    ef, em = core._preference(loaded_assets, "escalation.findings"), core._preference(loaded_assets, "escalation.max")
    if ef is not None and not (core._is_int(ef) and ef >= 1):
        errs.append(f"assets preferences.escalation.findings: bad value {ef} (expected int >= 1)")
    if em is not None and not (core._is_int(em) and 0 <= em <= 3):
        errs.append(f"assets preferences.escalation.max: bad value {em} (expected int 0..3)")


def _provider_group_value_errors(provider):
    groups = provider.get("groups")
    for group in groups if isinstance(groups, list) else ():
        if not isinstance(group, dict):
            continue
        name = group.get("name")
        scope = f"assets {provider.get('id')} group {name}"
        if name is not None and not isinstance(name, str):
            yield f"{scope}: name must be a string"
            continue
        if not name:
            continue
        pct = group.get("used_percent")
        if pct is not None:
            try:
                finite = abs(float(pct)) < float("inf")
            except (OverflowError, TypeError, ValueError):
                finite = False
            if not finite:
                yield f"{scope}: used_percent must be a finite number"
        models = group.get("models")
        if isinstance(models, list) and any(not isinstance(model, str) for model in models):
            yield f"{scope}: models must contain only strings"


def _provider_errors(core, loaded_assets, now, errs):
    for p in loaded_assets.get("providers", []) or []:
        if "id" not in p:
            errs.append("assets: provider without id")
        if "manual_reset" in p and not isinstance(p["manual_reset"], bool):
            errs.append(f"assets {p.get('id')}: manual_reset must be true or false")
        if "resets_day" in p and (not isinstance(p["resets_day"], int) or isinstance(p["resets_day"], bool) or not 1 <= p["resets_day"] <= 31):
            errs.append(f"assets {p.get('id')}: resets_day must be an integer from 1 to 31")
        if p.get("effort_key") is not None and (not isinstance(p.get("effort_key"), str) or not p.get("effort_key").strip()):
            errs.append(f"assets {p.get('id')}: effort_key must be a non-empty string")
        errs.extend((*_provider_group_value_errors(p), *core._sibling_module("orch_quota_pacing").metered_errors(core, p)))
        groups = p.get("groups")
        if groups is not None:
            if not isinstance(groups, list):
                errs.append(f"assets {p.get('id')}: groups must be a list")
            else:
                for g in groups:
                    if not isinstance(g, dict) or not g.get("name"):
                        errs.append(f"assets {p.get('id')}: group missing name")
                        continue
                    if g.get("models") is not None and not isinstance(g.get("models"), list):
                        errs.append(f"assets {p.get('id')} group {g.get('name')}: models must be a list")
                    em = g.get("exhausted_models")
                    if em is not None and (not isinstance(em, dict) or any(core.parse_time(v, now) is None for v in em.values())):
                        errs.append(f"assets {p.get('id')} group {g.get('name')}: exhausted_models must map model ids to timestamps")


def _followup_errors(core, c, loaded_assets, errs):
    followups = loaded_assets.get("followups")
    if followups is not None:
        if not isinstance(followups, list):
            errs.append("assets followups: must be a list")
        else:
            for idx, fu in enumerate(followups):
                if not isinstance(fu, dict):
                    errs.append(f"assets followups[{idx}]: must be a map")
                    continue
                for req_k in ("kind", "ref", "needs"):
                    if not fu.get(req_k):
                        errs.append(f"assets followups[{idx}]: missing {req_k}")
                if fu.get("kind") and fu.get("kind") not in core.VALID_FOLLOWUP_KINDS:
                    errs.append(
                        f"assets followups[{idx}].kind: bad value {fu.get('kind')} "
                        f"(expected {'|'.join(core.VALID_FOLLOWUP_KINDS)})"
                    )
                for stamp in ("recorded_at", "seen_at"):
                    if stamp in fu and not core._ts({"ts": fu[stamp]}, require_offset=True):
                        errs.append(f"assets followups[{idx}].{stamp}: expected ISO time with an offset")
                for flag in ("on_recovery", "fail_on_low"):
                    if flag in fu and not isinstance(fu.get(flag), bool):
                        errs.append(f"assets followups[{idx}].{flag}: must be true or false")
                needs_val = str(fu.get("needs") or "").strip()
                if needs_val.lower().startswith("provider:"):
                    parts = [p.strip() for p in needs_val[len("provider:"):].split("/") if p.strip()]
                    if len(parts) not in (2, 3):
                        errs.append(
                            f"assets followups[{idx}].needs: bad value {needs_val} "
                            "(expected provider:<id>/<tier|model> or provider:<id>/<group>/<tier>)"
                        )
                elif needs_val.startswith("!"):
                    fam, _, tier = needs_val[1:].lower().partition("/")
                    if fam not in {str(m.get("family") or "").lower() for m in c.get("models", [])} or tier.upper() not in core.FLOORS:
                        errs.append(
                            f"assets followups[{idx}].needs: bad value {needs_val} (expected !<family>/<tier>: a catalog family and T1-T4)"
                        )


def _print_check_errors(core, errors):
    lines = ["error: " + error for error in errors]
    for line in core._capped(lines):
        print(line if core._FULL else core._shown(line, core.PLAN_LINE_MAX))


def _report_check_errors(core, path, errors):
    _print_check_errors(core, errors)
    for error in errors:
        if str(error).startswith("assets preferences.approved_") and "(invalid binding:" in error:
            core._action(f"in {error.split(':', 1)[0]}, remove the grant and ask the owner for a new approval; "
                         f"rerun orch.py check --assets {shlex.quote(str(path))}")
            return 1
    for error in errors:
        if error.startswith("assets preferences.approved_") and error.endswith(": empty list)"):
            location, _, detail = error.partition(":")
            field = detail.rsplit(" (", 1)[-1].partition(":")[0]
            core._action(f"in {location}, fill {field} or omit the key to match any value; "
                         f"rerun orch.py check --assets {shlex.quote(str(path))}")
            return 1
    if errors and all(str(error).startswith(("assets preferences.approved_", "assets preferences.approvals.")) for error in errors):
        core._action(f"fix {errors[0].split(':', 1)[0]} and rerun orch.py check --assets {shlex.quote(str(path))}")
        return 1
    fallback = "fix the entries above in catalog.yaml or assets.yaml and rerun check"
    action = core._assets._assets_repair_action(path, errors, fallback)
    print(f"error: {len(errors)} problem(s); action: {action}")
    return 1


def _check_assets(core, ap, c, now, errs, diagnostics):
    loaded_assets = core._read_assets(ap, validation_errors=errs, diagnostics=diagnostics) or {}
    harness_notes, unlisted_approvals, unknown_windows = [], set(), set()
    if isinstance(loaded_assets, dict):
        harness_notes = _harness_issues(core, loaded_assets, errs)
        unlisted_approvals, unknown_windows = _approval_issues(core, c, loaded_assets, errs)
        _preference_errors(core, c, loaded_assets, errs)
        _orchestrator_preference_errors(core, loaded_assets, errs)
        _phase_and_escalation_errors(core, loaded_assets, errs)
    else:
        errs.append("assets: must be a map")
        loaded_assets = {}
    _provider_errors(core, loaded_assets, now, errs)
    _followup_errors(core, c, loaded_assets, errs)
    if "compat" in loaded_assets:
        errs.append("assets compat: removed in 0.14.0 (legacy repo policy is no longer supported); delete the key")
    return loaded_assets, harness_notes, unlisted_approvals, unknown_windows


def _process_preference_errors(core, assets):
    retro = core._PROCESS_MAPS["Retro"]
    fields = (
        ("severity_scale", core._preference(assets, "severity_scale"), core._valid_severity_scale, "map of P0 through P4 to non-empty one-line definitions"),
        ("selection.receipt_ttl_hours", core._preference(assets, "selection.receipt_ttl_hours"), core._POSITIVE_INT, "a positive integer"),
        ("dispatch.verify", core._preference(assets, "dispatch.verify"), core._DISPATCH_VERIFY.__contains__, "check or off"),
        ("context.refresh_tokens", core._preference(assets, "context.refresh_tokens"),
         lambda v: v == "auto" or core._POSITIVE_INT(v), "positive integer, auto, or null"),
        ("context.refresh_percent", core._preference(assets, "context.refresh_percent"), core._CONTEXT_PERCENT, "integer from 1 to 100 or null"),
        *core._sibling_module("orch_quota_pacing").preference_fields(core, assets), *core._sibling_module("orch_capacity").capacity_preference_fields(core, assets),
        ("select.measured_cost.enabled", core._preference(assets, "select.measured_cost.enabled"), core._BOOL, "boolean"),
        ("select.measured_cost.min_items", core._preference(assets, "select.measured_cost.min_items"), core._POSITIVE_INT, "positive integer"),
        ("select.measured_cost.window_days", core._preference(assets, "select.measured_cost.window_days"), core._POSITIVE_INT, "positive integer"),
        ("handback.auto_classify", core._preference(assets, "handback.auto_classify"), core._BOOL, "boolean"),
        ("select.count_design_blocks", core._preference(assets, "select.count_design_blocks"), core._BOOL, "boolean"),
        ("select.early_handback_limit", core._preference(assets, "select.early_handback_limit"), core._NONNEGATIVE_INT, "non-negative integer"),
        ("select.early_handback_window_hours", core._preference(assets, "select.early_handback_window_hours"), core._POSITIVE_INT, "positive integer"),
        ("refusal.patterns", core._preference(assets, "refusal.patterns"), core._valid_refusal_patterns, "map of selectors to non-empty regex lists"),
        ("refusal.text_patterns", core._preference(assets, "refusal.text_patterns"), core._valid_refusal_patterns, "map of selectors to non-empty regex lists"),
        ("followups.expire_after_days", core._preference(assets, "followups.expire_after_days"), core._NONNEGATIVE_INT, "non-negative integer"),
        ("supervision.report_progress", core._preference(assets, "supervision.report_progress"),
         core._PROCESS_MAPS["Supervision"]["report_progress"], "on-state-change or always"),
        ("release.notify", core._preference(assets, "release.notify"),
         core._PROCESS_MAPS["Release"]["notify"], "active-only, all, or none"),
        ("ledger.repo_aliases", core._preference(assets, "ledger.repo_aliases"), core._repo_alias_map, "map of old names to canonical repo names"),
        ("ledger.daily_min_ratio", core._preference(assets, "ledger.daily_min_ratio"), core._RATIO, "number in [0, 1]"),
        ("ledger.daily_min_baseline_rows", core._preference(assets, "ledger.daily_min_baseline_rows"), core._POSITIVE_INT, "positive integer"),
        ("ledger.daily_timezone", core._preference(assets, "ledger.daily_timezone"), core._timezone_valid, "local or an IANA time zone"),
        ("ledger.friction_default_category", core._preference(assets, "ledger.friction_default_category"), core._FRICTION_CATEGORY, "friction category"),
        ("ledger.friction_default_severity", core._preference(assets, "ledger.friction_default_severity"), core._FRICTION_SEVERITY, "P0 through P3"),
        ("usage.flag_unapproved_fast", core._preference(assets, "usage.flag_unapproved_fast"), core._BOOL, "boolean"),
        ("ledger.usage_enabled", core._preference(assets, "ledger.usage_enabled"), core._BOOL, "boolean"),
        ("ledger.usage_source_bytes", core._preference(assets, "ledger.usage_source_bytes"), core._POSITIVE_INT, "positive integer"),
        ("ledger.quota_sample_min_minutes", core._preference(assets, "ledger.quota_sample_min_minutes"), core._NONNEGATIVE_INT, "non-negative integer"),
        ("ledger.usage_max_rows", core._preference(assets, "ledger.usage_max_rows"), core._POSITIVE_INT, "positive integer"),
        ("ledger.usage_live_seconds", core._preference(assets, "ledger.usage_live_seconds"), core._NONNEGATIVE_INT, "non-negative integer"),
        ("ledger.session_export_skip_ratio", core._preference(assets, "ledger.session_export_skip_ratio"), core._RATIO, "number in [0, 1]"),
        ("ledger.context_unknown_window_ratio", core._preference(assets, "ledger.context_unknown_window_ratio"), core._RATIO, "number in [0, 1]"),
        ("history.continuation_hours", core._preference(assets, "history.continuation_hours"), core._POSITIVE_INT, "positive integer"),
        ("history.quality_events", core._preference(assets, "history.quality_events"), core._BOOL, "boolean"),
        ("history.quality_window_minutes", core._preference(assets, "history.quality_window_minutes"), core._POSITIVE_INT, "positive integer"),
        ("history.quality_min_turns", core._preference(assets, "history.quality_min_turns"), core._POSITIVE_INT, "positive integer"),
        ("history.quality_signals", core._preference(assets, "history.quality_signals"),
         lambda value: core._usage_module().valid_quality_signals(value), "map of event.field.value selectors to quality signal names"),
        ("tick.interval_minutes", core._preference(assets, "tick.interval_minutes"), core._POSITIVE_INT, "positive integer"),
        ("tick.jitter_seconds", core._preference(assets, "tick.jitter_seconds"), core._NONNEGATIVE_INT, "non-negative integer"),
        ("tick.stall_minutes", core._preference(assets, "tick.stall_minutes"), core._POSITIVE_INT, "positive integer"),
        ("tick.stall_minutes_by_work_type", core._preference(assets, "tick.stall_minutes_by_work_type"), core._stall_bounds,
         "map of work types to positive minutes"),
        ("tick.max_quiet_ticks", core._preference(assets, "tick.max_quiet_ticks"), core._POSITIVE_INT, "positive integer"),
        ("tick.pr_hold_hours", core._preference(assets, "tick.pr_hold_hours"), core._POSITIVE_INT, "positive integer"),
        ("tick.signal_timeout_seconds", core._preference(assets, "tick.signal_timeout_seconds"), core._POSITIVE_INT, "positive integer"),
        ("tick.signals", core._preference(assets, "tick.signals"), core._signal_map, "map of names to non-empty lists of strings"),
        ("workspace.branch_prefix", core._preference(assets, "workspace.branch_prefix", "work/"),
         lambda v: core._workspace_ref(v + "item") if isinstance(v, str) else False, "valid Git branch prefix"),
        ("workspace.base", core._preference(assets, "workspace.base", "HEAD"), core._workspace_ref, "Git ref or HEAD"),
        ("workspace.root", core._preference(assets, "workspace.root"), core._workspace_root, "absolute or ~/ path, or null"),
        ("workspace.pr_commands", core._preference(assets, "workspace.pr_commands", {}),
         core._workspace_pr_commands, "map of forge hosts to PR command argv"),
        ("landing.github_check_evidence", core._preference(assets, "landing.github_check_evidence"), core._BOOL, "boolean"),
        ("review.max_rounds", core._preference(assets, "review.max_rounds"), core._POSITIVE_INT, "positive integer"),
        ("review.stop_on_regression", core._preference(assets, "review.stop_on_regression"), core._BOOL, "boolean"),
        ("review.reviewer_runs_ci_suites", core._preference(assets, "review.reviewer_runs_ci_suites"), core._BOOL, "boolean"),
        ("review.warn_red_ci_on_clean", core._preference(assets, "review.warn_red_ci_on_clean"), core._BOOL, "boolean"),
        ("review.block_followups_before_cap", core._preference(assets, "review.block_followups_before_cap"), core._BOOL, "boolean"),
        ("review.after_cap_blocking", core._preference(assets, "review.after_cap_blocking"), core._review_blocking_classes,
         "list of distinct regression-vs-base, security, or data-loss classes"),
        ("review.after_cap_nonblocking", core._preference(assets, "review.after_cap_nonblocking"), core._review_nonblocking_classes,
         "list containing follow-up and optionally accepted-risk"),
        ("review.max_self_passes", core._preference(assets, "review.max_self_passes"), core._RETRY_COUNT, "non-negative integer"),
        ("review.cross_family_high_risk", core._preference(assets, "review.cross_family_high_risk"), core._BOOL, "boolean"),
        ("review.allow_authorized_exception", core._preference(assets, "review.allow_authorized_exception"), core._BOOL, "boolean"),
        ("review.authorized_exceptions", core._preference(assets, "review.authorized_exceptions"),
         lambda values: isinstance(values, list) and all(core._authorized_review_exception(row) for row in values),
         "list of approved repository, item, range and approval links"),
        ("review.legacy_item_refs", core._preference(assets, "review.legacy_item_refs", {}),
         lambda value: core._legacy_item_refs(value) is not None, "map of canonical forge items to unique legacy repository and ref pairs"),
        ("review.signal", core._preference(assets, "review.signal", "none"), core._review_signal, "status:<context>, label:<name>, or none"),
        ("review.attest", core._preference(assets, "review.attest"), core._PROCESS_CHOICES["Review-attest"].__contains__, "reviewer or orchestrator-with-run-id"),
        ("relative_reset_lag_minutes", core._preference(assets, "relative_reset_lag_minutes"), core._NONNEGATIVE_INT, "non-negative integer"),
        ("quota_reset_timezone", core._preference(assets, "quota_reset_timezone"), core._quota_reset_zone, "IANA time zone or null"),
        ("refusal.retries", core._preference(assets, "refusal.retries"), core._RETRY_COUNT, "non-negative integer"),
        ("refusal.reword_first", core._preference(assets, "refusal.reword_first"), core._BOOL, "boolean"),
        ("refusal.max_families", core._preference(assets, "refusal.max_families"), core._POSITIVE_INT, "positive integer"),
        ("rebalance", core._preference(assets, "rebalance"), core._PROCESS_CHOICES["Rebalance"].__contains__, "auto, suggest, or off"),
        ("worker_self_review", core._preference(assets, "worker_self_review"), core._PROCESS_CHOICES["Worker-self-review"].__contains__, "none, cheap, or full"),
        ("owner_language", core._preference(assets, "owner_language"), core._LANGUAGE, "language tag or null"),
        ("report_acks", core._preference(assets, "report_acks"), core._BOOL, "boolean"),
        ("prod_remote", core._preference(assets, "prod_remote"), lambda value: isinstance(value, str) and bool(core.POOL_ID.fullmatch(value)), "Git remote name or null"),
        ("prod_changes", core._preference(assets, "prod_changes"), core._PROCESS_CHOICES["Prod-changes"].__contains__, "delegate, direct-on-incident, or ask"),
        ("prod_window_override", core._preference(assets, "prod_window_override"), core._PROCESS_CHOICES["Prod-window-override"].__contains__, "ask or allow"),
        ("retro.default_lane", core._preference(assets, "retro.default_lane", core.RETRO_DEFAULT_LANE), core.RETRO_LANES.__contains__, ", ".join(core.RETRO_LANES)),
        ("retro.upstream_auto", core._preference(assets, "retro.upstream_auto", []),
         lambda value: core._sibling_module("orch_retro_upstream").approved_repos(core, value) is not None,
         "list of owner/repo names"),
        ("retro.max_groups_per_day", core._preference(assets, "retro.max_groups_per_day"), retro["max_groups_per_day"], "positive integer"),
        ("retro.gate_manual_clear_ratio", core._preference(assets, "retro.gate_manual_clear_ratio"), core._RATIO, "number in [0, 1]"),
        ("retro.gate_min_resolved", core._preference(assets, "retro.gate_min_resolved"), core._POSITIVE_INT, "positive integer"),
        ("retro.min_gap_hours", core._preference(assets, "retro.min_gap_hours"), retro["min_gap_hours"], "non-negative integer"),
        ("retro.cap_exempt_severity", core._preference(assets, "retro.cap_exempt_severity"), retro["cap_exempt_severity"], ", ".join(core.RETRO_CAP_EXEMPT)),
        ("retro.bypass_severity", core._preference(assets, "retro.bypass_severity"), retro["bypass_severity"], ", ".join(core.RETRO_BYPASS)),
    )
    board = ((f"board.{key}", value, core._BOARD_OPTIONS[key][1], core._BOARD_OPTIONS[key][2])
             for key, value in core._board_preferences(assets).items())
    surface = ((f"surface.{key}", value, core._PROCESS_MAPS["Surface"][key],
                "boolean" if isinstance(core.SURFACE_DEFAULTS[key], bool) else "positive integer")
               for key, value in core._surface_preferences(assets).items())
    return [f"assets preferences.{key}: expected {expected}" for key, value, valid, expected in (*fields, *board, *surface)
            if (value is not None or key in ("review.signal", "review.legacy_item_refs",
                                            "workspace.base", "workspace.branch_prefix", "workspace.pr_commands", "retro.default_lane", "retro.upstream_auto"))
            and not valid(value)] + core._sibling_module("orch_backlog").preference_errors(core, assets)
