"""Provider-instance capacity from the existing selection and completion ledger."""

from collections import defaultdict
from datetime import timedelta
from functools import lru_cache


SELECTION_TTL = timedelta(hours=24)
DISPATCH_KINDS = ("dispatch", "dispatch_reviewer", "dispatch_orchestrator", "stage")
HOLD_EVENT = "instance-hold"


def configured_caps(core, assets):
    providers = (assets or {}).get("providers")
    if not isinstance(providers, list):
        return {}
    return {p["id"]: p["max_concurrent"] for p in providers
            if isinstance(p, dict) and isinstance(p.get("id"), str) and core._POSITIVE_INT(p.get("max_concurrent"))}


def canonicalize_receipt(core, assets, entry):
    provider = entry["provider"]
    try:
        instance = core._pool_id(assets, provider)
    except core._harness_config().ProviderConfigurationError:
        return
    if instance != provider or instance in configured_caps(core, assets):
        entry["provider_instance"] = instance


def _item_key(core, a, assets):
    role = core._opt_str(a, "role") or ("reviewer" if core._opt_str(a, "implementer") else core.DEFAULT_SELECT_ROLE)
    repo = core._log_repo(a, core._repo_aliases(assets))
    ref = core._opt_str(a, "ref")
    return repo, core._ledger_ref_key(ref), role


def _active_selections(core, path, assets, now):
    aliases = core._repo_aliases(assets)
    active = {}
    for _, row in core._ledger.backend(path).iter_entries(strict=True):
        event = row.get("event")
        if event not in ("select", "complete", HOLD_EVENT):
            continue
        repo = core._alias_repo(row.get("repo"), aliases)
        ref = core._ledger_ref_key(row.get("ref"))
        if not (repo and ref):
            continue
        stamp = core._ts(row)
        if stamp is None or not timedelta(0) <= now - stamp < SELECTION_TTL:
            continue
        role = core._entry_role(row)
        if role not in core.VALID_ROLES:
            continue
        key = repo, ref, role
        if event != "select":
            active.pop(key, None)
        else:
            active[key] = row
    return active


def _reservations(core, a, assets, ap, now):
    path = core._opt_str(a, "ledger") or core.def_ledger(ap)
    # Only infer an old receipt's provider when its alias is unambiguous across harnesses.
    legacy_view = core._harness_config().effective_assets(assets, None)

    @lru_cache(maxsize=None)
    def legacy_instance(provider):
        return core._pool_id(legacy_view, provider)

    reservations = {}
    for key, row in _active_selections(core, path, assets, now).items():
        instance = row.get("provider_instance")
        if not isinstance(instance, str) and isinstance(provider := row.get("provider"), str):
            instance = legacy_instance(provider)
        if isinstance(instance, str):
            reservations[key] = instance, row["ref"]
    return path, reservations


def capped_instances(core, a, assets, ap, now):
    caps = configured_caps(core, assets)
    if not caps:
        return {}
    try:
        item = _item_key(core, a, assets)
        _, reservations = _reservations(core, a, assets, ap, now)
    except (OSError, ValueError, RecursionError):
        _warn("check ledger access and log active selections with canonical provider IDs, then rerun")
        return {}
    occupants = defaultdict(list)
    for key, (provider, ref) in reservations.items():
        if key != item and provider in caps:
            repo, _, role = key
            occupants[provider].append((repo, ref, role))
    return {provider: (tuple(sorted(items)), caps[provider])
            for provider, items in occupants.items() if len(items) >= caps[provider]}


def release_owner_hold(core, a, assets, ap, now):
    """Close only the slot reservation. A hold gives no completion outcome."""
    caps = configured_caps(core, assets)
    if not caps or not core._ledger_writes().may_write(a):
        return
    try:
        repo, ref, role = key = _item_key(core, a, assets)
        path, reservations = _reservations(core, a, assets, ap, now)
        if reservations.get(key, (None, None))[0] in caps:
            core._append_ledger(path, dict(ts=now.isoformat(timespec="seconds"), event=HOLD_EVENT, repo=repo, ref=ref, role=role))
    except (OSError, ValueError, RecursionError):
        _warn("restore ledger access and rerun defer --user-hold to release the slot")


def _warn(next_step):
    print(f"warning: instance capacity could not be counted; {next_step}")


def without_capped_instances(core, assets, pairs, caps):
    return [pair for pair in pairs if core._pool_id(assets, pair.partition(":")[0]) not in caps]


def instance_cap_match(core, assets, result, caps):
    if caps and result["kind"] in DISPATCH_KINDS and not result.get("in_place"):
        provider = core._pool_id(assets, result["candidate"]["provider"])
        if provider in caps:
            return provider, *caps[provider]
    return None


def queue_action(core, a, hit):
    provider, items, limit = hit
    commands = "; ".join(
        core._orch_command(a, "log", "--event", "complete", "--repo", repo, "--ref", ref,
                           "--role", role,
                           "--outcome", "failed", preserve=("assets", "ledger"))
        for repo, ref, role in items
    )
    ref = core._opt_str(a, "ref")
    rerun = "rerun select with the original selection flags"
    if not ref:
        rerun += " and --ref <item>"
    return (f"queue {ref or 'this step'} for the next batch (instance {provider} at cap {len(items)}/{limit}); "
            f"for each stopped occupant run its command: {commands}; then {rerun}")


def active_role(core, path, assets, now, repo, ref):
    try:
        roles = [row.get("role") for (other_repo, other_ref, _), row in _active_selections(core, path, assets, now).items()
                 if (other_repo, other_ref) == (repo, ref)]
    except (OSError, ValueError, RecursionError):
        return None
    return roles[0] if len(roles) == 1 and roles[0] in core.VALID_ROLES else None
