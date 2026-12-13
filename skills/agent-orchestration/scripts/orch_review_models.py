"""Model identity for review evidence and reviewer selection."""

import re

_SUFFIX = re.compile(r"(?:-latest|-20[0-9]{2}-?[01][0-9]-?[0-3][0-9])+$")


def _model_key(core, value, family=""):
    name = re.split("[:/]", value.partition("@")[0])[-1]
    key = _SUFFIX.sub("", core.norm(name))
    return key.removeprefix(f"{core.norm(family)}-") if family else key


def _review_model_keys(core, model):
    names = (model["id"], model.get("name"), *(model.get("aliases") or ()))
    return {_model_key(core, name, model.get("family")) for name in names if name} - {""}


def same_model(core, left, right):
    return left["id"] == right["id"] or bool(_review_model_keys(core, left) & _review_model_keys(core, right))


def resolve_review_model(core, catalog, value):
    if not isinstance(value, str):
        return None
    model = core.resolve_implementer(catalog, value)
    if model:
        return model
    matches = [model for model in catalog.get("models") or ()
               if _model_key(core, value, model.get("family")) in _review_model_keys(core, model)]
    return matches[0] if len(matches) == 1 else None


def receipt_model(core, catalog, row):
    name = row.get("model")
    model = resolve_review_model(core, catalog, name)
    if (model and model["family"] == row.get("family") and isinstance(row.get("provider"), str)
            and core.POOL_ID.fullmatch(row["provider"]) and isinstance(row.get("effort"), str)
            and core._parse_pme(f"{row['provider']}:{name}@{row['effort']}")):
        return model
    return None
