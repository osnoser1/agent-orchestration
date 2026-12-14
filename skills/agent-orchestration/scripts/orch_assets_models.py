"""Resolve catalog models, provider groups, and model policies."""

from functools import lru_cache
from importlib.util import module_from_spec, spec_from_file_location
import os
import re

HERE = os.path.dirname(os.path.abspath(__file__))
norm = lambda s: re.sub(r"[^a-z0-9]+", "-", str(s).lower()).strip("-")


@lru_cache(maxsize=1)
def _harness_config():
    spec = spec_from_file_location("orch_harness", os.path.join(HERE, "orch_harness.py"))
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def review_family(model):
    value = (model or {}).get("family")
    return (value.strip().casefold() or None) if isinstance(value, str) else None


def _aliases(model):
    aliases = model.get("aliases")
    return aliases if isinstance(aliases, list) else ()


def review_spellings(model):
    return (model.get("id"), *_aliases(model))


def routed(model):
    return any(":" in raw or "/" in raw or re.match(r"^[a-z][a-z0-9-]*\.[a-z]", raw.strip().casefold())
               for raw in (*review_spellings(model), model.get("name")) if isinstance(raw, str))


def _model_keys(mid, model_obj=None):
    """Normalised spellings of a model: the given id plus the catalog id, name, and aliases."""
    keys = {norm(mid)}
    if isinstance(model_obj, dict):
        for k in (*review_spellings(model_obj), model_obj.get("name")):
            if k:
                keys.add(norm(k))
    return keys


def model_spellings(raw, separators=":/"):
    raw = raw.strip()
    head = raw.split(maxsplit=1)[0] if raw else ""
    last_slash = head.rfind("/")
    yield raw
    for i, char in enumerate(head):
        if char in separators and (char != ":" or last_slash < 0 or i < last_slash):
            yield raw[i + 1:]


def model_snapshot_base(raw):
    return re.sub(r"-(?:20[0-9]{6}|20[0-9]{2}-[0-9]{2}-[0-9]{2})$", "", raw)


def pending_model_keys(raw):
    return {key for spelling in model_spellings(raw, "/")
            for model in (spelling, model_snapshot_base(spelling)) if (key := norm(model))}


def _catalog_model_resolver(catalog):
    """Resolve each spelling from longest to shortest, returning the model and whether the match was ambiguous."""
    exact = {m["id"]: m for m in (catalog or {}).get("models") or [] if m.get("id")}
    spellings = {}
    for mid, model in exact.items():
        for key in _model_keys(mid, model):
            spellings.setdefault(key, {})[mid] = model

    def resolve(raw, *, allow_prefixes=True):
        for spelling in model_spellings(raw) if allow_prefixes else (raw.strip(),):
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


def group_model_names(group):
    models = group.get("models") or [group.get("name")]
    return [model for model in models if isinstance(model, str) and model] if isinstance(models, list) else []


def policy_only_group(group):
    return group.get("unprobed") or "policy" in group and not any(
        key in group for key in ("status", "used_percent", "window", "windows", "exhausted_until", "resets_at")
    )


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


def model_policy(p, mid=None, model_obj=None, group=None, *, avoid=None):
    if mid and avoid and avoid(mid):
        return "avoid"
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
    if "@" in base or re.search(r"[+,;&|]|\s+(?:and|with)\s+", impl_id, re.I):
        return None
    resolve = _catalog_model_resolver(catalog)
    model, ambiguous = resolve(base)
    if model or ambiguous:
        return model
    return resolve(model_snapshot_base(base.casefold().removesuffix("-latest")))[0]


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
        for alias in _aliases(m):
            if alias:
                by_norm[norm(alias)] = mid
    return by_norm


