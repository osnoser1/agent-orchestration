"""Load harness assets and resolve the effective provider and model catalog."""

from functools import lru_cache
from importlib.util import module_from_spec, spec_from_file_location
import os
import re


HERE = os.path.dirname(os.path.abspath(__file__))

DEF_CATALOG = os.path.join(HERE, "..", "catalog.yaml")
DEFAULT_LOW_THRESHOLD = 85
DEFAULT_EXHAUSTED_THRESHOLD = 98
DEFAULT_LAND_HOLD_HOURS = 4
DEFAULT_RELATIVE_RESET_LAG_MINUTES = 60
VALID_UI_FALLBACK = ("proceed", "defer", "ask")
VALID_BELOW_TIER = ("stage", "wait", "proceed")
VALID_PAY_PER_USE = ("never", "ask")
VALID_NEW_CONVERSATIONS = ("ask", "allow")
VALID_DESIGN_CHECKPOINTS = ("ask", "delegate")
SERVICE_TIERS = ("default", "fast", "ultrafast")
SERVICE_TIER_POLICIES = ("default", "fast", "fast-when-approved")
ORCH_TIERS_DEFAULT = {0: "T1", 1: "T2", 2: "T3"}
ORCH_EFFORTS = ("none", "low", "medium", "high")
SURFACE_DEFAULTS = {
    "delegate_high_risk": False,
    "orchestrator_min_phases": 3,
    "orchestrator_min_children": 4,
    "orchestrator_min_hours": 4,
    "orchestrator_on_stacked": True,
    "orchestrator_on_other_repo": True,
    "orchestrator_on_owner_steers": True,
}
PREFERENCE_KEYS = (
    "surface.orchestrator_min_phases", "surface.orchestrator_min_children", "surface.orchestrator_min_hours",
    "surface.delegate_high_risk", "surface.orchestrator_on_stacked", "surface.orchestrator_on_other_repo", "surface.orchestrator_on_owner_steers",
    "approved_emergency", "approved_fast", "approvals.reset_drop_margin", "below_tier", "design_checkpoints", "dispatch.verify", "selection.receipt_ttl_hours", "escalation.findings", "escalation.max",
    "context.refresh_tokens", "context.refresh_percent", "exhausted_threshold", "implementer_family", "land_hold_hours", "low_threshold", "new_conversations",
    "orchestrator.ladder", "orchestrator.max_effort", "orchestrator.max_escalations",
    "orchestrator.phase_effort", "orchestrator.unflagged_findings", "pay_per_use",
    "ui_fallback", "usage_cache_ttl_seconds", "usage.flag_unapproved_fast",
    "workspace.root", "workspace.branch_prefix", "workspace.base",
    "plans.warn_blocked_without_friction",
    "board.language", "board.stale_hours", "board.owner_question_reminder_hours", "board.default_repo", "board.reconcile",
    "board.forge_cache_ttl_seconds", "board.forge_batch_size", "board.forge_timeout_seconds", "board.nudge_timezone", "board.thread_id_max_chars", "review.max_rounds", "tick.interval_minutes",
    "tick.max_quiet_ticks", "tick.pr_hold_hours", "tick.signal_timeout_seconds", "tick.stall_minutes",
    "ledger.daily_min_baseline_rows", "ledger.daily_min_ratio", "ledger.daily_timezone", "tick.jitter_seconds",
    "ledger.friction_default_category", "ledger.friction_default_severity", "ledger.rotate_bytes",
    "ledger.retention_enabled", "ledger.retention_days", "ledger.layout", "ledger.usage_rotate_bytes", "ledger.optimistic_attempts",
    "ledger.quota_sample_min_minutes",
    "ledger.usage_enabled", "ledger.usage_source_bytes", "ledger.usage_max_rows",
    "ledger.usage_live_seconds", "ledger.context_unknown_window_ratio", "ledger.session_export_skip_ratio",
    "history.continuation_hours", "history.quality_window_minutes", "history.quality_min_turns", "history.quality_events",
    "handback.auto_classify", "select.count_design_blocks", "select.early_handback_limit", "select.early_handback_window_hours",
    "quota.pacing", "quota.reading_max_age_minutes", "quota.high_risk_reserve_percent", "select.tie_margin",
    "selection.calibration", "selection.calibration_prior_weight", "selection.calibration_half_life_days",
    "selection.calibration_scale_per_pct", "selection.calibration_max_points", "selection.tie_margin",
    "selection.total_max_points", "selection.min_coverage", "selection.calibration_cross_cost",
    "selection.calibration_emergency_surcharge", "selection.calibration_exclude",
    "select.measured_cost.enabled", "select.measured_cost.min_items", "select.measured_cost.window_days",
    "rebalance", "refusal.retries", "refusal.reword_first", "refusal.max_families", "review.attest", "review.signal", "review.stop_on_regression", "worker_self_review",
    "landing.github_check_evidence",
    "review.chain_plan", "review.on_cap", "review.reviewer_runs_ci_suites", "review.warn_red_ci_on_clean",
    "review.block_followups_before_cap", "review.after_cap_blocking", "review.after_cap_nonblocking", "review.max_self_passes",
    "review.cross_family_high_risk", "review.allow_authorized_exception", "review.authorized_exceptions",
    "owner_language", "prod_changes", "prod_remote", "prod_window_override", "report_acks",
    "backlog.signal_dedup_hours", "backlog.auto_signal_threshold", "backlog.blocking_window_days", "backlog.half_life_days", "backlog.weights",
    "retro.default_lane", "retro.upstream_auto", "retro.gate_manual_clear_ratio", "retro.gate_min_resolved", "retro.bypass_severity", "retro.cap_exempt_severity", "retro.max_groups_per_day", "retro.min_gap_hours",
    "relative_reset_lag_minutes", "quota_reset_timezone", "capacity.patterns", "capacity.backoff_minutes", "capacity.decay_minutes",
    "board.close_after_days", "supervision.report_progress", "release.notify", "followups.expire_after_days",
    # Map-valued leaves are opaque to namespace checks. Their value readers
    # and validators own the keys (such as provider IDs, labels, or tiers).
    "board.state_prefixes", "evidence", "history.quality_signals", "ledger.repo_aliases",
    "orchestrator.defaults", "orchestrator.tiers", "refusal.patterns", "refusal.text_patterns",
    "review.legacy_item_refs", "severity_scale", "tick.signals", "tick.stall_minutes_by_work_type",
    "tier_floors", "workspace.pr_commands",
)
COST = {"cheap": 0, "normal": 1, "expensive": 2, "emergency": 3}
POLICY = {"ending": 0, "spend-first": 1, "normal": 2, "preserve": 3}
FLOORS = {"T1": 20, "T2": 40, "T3": 50, "T4": 57}
POOL_ID = re.compile(r"[A-Za-z0-9._/-]+")
VALID_FOLLOWUP_KINDS = ("ui-review", "preferred-review", "resume")
norm = lambda s: re.sub(r"[^a-z0-9]+", "-", str(s).lower()).strip("-")


EFFORT_ORDER = {"none": 0, "low": 1, "medium": 2, "high": 3, "xhigh": 4, "max": 5, "ultra": 6}
_is_int = lambda v: isinstance(v, int) and not isinstance(v, bool)  # noqa: E731


def _load_assets_yaml():
    spec = spec_from_file_location("orch_assets_yaml", os.path.join(HERE, "orch_assets_yaml.py"))
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_yaml = _load_assets_yaml()
load_yaml = _yaml.parse_assets_yaml
_strip = _yaml._strip
_split = _yaml._split
_split_kv = _yaml._split_kv
_unquote_key = _yaml._unquote_key


def load_file(path):
    with open(path, encoding="utf-8") as f:
        return load_yaml(f.read())


def def_assets():
    return os.environ.get("AGENT_ORCHESTRATION_ASSETS") or os.path.expanduser(
        "~/.config/agent-orchestration/assets.yaml"
    )


def _preference(assets, key, default=None):
    if key not in PREFERENCE_KEYS:
        raise KeyError(f"unregistered preference {key!r}")
    return _preference_value(assets, key, default)


def _preference_container(assets):
    return _map(assets).get("preferences")


def _preference_value(assets, key, default=None):
    value = _preference_container(assets)
    for part in key.split("."):
        if not isinstance(value, dict) or part not in value:
            return default
        value = value[part]
    return value


_PREFERENCE_NAMESPACES = tuple(sorted({
    key.rsplit(".", i)[0] for key in PREFERENCE_KEYS for i in range(1, key.count(".") + 1)
}))


def _invalid_preference_namespaces(assets):
    return [path for path in _PREFERENCE_NAMESPACES if (v := _preference_value(assets, path)) is not None and not isinstance(v, dict)]


def _preference_namespace_keys(assets, path):
    """Compare the keys of a closed preference namespace to its registered keys."""
    prefix = path + "." if path else ""
    valid = {key.removeprefix(prefix).partition(".")[0] for key in PREFERENCE_KEYS if key.startswith(prefix)}
    if not valid:
        raise KeyError(f"unregistered preference namespace {path!r}")
    value = _preference_value(assets, path) if path else _preference_container(assets)
    value = {} if value is None else value
    return (value.keys() - valid if isinstance(value, dict) else None), valid, value


def _unknown_preference_keys(assets):
    for path in ("", *_PREFERENCE_NAMESPACES):
        unknown, valid, _ = _preference_namespace_keys(assets, path)
        if unknown:
            yield path, unknown, valid


def _map(value):
    return value if isinstance(value, dict) else {}


class _AssetsReadError(Exception):
    pass


class _AssetsProviderLayoutError(ValueError):
    pass


class _AssetsChoiceError(Exception):
    pass


class _ProvidersShapeDiagnostic(str):
    pass


class _CodexHomeDiagnostic(str):
    pass


class _TierFloorsDiagnostic(str):
    pass


def _only_tier_floor_errors(errors):
    return bool(errors) and all(isinstance(error, _TierFloorsDiagnostic) for error in errors)


def _assets_repair_action(path, errors, fallback):
    if any(isinstance(error, _CodexHomeDiagnostic) for error in errors):
        return f"replace codex probe.home with probe.codex_home in {path}, fix any other reported errors, and rerun"
    if _only_tier_floor_errors(errors):
        return f"fix preferences.tier_floors at the reported location in {path} to map tier names to numbers and rerun"
    if any(isinstance(error, _TierFloorsDiagnostic) for error in errors):
        return fallback
    if any(isinstance(error, _ProvidersShapeDiagnostic) for error in errors):
        return f'in {path}, write providers as a list of mappings ("- id: <provider>") and rerun'
    return fallback


def _print_assets_choice_errors(path, errors):
    for error in errors:
        print(f"error: {error}")
    action = _assets_repair_action(path, errors, f"fix {path} and rerun")
    if _only_tier_floor_errors(errors):
        print(f"action: {action}")
    else:
        print(f"error: {len(errors)} problem(s); action: {action}")


def _provider_choice_errors(path, assets, *, tolerate_unreadable_policy=False):
    providers = _map(assets).get("providers")
    if not isinstance(providers, list):
        return
    fields = {
        "policy": ("normal", (*POLICY, "avoid")),
        "status": ("ok", ("ok", "low", "exhausted")),
        "service_tier": ("default", SERVICE_TIER_POLICIES),
    }
    for index, provider in enumerate(providers):
        if not isinstance(provider, dict):
            continue
        key = provider.get("id", index)
        for field, (default, choices) in fields.items():
            value = provider.get(field, default)
            if field == "policy" and tolerate_unreadable_policy and not isinstance(value, str):
                continue
            if value not in choices:
                yield f"{path}: providers[{key}].{field}: {value!r} not in {'|'.join(choices)}"
        if "efforts" in provider:
            efforts = provider["efforts"]
            if (not isinstance(efforts, list) or not efforts
                    or any(not isinstance(e, str) or e.casefold() not in EFFORT_ORDER for e in efforts)
                    or len({e.casefold() for e in efforts}) != len(efforts)):
                yield f"{path}: providers[{key}].efforts: {efforts!r}; set efforts to a non-empty list of distinct values from {'|'.join(EFFORT_ORDER)}"
        probe = provider.get("probe")
        if isinstance(probe, dict) and "home" in probe:
            home = probe["home"]
            if probe.get("kind") == "codex":
                yield _CodexHomeDiagnostic(f"{path}: providers[{key}].probe.home: replace home with codex_home for codex")
            elif probe.get("kind") != "antigravity" or not isinstance(home, str) or not home.strip():
                yield f"{path}: providers[{key}].probe.home: expected a non-empty path for antigravity"
        limit = provider.get("max_concurrent")
        if limit is not None and (type(limit) is not int or limit < 1):
            yield f"{path}: providers[{key}].max_concurrent: expected a positive integer or null"
        groups = provider.get("groups")
        if isinstance(groups, list):
            for group in groups:
                if isinstance(group, dict) and group.get("name"):
                    policy = group.get("policy", provider.get("policy", "normal"))
                    inherited_unreadable = tolerate_unreadable_policy and "policy" not in group and not isinstance(policy, str)
                    if not inherited_unreadable and policy not in fields["policy"][1]:
                        yield f"{path}: providers[{key}].groups[{group['name']}].policy: {policy!r} not in {'|'.join(fields['policy'][1])}"
                    status = group.get("status", "ok")
                    choices = fields["status"][1]
                    if status not in choices:
                        yield f"{path}: providers[{key}].groups[{group['name']}].status: {status!r} not in {'|'.join(choices)}"

        limit = provider.get("tpm_limit")
        if limit is not None and (type(limit) is not int or limit < 1):
            yield f"{path}: providers[{key}].tpm_limit: expected a positive integer or null"


def _validated_providers(path, assets, errors):
    providers = _map(assets).get("providers")
    # The assets editor writes a bare providers key before any provider is added.
    if providers is None:
        return assets
    if providers == {}:
        return {**assets, "providers": []}
    if not isinstance(providers, list):
        errors.append(_ProvidersShapeDiagnostic(f"{path}: providers: expected a list of mappings; replace it with a list"))
        return {**assets, "providers": []}
    valid = []
    for index, provider in enumerate(providers):
        if isinstance(provider, dict):
            valid.append(provider)
        else:
            errors.append(_ProvidersShapeDiagnostic(f"{path}: providers[{index}]: expected a mapping; replace or remove this entry"))
    return {**assets, "providers": valid} if len(valid) != len(providers) else assets


def _tier_floor_errors(path, assets):
    scopes = [("", assets)]
    scopes.extend((f"harnesses.{name}.", scope) for name, scope in _map(_map(assets).get("harnesses")).items())
    for prefix, scope in scopes:
        floors = _preference(scope, "tier_floors")
        field = f"{path}: {prefix}preferences.tier_floors"
        if floors is None:
            continue
        if not isinstance(floors, dict):
            yield _TierFloorsDiagnostic(f"{field}: expected a mapping")
        else:
            for tier, floor in floors.items():
                if type(floor) not in (int, float):
                    yield _TierFloorsDiagnostic(f"{field}.{tier}: expected a number")


def _parse_assets(text, path, validation_errors=None, *, diagnostics=None):
    assets = load_yaml(text, diagnostics=diagnostics)
    if assets is None:
        return {}
    if isinstance(assets, dict):
        return assets
    error = f"{path}: expected a top-level mapping"
    if validation_errors is None:
        raise _AssetsChoiceError(path, [error])
    validation_errors.append(error)
    return {}


def _read_assets(path, *, validate=False, validation_errors=None, diagnostics=None):
    try:
        with open(path, encoding="utf-8") as fh:
            assets = _parse_assets(fh.read(), path, validation_errors, diagnostics=diagnostics)
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeError) as exc:
        raise _AssetsReadError(path) from exc
    if validate or validation_errors is not None:
        errors = []
        assets = _validated_providers(path, assets, errors)
        if validate != "shape":
            errors.extend(_provider_choice_errors(path, assets, tolerate_unreadable_policy=validation_errors is None))
        if validate not in ("shape", "providers"):
            errors.extend(_tier_floor_errors(path, assets))
        if validation_errors is not None:
            validation_errors.extend(errors)
        elif errors:
            raise _AssetsChoiceError(path, errors)
    return assets


@lru_cache(maxsize=1)
def _harness_config():
    spec = spec_from_file_location("orch_harness", os.path.join(HERE, "orch_harness.py"))
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def effective_asset_view(raw, harness):
    raw = _map(raw)
    if harness or "harnesses" in raw or "providers" in raw:
        view = _harness_config().effective_assets(raw, harness)
        if view._duplicate_id is not None:
            raise _harness_config().DuplicateProviderId(view._duplicate_id)
        return view
    return raw


def _pool_id(assets, pid):
    canonical = getattr(assets, "canonical_provider", None)
    return canonical(pid) if canonical else pid


def _harness_offers(assets, available):
    scope = getattr(assets, "offers", None)
    return scope(available) if scope else list(available)


def _provider_config(assets, pid):
    pid = _pool_id(assets, pid)
    if not isinstance(pid, str):
        return {}
    return next((p for p in (assets or {}).get("providers") or [] if isinstance(_map(p).get("id"), str) and p["id"].casefold() == pid.casefold()), {})


def _infer_probe(p):
    return _harness_config().infer_probe(p)


def _provider_inferred_family(p):
    if p.get("family"):
        return str(p["family"]).strip().lower()
    probe_cfg = p.get("probe") if isinstance(p.get("probe"), dict) else {}
    kind = str(probe_cfg.get("kind") or "").lower()
    pid = str(p.get("id") or "").lower()
    if kind == "claude" or "claude" in pid or "anthropic" in pid:
        return "anthropic"
    if kind == "codex" or "codex" in pid or "openai" in pid:
        return "openai"
    if kind == "antigravity" or "gemini" in pid or "google" in pid:
        return "google"
    return None


def _pool_need(assets, need):
    if isinstance(need, str) and need.lower().startswith("provider:"):
        pid, slash, suffix = need[9:].partition("/")
        if slash:
            return f"provider:{_pool_id(assets, pid)}{slash}{suffix}"
    return need


def _provider_quirk(catalog, assets, provider, field, *, backend=None, family=None):
    pool = _provider_config(assets, provider) or {"id": provider}
    backend = backend or _map(_infer_probe(pool)).get("kind")
    quirks = _map(catalog.get("quirks"))
    driver_family = _provider_inferred_family({"id": backend}) if backend else None
    for key in (provider, _pool_id(assets, provider), backend, driver_family, _provider_inferred_family(pool), family):
        values = _map(quirks.get(key))
        if field in values:
            return values[field]
    return None


def load_catalog_with_local(catalog_path, assets_path):
    cat = load_file(catalog_path)
    local_path = os.path.join(os.path.dirname(os.path.abspath(assets_path)), "catalog.local.yaml")
    if not os.path.exists(local_path):
        return cat
    loc = load_file(local_path)
    if not isinstance(loc, dict):
        return cat
    merged = dict(cat)
    merged["index_versions"] = {
        **(cat.get("index_versions") or {}),
        **(loc.get("index_versions") or {}),
    }
    if "refusal_patterns" in loc:
        base = dict(_map(cat.get("refusal_patterns")))
        extra = loc["refusal_patterns"]
        if isinstance(extra, dict):
            for key, patterns in extra.items():
                previous = base.get(key, [])
                if isinstance(previous, list) and isinstance(patterns, list) and all(isinstance(p, str) for p in previous + patterns):
                    patterns = list(dict.fromkeys(previous + patterns))
                base[key] = patterns
            merged["refusal_patterns"] = base
        else:
            merged["refusal_patterns"] = extra
    if loc.get("emergency_efforts"):
        merged["emergency_efforts"] = list(
            dict.fromkeys((cat.get("emergency_efforts") or []) + list(loc.get("emergency_efforts") or []))
        )
    if "quirks" in loc:
        merged["quirks"] = {**_map(cat.get("quirks")), **loc["quirks"]} if isinstance(loc["quirks"], dict) else loc["quirks"]
    by_id = {}
    order = []
    for m in (cat.get("models") or []):
        k = norm(m["id"])
        by_id[k] = m
        order.append(k)
    for m in (loc.get("models") or []):
        k = norm(m["id"])
        if k not in by_id:
            order.append(k)
        else:
            prev = by_id[k]
            if "coordinator" in prev and "coordinator" not in m:
                m = {**m, "coordinator": prev["coordinator"]}
        by_id[k] = m
    merged["models"] = [by_id[k] for k in order]
    return merged


def _model_keys(mid, model_obj=None):
    """Normalised spellings of a model: the given id plus the catalog id, name, and aliases."""
    keys = {norm(mid)}
    if isinstance(model_obj, dict):
        for k in [model_obj.get("id"), model_obj.get("name")] + list(model_obj.get("aliases") or []):
            if k:
                keys.add(norm(k))
    return keys


def _catalog_model_resolver(catalog):
    """Resolve each spelling from longest to shortest, returning the model and whether the match was ambiguous."""
    exact = {m["id"]: m for m in (catalog or {}).get("models") or [] if m.get("id")}
    spellings = {}
    for mid, model in exact.items():
        for key in _model_keys(mid, model):
            spellings.setdefault(key, {})[mid] = model

    def resolve(raw, *, allow_prefixes=True):
        raw = raw.strip()
        head = raw.split(maxsplit=1)[0] if raw else ""
        suffixes = (raw[i + 1:] for i, ch in enumerate(head) if ch in ":/") if allow_prefixes else ()
        for spelling in (raw, *suffixes):
            if spelling in exact:
                return exact[spelling], False
            matches = spellings.get(norm(spelling))
            if matches:
                return (next(iter(matches.values())), False) if len(matches) == 1 else (None, True)
        return None, False

    return resolve


def _resolve_offer_model(resolve, mid, pool):
    """Suffix-only matches require a configured pool before they are eligible to dispatch."""
    model, ambiguous = resolve(mid)
    suffix_match = model is not None and resolve(mid, allow_prefixes=False)[0] is None
    return (None if suffix_match and not pool else model), ambiguous, suffix_match


def _catalog_family(catalog, value):
    if not isinstance(value, str) or not (family := value.strip().lower()):
        return None
    families = {str(model.get("family") or "").lower() for model in catalog.get("models") or []}
    return family if family in families else None


def _match_catalog_offer(available, resolve, provider, mid):
    """An exact route, or the single offer of the requested catalog model in this provider."""
    offers = {}
    provider_key = provider.casefold()
    for pair in available:
        advertised, _, raw = pair.partition(":")
        if advertised.casefold() != provider_key:
            continue
        raw = raw.strip()
        if advertised == provider or raw not in offers:
            offers[raw] = pair
    if mid in offers:
        return offers[mid], False
    model, ambiguous = resolve(mid, allow_prefixes=False)
    if not model:
        return None, ambiguous
    matches = [pair for raw, pair in offers.items() if resolve(raw)[0] == model]
    return (matches[0], False) if len(matches) == 1 else (None, len(matches) > 1)


def model_group(p, mid, model_obj=None):
    groups = (p or {}).get("groups")
    if not isinstance(groups, list) or not groups:
        return None
    keys = _model_keys(mid, model_obj)
    for g in groups:
        if not isinstance(g, dict) or g.get("unprobed"):
            continue
        models = g.get("models")
        if isinstance(models, list) and models:
            if any(norm(gm) in keys for gm in models):
                return g
        elif g.get("name") and norm(g["name"]) in keys:
            return g
    return None


def unreadable_groups(p):
    raw = (p or {}).get("groups")
    if raw is None:
        return False
    if not isinstance(raw, list):
        return True
    for candidate in raw:
        if not isinstance(candidate, dict):
            return True
        models = candidate.get("models")
        if models is not None and (not isinstance(models, list) or any(not isinstance(m, str) for m in models)):
            return True
    return False


def model_policy(p, mid=None, model_obj=None, group=None):
    groups = []
    unreadable = False
    if mid:
        keys = _model_keys(mid, model_obj)
        raw_groups = (p or {}).get("groups")
        # Groups or model lists that cannot be read may cover this model: fail closed.
        unreadable = unreadable_groups(p)
        for candidate in raw_groups if isinstance(raw_groups, list) else ():
            if not isinstance(candidate, dict):
                continue
            raw_models = candidate.get("models")
            models = raw_models if isinstance(raw_models, list) else []
            if (raw_models is not None and not isinstance(raw_models, list)) or any(
                    not isinstance(model, str) for model in models):
                continue
            if any(norm(model) in keys for model in models) or (not models and norm(candidate.get("name")) in keys):
                groups.append(candidate)
    if group is not None:
        groups.append(group)
    policies = [_harness_config().group_policy(p, candidate) for candidate in groups] or [_harness_config().group_policy(p)]
    if unreadable:
        policies.append("avoid")
    return _harness_config().restrictive_policy(policies)


def _show_entry(pair):
    """An --available entry on one output line: control characters escaped."""
    return pair if pair.isprintable() else repr(pair)


def bad_available_entries(pairs, catalog=None):
    """Reject malformed `provider:model` pairs. Allow whitespace inside a model's display name."""
    known = set(_catalog_name_map(catalog)) if catalog else set()
    resolve = _catalog_model_resolver(catalog)
    bad = []
    for pair in pairs:
        prov, sep, mid = pair.partition(":")
        mid = mid.strip()
        extra = mid.split()[1:]
        joined = any(":" in t or norm(t) in known for t in extra) and not any(resolve(mid))
        if not sep or not prov or any(ch.isspace() for ch in prov) or not mid or ";" in pair or not pair.isprintable() or joined:
            bad.append(pair)
    return bad


def resolve_implementer(catalog, impl_id):
    """Catalog model for `--implementer`: a model id, name, or alias, optionally prefixed `provider:` or `provider/`
    and suffixed `@ effort` as select prints it. Longer candidates win, so a slash model id beats its last segment."""
    base = re.sub(r"\s*@\s*\S+$", "", impl_id.strip())
    return _catalog_model_resolver(catalog)(base)[0]


def suggest_review_model(catalog, value):
    """Suggest a model only when a complete sequence of name tokens identifies one catalog entry."""
    value = re.sub(r"\s*@\s*\S+$", "", value.strip())
    query = norm(value)
    if len(query) < 3 or not re.search(r"[a-z]", query):
        return None
    matches = {
        model["id"] for model in catalog.get("models", [])
        if any(f"-{query}-" in f"-{key}-" for key in _model_keys(model["id"], model))
    }
    return next(iter(matches)) if len(matches) == 1 else None


def _implementer_provider(catalog, impl_id, available, model):
    base = re.sub(r"\s*@\s*\S+$", "", impl_id.strip())
    resolve = _catalog_model_resolver(catalog)
    offered = [(prov, mid.strip()) for pair in available for prov, _, mid in [pair.partition(":")]
               if resolve(mid)[0] == model]
    explicit = {p for p, mid in offered if base in (f"{p}:{mid}", f"{p}/{mid}")}
    if explicit:
        return next(iter(explicit)) if len(explicit) == 1 else None
    matching = {p for p, mid in offered if base == mid}
    if matching:
        return next(iter(matching)) if len(matching) == 1 else None
    keys = _model_keys(model["id"], model)
    if norm(base) not in keys:
        prov, _, mid = base.partition(":" if ":" in base else "/")
        if resolve(mid)[0] == model:
            return prov
    providers = {p for p, _ in offered}
    return next(iter(providers)) if len(providers) == 1 else None


def _rung_model(catalog, mid):
    """Catalog model for a model id, name, or alias, or None."""
    return _catalog_model_resolver(catalog)(mid)[0]


def _catalog_name_map(catalog):
    by_norm = {}
    for m in (catalog or {}).get("models") or []:
        mid = m.get("id")
        if not mid:
            continue
        by_norm[norm(mid)] = mid
        if m.get("name"):
            by_norm[norm(m["name"])] = mid
        for alias in (m.get("aliases") or []):
            if alias:
                by_norm[norm(alias)] = mid
    return by_norm


def check_available_notes(catalog, assets_path, loaded_assets, available):
    """`(reason, item, "[note] ...")` for assets, local-catalog, and followup entries the harness's discovery does not offer."""
    names = _catalog_name_map(catalog)
    resolve = _catalog_model_resolver(catalog)

    def canon(x):
        model, _ = resolve(x)
        return norm(model["id"] if model else x)

    notes = []
    avail_models = {}
    pairs = [x.strip() for x in available.split(",") if x.strip()]
    bad = set(bad_available_entries(pairs, catalog))
    for pair in pairs:
        prov, sep, mid = pair.partition(":")
        if pair in bad:
            shown = _show_entry(pair)
            notes.append(("--available entry is not provider:model; ignored", shown, f"[note] --available entry {shown} is not provider:model; ignored"))
            continue
        avail_models.setdefault(norm(prov), set()).add(canon(mid))
    all_models = set().union(*avail_models.values()) if avail_models else set()
    for p in (loaded_assets or {}).get("providers") or []:
        if isinstance(p, dict) and p.get("id") and norm(p["id"]) not in avail_models:
            notes.append(("assets provider has no available model in --available", p["id"], f"[note] assets provider {p['id']} has no available model in --available"))
    local_path = os.path.join(os.path.dirname(os.path.abspath(assets_path)), "catalog.local.yaml")
    loc = load_file(local_path) if os.path.exists(local_path) else None
    for m in (loc.get("models") or []) if isinstance(loc, dict) else []:
        if isinstance(m, dict) and m.get("id") and canon(m["id"]) not in all_models:
            notes.append(("catalog.local.yaml model is not in the available list", m["id"], f"[note] catalog.local.yaml model {m['id']} is not in the available list"))
    for fu in (loaded_assets or {}).get("followups") or []:
        if not isinstance(fu, dict) or not fu.get("needs"):
            continue
        need = str(fu["needs"]).strip()
        if need.lower().startswith("provider:"):
            parts = [x.strip() for x in need[len("provider:"):].split("/") if x.strip()]
            if len(parts) not in (2, 3):
                continue
            models = avail_models.get(norm(parts[0]))
            missing = models is None or (norm(parts[-1]) in names and canon(parts[-1]) not in models)
        else:
            missing = norm(need) in names and canon(need) not in all_models
        if missing:
            notes.append(("followup needs a model that is not available", f"{fu.get('ref', '')} (needs {need})", f"[note] followup {fu.get('ref', '')} needs {need}, which is not available"))
    return notes


def _parse_orch_tier_key(k):
    if isinstance(k, bool):
        return None
    if isinstance(k, int) and k in (0, 1, 2):
        return k
    if isinstance(k, str) and k.strip() in ("0", "1", "2"):
        return int(k.strip())
    return None


def _orchestrator_prefs(assets):
    """Return `(cfg, notes)` for `preferences.orchestrator` with safe defaults and clamping."""
    notes, tiers, defaults = [], dict(ORCH_TIERS_DEFAULT), {}
    configured_tiers = _preference(assets, "orchestrator.tiers")
    if isinstance(configured_tiers, dict):
        for k, v in configured_tiers.items():
            ik = _parse_orch_tier_key(k)
            if ik is not None and isinstance(v, str) and v in FLOORS:
                tiers[ik] = v
    max_effort = "high"
    configured_effort = _preference(assets, "orchestrator.max_effort")
    if configured_effort is not None:
        if isinstance(configured_effort, str) and configured_effort in ORCH_EFFORTS:
            max_effort = configured_effort
        else:
            notes.append(f"preferences.orchestrator.max_effort: value {configured_effort!r} invalid or above high -> capped at high")
    configured_defaults = _preference(assets, "orchestrator.defaults")
    if isinstance(configured_defaults, dict):
        for k, v in configured_defaults.items():
            if not isinstance(k, str) or not k.strip():
                continue
            if not isinstance(v, str) or v not in ORCH_EFFORTS:
                notes.append(f"preferences.orchestrator.defaults[{k}]: invalid effort {v!r} -> ignored")
            elif EFFORT_ORDER[v] > EFFORT_ORDER[max_effort]:
                notes.append(f"preferences.orchestrator.defaults[{k}]: {v!r} exceeds max_effort {max_effort} -> capped at {max_effort}")
                defaults[k.strip()] = max_effort
            else:
                defaults[k.strip()] = v
    esc = _preference(assets, "orchestrator.max_escalations")
    max_escalations = esc if isinstance(esc, int) and not isinstance(esc, bool) and 0 <= esc <= 3 else 2
    lad = _preference(assets, "orchestrator.ladder")
    ladder = list(lad) if isinstance(lad, list) and lad else "auto"
    unf = _preference(assets, "orchestrator.unflagged_findings")
    return {
        "tiers": tiers, "max_effort": max_effort, "defaults": defaults, "max_escalations": max_escalations, "ladder": ladder,
        "unflagged_findings": unf if _is_int(unf) and unf >= 1 else 3,
        "phase_effort": "on" if _preference(assets, "orchestrator.phase_effort") == "on" else "off",
    }, notes


def _escalation_prefs(assets):
    """`preferences.escalation` for workers with defaults: `findings` (trigger threshold, >= 1) and `max` (cap, 0..3)."""
    f = _preference(assets, "escalation.findings")
    m = _preference(assets, "escalation.max")
    return {"findings": f if _is_int(f) and f >= 1 else 3, "max": m if _is_int(m) and 0 <= m <= 3 else 2}


def _surface_preferences(assets):
    return {
        "delegate_high_risk": _preference(assets, "surface.delegate_high_risk"),
        "orchestrator_min_phases": _preference(assets, "surface.orchestrator_min_phases"),
        "orchestrator_min_children": _preference(assets, "surface.orchestrator_min_children"),
        "orchestrator_min_hours": _preference(assets, "surface.orchestrator_min_hours"),
        "orchestrator_on_stacked": _preference(assets, "surface.orchestrator_on_stacked"),
        "orchestrator_on_other_repo": _preference(assets, "surface.orchestrator_on_other_repo"),
        "orchestrator_on_owner_steers": _preference(assets, "surface.orchestrator_on_owner_steers"),
    }


def _board_preferences(assets):
    return {
        "language": _preference(assets, "board.language"),
        "close_after_days": _preference(assets, "board.close_after_days"),
        "stale_hours": _preference(assets, "board.stale_hours"),
        "owner_question_reminder_hours": _preference(assets, "board.owner_question_reminder_hours"),
        "state_prefixes": _preference(assets, "board.state_prefixes"),
        "default_repo": _preference(assets, "board.default_repo"),
        "reconcile": _preference(assets, "board.reconcile"),
        "forge_cache_ttl_seconds": _preference(assets, "board.forge_cache_ttl_seconds"),
        "forge_batch_size": _preference(assets, "board.forge_batch_size"),
        "forge_timeout_seconds": _preference(assets, "board.forge_timeout_seconds"),
        "nudge_timezone": _preference(assets, "board.nudge_timezone"),
        "thread_id_max_chars": _preference(assets, "board.thread_id_max_chars"),
    }
