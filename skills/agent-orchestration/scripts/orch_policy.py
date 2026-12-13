"""Effective repository policy and reporting."""

import json
import os
import re


RETRO_CAP_EXEMPT_FIELD = "Retro.cap_exempt_severity"


def _retro_cap_exemption_error(core):
    *choices, last = core.RETRO_CAP_EXEMPT
    return f"{RETRO_CAP_EXEMPT_FIELD}: expected {', '.join(choices)}, or {last}"


def report_retro_cap_config(core, a, root, policy, *, warn_exemption=False, show_error=True):
    command = core._orch_command(a, "policy", "--check", "--repo", root)
    if options := policy.get("retro_unknown_options"):
        unknown = ", ".join(repr(key) for key in sorted(options))
        valid = ", ".join(sorted(core._PROCESS_MAPS["Retro"]))
        core._action(f"remove or correct unknown keys {unknown} in Retro in {policy['source_rel']} "
                     f"(valid keys: {valid}) and run {command}")
        return True
    if RETRO_CAP_EXEMPT_FIELD not in policy["invalid_fields"]:
        return False
    repair = f"fix {RETRO_CAP_EXEMPT_FIELD} in {policy['source_rel']} and run {command}"
    if warn_exemption:
        print(f"warning: {_retro_cap_exemption_error(core)}. {repair}")
        return False
    if show_error:
        print(f"error: {_retro_cap_exemption_error(core)}")
    core._action(repair)
    return True


def _board_options(core, assets, policy):
    local, project = core._board_preferences(assets), core._map(policy.get("Board"))
    options = {key: core._process_option(project, key, local[key], default, valid)
               for key, (default, valid, _) in core._BOARD_OPTIONS.items()}
    options["warn_blocked_without_friction"] = core._preference(assets, "plans.warn_blocked_without_friction", True) is not False
    options["state_prefixes"] = {**core._BOARD_PREFIXES, **options["state_prefixes"]}
    return options


def _signal_map(core, value):
    return isinstance(value, dict) and core._NAMES(list(value)) and all(core._ARGV(argv) for argv in value.values())


class PolicyReadError(Exception):
    pass


def _project_options(core, repo_dir=None, *, strict_review=False):
    selected, loaded = _selected_repo_policy(core, repo_dir or core._default_repo_dir(), check_fs=False)
    if loaded.get("read_error"):
        raise PolicyReadError(selected)
    if strict_review and "Review-options" in loaded["invalid_fields"]:
        raw = loaded["fields"].get("Review-options") or "(invalid or duplicate field)"
        source = loaded["source_path"]
        raise ValueError(f"repair Review-options value {raw!r} in {source}; "
                         f"then run orch.py policy --check --repo-dir {core.shlex.quote(selected)}")
    fields = loaded["parsed"]
    return {key: val for key, val in fields.items() if val is not None}


def _friction_defaults(core, assets, policy):
    category = core._process_option(policy, "friction_default_category", core._preference(assets, "ledger.friction_default_category"), "unknown", core._FRICTION_CATEGORY)
    severity = core._process_option(policy, "friction_default_severity", core._preference(assets, "ledger.friction_default_severity"), "P3", core._FRICTION_SEVERITY)
    return category, severity


def _process_choice(core, policy, key, value, default):
    return policy.get(key, value if value in core._PROCESS_CHOICES[key] else default)


def _worker_self_review(core, assets, policy):
    return _process_choice(core, policy, "Worker-self-review", core._preference(assets, "worker_self_review"), "cheap")


def _review_availability(core, a, available, policy=None):
    paths = [path.replace("\\", "/").removeprefix("./") for path in core._opt_list(a, "paths")]
    excludes = set(core._opt_list(a, "exclude_provider"))
    if paths:
        rules = (policy if policy is not None else _project_options(core)).get("Review-skip", [])
        for provider, glob in rules:
            pattern = core._glob_re(glob.removeprefix("./"))
            if any(pattern.fullmatch(path) for path in paths):
                excludes.add(provider)
    return [pair for pair in available if pair.partition(":")[0] not in excludes]


def _parse_typed_policy(core, key, raw, errors, invalid_fields, retro_unknown_options):
    invalid_options = set()
    value = core._typed_process_field(key, raw, invalid_options=invalid_options)
    if value is not None:
        return value
    invalid_fields.add(key)
    if key == "Retro":
        retro_unknown_options.update(invalid_options - core._PROCESS_MAPS["Retro"].keys())
        if "cap_exempt_severity" in invalid_options:
            invalid_fields.add(RETRO_CAP_EXEMPT_FIELD)
            errors.append(_retro_cap_exemption_error(core))
            return None
    errors.append(f"{key}: invalid value {raw!r} (see references/repo-policy.md)"
                  if key in ("Prod-remote", "Publish-mode")
                  else f"{key}: invalid value (see references/repo-policy.md)")
    return None


def _high_risk_glob_candidates(core, fields):
    return [item for item in core._policy_parser_module._split_policy_items(fields.get("High risk", ""))
            if (not any(c.isspace() for c in item) and not any(c in item for c in ":,{}")
                and not core.POLICY_LINK_RE.search(item))]


def _path_glob_errors(core, fields):
    candidates = []
    candidates.extend(("High risk", item) for item in _high_risk_glob_candidates(core, fields))
    for item in core._policy_parser_module._split_policy_items(fields.get("Review-skip", "")):
        if "->" in item:
            candidates.append(("Review-skip", item.split("->", 1)[1].strip()))
    try:
        lanes = json.loads(fields.get("Retro lanes", "{}"))
        if isinstance(lanes, dict):
            candidates.extend(("Retro lanes", glob) for glob in lanes if glob != "default")
    except (ValueError, RecursionError):
        pass
    errors = [f"{field}: {glob!r}: {reason}" for field, glob in candidates
              if (reason := core._policy_parser_module._path_glob_error(glob))]
    for item in _high_risk_glob_candidates(core, fields):
        if item.startswith("./") and not core._policy_parser_module._path_glob_error(item):
            errors.append(f"High risk: {item!r}: leading ./ is ambiguous")
    for item in core._policy_parser_module._split_policy_items(fields.get("Prod", "")):
        if core._policy_parser_module._negated_glob_class(item):
            errors.append(f"Prod: {item!r}: negated character class; list the allowed characters instead")
    return errors


def _glob_repair_actions(core, fields, source):
    actions = []
    for item in _high_risk_glob_candidates(core, fields):
        if item.startswith("./"):
            normalized = item
            while normalized.startswith("./"):
                normalized = normalized[2:]
            if normalized:
                actions.append(f"in {source}, replace High risk {item!r} with {normalized!r}")
            else:
                actions.append(f"in {source}, remove High risk entry {item!r}")
    for item in core._policy_parser_module._split_policy_items(fields.get("Prod", "")):
        if (group := core._policy_parser_module._negated_glob_class(item)):
            actions.append(f"in {source}, replace {group!r} in Prod {item!r}: list the allowed characters instead")
    return actions


def _load_repo_policy(core, repo_dir, catalog=None, check_links=False, check_fs=True, decode_errors="replace", *, base_tip=None):
    reader = core._base_policy_reader(repo_dir, base_tip) if base_tip is not None else None
    located = core._locate_repo_policy(repo_dir, decode_errors=decode_errors, read_file=reader)
    if located is None:
        return {"found": False, "fields": {}, "parsed": {}, "warnings": [], "errors": [], "invalid_fields": set()}
    source_rel, source_path, sec_lines, loc_warnings, read_err = located
    if read_err is not None:
        return {
            "found": True,
            "source_rel": source_rel,
            "source_path": source_path,
            "fields": {},
            "parsed": {},
            "warnings": loc_warnings,
            "errors": [read_err],
            "invalid_fields": set(),
            "read_error": read_err,
        }
    fields, bullet_warns, errors, invalid_fields = core._parse_policy_bullets(sec_lines)
    glob_errors = _path_glob_errors(core, fields)
    families = {str(m.get("family")).lower() for m in (catalog or {}).get("models", []) if m.get("family")}
    parsed, warnings = {}, list(loc_warnings) + bullet_warns
    retro_unknown_options = set()

    for key, val in fields.items():
        if key == "Models":
            items, w, e = core._parse_models_field(val, families)
            parsed[key] = items
            warnings.extend(w)
            errors.extend(e)
            if check_links:
                for it in items:
                    if it.get("note"):
                        errors.extend(core._check_policy_links(key, it["note"], source_path, repo_dir))
        elif key == "High risk":
            items, w, e = core._parse_high_risk_field(val, repo_dir, check_fs=check_fs)
            if "Retro lanes" in fields:
                for item in items:
                    if item["kind"] == "glob":
                        try:
                            core._glob_re(item["value"].removeprefix("./"))
                        except re.error:
                            e.append(f"High risk: invalid glob {item['value']!r} (see references/repo-policy.md)")
            parsed[key] = items
            warnings.extend(w)
            errors.extend(e)
            if e:
                invalid_fields.add(key)
        elif key == "Known failures":
            items, w, e = core._parse_known_failures_field(val)
            parsed[key] = items
            warnings.extend(w)
            errors.extend(e)
        elif key == "Retro lanes" or (key == "Retro land" and "Retro lanes" in fields):
            parsed[key] = core.parse_retro_policy(key, val)
            if parsed[key] is None:
                errors.append(f"{key}: invalid value (see references/repo-policy.md)")
                invalid_fields.add(key)
        elif key in ("Repo-name", "Review-signal", "Review-skip", "Prod", "Prod-remote", "Owner-language", "Report-acks", "Merged-result check", "Merged-result env") or key in core._PROCESS_MAPS or key in core._PROCESS_CHOICES:
            parsed[key] = _parse_typed_policy(core, key, val, errors, invalid_fields, retro_unknown_options)
        else:
            parsed[key] = val
            if check_links:
                errors.extend(core._check_policy_links(key, val, source_path, repo_dir))

    return {
        "found": True,
        "source_rel": source_rel,
        "source_path": source_path,
        "fields": fields,
        "parsed": parsed,
        "warnings": warnings,
        "errors": errors,
        "invalid_fields": invalid_fields,
        "retro_unknown_options": retro_unknown_options,
        "glob_errors": glob_errors,
    }


def _selected_repo_policy(core, repo_dir, **options):
    """Prefer the selected directory's policy, falling back to the repository root."""
    loaded = _load_repo_policy(core, repo_dir, **options)
    root = core._default_repo_dir(repo_dir)
    if not loaded["found"] and os.path.realpath(root) != os.path.realpath(repo_dir):
        return root, _load_repo_policy(core, root, **options)
    return repo_dir, loaded


def _load_repo_known_failures(core, repo_dir, explicit_repo=False):
    """Load typed `Known failures` from repo policy; keep valid entries even if others fail."""
    notes = []
    if not repo_dir or not os.path.isdir(repo_dir):
        if explicit_repo:
            notes.append(f"repo directory not found: {repo_dir}")
        return [], notes
    selected, loaded = _selected_repo_policy(core, repo_dir, check_fs=False)
    if loaded.get("read_error"):
        raise PolicyReadError(selected)
    located = core._locate_repo_policy(selected)
    if located is None:
        if explicit_repo:
            notes.append(f"no repo policy found in {repo_dir}")
        return [], notes
    _, _, sec_lines, _, read_err = located
    if read_err is not None:
        if explicit_repo:
            notes.append(read_err)
        return [], notes
    fields, _, _, _ = core._parse_policy_bullets(sec_lines)
    val = fields.get("Known failures")
    if not val:
        return [], notes
    items, _, errs = core._parse_known_failures_field(val)
    if errs:
        n = len(errs)
        noun = "entry" if n == 1 else "entries"
        notes.append(f"repo Known failures has {n} invalid {noun}; run orch.py policy")
    known = [(it["compiled"], it["regex"], it["action"]) for it in items]
    return known, notes


def _cap_inline_list(core, key, rendered_items):
    """Render `; `-joined list within CAP items and ~240 chars in compact mode."""
    shown, budget = [], 240
    for it in rendered_items[:core.CAP]:
        next_len = sum(len(x) + 2 for x in shown) + len(it) + len(key) + 2
        if shown and next_len > budget:
            break
        shown.append(it)
    rem = len(rendered_items) - len(shown)
    line = f"{key}: " + "; ".join(shown)
    if rem > 0:
        line += f"; {core._more(rem)}"
    return line


def _fmt_known_failure_item(it):
    act = "rerun" if it["action_kind"] == "rerun" else f"`{it['action']}`"
    return f"/{it['display_regex']}/ => {act}"


def _context_refresh_action(core, a, repo_dir, assets_path, input_tokens):
    window = core._opt_int(a, "context_window")
    if input_tokens < 0 or (window is not None and window <= 0):
        core._action("pass a non-negative input-token count and a positive context-window size")
        return 1
    _, policy = _selected_repo_policy(core, repo_dir, check_fs=False)
    if "Context" in policy["invalid_fields"] or policy.get("read_error"):
        print("warn: context policy unavailable; check it with orch.py policy --check")
    assets = core._assets_at(assets_path)
    options = core._map(policy["parsed"].get("Context"))
    missing = object()
    local = {}
    for key, value, valid in (
        ("refresh_tokens", core._preference(assets, "context.refresh_tokens", missing), core._POSITIVE_INT),
        ("refresh_percent", core._preference(assets, "context.refresh_percent", missing), core._CONTEXT_PERCENT),
    ):
        if value is None or valid(value):
            local[key] = value
        elif value is not missing and (key, value) != ("refresh_tokens", "auto"):
            print(f"warn: invalid context.{key} in assets; check it with orch.py check")
    thresholds = ((key, layer[key]) for layer in (options, local)
                  for key in ("refresh_tokens", "refresh_percent") if key in layer)
    key, value = next(thresholds, ("refresh_percent", core.CONTEXT_REFRESH_PERCENT))
    if value is None:
        core._action("keep context (token threshold disabled; refresh on harness signals)")
        return 0
    if key == "refresh_percent" and window is None:
        if model := core._opt_str(a, "context_model"):
            catalog = core.load_catalog_with_local(core._opt_str(a, "catalog") or core.DEF_CATALOG, assets_path)
            window = core._map(core.resolve_implementer(catalog, model)).get("context_window")
        if not core._POSITIVE_INT(window):
            core._action("keep context (unknown window; pass --context-window or refresh on harness signals)")
            return 0
    threshold = value if key == "refresh_tokens" else (window * value + 99) // 100
    if input_tokens >= threshold:
        core._action(f"refresh context (reached {threshold} input tokens)")
    else:
        core._action(f"keep context (below {threshold} input tokens)")
    return 0


def _publish_mode(core, a, repo_dir, res, requirement):
    if "Publish-mode" in res.get("invalid_fields", set()):
        reasons = [error for error in res["errors"] if "Publish-mode" in error]
        for reason in reasons:
            print(f"error: {res['source_rel']}: {reason}")
        command = core._orch_command(a, "policy", "--check", "--repo", repo_dir)
        fix = "remove duplicate Publish-mode entries and keep one" if any("duplicate" in reason for reason in reasons) else "set Publish-mode to draft+hold, ready+hold, or queue-on-publish"
        core._action(f"edit {res['source_rel']}: {fix}; then run {command}")
        return 1
    if res.get("read_error"):
        return _report_policy_result(core, a, repo_dir, res)
    mode = res["parsed"].get("Publish-mode", "ready+hold" if requirement == "yes" else "queue-on-publish")
    if requirement == "yes" and mode == "queue-on-publish":
        mode = "ready+hold"
        print("note: Publish-mode queue-on-publish overridden because review is required before merge")
    print(f"PUBLISH_MODE: {mode}")
    if res["errors"]:
        return _report_policy_result(core, a, repo_dir, res)
    return 0


def policy_cmd(core, a):
    core._begin(a)
    explicit_repo = core._opt_str(a, "repo")
    repo_dir = os.path.abspath(explicit_repo) if explicit_repo else core._default_repo_dir()
    if not os.path.isdir(repo_dir):
        print(f"error: repo directory not found: {repo_dir}")
        print("error: 1 problem(s); action: proceed with skill defaults and pass an existing path with --repo DIR")
        return 1
    ap = core._opt_str(a, "assets") or core.def_assets()
    if (input_tokens := core._opt_int(a, "context_tokens")) is not None:
        return _context_refresh_action(core, a, repo_dir, ap, input_tokens)
    if core._opt_int(a, "context_window") is not None or core._opt_str(a, "context_model"):
        core._action("use --context-window or --context-model with --context-tokens")
        return 1
    if core._opt_bool(a, "check"):
        diagnostics = []
        assets = core._read_assets(ap, diagnostics=diagnostics)
        if core._assets_check.report_retro_cap_preferences(core, a, ap, assets, diagnostics, active_only=True):
            return 1
    cat_path = core._opt_str(a, "catalog") or core.DEF_CATALOG
    catalog = core.load_catalog_with_local(cat_path, ap) if os.path.exists(cat_path) else {"models": []}
    repo_dir, res = _selected_repo_policy(
        core, repo_dir,
        catalog=catalog,
        check_links=core._opt_bool(a, "check"),
        check_fs=True,
    )
    requirement = core._opt_str(a, "review_required")
    if requirement:
        return _publish_mode(core, a, repo_dir, res, requirement)
    if not res["found"]:
        print("ok: no policy found (defaults apply)")
        return 0

    print(f"policy: {res['source_rel']}")
    fields = res["fields"]
    parsed = res["parsed"]
    for key, raw_val in fields.items():
        val = parsed.get(key)
        if key == "Models" and val:
            if core._FULL:
                print(f"Models ({len(val)}):")
                for it in val:
                    note = f" ({it['note']})" if it.get("note") else ""
                    print(f"  {it['task']} → family:{it['family']}{note}")
            else:
                rendered = [f"{it['task']} → family:{it['family']}" for it in val]
                print(_cap_inline_list(core, "Models", rendered))
        elif key == "High risk" and val:
            if core._FULL:
                print(f"High risk ({len(val)}):")
                for it in val:
                    print(f"  {it['kind']}: {it['value']}")
            else:
                rendered = [
                    it["value"] if it["kind"] == "glob" else f"{it['kind']}:{it['value']}"
                    for it in val
                ]
                print(_cap_inline_list(core, "High risk", rendered))
        elif key == "Known failures" and val:
            if core._FULL:
                print(f"Known failures ({len(val)}):")
                for it in val:
                    print(f"  {_fmt_known_failure_item(it)}")
            else:
                rendered = [_fmt_known_failure_item(it) for it in val]
                print(_cap_inline_list(core, "Known failures", rendered))
        else:
            txt = raw_val
            if not core._FULL and len(txt) > 220:
                txt = txt[:200].rstrip() + " … (rerun with --full)"
            print(f"{key}: {txt}")

    return _report_policy_result(core, a, repo_dir, res)


def _auto_activating_warnings(core, fields, source):
    class_name = core._sibling_module("orch_landing_risk").AUTO_ACTIVATING_CLASS
    for item in core._policy_parser_module._split_policy_items(fields.get("High risk", "")):
        prefix, _, phrase = item.partition(":")
        if prefix == "class" and phrase.strip() == class_name:
            continue
        if re.fullmatch(r"class:\s*auto[-_ ]activat(?:e|ing|ion)", item, re.IGNORECASE):
            yield f"High risk: in {source}, replace {item!r} with 'class:{class_name}'"


def _report_policy_result(core, a, repo_dir, res):
    warnings = list(res["warnings"])
    if core._opt_bool(a, "check"):
        warnings.extend(_auto_activating_warnings(core, res["fields"], res["source_rel"]))
    for line in core._capped([f"warn: {w}" for w in warnings]):
        print(line)
    errs = res["errors"]
    if res.get("glob_errors"):
        for line in core._capped([f"error: {e}" for e in errs]):
            print(line)
        for line in core._capped([f"error: {issue}" for issue in res["glob_errors"]]):
            print(line)
        for repair in core._capped(_glob_repair_actions(core, res["fields"], res["source_rel"])):
            core._action(repair)
        core._action("repair the policy globs: list the allowed characters instead of negated classes and use normalized repo-relative paths, then rerun policy --check")
        return 1
    for line in core._capped([f"error: {e}" for e in errs]):
        print(line)
    if report_retro_cap_config(core, a, repo_dir, res, show_error=False):
        return 1
    if "Publish-mode" in res["invalid_fields"]:
        command = core._orch_command(a, "policy", "--check", "--repo", repo_dir)
        fix = "remove duplicate Publish-mode entries and keep one" if any("duplicate policy key 'Publish-mode'" in error for error in errs) else "set Publish-mode to draft+hold, ready+hold, or queue-on-publish"
        core._action(f"edit {res['source_rel']}: {fix}; then run {command}")
        return 1
    if "Retro" in res["invalid_fields"]:
        command = core._orch_command(a, "policy", "--check", "--repo", repo_dir)
        core._action(f"fix the retro policy in {res['source_rel']} and run {command}")
        return 1
    if errs:
        print(
            f"error: {len(errs)} problem(s); action: proceed with skill defaults for the invalid field(s) "
            "and tell the user once (converting is their call; references/repo-policy.md)"
        )
        return 1
    n = len(res["fields"])
    print(f"ok: policy valid ({n} field{'s' if n != 1 else ''})")
    return 0
