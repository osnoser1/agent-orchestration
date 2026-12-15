"""Service-tier observations and corrective actions."""

import json, os, re
import shlex
from datetime import timedelta
from functools import lru_cache


def _emergency_access(core, catalog, assets, model, provider, now, *, allow_approved=True):
    """Whether a model is eligible and which emergency efforts still need approval."""
    emergency = core._emergency_efforts(catalog)
    if model is None:
        return False, emergency
    if not allow_approved:
        return model.get("cost") != "emergency", emergency
    model_id = model["id"]
    pool = core._pool_id(assets, provider)

    def matches(target):
        if target.endswith(":*"):
            return provider and core._pool_id(assets, target.removesuffix(":*")) == pool
        return target.rsplit("@", 1)[0] == model_id

    approved = core._active_approvals(catalog, assets, "approved_emergency", now, provider=provider, matches=matches)
    if model_id in approved or any(target.endswith(":*") for target in approved):
        return True, set()
    if model.get("cost") == "emergency":
        return False, emergency
    return True, {e for e in emergency if f"{model['id']}@{e}" not in approved}


def _fast_multiplier(core, catalog, assets, provider, now):
    pool, _, _ = core.provider_state(assets, provider, now)
    backend = core._map(core._infer_probe(pool or {"id": provider})).get("kind")
    quirks = core._map((catalog or {}).get("quirks"))
    for key in (provider, core._pool_id(assets, provider), backend):
        value = core._map(quirks.get(key)).get("fast_quota_multiplier")
        if _valid_fast_multiplier(value):
            return value
    return None


def _granted_tier(core, catalog, assets, provider, now, *, allow_unknown_context=False):
    pool = core._pool_id(assets, provider)
    tiers = {tier for _, tier in core._active_grants(
        catalog, assets, "approved_fast", now, provider=provider,
        matches=lambda target: pool == core._pool_id(assets, target), allow_unknown_context=allow_unknown_context,
    )}
    if core._provider_config(assets, provider).get("service_tier") == "fast":
        tiers.add("fast")
    return max(tiers, key=core.SERVICE_TIERS.index, default="default")


def _has_conditional_fast_grant(core, assets, provider):
    entries = core._preference(assets, "approved_fast", [])
    pool = core._pool_id(assets, provider)
    return isinstance(entries, list) and any(
        isinstance(entry, dict) and "when" in entry and isinstance(entry.get("target"), str)
        and core._pool_id(assets, entry["target"]) == pool for entry in entries
    )


def _fast_approved(core, catalog, assets, provider, now=None, tier="fast", *, allow_unknown_context=False):
    tiers = {"priority": "fast", "fast": "fast", "ultrafast": "ultrafast"}
    tier = tiers.get(tier.strip().casefold()) if isinstance(tier, str) else None
    if tier is None:
        return False
    granted = _granted_tier(core, catalog, assets, provider, now, allow_unknown_context=allow_unknown_context)
    return core.SERVICE_TIERS.index(tier) <= core.SERVICE_TIERS.index(granted)


def _is_fast_tier(core, catalog, assets, provider, tier, *, backend=None, family=None):
    names = core._provider_quirk(catalog, assets, provider, "standard_service_tiers", backend=backend, family=family)
    if not isinstance(tier, str) or not tier.strip():
        return False
    standard = names if isinstance(names, list) else ("default", "standard", "auto")
    return tier.strip().casefold() not in {name.casefold() for name in standard if isinstance(name, str)}


def _native_tier_pools(core, assets, source):
    pools = [p for p in core._map(assets).get("providers") or []
             if core._map(core._infer_probe(core._map(p))).get("kind") == source and core._map(p).get("id")]
    return pools or [{"id": source, "probe": {"kind": source}}]


def _native_usage_provider(core, assets, source, path):
    if source not in ("codex", "claude"):
        return None
    pools = _native_tier_pools(core, assets, source)
    if len(pools) == 1:
        return pools[0]["id"]
    if path is None and source == "claude":
        path = os.path.join(core._harness_config().probe_account_home({}, source), "projects")
    if path:
        path = os.path.realpath(os.path.expanduser(path))
        matches = []
        directory = "sessions" if source == "codex" else "projects"
        for pool in pools:
            home = core._harness_config().probe_account_home(core._map(core._infer_probe(pool)), source)
            root = os.path.realpath(os.path.join(home, directory))
            if path == root or path.startswith(root + os.sep):
                matches.append(pool["id"])
        if len(matches) == 1:
            return matches[0]
    return None


def _configured_codex_tier(core, handle):
    try:
        import tomllib
    except ImportError:  # Python 3.9–3.10: recognize simple root and profile assignments.
        config, profiles, scope = {}, {}, None
        for line in handle.read().decode("utf-8").splitlines():
            if line.lstrip().startswith("["):
                match = re.fullmatch(r'\s*\[profiles\.(?:"([^"]+)"|([\w-]+))\]\s*(?:#.*)?', line)
                scope = profiles.setdefault(match[1] or match[2], {}) if match else None
                if scope is None:
                    scope = {}
            elif match := re.fullmatch(r"""\s*(profile|service_tier)\s*=\s*(["'])([\w-]+)\2\s*(?:#.*)?""", line):
                (config if scope is None else scope)[match[1]] = match[3]
        config["profiles"] = profiles
    else:
        config = tomllib.load(handle)
    profile = config.get("profile")
    if isinstance(profile, str):
        selected = core._map(core._map(config.get("profiles")).get(profile))
        if "service_tier" in selected:
            label = profile if profile.isprintable() else ascii(profile)[1:-1]
            return f"profiles.{core._shown(label, 50)}.service_tier", selected["service_tier"]
    return "service_tier", config.get("service_tier")


def _fast_provider_defaults(core, catalog, assets):
    for backend, filename, field, standard in (
        ("codex", "config.toml", "service_tier", "default"),
        ("claude", "settings.json", "fastMode", "false"),
    ):
        for pool in _native_tier_pools(core, assets, backend):
            provider = pool["id"]
            home = core._harness_config().probe_account_home(core._map(core._infer_probe(pool)), backend)
            path = os.path.abspath(os.path.join(home, filename))
            try:
                with open(path, "rb") as handle:
                    if backend == "codex":
                        config_field, tier = _configured_codex_tier(core, handle)
                    else:
                        config_field = field
                        tier = "fast" if core._map(json.load(handle)).get(field) is True else None
            except (OSError, ValueError, RecursionError):
                continue
            if _is_fast_tier(core, catalog, assets, provider, tier, backend=backend):
                yield provider, path, config_field, standard, tier


def _fast_default_actions(core, catalog, assets, now, defaults=None):
    if defaults is None:
        defaults = _fast_provider_defaults(core, catalog, assets)
    approvals = list(core._approval_entries(catalog, "approved_fast", core._preference(assets, "approved_fast", [])))
    actions, notes = [], []
    for provider, path, field, standard, tier in defaults:
        grants = [until for _, target, until, _ in approvals
                  if target and core._pool_id(assets, target) == core._pool_id(assets, provider)]
        label = core._shown(provider, 70)
        location = shlex.quote(ascii(path)[1:-1] if not path.isprintable() else path)
        if len(location) > 140:
            location = f"<{os.path.basename(path)} for {label}>"
        deadlines = [until for until in grants if isinstance(until, core.datetime)]
        expiry = max(deadlines, default=None)
        if _fast_approved(core, catalog, assets, provider, now, tier):
            grant = (f"; approval {label} expires {expiry.isoformat()}"
                     if expiry and not _fast_approved(core, catalog, assets, provider, tier=tier) else "")
            value = core._shown(tier.strip(), 48) if tier.isprintable() else "<fast tier>"
            notes.append(f"note: {location} sets {value} globally{grant}; apply fast per dispatch instead")
            continue
        reason = (f"approval for {label} expired at {expiry.isoformat()}"
                  if expiry else f"unapproved fast tier for {label}")
        actions.append(f"restore {location} {field} to {standard} ({reason})")
    for line in core._capped(list(dict.fromkeys(notes))):
        print(line)
    return actions


def _valid_fast_multiplier(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and 0 < value < float("inf")


def _service_tier(core, catalog, assets, provider, now, model=None, advisories=None):
    pool, _, _ = core.provider_state(assets, provider, now)
    if pool.get("service_tier") not in ("fast", "fast-when-approved"):
        return "default", 1
    tier = _granted_tier(core, catalog, assets, provider, now)
    if tier == "default":
        return tier, 1
    option = core._provider_quirk(catalog, assets, provider, "t3_tier_option")
    multiplier = _fast_multiplier(core, catalog, assets, provider, now) if tier == "fast" else None
    supported = core._map(model).get("service_tiers", ("default", "fast"))
    exposed = multiplier or option
    if exposed and isinstance(supported, (list, tuple)) and tier in supported:
        return tier, multiplier
    if advisories is not None:
        advisories.append(f"advisory: {provider}/{model['id']} does not expose {tier}; use service_tier=default")
    return "default", 1


def _flag_unapproved_fast(core, assets, policy):
    return core._process_option(core._map(policy.get("Usage")), "flag_unapproved_fast",
                           core._preference(assets, "usage.flag_unapproved_fast"), True, core._BOOL)


def _print_tier_actions(core, actions, *, then=None):
    actions = list(dict.fromkeys(actions))
    if len(actions) == 1:
        decision = actions[0]
        if then and len(f"action: {decision}; then {then}") > core.PLAN_LINE_MAX:
            print("next: " + then)
            then = None
        core._action(decision + (f"; then {then}" if then else ""))
    else:
        for line in core._capped(["note: " + action for action in actions]):
            print(line)
        if then:
            print("next: " + then)
        core._action("apply the service-tier changes listed above" + ("; then follow the next step" if then else ""))


def _tier_observations(core, module, rows, now, *, active, history):
    observations, latest = {}, {}
    for row in rows:
        thread, tier = row.get("tier_thread"), row.get("service_tier")
        if not (isinstance(thread, str) and module.RUN_ID.fullmatch(thread)
                and isinstance(tier, str) and tier.strip()):
            continue
        if not history and thread not in active:
            continue
        observed = (module._stamp(row.get("observed_at")) or module._stamp(row.get("tier_observed_at"))
                    or core._ts(row) or now)
        if thread not in latest or observed >= latest[thread][0]:
            latest[thread] = (observed, row)
        if history:
            observations[len(observations)] = (observed, row)
    return observations, latest


def _tier_context(core, assets, resolve_model, row):
    source = row.get("source")
    backend = source if source in ("codex", "claude") else None
    provider = row.get("provider")
    family = None
    if isinstance(provider, str) and core.POOL_ID.fullmatch(provider):
        providers = [provider]
        if source == "t3" and not core._provider_config(assets, provider):
            driver = row.get("provider_driver")
            if isinstance(driver, str):
                backend = driver
            model = row.get("model") or row.get("requested_model")
            if isinstance(model, str):
                family = core._map(resolve_model(model)[0]).get("family")
    elif backend:
        providers = [pool["id"] for pool in _native_tier_pools(core, assets, backend)]
    else:
        providers = []
    return providers, backend, family


def _tier_selection_lookup(core, module, ledger, assets, plans_dir, board, fallback_repo):
    aliases = core._repo_aliases(assets)
    by_ref, by_run = {}, {}
    for _, entry in core._ledger.backend(ledger).iter_entries():
        if entry.get("event") != "select" or (stamp := core._ts(entry)) is None:
            continue
        if ref := core._ledger_ref_key(entry.get("ref")):
            by_ref.setdefault(ref, []).append((stamp, entry))
        if isinstance(run := entry.get("worker_run", entry.get("run_id")), str) and core._runs.key(run):
            for source in module.SOURCES:
                by_run[module._run_key(source, run)] = entry

    @lru_cache(maxsize=None)
    def attribution(source):
        return core._sibling_module("orch_usage_commands")._usage_attribution(core, plans_dir, source, board, aliases)

    def lookup(row, observed):
        if isinstance(usage_key := row.get("run_key"), str) and usage_key in by_run:
            return by_run[usage_key]
        source = row.get("source")
        role, ref, repo = attribution(source if isinstance(source, str) else None)(row["tier_thread"])
        role = row.get("role") if row.get("role") in core.VALID_ROLES else role
        if role not in core.VALID_ROLES:
            # Without a known role, another role's selection on the same ref must not lend its context.
            return {}
        ref = core._ledger_ref_key(row.get("ref")) or ref
        repo = core._alias_repo(row.get("repo"), aliases) or repo or core._alias_repo(fallback_repo, aliases)
        candidates = [(stamp, entry) for stamp, entry in by_ref.get(ref, ()) if stamp <= observed
                      and core._entry_role(entry) == role
                      and (repo is None or core._alias_repo(entry.get("repo"), aliases) == repo)]
        scopes = {(core._alias_repo(entry.get("repo"), aliases), core._entry_role(entry)) for _, entry in candidates}
        return max(reversed(candidates), key=lambda candidate: candidate[0])[1] if len(scopes) == 1 else {}

    return lookup


def _tier_approvals(core, catalog, assets, providers, time, row, selection, historical_usage):
    context = {}
    if selection is not None:
        choices = {"role": core.VALID_ROLES, "complexity": tuple(core.TIER), "risk": tuple(core.TIER["standard"])}
        context = {field: value if (value := selection.get(field)) in valid else None for field, valid in choices.items()}
        assets = core._approval_context(assets, **context, historical_usage=historical_usage)
    tier = row["service_tier"]
    approved = [_fast_approved(core, catalog, assets, provider, time, tier) for provider in providers]
    possible = selection is not None and not any(approved) and any(
        _fast_approved(core, catalog, assets, provider, time, tier, allow_unknown_context=True) for provider in providers
    )
    return approved, possible


def _tier_run_actions(core, rows, ledger, catalog, assets, now, *, active, plans_dir, board, history=False, repo=None):
    module = core._usage_module()
    observations, latest = _tier_observations(core, module, rows, now, active=active, history=history)

    resolve_model = core._catalog_model_resolver(catalog)

    def is_fast(row, providers, backend, family):
        return bool(providers) and all(_is_fast_tier(core, catalog, assets, p, row["service_tier"],
                                                    backend=backend, family=family) for p in providers)

    selection_lookup = None

    @lru_cache(maxsize=1)
    def quota_usage():
        return core._sibling_module("orch_outcomes").quota_usage_lookup(core, ledger)

    def approvals(row, observed, providers, time):
        nonlocal selection_lookup
        selection = None
        if any(_has_conditional_fast_grant(core, assets, provider) for provider in providers):
            if selection_lookup is None:
                selection_lookup = _tier_selection_lookup(core, module, ledger, assets, plans_dir, board, repo)
            selection = selection_lookup(row, observed)
        start = module._stamp(row.get("tier_observed_at"))
        return _tier_approvals(core, catalog, assets, providers, time, row, selection, lambda provider: quota_usage()(provider, start))

    actions, friction, affected = {}, {}, {}
    ambiguous = 0
    for observed, row in reversed(list((observations if history else latest).values())):
        thread = row["tier_thread"]
        tiers = _tier_context(core, assets, resolve_model, row)
        if not is_fast(row, *tiers):
            continue
        providers = tiers[0]
        start = module._stamp(row.get("tier_observed_at"))
        # A grant that expires at the terminal event still covered the entire run.
        approval_time = observed - timedelta(microseconds=1) if start and start < observed else observed
        approved, possible = approvals(row, observed, providers, approval_time if history else now)
        if possible or any(approved):
            ambiguous += possible or not all(approved)
            continue
        key = module.thread_key(thread)
        affected[key] = affected.get(key, 0) + 1
        if key in friction:
            continue
        if thread in active:
            current_observed, current = latest[thread]
            current_tiers = _tier_context(core, assets, resolve_model, current)
            if is_fast(current, *current_tiers):
                current_approved, current_possible = approvals(current, current_observed, current_tiers[0], now)
                if not (any(current_approved) or current_possible):
                    actions[key] = f"switch {shlex.quote(thread)} to default; check the provider's default config"
        entry = {"event": "friction", "ts": now.isoformat(timespec="seconds"),
                 "category": "tool-economy", "severity": "P2", "failure_class": "unapproved-fast-tier",
                 "component": core._ledger.SKILL_COMPONENT,
                 "thread_key": key, "note": "Observed fast service tier without a matching active approval."}
        if label := (row.get("repo") or repo):
            entry["repo"] = label
        if isinstance(ref := row.get("ref"), str):
            entry["ref"] = core._clean_ref(ref)
        friction[key] = entry
    if ambiguous:
        print(f"note: {ambiguous} fast run(s) have ambiguous provider approval; run orch.py probe before dispatch "
              "and record the provider and selection context with orch.py log")
    new = set()
    if friction:
        try:
            new = core._append_tier_friction(ledger, friction)
        except (OSError, UnicodeError):
            print("note: restore ledger write access to record service-tier friction")
    if history:
        actions = {key: action for key, action in actions.items() if key in new}
        past = affected.keys() - actions.keys()
        if past:
            print(f"note: {sum(affected[key] for key in past)} past unapproved fast run(s) "
                  f"on {len(past)} thread(s)")
    return list(actions.values())


def _tick_tier_actions(core, a, assets_path, options, now, active, repo=None):
    assets, policy = options["tier_assets"], options["tier_policy"]
    catalog = core.load_catalog_with_local(core._opt_str(a, "catalog") or core.DEF_CATALOG, assets_path)
    actions = _fast_default_actions(core, catalog, assets, now)
    if active and _flag_unapproved_fast(core, assets, policy):
        ledger = options["ledger"]
        actions.extend(_tier_run_actions(core, core._usage_rows(ledger), ledger, catalog, assets, now, active=active,
                                         plans_dir=core._plans_dir(a, assets_path), board=options["board"], repo=repo))
    return actions
