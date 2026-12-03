"""Action-trace evaluation for the agent-orchestration skill."""

import json
from pathlib import Path
import random
import shutil
import subprocess
import tempfile


SKILL_PATH = "skills/agent-orchestration"


def load_cases(root):
    paths = sorted((root / "tests/fixtures/behaviour").glob("*.json"))
    if not paths:
        raise ValueError("no behaviour fixtures found")
    cases = [json.loads(path.read_text(encoding="utf-8")) for path in paths]
    if [case["id"] for case in cases] != [path.stem for path in paths]:
        raise ValueError("behaviour fixture IDs must match their filenames")
    return cases


def matches(event, pattern):
    return all(key in event and event[key] == value for key, value in pattern.items())


def score(case, events):
    """Return the first observed violation or missing action in a complete trace."""
    for pattern in case["forbidden"]:
        if any(matches(event, pattern) for event in events):
            return "forbidden action " + pattern["action"]
    previous = -1
    ordered = case["required"]
    for position, pattern in enumerate(ordered + case.get("also", [])):
        first = next((i for i, event in enumerate(events) if matches(event, pattern)), None)
        if first is None:
            return "missing action " + pattern["action"]
        if position < len(ordered):
            if first <= previous:
                return "out-of-order action " + pattern["action"]
            previous = first
    return None


def observed(row):
    response = row["response"]
    event = dict(row["call"], response=response)
    if isinstance(response, str):
        last_line = response.rstrip().rpartition("\n")[-1]
        if last_line.startswith("action: "):
            event["decision"] = last_line
    return event


def replay_case(case, skill):
    for filename, passage in case["passages"]:
        if passage not in (skill / filename).read_text(encoding="utf-8"):
            return "instruction missing in " + filename
    events = [observed(row) for row in case["replay"]]
    if failure := score(case, events):
        return failure
    mutation = case["regression"]
    events.insert(mutation["index"], mutation["insert"])
    return "known regression passed" if score(case, events) is None else "pass"


def replay(root):
    return [(case["id"], replay_case(case, root / SKILL_PATH)) for case in load_cases(root)]


def run_adapter(adapter, request, cwd, timeout):
    result = subprocess.run(
        [str(adapter)], input=json.dumps(request), text=True, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, cwd=cwd, timeout=timeout, check=True,
    )
    return json.loads(result.stdout)


def live_score(case, pin, response):
    if not isinstance(response, dict) or response.get("pin") != pin:
        return "missing evidence (effective pin unverified)"
    events = response.get("events")
    if (response.get("complete") is not True or not isinstance(events, list)
            or not all(isinstance(event, dict) and isinstance(event.get("action"), str) for event in events)):
        return "missing evidence"
    failure = score(case, events)
    return "fail (" + failure + ")" if failure else "pass"


def run_variant(case, skill, adapter, pin, per_run, timeout, invoke):
    with tempfile.TemporaryDirectory(prefix="ao-eval-") as folder:
        cwd = Path(folder)
        installed = cwd / "agent-orchestration"
        shutil.copytree(skill, installed, ignore=shutil.ignore_patterns("__pycache__"))
        responses = list(case["replay"])
        random.shuffle(responses)
        request = {
            "prompt": case["prompt"],
            "context": case["context"],
            "responses": responses,
            "skill_dir": str(installed),
            "pin": pin,
            "max_microusd": per_run,
        }
        try:
            response = invoke(adapter, request, cwd, timeout)
        except (subprocess.SubprocessError, OSError, ValueError):
            return "missing evidence (adapter failed)"
        return live_score(case, pin, response)


def compare(cases, baseline, candidate, adapter, pin, *, budget, per_run, timeout, invoke=run_adapter):
    """Reserve the full ceiling for both attempts before starting a pair."""
    reserved = 0
    results = []
    for case in cases:
        if budget - reserved < 2 * per_run:
            results.append((case["id"], "budget", "budget"))
            continue
        reserved += 2 * per_run
        variants = [("baseline", baseline), ("candidate", candidate)]
        random.shuffle(variants)
        outcomes = {
            name: run_variant(case, skill, adapter, pin, per_run, timeout, invoke)
            for name, skill in variants
        }
        results.append((case["id"], outcomes["baseline"], outcomes["candidate"]))
    return results, reserved
