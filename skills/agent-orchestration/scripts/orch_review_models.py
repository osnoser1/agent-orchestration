"""Model identity for review evidence and reviewer selection."""

import re


def _spelling(model_id):
    return model_id.lower().replace(".", "-")


def _exact_alias(model, name):
    return any(name == alias.lower() for alias in model.get("aliases") or ())


def same_model(left, right):
    left_id, right_id = left["id"].lower(), right["id"].lower()
    return (_spelling(left_id) == _spelling(right_id)
            or _exact_alias(left, right_id) or _exact_alias(right, left_id))


def _match_rank(model, name):
    model_id = model["id"].lower()
    if name == model_id:
        return 0
    if _exact_alias(model, name):
        return 1
    if _spelling(name) == _spelling(model_id):
        return 2
    return None


def resolve_review_model(catalog, value):
    if not isinstance(value, str):
        return None
    name = value.strip().lower()
    namespaced = re.split(r"[:/]", name, maxsplit=1)
    # A declared namespace is considered only after all whole-name matches.
    matches = {}
    for model in catalog.get("models") or ():
        rank = _match_rank(model, name)
        if rank is None and len(namespaced) == 2 and namespaced[0]:
            prefix, model_name = namespaced
            if any(prefix == (model.get(field) or "").lower() for field in ("provider", "family")):
                if (inner_rank := _match_rank(model, model_name)) is not None:
                    rank = 3 + inner_rank
        if rank is not None:
            matches.setdefault(rank, []).append(model)
    if matches:
        best = matches[min(matches)]
        return best[0] if len(best) == 1 else None
    return None


def receipt_model(core, catalog, row):
    name = row.get("model")
    model = resolve_review_model(catalog, name)
    if (model and model["family"] == row.get("family") and isinstance(row.get("provider"), str)
            and core.POOL_ID.fullmatch(row["provider"]) and isinstance(row.get("effort"), str)
            and core._parse_pme(f"{row['provider']}:{name}@{row['effort']}")):
        return model
    return None
