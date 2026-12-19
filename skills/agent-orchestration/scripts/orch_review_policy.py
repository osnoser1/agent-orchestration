"""Review outcome and options."""

import re
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

_spec = spec_from_file_location("orch_assets_models", Path(__file__).with_name("orch_assets_models.py"))
_models = module_from_spec(_spec)
_spec.loader.exec_module(_models)
review_family = _models.review_family

DEFAULT_REVIEW_RESULT = "findings"
REVIEW_RESULTS = ("clean", "findings", "regression", "design-gap")
REVIEW_BLOCKING_CLASSES = ("regression-vs-base", "security", "data-loss")
REVIEW_CAP_BLOCKING_CLASSES = (*REVIEW_BLOCKING_CLASSES, "false-pass", "hang")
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

def valid_followup_target(value):
    return isinstance(value, str) and bool(value.strip()) and not any(ord(c) < 32 for c in value)


def followup_disposition(count, accepted, options):
    target = options.get("followup_target")
    destination = (f"otherwise comment on {target} for minor findings" if target else
                   "otherwise file one issue per verifiable cause")
    return (f"group {count} follow-up finding(s) by cause; search topic issue; "
            f"{destination}; add {accepted} line(s) to Accepted risk")


def valid_cross_family_high_risk(value):
    return isinstance(value, bool) or value == "strict"


def explicit_cross_family(core, policy):
    return core._map(policy.get("Review-options")).get("cross_family_high_risk") in (True, "strict")


def _review_options(core, assets, policy):
    project = core._map(policy.get("Review-options"))
    scoped = core._map(core._map(project.get("by_harness")).get(getattr(assets, "harness", None)))
    user_scope = getattr(assets, "scoped_review_requirement", None)
    project_req = project.get("cross_family_high_risk")
    if user_scope is False and project_req in (True, "strict"):
        user_scope = None
    elif user_scope is True and project_req == "strict":
        user_scope = "strict"
    requirement = scoped.get("cross_family_high_risk", user_scope)
    global_requirement = core._process_option(project, "cross_family_high_risk",
                                         core._preference(assets, "review.cross_family_high_risk"), False, valid_cross_family_high_risk)
    return {
        "followup_target": core._process_option(project, "followup_target", core._preference(assets, "review.followup_target"), None, valid_followup_target),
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

def same_family_allowed(required, options, explicit, families, family, *, usable_families=None):
    if not required:
        return True
    if options["scoped_cross_family_requirement"] in (True, "strict"):
        return False
    if options["cross_family_high_risk"] == "strict":
        return families == {family}
    if explicit:
        active = families if usable_families is None else usable_families
        return active == {family} or (bool(families) and not (active - {family}))
    return True


def _review_outcome(core, record, rounds, options):
    result = record.get("result")
    counts = record.get("finding_classes")
    blocking = isinstance(counts, dict) and any(kind in counts for kind in REVIEW_CAP_BLOCKING_CLASSES)
    final = record.get("cap_decision")
    if final == "close-and-redesign":
        return "redesign"
    if final == "land":
        return "redesign" if blocking else "clean"
    if result == "design-gap" or (result == "regression" and options["stop_on_regression"]):
        return "redesign"
    at_cap = record.get("_cap_round", rounds) >= options["max_rounds"]
    if blocking:
        return "redesign" if at_cap else "continue"
    if result == "clean":
        if counts and options.get("block_followups_before_cap") and not at_cap:
            return "continue"
        return "nonblocking" if counts else "clean"
    if result in REVIEW_RESULTS and "finding_classes" in record:
        if at_cap and (counts is None or counts == {}):
            return "classify"
        if _valid_finding_classes(core, counts) and not any(kind in counts for kind in options["after_cap_blocking"]):
            if at_cap or (result == "findings" and not options.get("block_followups_before_cap")
                          and set(counts).issubset(REVIEW_NONBLOCKING_CLASSES)):
                return "nonblocking"
    return "redesign" if at_cap else "continue"


def blocks_landing(core, record, rounds, options):
    return _review_outcome(core, record, rounds, options) not in ("clean", "nonblocking")


def _identity_key(leaf):
    normalized = re.sub(r"[.\s_-]+", "-", leaf.strip())
    return re.sub(r"(?:-(?:latest|20\d\d-?\d\d-?\d\d))+$", "", normalized)


def _identity_leaf(name, known):
    """Prefer a known model over guessing which side of a bare colon is the model."""
    leaf = re.sub(r"-v\d+(?=:\d+$)", "", name.rsplit("/", 1)[-1])
    model, sep, rest = leaf.partition(":")
    if not sep or "/" in name:
        return model
    candidate = rest.partition(":")[0]
    first, second = _identity_key(model), _identity_key(candidate)
    provider_route = "-" not in first and "-" in second and re.search(r"[a-z]", second)
    if first not in known and (second in known or provider_route):
        return candidate
    return model


def _identity_keys(model, known=()):
    """Compare resolved catalog entries conservatively, even across vendor catalogs."""
    aliases = model.get("aliases")
    if (model.get("coordinator") is True or not model.get("id")
            or (aliases is not None and not isinstance(aliases, list))):
        return set()
    keys = set()
    for raw in (model["id"], model.get("name"), *(model.get("aliases") or ())):
        if raw is not None and not isinstance(raw, str):
            return set()
        if not raw:
            continue
        name = re.sub(r"\s*@\s*\S+$", "", raw.strip().casefold())
        if re.search(r"[+,;&|@]|\s+(?:and|with)\s+", name):
            return set()
        key = _identity_key(_identity_leaf(name, known))
        if not key:
            return set()
        keys.add(key)
    return keys


def spellings(model):
    return {key for raw in _models.review_spellings(model) if isinstance(raw, str) and (key := _models.norm(raw))}


def contained(a, b):
    left, right = spellings(a), spellings(b)
    return any(f"-{x}-" in f"-{y}-" or f"-{y}-" in f"-{x}-" for x in left for y in right)


def independent(author, reviewer):
    family, other = review_family(author), review_family(reviewer)
    if not family or not other:
        return False
    left, right = _identity_keys(author), _identity_keys(reviewer)
    if not left or not right or not left.isdisjoint(right):
        return False
    if not (_identity_keys(author, right).isdisjoint(right) and _identity_keys(reviewer, left).isdisjoint(left)):
        return False
    return family != other or (author.get("_review_vouched", True) and reviewer.get("_review_vouched", True)
                               and not contained(author, reviewer))


def same_model(author, reviewer):
    family, other = review_family(author), review_family(reviewer)
    if not family or family != other:
        return False
    left, right = _identity_keys(author), _identity_keys(reviewer)
    return bool(left and right and author.get("id") == reviewer.get("id"))


def fresh_context_eligible(author, reviewer):
    return independent(author, reviewer) or same_model(author, reviewer)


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
        if (not fresh_context_eligible(author, reviewer)
                or (same_model(author, reviewer) and row["model"] != reviewer["id"])
                or (review_family(author) == review_family(reviewer) and row.get("relation") != "same-family")):
            if isinstance(row.get("run_id"), str):
                yield row["run_id"]


def vouching_notes(author, candidates):
    """Suggest an edit only when it would make an otherwise eligible pair independent."""
    for candidate in candidates:
        pair = (author, candidate)
        missing = [m for m in pair if not m.get("_review_vouched", True)]
        if not missing or review_family(author) != review_family(candidate) or any(_models.routed(m) for m in missing):
            continue
        if independent(*(dict(m, _review_vouched=True) for m in pair)):
            for model in missing:
                yield (f"warning: only the user vouches; if {model['id']} is a different model from every "
                       f"{review_family(model)} entry, add review_distinct: true to it in catalog.local.yaml")


def warn_vouching(core, models, local_ids, offered, available_given=False):
    local = [m for m in models if _models.norm(m["id"]) in local_ids]
    excluded = sum(not m["_review_vouched"] for m in local)
    if excluded:
        noun = "entry" if excluded == 1 else "entries"
        hint = "" if available_given else " or run orch.py check --available <provider:model,...>"
        print(f"warning: {excluded} local {noun} excluded from same-family review; only the user vouches. "
              f"Use a different family{hint}")
    seen = set()
    for model in local:
        mid = model["id"]
        if "review_distinct" in model:
            if not isinstance(model["review_distinct"], bool):
                print(f"warning: only the user vouches; non-boolean review_distinct for {mid}: "
                      "set it to lowercase true or false in catalog.local.yaml")
            if _models.routed(model):
                print(f"warning: only the user vouches; review_distinct ignored for routed ID, name, or alias of {mid}; "
                      "remove it from catalog.local.yaml")
        if not model["_review_vouched"]:
            continue
        for other in models:
            if other is model or not other["_review_vouched"] or review_family(other) != review_family(model):
                continue
            pair = tuple(sorted((mid, other["id"])))
            if pair not in seen and contained(model, other):
                seen.add(pair)
                print(f"warning: only the user vouches; {mid} and {other['id']} have overlapping IDs or aliases. "
                      "For review, rerun select --role reviewer with a different model in --available")
    if excluded and offered:
        families = {}
        for model in offered:
            if model.get("rating") != "unrated":
                families.setdefault(review_family(model), {})[model["id"]] = model
        notes = (note for group in families.values() for model in group.values()
                 for note in vouching_notes(model, group.values()))
        for note in core._capped(dict.fromkeys(notes)):
            print(note)
