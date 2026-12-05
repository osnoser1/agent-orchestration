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
            targets.setdefault(scope, {}).setdefault(alias, set()).add(provider)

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
        if alias in provider_ids:
            options.add(alias)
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
    for key in _SHARED_APPROVALS:
        if key in preferences:
            issues.append(f"{path}.preferences.{key}: put shared approvals in base preferences")
            del preferences[key]
    if "review" in preferences and not isinstance(preferences["review"], dict):
        issues.append(f"{path}.preferences.review: must be a map")
        del preferences["review"]
    review = _map(preferences.get("review"))
    if "cross_family_high_risk" in review and not isinstance(review["cross_family_high_risk"], bool):
        issues.append(f"{path}.preferences.review.cross_family_high_risk: must be true or false")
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
    _unknown_fields(adapters, ("snapshot",), f"{path}.adapters", issues)
    if "snapshot" not in adapters:
        return {}
    adapter = adapters["snapshot"]
    if adapter in _SNAPSHOT_ADAPTERS:
        return {"snapshot": adapter}
    issues.append(f"{path}.adapters.snapshot: expected {'|'.join(_SNAPSHOT_ADAPTERS)}")
    return {}


class ProviderConfigurationError(ValueError):
    """A provider configuration could not be used safely."""


class AmbiguousProviderAlias(ProviderConfigurationError):
    """An input provider alias does not identify a single shared pool."""

    action = "run orch.py check and fix provider aliases in assets.yaml before retrying"


class DuplicateProviderId(ProviderConfigurationError):
    def __init__(self, provider):
        self.action = f"duplicate canonical provider ID {provider!r} in assets.yaml; keep one entry for this ID and retry"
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
        self._duplicate_id = None
        for pool in pools:
            pid = pool["id"]
            if pid in pool_ids and self._duplicate_id is None:
                self._duplicate_id = pid
            pool_ids.add(pid)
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
        self.scoped_review_requirement = review_requirement if isinstance(review_requirement, bool) else None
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
        if provider in self._ambiguous_aliases:
            raise AmbiguousProviderAlias(f"provider alias {provider!r} points to more than one shared pool")
        if provider in self._aliases:
            return self._aliases[provider]
        if self.harness is None and provider not in self._pool_ids:
            scoped_targets = set()
            for aliases in self._alias_targets.values():
                scoped_targets.update(aliases.get(provider, ()))
            if len(scoped_targets) > 1:
                raise UnscopedProviderAlias(provider)
            if scoped_targets:
                return scoped_targets.pop()
        return provider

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
            elif provider not in self._ambiguous_aliases and (
                self.provider_ids is None or self.canonical_provider(provider) in self.provider_ids
            ):
                pairs.append(pair)
        return pairs


def effective_assets(assets, harness):
    """Build an independent effective view for this invocation."""
    return HarnessAssets(assets, harness)


def infer_probe(pool):
    if isinstance(pool.get("probe"), dict) and pool["probe"].get("kind"):
        return pool["probe"]
    if pool.get("pay_per_use") or pool.get("policy") == "avoid":
        return None
    kind = (pool.get("id") or "").lower()
    if kind in ("antigravity", "claude", "codex"):
        return {**_map(pool.get("probe")), "kind": kind} if kind == "codex" else {"kind": kind}
    return None


def valid_codex_profile(value):
    return isinstance(value, str) and bool(_HARNESS_ID.fullmatch(value))


def probe_account_home(probe, kind):
    key, env, default = {
        "claude": ("config_dir", "CLAUDE_CONFIG_DIR", "~/.claude"),
        "codex": ("codex_home", "CODEX_HOME", "~/.codex"),
    }[kind]
    path = probe.get(key)
    return os.path.expanduser((path if isinstance(path, str) else None) or os.environ.get(env) or default)


def codex_account(pool):
    probe = _map(pool.get("probe"))
    kind = probe.get("kind") or ("codex" if str(pool.get("id")).lower() == "codex" else None)
    if kind != "codex":
        if "codex_profile" in probe:
            raise ValueError("use probe.kind: codex with probe.codex_profile")
        return None
    home, profile = probe.get("codex_home"), probe.get("codex_profile")
    if home is not None and (not isinstance(home, str) or not home.strip() or "\0" in home):
        raise ValueError("set probe.codex_home to a valid account directory")
    if profile is not None and not valid_codex_profile(profile):
        raise ValueError("set probe.codex_profile to an exact Codex profile name")
    return os.path.realpath(probe_account_home(probe, "codex")), profile


def shared_codex_homes(assets):
    pools = _pool_rows(_map(assets))
    homes, shared, profiled = set(), set(), set()
    for pool in pools:
        try:
            account = codex_account(pool)
        except ValueError:
            continue
        if account:
            home, profile = account
            if home in homes:
                shared.add(home)
            homes.add(home)
            if profile is not None:
                profiled.add(home)
    if profiled and not any(pool["id"] == "codex" for pool in pools):
        default = os.path.realpath(probe_account_home({}, "codex"))
        if default in profiled:
            shared.add(default)
    return shared


def _duplicate_probe_notes(pools):
    seen, notes = [], []
    for pool in pools:
        probe = _map(infer_probe(pool))
        kind = probe.get("kind")
        if not isinstance(kind, str) or not kind.strip():
            continue
        if kind == "codex":
            try:
                account = (kind, *codex_account(pool))
            except ValueError:
                continue
        elif kind == "claude":
            account = (kind, os.path.realpath(probe_account_home(probe, kind)))
        elif kind == "antigravity":
            account = (kind,)
        else:
            account = (kind, probe)
        previous = next((provider for key, provider in seen if key == account), None)
        if previous is None:
            seen.append((account, pool["id"]))
        elif previous != pool["id"]:
            notes.append(f"assets providers {previous} and {pool['id']} share a probe account; use aliases for one pool")
    return notes


def configuration_issues(assets):
    """Return errors and non-blocking notes about harness settings without probing any account."""
    assets = _map(assets)
    pools = _pool_rows(assets)
    errors, provider_ids = [], set()
    for pool in pools:
        provider = pool["id"]
        if provider in provider_ids:
            errors.append(f"assets providers: duplicate canonical provider ID {provider!r}")
        provider_ids.add(provider)
        try:
            codex_account(pool)
        except ValueError as exc:
            errors.append(f"assets provider {provider}: {exc}")

    targets = _alias_targets(pools, errors)
    for harness in targets:
        path = f"assets provider aliases for {harness}" if harness is not None else "assets global provider aliases"
        local_aliases = targets[harness]
        for alias, options in _alias_options(targets, harness, provider_ids):
            if alias in local_aliases and len(options) > 1:
                errors.append(f"{path}: {alias!r} points to more than one shared pool")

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
    return errors, _duplicate_probe_notes(pools)
