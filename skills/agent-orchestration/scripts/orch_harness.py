"""Resolve harness settings while keeping quota and approvals on shared provider IDs."""

from copy import deepcopy
import os
import re


_HARNESS_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_PROVIDER_ID = re.compile(r"[A-Za-z0-9._/-]+")
_OVERLAY_KEYS = ("providers", "preferences", "routines", "adapters")
_SHARED_APPROVALS = ("approved_emergency", "approved_fast")
_SERVICE_TIERS = ("default", "fast", "fast-when-approved")
_SNAPSHOT_ADAPTERS = ("codex", "t3")
DISPATCH_ADAPTERS = ("t3", "claude", "codex", "normalized")
def restrictive_policy(policies):
    ranks = {"ending": 0, "spend-first": 1, "normal": 2, "preserve": 3, "avoid": 4}
    return max((policy if isinstance(policy, str) else "avoid" for policy in policies),
               key=lambda policy: ranks.get(policy, 2))


def group_policy(pool, group=None):
    pool = pool or {}
    policies = [pool.get("policy", "normal")]
    if group and "policy" in group:
        policies.append(group["policy"])
    return restrictive_policy(policies)


def detect_harness(explicit, environ, capabilities=False):
    """Resolve a caller-supplied harness or a runtime signal. Capabilities means verified T3 discovery."""
    for name in (explicit, environ.get("AGENT_ORCHESTRATION_HARNESS")):
        if isinstance(name, str) and name.strip():
            return name.strip()
    t3_thread = environ.get("T3CODE_THREAD_ID")
    if capabilities is True or (isinstance(t3_thread, str) and t3_thread.strip()):
        return "t3"
    codex_thread = environ.get("CODEX_THREAD_ID")
    return "codex" if isinstance(codex_thread, str) and codex_thread.strip() else None


def _map(value):
    return value if isinstance(value, dict) else {}


def _pool_rows(assets):
    pools = assets.get("providers")
    if not isinstance(pools, list):
        return []
    return [pool for pool in pools if isinstance(pool, dict) and isinstance(pool.get("id"), str) and pool["id"]]


def _merge(base, overlay):
    merged = dict(base)
    for name, value in overlay.items():
        merged[name] = _merge(_map(base.get(name)), value) if isinstance(value, dict) else value
    return merged


def _section(config, name, path, issues):
    if name not in config:
        return {}
    value = config[name]
    if isinstance(value, dict):
        return value
    issues.append(f"{path}.{name}: must be a map")
    return {}


def _unknown_fields(config, allowed, path, issues):
    for key in config:
        if key not in allowed:
            issues.append(f"{path}: unknown key {key!r}")


def _alias_targets(pools, issues):
    targets = {}

    def add(scope, aliases, provider, path):
        if not isinstance(aliases, list):
            shape = "a provider ID or list of provider IDs" if scope is not None else "a list of provider IDs"
            issues.append(f"{path}: expected {shape}")
            return
        for alias in aliases:
            if not isinstance(alias, str) or not _PROVIDER_ID.fullmatch(alias):
                issues.append(f"{path}: aliases must be provider IDs")
                continue
            targets.setdefault(scope, {}).setdefault(alias.casefold(), set()).add(provider)

    for pool in pools:
        if "aliases" not in pool:
            continue
        provider, aliases = pool["id"], pool["aliases"]
        path = f"assets provider {provider}.aliases"
        if isinstance(aliases, dict):
            for scope, names in aliases.items():
                if not isinstance(scope, str) or not _HARNESS_ID.fullmatch(scope):
                    issues.append(f"{path}: expected a harness ID as a key")
                    continue
                add(scope, [names] if isinstance(names, str) else names, provider, f"{path}.{scope}")
        else:
            add(None, aliases, provider, path)
    return targets


def _alias_options(targets, harness, provider_ids):
    global_targets = targets.get(None, {})
    local_targets = targets.get(harness, {}) if harness is not None else {}
    for alias in sorted(global_targets.keys() | local_targets.keys()):
        options = global_targets.get(alias, set()) | local_targets.get(alias, set())
        for provider in provider_ids:
            if alias == provider.casefold():
                options.add(provider)
        yield alias, options


def _provider_overrides(scope, provider_ids, path, issues):
    if "providers" not in scope:
        return None
    overrides = {}
    for provider, overrides_raw in _section(scope, "providers", path, issues).items():
        if provider not in provider_ids:
            issues.append(f"{path}.providers: {provider!r} is not a canonical provider ID")
            continue
        overlay_path = f"{path}.providers.{provider}"
        if not isinstance(overrides_raw, dict):
            issues.append(f"{overlay_path}: must be a map")
            continue
        _unknown_fields(overrides_raw, ("service_tier", "effort_key"), overlay_path, issues)
        fields = {}
        if "service_tier" in overrides_raw:
            tier = overrides_raw["service_tier"]
            if tier in _SERVICE_TIERS:
                fields["service_tier"] = tier
            else:
                issues.append(f"{overlay_path}.service_tier: expected {'|'.join(_SERVICE_TIERS)}")
        if "effort_key" in overrides_raw:
            effort = overrides_raw["effort_key"]
            if isinstance(effort, str) and effort.strip() and effort.isprintable():
                fields["effort_key"] = effort
            else:
                issues.append(f"{overlay_path}.effort_key: expected a non-empty option key")
        overrides[provider] = fields
    return overrides


def _preferences(scope, path, issues):
    preferences = dict(_section(scope, "preferences", path, issues))
    if "models" in preferences:
        issues.append(f"{path}.preferences.models: move it to base preferences so the avoid list applies to every harness")
        del preferences["models"]
    if preferences.get("retro") is None:
        preferences.pop("retro", None)
    for key in _SHARED_APPROVALS:
        if key in preferences:
            issues.append(f"{path}.preferences.{key}: put shared approvals in base preferences")
            del preferences[key]
    if "review" in preferences and not isinstance(preferences["review"], dict):
        issues.append(f"{path}.preferences.review: must be a map")
        del preferences["review"]
    review = _map(preferences.get("review"))
    if "cross_family_high_risk" in review and not (isinstance(review["cross_family_high_risk"], bool) or review["cross_family_high_risk"] == "strict"):
        issues.append(f'{path}.preferences.review.cross_family_high_risk: must be true, false, or "strict"')
    return preferences


def _routines(scope, path, issues):
    routines = _section(scope, "routines", path, issues)
    _unknown_fields(routines, ("tick",), f"{path}.routines", issues)
    tick = _section(routines, "tick", f"{path}.routines", issues)
    _unknown_fields(tick, ("interval_minutes",), f"{path}.routines.tick", issues)
    if "interval_minutes" not in tick:
        return {}
    interval = tick["interval_minutes"]
    if type(interval) is int and interval > 0:
        return {"tick": {"interval_minutes": interval}}
    issues.append(f"{path}.routines.tick.interval_minutes: expected a positive integer")
    return {}


def _adapters(scope, path, issues):
    adapters = _section(scope, "adapters", path, issues)
    choices = {"snapshot": _SNAPSHOT_ADAPTERS, "dispatch": DISPATCH_ADAPTERS}
    _unknown_fields(adapters, choices, f"{path}.adapters", issues)
    result = {}
    for key, names in choices.items():
        if key in adapters:
            if adapters[key] in names:
                result[key] = adapters[key]
            else:
                issues.append(f"{path}.adapters.{key}: expected {'|'.join(names)}")
    return result


def _t3_dispatch(raw, effort_key, tier_key, expected_tier):
    selection = _map(raw.get("modelSelection")) or raw
    instance = selection.get("providerInstanceId") or selection.get("instanceId")
    provider = instance or raw.get("provider")
    if isinstance(provider, str):
        provider = provider.strip()
    options = selection.get("options")
    if isinstance(options, list):
        options = {entry["id"]: entry.get("value") for entry in options if isinstance(entry, dict)
                   and isinstance(entry.get("id"), str)}
    options = _map(options)
    effort = effort_key(provider)
    if not effort:
        reported = options.keys() & {"effort", "reasoningEffort", "thought_level"}
        effort = next(iter(reported)) if len(reported) == 1 else None
    speed = tier_key(provider)
    tier_options = options.keys() & {"serviceTier", "fastMode"}
    if not speed:
        speed = next(iter(tier_options)) if len(tier_options) == 1 else None
    tier = options.get(speed)
    if speed == "fastMode":
        tier = ("fast" if tier else "default") if isinstance(tier, bool) else None
    usage = _map(raw.get("usage"))
    if (expected_tier == "default" and isinstance(instance, str) and instance.strip()
            and not speed and not tier_options and "serviceTier" not in usage
            and not raw.keys() & {"effectiveServiceTier", "serviceTier", "service_tier"}):
        tier = "default"
    thread = raw.get("threadId")
    launched = thread if raw.get("projectId") and isinstance(thread, str) and not raw.get("childThreadId") else None
    return {"provider": provider, "model": selection.get("model"), "effort": options.get(effort, raw.get("effort")),
            "executed_model": raw.get("executedModel") or raw.get("executed_model"),
            "service_tier": (raw.get("effectiveServiceTier") or usage.get("serviceTier") or raw.get("serviceTier")
                             or raw.get("service_tier") or tier),
            "worker": raw.get("childThreadId") or thread, "task": raw.get("taskId"), "launch_thread": launched,
            "run": raw.get("childRunId", raw.get("runId"))}


def dispatch_observation(adapter, data, effort_key, tier_key, *, expected_tier=None):
    """Translate one run observation, including T3's implicit tier for default-only providers."""
    raw = _map(data.get("structuredContent", data))
    if adapter == "t3":
        return _t3_dispatch(raw, effort_key, tier_key, expected_tier)
    if adapter == "claude":
        message = _map(raw.get("message"))
        if raw.get("type") == "assistant" and message:
            return {"model": message.get("model"), "service_tier": _map(message.get("usage")).get("speed"),
                    "worker": raw.get("sessionId")}
    if adapter == "codex" and raw.get("type") == "turn_context":
        payload = _map(raw.get("payload"))
        return {key: payload.get(key) for key in ("model", "effort", "service_tier")}
    return raw


class ProviderConfigurationError(ValueError):
    """A provider configuration could not be used safely."""


class AmbiguousProviderAlias(ProviderConfigurationError):
    """An input provider alias does not identify a single shared pool."""

    action = "run orch.py check and fix provider aliases in assets.yaml before retrying"


class DuplicateProviderId(ProviderConfigurationError):
    def __init__(self, provider):
        self.action = f"duplicate canonical provider ID {provider!r} in assets.yaml; merge entries, keep the most restrictive state, and retry"
        super().__init__(self.action)


class UnscopedProviderAlias(AmbiguousProviderAlias):
    action = "pass --harness with the provider alias's scope and rerun"


class HarnessAssets(dict):
    """Effective settings plus the mapping between discovered routes and shared pools."""

    def __init__(self, assets, harness):
        super().__init__(deepcopy(_map(assets)))
        self.harness = harness
        pools = _pool_rows(self)
        self._pool_ids = pool_ids = set()
        self._pool_by_casefold = {}
        self._duplicate_id = None
        for pool in pools:
            pid = pool["id"]
            if pid.casefold() in self._pool_by_casefold and self._duplicate_id is None:
                self._duplicate_id = pid
            pool_ids.add(pid)
            self._pool_by_casefold[pid.casefold()] = pid
        issues = []
        self._alias_targets = targets = _alias_targets(pools, issues)
        self._aliases = {}
        self._ambiguous_aliases = set()
        self._invalid_aliases = bool(issues)
        for alias, options in _alias_options(targets, harness, pool_ids):
            if len(options) == 1:
                self._aliases[alias] = next(iter(options))
            else:
                self._ambiguous_aliases.add(alias)

        harnesses = self.get("harnesses", {})
        scopes = _map(harnesses)
        scope = scopes.get(harness, {})
        malformed = not isinstance(harnesses, dict) or not isinstance(scope, dict)
        scope = _map(scope)
        path = f"assets harnesses.{harness}"
        overrides = {} if malformed else _provider_overrides(scope, pool_ids, path, issues)
        self.provider_ids = None if overrides is None else set(overrides)
        if overrides:
            for pool in pools:
                pool.update(overrides.get(pool["id"], {}))

        self.routines = _routines(scope, path, issues)
        self.adapters = _adapters(scope, path, issues)
        preferences = _preferences(scope, path, issues)
        review_requirement = _map(preferences.get("review")).get("cross_family_high_risk")
        self.scoped_review_requirement = (review_requirement if isinstance(review_requirement, bool) or review_requirement == "strict" else None)
        if self.routines or preferences:
            self["preferences"] = _merge(_map(self.get("preferences")), _merge(self.routines, preferences))

    def _validate_provider_ids(self):
        if self._duplicate_id is not None:
            raise DuplicateProviderId(self._duplicate_id)
        if self._invalid_aliases:
            raise AmbiguousProviderAlias("provider alias configuration is invalid")

    def canonical_provider(self, provider):
        """Map a discovered provider ID to the shared account used to read or write state."""
        self._validate_provider_ids()
        if not isinstance(provider, str):
            return provider
        key = provider.casefold()
        if key in self._ambiguous_aliases:
            raise AmbiguousProviderAlias(f"provider alias {provider!r} points to more than one shared pool")
        if key in self._aliases:
            return self._aliases[key]
        if self.harness is None and key not in self._pool_by_casefold:
            scoped_targets = set()
            for aliases in self._alias_targets.values():
                scoped_targets.update(aliases.get(key, ()))
            if len(scoped_targets) > 1:
                raise UnscopedProviderAlias(provider)
            if scoped_targets:
                return scoped_targets.pop()
        return self._pool_by_casefold.get(key, provider)

    def offers(self, available):
        """Intersect discovery with the allowlist and keep original dispatch spellings."""
        self._validate_provider_ids()
        if isinstance(available, str):
            available = [part.strip() for part in available.split(",") if part.strip()]
        pairs = []
        for pair in available or ():
            provider, separator, model = pair.partition(":")
            if not (separator and provider and model.strip()):
                pairs.append(pair)  # Keep malformed entries for the caller's available-input validation.
            elif provider.casefold() not in self._ambiguous_aliases and (
                self.provider_ids is None or self.canonical_provider(provider) in self.provider_ids
            ):
                pairs.append(pair)
        return pairs


def effective_assets(assets, harness):
    """Build an independent effective view for this invocation."""
    return HarnessAssets(assets, harness)


def infer_probe(pool):
    if pool.get("policy") == "avoid":
        return None
    if isinstance(pool.get("probe"), dict) and pool["probe"].get("kind"):
        return pool["probe"]
    raw_groups = pool.get("groups")
    groups = [g for g in raw_groups if isinstance(g, dict)] if isinstance(raw_groups, list) else []
    if pool.get("pay_per_use") or (group_policy(pool) == "avoid" and not any(
        group_policy(pool, g) != "avoid" for g in groups
    )):
        return None
    kind = (pool.get("id") or "").lower()
    if kind in ("antigravity", "claude", "codex"):
        return {"kind": kind}
    return None


def probe_account_home(probe, kind):
    key, env, default = {
        "claude": ("config_dir", "CLAUDE_CONFIG_DIR", "~/.claude"),
        "codex": ("codex_home", "CODEX_HOME", "~/.codex"),
    }[kind]
    path = probe.get(key)
    return os.path.expanduser((path if isinstance(path, str) else None) or os.environ.get(env) or default)


def _duplicate_probe_notes(pools):
    seen, notes = [], []
    for pool in pools:
        probe = _map(infer_probe(pool))
        kind = probe.get("kind")
        if not isinstance(kind, str) or not kind.strip():
            continue
        if kind in ("claude", "codex"):
            account = (kind, os.path.realpath(probe_account_home(probe, kind)))
        elif kind == "antigravity":
            home = probe.get("home")
            account = (kind, os.path.realpath(os.path.expanduser(home if isinstance(home, str) and home.strip() else "~")))
        else:
            account = (kind, probe)
        previous = next((provider for key, provider in seen if key == account), None)
        if previous is None:
            seen.append((account, pool["id"]))
        elif previous != pool["id"]:
            notes.append(f"assets providers {previous} and {pool['id']} share a probe account; use aliases for one pool")
    return notes


def overlay_issues(assets, provider_ids):
    """Validate harness overlays against canonical provider IDs."""
    errors = []
    for harness, scope in _section(assets, "harnesses", "assets", errors).items():
        if not isinstance(harness, str) or not _HARNESS_ID.fullmatch(harness):
            errors.append("assets harnesses: expected a harness ID as a key")
            continue
        path = f"assets harnesses.{harness}"
        if not isinstance(scope, dict):
            errors.append(f"{path}: must be a map")
            continue
        _unknown_fields(scope, _OVERLAY_KEYS, path, errors)
        _provider_overrides(scope, provider_ids, path, errors)
        _preferences(scope, path, errors)
        _routines(scope, path, errors)
        _adapters(scope, path, errors)
    return errors


def configuration_issues(assets):
    """Return errors and non-blocking notes about harness settings without probing any account."""
    assets = _map(assets)
    pools = _pool_rows(assets)
    errors, provider_ids = [], set()
    seen_ids = set()
    for pool in pools:
        provider = pool["id"]
        if provider.casefold() in seen_ids:
            errors.append(f"assets providers: duplicate canonical provider ID {provider!r}")
        provider_ids.add(provider)
        seen_ids.add(provider.casefold())

    targets = _alias_targets(pools, errors)
    for harness in targets:
        path = f"assets provider aliases for {harness}" if harness is not None else "assets global provider aliases"
        local_aliases = targets[harness]
        for alias, options in _alias_options(targets, harness, provider_ids):
            if alias in local_aliases and len(options) > 1:
                errors.append(f"{path}: {alias!r} points to more than one shared pool")

    errors.extend(overlay_issues(assets, provider_ids))
    notes = _duplicate_probe_notes(pools)
    for pool in pools:
        seen = {}
        group_names = set()
        groups = pool.get("groups")
        for group in groups if isinstance(groups, list) else ():
            if not isinstance(group, dict):
                continue
            name = re.sub(r"[^a-z0-9]+", "-", str(group.get("name") or "").lower()).strip("-")
            if name and name in group_names:
                notes.append(f"provider {pool.get('id')}: duplicate group name {group['name']}; rename or merge the groups")
            group_names.add(name)
            if group.get("exhausted_models") and "policy" not in group and not any(
                key in group for key in ("status", "used_percent", "window", "windows", "exhausted_until", "resets_at")
            ):
                continue
            models = group.get("models")
            for model in models if isinstance(models, list) else ():
                key = re.sub(r"[^a-z0-9]+", "-", str(model).lower()).strip("-")
                policy = group.get("policy", pool.get("policy", "normal"))
                if key in seen and seen[key] != policy:
                    notes.append(f"provider {pool.get('id')}: model {model} appears in groups with different policies; align group policies if unintended")
                seen[key] = policy
    return errors, notes
