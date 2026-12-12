"""Cache warm selection fits by ordered ledger evidence and estimator inputs."""

from contextlib import suppress
from hashlib import sha256
import json
from math import isfinite
import os
from types import SimpleNamespace


# Bump when fitted aggregates, evidence semantics, or the serialized shape change.
_FIT_FORMAT = 1
# The first five Counts fields are decaying sums. The final two are event counts.
_WEIGHTED_FIELDS = 5


def _fit_key(core, fingerprint, catalog, assets, options):
    outcomes = core._sibling_module("orch_outcomes")
    inputs = (_FIT_FORMAT, fingerprint, catalog, core._repo_aliases(assets),
              outcomes._continuation_hours(core, assets), options.half_life)
    return sha256(json.dumps(inputs, separators=(",", ":"), sort_keys=True).encode()).hexdigest()


def _cached_counts(module, values, factor):
    weights, counts = values[:_WEIGHTED_FIELDS], values[_WEIGHTED_FIELDS:]
    if (len(weights) != _WEIGHTED_FIELDS or len(counts) != 2
            or not all(type(x) in (int, float) and isfinite(x) and x >= 0 for x in weights)
            or not all(type(x) is int and x >= 0 for x in counts)):
        raise ValueError("invalid calibration counts")
    return module.Counts(*(value * factor for value in weights), *counts)


def _restore_fit(module, payload, models, options, now, anchor):
    fit = module.Fit(SimpleNamespace(options=options, models=models), {}, now)
    age = (now - anchor).total_seconds() / 86400
    factor = 2 ** (-age / options.half_life)
    fit.total = _cached_counts(module, payload["total"], factor)
    for (complexity, risk), values in payload["strata"]:
        fit.strata[complexity, risk] = _cached_counts(module, values, factor)
    for (model, effort), cells in payload["rungs"]:
        for (complexity, risk), values in cells:
            fit.rungs[model, effort][complexity, risk] = _cached_counts(module, values, factor)
    fit.total_items, fit.known_items = payload["coverage"]
    if not 0 <= fit.known_items <= fit.total_items:
        raise ValueError("invalid calibration coverage")
    fit.discounts.update((tuple(pair), count) for pair, count in payload["discounts"])
    return fit


def _fit_payload(fit, key, anchor):
    def counts_by_key(mapping):
        return [(name, list(vars(counts).values())) for name, counts in mapping.items()]

    return {
        "key": key, "anchor": anchor.isoformat(), "total": list(vars(fit.total).values()),
        "strata": counts_by_key(fit.strata),
        "rungs": [(rung, counts_by_key(cells)) for rung, cells in fit.rungs.items()],
        "coverage": (fit.total_items, fit.known_items), "discounts": list(fit.discounts.items()),
    }


def selection_fit(core, module, path, rows, catalog, assets, now):
    """Fit at a stable evidence timestamp, then decay cell sums at the requested time."""
    options = module.calibration_settings(core, assets)
    models = {model["id"]: model for model in catalog.get("models", ())}
    fingerprint = getattr(rows, "fingerprint", None)
    cache_path = os.path.realpath(path) + ".calibration.selection-cache.json"
    key = _fit_key(core, fingerprint, catalog, assets, options) if fingerprint else None
    if key:
        with suppress(OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError, RecursionError):
            with open(cache_path, encoding="utf-8") as stream:
                payload = json.load(stream)
            if payload["key"] == key and (anchor := core._ts({"ts": payload["anchor"]})) and anchor <= now:
                return _restore_fit(module, payload, models, options, now, anchor)

    # All events and catalog changes must precede the anchor. Earlier cutoff queries
    # use a fresh fold, so future bindings, reviews, and snapshots stay invisible.
    latest_row = max((stamp for _, row in rows if (stamp := core._ts(row))), default=now)
    latest_epoch = max((stamp for model in models.values() if (stamp := module.epoch_date(model.get("prior_epoch")))),
                       default=latest_row)
    anchor = max(latest_row, latest_epoch)
    if anchor > now:
        return module.Dataset(core, rows, catalog, assets, now).fit(now)
    fit = module.Dataset(core, rows, catalog, assets, anchor).fit(anchor)
    payload = _fit_payload(fit, key, anchor)
    if key:
        with suppress(OSError):
            core._atomic_text(cache_path, json.dumps(payload, separators=(",", ":")) + "\n", mode=0o600)
    return _restore_fit(module, payload, models, options, now, anchor)
