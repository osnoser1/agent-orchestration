"""Contracts for a dispatch attempt, from the exact outgoing route to execution evidence."""

import hashlib
import json
import os
import re
from typing import Dict, NamedTuple, Optional


FIELDS = ("instance", "model", "effort", "tier")
OPERATIONS = ("dispatch", "resume", "switch")
_TOKEN = re.compile(r"[A-Za-z0-9._:/@%+~=-]+")
_INSTANCE = re.compile(r"[A-Za-z0-9._/-]+")
_TIERS = ("default", "fast")
_BINDING = ("destination", "thread", "task", "run")

# The receipt stores the inputs to a selector, never a command to re-execute.
SELECT_INPUTS = {
    "available": str, "ref": str, "role": str, "complexity": str, "risk": str, "coordination": int,
    "implementer": str, "ui": bool, "prefer_family": str, "fallback": str, "below_tier": str,
    "fail_on_low": bool, "phase": str, "current": str, "plan": str, "plans_dir": str,
    "surface_rule": str, "rubric": str, "paths": list, "exclude_provider": list,
}
LAUNCH_INPUTS = {
    "available": str, "spec": str, "paths": list, "exclude_provider": list, "plans_dir": str,
    "resume": str, "codex_profile": str, "run_resume": str, "conversation_language": str,
}
ESCALATE_INPUTS = {
    "available": str, "ref": str, "role": str, "complexity": str, "risk": str, "coordination": int,
    "implementer": str, "current": str, "cause": str, "findings": int, "approved": bool, "to": str,
    "repo": str,
}
INPUTS = {"select": SELECT_INPUTS, "launch": LAUNCH_INPUTS, "escalate": ESCALATE_INPUTS}


class Route(NamedTuple):
    instance: str
    model: str
    effort: str
    tier: str
    pool: str
    catalog_model: str


class Capture(NamedTuple):
    request: str
    binding: Dict[str, str]
    values: Dict[str, str]
    executed: frozenset
    unobservable: frozenset
    correction: Optional[int]
    tier_control: bool


def _string(value):
    return isinstance(value, str) and bool(value.strip()) and value.isprintable()


def _token(value, label, rule=_TOKEN):
    if not isinstance(value, str) or rule.fullmatch(value) is None:
        raise ValueError(f"{label} must be a non-empty identifier")
    return value


def _mapping(value, label):
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be a map")
    return value


def _fields(raw, label):
    if not isinstance(raw, list) or any(key not in FIELDS for key in raw):
        raise ValueError(f"{label} must list settings fields")
    return frozenset(raw)


def _settings_shape(values, label):
    if not isinstance(values, dict) or any(key not in FIELDS for key in values):
        raise ValueError(f"{label} must map settings fields")
    for key, value in values.items():
        if key == "instance":
            _token(value, f"{label}.instance", _INSTANCE)
        elif key == "tier":
            if value not in _TIERS:
                raise ValueError(f"{label}.tier must be default or fast")
        elif not _string(value) or (key == "model" and ";" in value):
            raise ValueError(f"{label}.{key} must be a non-empty setting")
    return values


def _binding_shape(binding):
    for key, value in _mapping(binding, "execution binding").items():
        if key not in _BINDING:
            raise ValueError("unknown field in execution binding")
        _token(value, f"execution binding {key}")
    return binding


def _input_value(value, expected):
    if value is None:
        return True
    if type(value) is not expected:
        return False
    if expected is str:
        return bool(value)
    if expected is list:
        return all(_string(item) for item in value)
    return True


def validate_receipt(raw):
    r = _mapping(raw, "dispatch receipt")
    expected = {"version", "id", "command", "cwd", "harness", "operation", "destination", "requested", "assets",
                "catalog", "ledger", "inputs", "required_files", "configured_pool", "target", "authorization"}
    if set(r) != expected:
        raise ValueError("dispatch receipt fields do not match the schema")
    if type(r.get("version")) is not int or r["version"] != 2:
        raise ValueError("expected a version 2 dispatch receipt")
    _token(r.get("id"), "receipt request ID")
    if r.get("harness") is not None:
        _token(r["harness"], "receipt harness")
    command = r.get("command")
    if command not in tuple(INPUTS) or r.get("operation") not in OPERATIONS:
        raise ValueError("invalid receipt command or operation")
    if r.get("destination") is not None:
        _token(r["destination"], "receipt destination")
    elif r["operation"] != "dispatch":
        raise ValueError("resume and switch need a destination")
    for key in ("cwd", "assets", "catalog", "ledger"):
        if not _string(r.get(key)) or not os.path.isabs(r[key]):
            raise ValueError(f"receipt {key} must be an absolute path")
    inputs = _mapping(r.get("inputs"), "receipt inputs")
    schema = INPUTS[command]
    if set(inputs) != set(schema) or any(not _input_value(inputs[k], typ) for k, typ in schema.items()):
        raise ValueError("invalid dispatch receipt inputs")
    needed = "spec" if command == "launch" else "available"
    if not _string(inputs[needed]):
        raise ValueError(f"receipt requires {needed}")
    if command == "launch" and (r["operation"] != ("resume" if inputs["resume"] else "dispatch")
                                or inputs["resume"] and inputs["resume"] != r["destination"]):
        raise ValueError("launch receipt operation and destination must match its inputs")
    if not isinstance(r.get("required_files"), list) or any(
        not _string(path) or not os.path.isabs(path) for path in r["required_files"]
    ):
        raise ValueError("receipt required_files must list absolute paths")
    if type(r.get("configured_pool")) is not bool or r.get("target") is not None and not _string(r["target"]):
        raise ValueError("invalid receipt target or pool setting")
    requested = _mapping(r.get("requested"), "requested route")
    if set(requested) != set(Route._fields):
        raise ValueError("receipt requires a complete requested route")
    _settings_shape({key: requested[key] for key in FIELDS}, "requested route")
    _token(requested["pool"], "requested pool", _INSTANCE)
    if not _string(requested["catalog_model"]):
        raise ValueError("requested catalog model must be a non-empty string")
    if (a := r.get("authorization")) is not None:
        _mapping(a, "receipt authorization")
        if not _string(a.get("at")) or type(a.get("in_flight")) is not bool:
            raise ValueError("invalid receipt authorization")
        _binding_shape(a.get("binding"))
        _fields(a.get("required"), "authorization.required")
        _settings_shape(a.get("outgoing"), "authorization.outgoing")
        decision = _mapping(a.get("decision"), "authorization decision")
        if not all(_string(decision.get(key)) for key in ("kind", "action")):
            raise ValueError("authorization requires the selected decision")
        log = _mapping(a.get("log"), "authorization log fields")
        for key in ("ref", "repo", "role", "surface"):
            if not _string(log.get(key)):
                raise ValueError(f"authorization log requires {key}")
        for key in ("complexity", "risk", "surface_rule", "rubric"):
            if log.get(key) is not None and not _string(log[key]):
                raise ValueError(f"invalid authorization log {key}")
        for key in ("ui", "provisional"):
            if type(log.get(key)) is not bool:
                raise ValueError(f"invalid authorization log {key}")
    return r


def _options(settings):
    options = settings.get("options")
    if options is None:
        return {}
    if isinstance(options, list):
        rows = [_mapping(row, "option") for row in options]
        if any(not _string(row.get("id")) or "value" not in row for row in rows):
            raise ValueError("expected options with id and value")
        by_id = {row["id"]: row["value"] for row in rows}
        if len(by_id) != len(rows):
            raise ValueError("settings contain duplicate option IDs")
        return by_id
    return _mapping(options, "settings options")


def _one(values, label):
    values = list(dict.fromkeys(values))
    if len(values) > 1:
        raise ValueError(f"evidence reports conflicting values for {label}")
    return next(iter(values), None)


def _tags(raw, settings, names, label):
    return _one((_token(source[key], label) for source in (raw, settings)
                 for key in names if source.get(key) is not None), label)


def _read_settings(settings, effort_key, tier_key, tier_alias, *, outgoing):
    opts = _options(settings)
    result, executed = {}, set()
    override = {
        "instance": ("effectiveInstance", "executedInstance", "executedProviderInstanceId"),
        "model": ("executedModel",),
        "effort": ("effectiveEffort", "executedEffort"),
        "tier": ("effectiveServiceTier", "executedServiceTier"),
    }
    direct = {
        "instance": ("instance", "instanceId", "providerInstanceId"),
        "model": ("model",),
        "effort": ("effort", "reasoningEffort", "thought_level", "model_reasoning_effort"),
        "tier": ("tier", "serviceTier", "service_tier", "fastMode"),
    }
    option_names = {
        "effort": dict.fromkeys((effort_key, *direct["effort"])),
        "tier": dict.fromkeys((tier_key, *direct["tier"])),
    }

    def value(field, key, raw):
        if field == "instance":
            return _token(raw, "settings instance", _INSTANCE)
        if field == "tier" and key == "fastMode":
            if type(raw) is not bool:
                raise ValueError("settings fastMode must be a boolean")
            return "fast" if raw else "default"
        if not _string(raw) or (field == "model" and ";" in raw):
            raise ValueError(f"settings {field} must be a non-empty string or null")
        if field == "tier":
            return tier_alias(raw.strip(), result.get("instance"))
        return raw.strip().lower() if field == "effort" else raw.strip()

    for field in FIELDS:
        actual = [(key, settings[key]) for key in override[field] if settings.get(key) is not None]
        if outgoing and actual:
            raise ValueError(f"outgoing settings must describe the request, not executed {field}")
        reported = actual or ([(key, settings.get(key)) for key in direct[field]]
                              + [(key, opts.get(key)) for key in option_names.get(field, ()) if key])
        if (known := _one((value(field, key, raw) for key, raw in reported if raw is not None), field)) is not None:
            result[field] = known
            if actual:
                executed.add(field)
    return result, executed


def capture(raw, effort_key, tier_key, tier_alias, *, operation, outgoing=False):
    raw = _mapping(raw, "adapter evidence")
    settings = _mapping(raw.get("settings", raw.get("modelSelection")), "adapter settings")
    request = _tags(raw, settings, ("requestId", "clientRequestId"), "request ID")
    if request is None:
        raise ValueError("adapter evidence requires the request ID")
    names = {"destination": ("destination", "projectId") if operation == "dispatch" else ("destination",),
             "thread": ("threadId", "childThreadId", "thread_id"), "task": ("taskId",), "run": ("runId", "turn_id")}
    binding = {key: known for key, aliases in names.items() if (known := _tags(raw, settings, aliases, key)) is not None}
    values, executed = _read_settings(settings, effort_key, tier_key, tier_alias, outgoing=outgoing)
    inherited = _fields(raw.get("inherit", []), "inherit")
    if parent := raw.get("parent"):
        parent = _mapping(parent, "parent")
        if type(parent.get("verified")) is not bool:
            raise ValueError("parent.verified must be a boolean")
        if parent["verified"] and inherited:
            known, _ = _read_settings(_mapping(parent.get("settings"), "parent settings"),
                                      effort_key, tier_key, tier_alias, outgoing=False)
            values = {**{key: known[key] for key in inherited if key in known}, **values}
    elif raw.get("parent") is not None:
        _mapping(raw["parent"], "parent")
    missing = _fields(raw.get("unobservable", []), "unobservable")
    if values.keys() & missing:
        raise ValueError("observed fields cannot also be unobservable")
    correction = raw.get("afterObservation")
    if correction is not None and (type(correction) is not int or correction < 1 or outgoing):
        raise ValueError("afterObservation must be the number of a previous mismatch")
    tier_control = raw.get("tierControl", False)
    if type(tier_control) is not bool:
        raise ValueError("tierControl must be a boolean")
    return Capture(request, binding, values, frozenset(executed), missing, correction, tier_control)


def authorize_binding(receipt, capture):
    if capture.request != receipt["id"]:
        raise ValueError("outgoing request ID does not match the receipt")
    binding = capture.binding.copy()
    expected = receipt.get("destination")
    if receipt["operation"] == "dispatch":
        if receipt["harness"] == "t3" and not binding.get("destination"):
            raise ValueError("pass the T3 project ID as projectId or destination")
        if expected is not None and binding.get("destination") != expected:
            raise ValueError("outgoing destination does not match the receipt")
    else:
        if binding.get("thread") != expected or binding.get("destination", expected) != expected:
            raise ValueError("outgoing thread does not match the receipt's destination")
        binding["destination"] = expected
    return binding


def fingerprint(values):
    return hashlib.sha256(json.dumps(values, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def observation(receipt, capture, prior, fingerprints, matches):
    """Merge evidence into the last recorded observation without losing known fields or their provenance."""
    if capture.request != receipt["id"]:
        raise ValueError("read-back request ID does not match the authorized request")
    a = receipt["authorization"]
    locked = prior.get("binding", a["binding"])
    for key in _BINDING:
        if key in locked and capture.binding.get(key) != locked[key]:
            raise ValueError(f"read-back {key} does not match the authorized execution")
    binding = {**locked, **capture.binding}
    digest = fingerprint([binding, capture.values, sorted(capture.executed), sorted(capture.unobservable), capture.correction])
    if digest in fingerprints:
        return prior

    previous = prior.get("observed", {})
    values = {key: value for key, value in previous.items() if value is not None}
    observed_execution = set(prior.get("executed", ()))
    execution = dict(prior.get("execution", {}))
    missing = set(prior.get("unobservable", ())) | capture.unobservable
    differences = set(prior.get("mismatches", ()))
    if capture.correction is not None:
        if capture.correction != prior.get("observation") or not differences:
            raise ValueError("afterObservation must name the latest mismatch for this execution")
        if any(key not in capture.values or not matches(key, capture.values[key]) for key in differences):
            raise ValueError("verify each mismatched field in the corrected configuration")
        observed_execution.difference_update(differences)

    for key, value in capture.values.items():
        if key in capture.executed:
            if key in execution and value != execution[key] and not (matches(key, value) and matches(key, execution[key])):
                raise ValueError(f"conflicting executed {key} for the same run")
            execution[key] = value
        replacing = capture.correction is not None and key in differences
        if key in observed_execution and key not in capture.executed and not replacing:
            continue
        stronger = key in capture.executed and key not in observed_execution
        if key in values and values[key] != value and not (replacing or stronger):
            if matches(key, values[key]) and matches(key, value):
                continue
            raise ValueError(f"conflicting same-run {key}; verify the execution or record a reconfiguration")
        values[key] = value
    observed_execution.update(capture.executed)
    missing.difference_update(values)
    unknown = set(FIELDS) - values.keys()
    differences = {key for key, value in values.items() if not matches(key, value)}
    unverified = unknown & missing & set(a["required"])
    differences |= unverified
    if differences:
        status = "mismatch"
    elif unknown - missing:
        status = "pending"
    elif unknown:
        status = "unsupported"
    else:
        status = "match"
    if (status in ("match", "unsupported") and not any(key in binding for key in ("thread", "task", "run"))
            and receipt["harness"] in ("t3", "codex")):
        status = "pending"

    state = {"binding": binding, "observed": {key: values.get(key) for key in FIELDS}, "executed": sorted(observed_execution),
             "execution": execution, "unobservable": sorted(missing), "mismatches": sorted(differences), "status": status}
    if all(prior.get(key) == value for key, value in state.items()):
        return prior
    return {**state, "id": receipt["id"], "operation": receipt["operation"], "authorization": a["at"],
            "requested": receipt["requested"], "outgoing": a["outgoing"], "decision": a["decision"], "capture": digest,
            "observation": prior.get("observation", 0) + 1}
