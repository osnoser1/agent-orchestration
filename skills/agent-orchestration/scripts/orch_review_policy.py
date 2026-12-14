"""Review outcome and options."""

import json
import re
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

_spec = spec_from_file_location("orch_assets_models", Path(__file__).with_name("orch_assets_models.py"))
_models = module_from_spec(_spec)
_spec.loader.exec_module(_models)

DEFAULT_REVIEW_RESULT = "findings"
REVIEW_RESULTS = ("clean", "findings", "regression", "design-gap")
REVIEW_BLOCKING_CLASSES = ("regression-vs-base", "security", "data-loss")
REVIEW_NONBLOCKING_CLASSES = ("follow-up", "accepted-risk")
REVIEW_FINDING_CLASSES = (*REVIEW_BLOCKING_CLASSES, *REVIEW_NONBLOCKING_CLASSES, "false-pass", "hang", "other")


def _valid_finding_classes(core, counts):
    return isinstance(counts, dict) and bool(counts) and all(
        kind in REVIEW_FINDING_CLASSES and core._POSITIVE_INT(count) for kind, count in counts.items()
    )

def _text_only_paths(core, policy):
    project = core._map(policy.get("Review-options"))
    directory = project.get("changelog_fragment_dir")
    return tuple(project.get("text_only_paths", [directory.rstrip("/") + "/"] if directory else []))

def _review_blocking_classes(value):
    return (isinstance(value, list) and all(isinstance(kind, str) and kind in REVIEW_BLOCKING_CLASSES for kind in value)
            and len(set(value)) == len(value))

def _review_nonblocking_classes(value):
    if not isinstance(value, list) or any(kind not in REVIEW_NONBLOCKING_CLASSES for kind in value):
        return False
    return "follow-up" in value and len(set(value)) == len(value)

def _review_options(core, assets, policy):
    project = core._map(policy.get("Review-options"))
    scoped = core._map(core._map(project.get("by_harness")).get(getattr(assets, "harness", None)))
    user_scope = getattr(assets, "scoped_review_requirement", None)
    if user_scope is False and project.get("cross_family_high_risk") is True:
        user_scope = None
    requirement = scoped.get("cross_family_high_risk", user_scope)
    global_requirement = core._process_option(project, "cross_family_high_risk",
                                         core._preference(assets, "review.cross_family_high_risk"), False, core._BOOL)
    return {
        "chain_automatic_merges": project.get("chain_automatic_merges", True),
        "max_rounds": core._process_option(project, "max_rounds", core._preference(assets, "review.max_rounds"), 3),
        "round_counting": core._process_option(project, "round_counting", core._preference(assets, "review.round_counting"),
                                               "patch", ("patch", "review").__contains__),
        "on_cap": core._process_option(project, "on_cap", core._preference(assets, "review.on_cap"), "final-review",
                                       core._sibling_module("orch_review_cap").valid_policy),
        "stop_on_regression": core._process_option(project, "stop_on_regression", core._preference(assets, "review.stop_on_regression"), True, core._BOOL),
        "block_followups_before_cap": core._process_option(
            project, "block_followups_before_cap", core._preference(assets, "review.block_followups_before_cap"),
            False, core._BOOL),
        "after_cap_blocking": core._process_option(project, "after_cap_blocking", core._preference(assets, "review.after_cap_blocking"),
                                              REVIEW_BLOCKING_CLASSES, _review_blocking_classes),
        "after_cap_nonblocking": core._process_option(project, "after_cap_nonblocking", core._preference(assets, "review.after_cap_nonblocking"),
                                                 REVIEW_NONBLOCKING_CLASSES, _review_nonblocking_classes),
        "max_self_passes": core._process_option(project, "max_self_passes", core._preference(assets, "review.max_self_passes"), 2, core._RETRY_COUNT),
        **({"text_only_paths": paths} if (paths := _text_only_paths(core, policy)) else {}),
        "cross_family_high_risk": global_requirement if requirement is None else requirement,
        "scoped_cross_family_requirement": requirement,
        "allow_authorized_exception": core._process_option(project, "allow_authorized_exception",
                                                      core._preference(assets, "review.allow_authorized_exception"), False, core._BOOL),
    }

def same_family_allowed(required, options, explicit, families, family):
    return not (required and (options["scoped_cross_family_requirement"] is True
                              or (explicit and families != {family})))


def _review_outcome(core, record, rounds, options):
    if record.get("cap_decision") == "close-and-redesign":
        return "redesign"
    if record.get("cap_decision") == "land":
        return "clean"
    result = record.get("result")
    if result == "clean":
        return "nonblocking" if record.get("finding_classes") else "clean"
    if result == "design-gap" or (result == "regression" and options["stop_on_regression"]):
        return "redesign"
    at_cap = record.get("_cap_round", rounds) >= options["max_rounds"]
    if result in REVIEW_RESULTS and "finding_classes" in record:
        counts = record["finding_classes"]
        if at_cap and (counts is None or counts == {}):
            return "classify"
        if _valid_finding_classes(core, counts) and not any(kind in counts for kind in options["after_cap_blocking"]):
            if at_cap or (result == "findings" and not options.get("block_followups_before_cap")
                          and set(counts).issubset(REVIEW_NONBLOCKING_CLASSES)):
                return "nonblocking"
    return "redesign" if at_cap else "continue"


def _identity_key(leaf):
    normalized = re.sub(r"[.\s_-]+", "-", leaf.strip())
    return re.sub(r"(?:-(?:latest|20\d\d-?\d\d-?\d\d))+$", "", normalized)


def _identity_leaf(name, known):
    """Prefer known models. Key numeric size tags as model:size, stripping only a terminal
    Q2–Q8 _K[_S/M/L] or _0/1 encoding, FP16 or BF16; other tag suffixes stay distinct."""
    leaf = re.sub(r"^(?:[a-z]+\.)+(?=[a-z][^.:]*-)", "", name.rsplit("/", 1)[-1])
    leaf = re.sub(r"-v\d+(?=:\d+$)", "", leaf)
    model, *parts = leaf.split(":")
    if not parts or "/" in name:
        return model
    for part in (model, *parts):
        if _identity_key(part) in known:
            return part
    if re.match(r"^\d+(?:\.\d+)?b(?:-|$)", parts[-1]):
        return re.sub(r"-(?:q[2-8]_(?:k(?:_[sml])?|[01])|(?:bf|fp)16)$", "", ":".join([model, *parts][-2:]))
    for part in reversed(parts):
        key = _identity_key(part)
        if "-" in key and re.search(r"[a-z]", key):
            return part
    return parts[-1] if len(parts) > 1 else model


def _identity_keys(model, known=()):
    """Compare resolved catalog entries conservatively, even across vendor catalogs."""
    if model.get("coordinator") is True:
        return set()
    keys = set()
    for raw in (model["id"], model.get("name"), *(model.get("aliases") or ())):
        if not raw:
            continue
        name = re.sub(r"\s*@\s*\S+$", "", raw.strip().casefold())
        if re.search(r"[+,;&|@]|\s+(?:and|with)\s+", name):
            return set()
        key = _identity_key(_identity_leaf(name, known))
        if not key:
            return set()
        keys.add(key)
        if ":" in name and "/" not in name and ":" not in key:
            keys.update(k for part in name.split(":") if "-" in (k := _identity_key(part)) and re.search(r"[a-z]", k))
        if known:
            full = _models.norm(name)
            keys.update(k for k in known if _models.contains_tokens(full, k) or _models.contains_tokens(key, k))
    return keys


def independent(author, reviewer):
    if not author or not reviewer:
        return False
    left, right = _identity_keys(author), _identity_keys(reviewer)
    if not left or not right or not left.isdisjoint(right):
        return False
    return _identity_keys(author, right).isdisjoint(right) and _identity_keys(reviewer, left).isdisjoint(left)


def wrapped_id_notes(catalog):
    """Index catalog IDs by token sequence and group matching routes by target."""
    index = {}
    routes = {}
    for model in catalog.get("models", []):
        mid = model.get("id")
        if not isinstance(mid, str):
            continue
        key = _models.norm(mid)
        if "." in mid and ":" in mid:
            key = _identity_key(_identity_leaf(mid.casefold(), ()))
        tokens = tuple(key.split("-"))
        if tokens in index:
            routes.setdefault(tokens, []).append(mid)
        else:
            index[tokens] = model
    lengths = {len(tokens) for tokens in index}
    for full, model in index.items():
        for length in lengths:
            if length >= len(full):
                continue
            for start in range(len(full) - length + 1):
                key = full[start:start + length]
                if key in index:
                    routes.setdefault(key, []).append(model["id"])
    for key, matches in routes.items():
        target = index[key]
        aliases = list(dict.fromkeys([*(target.get("aliases") or ()), *matches]))
        yield (f'overlapping IDs for {target["id"]}: {", ".join(dict.fromkeys(matches))}. '
               f'Review independence counts them as {target["id"]}, with no override. '
               f'For routes to one model remove the separate entries and set aliases: {json.dumps(aliases)} on {target["id"]}.')


def auto_activating(policy):
    return {"kind": "class", "value": "auto-activating"} in policy.get("High risk", ())


def warn_inactive(core, assets, policy):
    if not auto_activating(policy):
        return
    options = _review_options(core, assets, policy)
    if not options["cross_family_high_risk"]:
        harness = getattr(assets, "harness", None)
        scope = f".by_harness.{harness}" if harness and options["scoped_cross_family_requirement"] is False else ""
        print('warning: class:auto-activating needs review.cross_family_high_risk; '
              f'set "cross_family_high_risk": true in Review-options{scope}')


def disqualified_runs(core, rows, catalog):
    """Historical rounds cannot resolve findings through an alias or undeclared fallback."""
    for row in rows:
        if not isinstance(row.get("implementer"), str) or not isinstance(row.get("model"), str):
            continue
        models = catalog()
        author = core.resolve_implementer(models, row["implementer"])
        reviewer = core.resolve_implementer(models, row["model"])
        if (not independent(author, reviewer) or
                (author["family"] == reviewer["family"] and row.get("relation") != "same-family")):
            if isinstance(row.get("run_id"), str):
                yield row["run_id"]
