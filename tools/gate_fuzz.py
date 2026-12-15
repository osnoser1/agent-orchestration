"""Generate pairwise gate stories for changed rule modules and reduce a divergence.

The module map lists each rule's input dependencies. Modules outside the map
have no fuzz lane.
"""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import partial
from itertools import combinations, product
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import zipfile

from . import gate_diff as gates

REF = "ref"
RUN = "run"
ORDER = "order"
PHASE = "phase"
ALL = (REF, RUN, ORDER, PHASE)
MODULES = {
    **dict.fromkeys(("orch", "orch_cli", "orch_cli_options", "orch_command_dispatcher",
                     "orch_core", "orch_core_compat", "orch_ledger", "orch_ledger_log",
                     "orch_ledger_writes", "orch_store", "orch_gate_state", "orch_gate_policy"), ALL),
    **dict.fromkeys(("orch_repo_identity", "orch_item_refs", "orch_review_identity_reporting",
                     "orch_forge", "orch_scope", "orch_landing", "orch_landing_once"), (REF,)),
    "orch_harness": (RUN,),
    **dict.fromkeys(("orch_selection_receipts", "orch_dispatch_reviewer", "orch_dispatch_select",
                     "orch_review_candidate"), (REF, RUN, ORDER)),
    **dict.fromkeys(("orch_review_cap", "orch_review_rounds", "orch_review_receipts",
                     "orch_dispatch_check", "orch_landing_check", "orch_landing_policy"), ALL),
    **dict.fromkeys(("orch_cap_update", "orch_review_policy", "orch_review_containment",
                     "orch_review_ranges", "orch_review_deltas", "orch_review_range_evidence",
                     "orch_landing_preflight", "orch_merge_review", "orch_gate_defer"), (REF, ORDER, PHASE)),
}

REVIEW = "reviewer-replacement"
OBSERVE = "percent-encoded-run"
ALIASES = "alias-switch"
LINKED = "linked-issue-landing"

RAW_RUN = "run:thread:mcp:launch:abc:ordinal:1"
ENCODED_RUN = "run:thread:mcp%3Alaunch%3Aabc:ordinal:1"
REFS = ("example#7", "github.com/team/example#7",
        "https://github.com/team/example/pull/7", "https://github.com/team/example/issues/7")
RUNS = ("final", RAW_RUN, ENCODED_RUN, "initial")
ORDERS = ("interposed", "seed", "late-negative", "retry")


def dimensions(root, start, changed):
    scripts = gates.SKILL / "scripts"
    tracked = gates.git(root, "diff", "--name-only", "--no-renames", "-z", start, "--", str(scripts))
    paths = {Path(os.fsdecode(path)) for path in tracked.split(b"\0") if path}
    modules = sorted({path.stem for path in paths | changed if path.parent == scripts and path.suffix == ".py"}
                     & MODULES.keys())
    return modules, {dimension for module in modules for dimension in MODULES[module]}


def pairwise(domains):
    """Greedily cover all level pairs. Ties follow the domain and level order."""
    candidates = list(product(*domains))
    if len(domains) == 1:
        return candidates
    covered_by = {
        row: set(combinations(enumerate(row), 2))
        for row in candidates
    }
    uncovered = set().union(*covered_by.values())
    rows = []
    while uncovered:
        row = max(candidates, key=lambda candidate: len(covered_by[candidate] & uncovered))
        rows.append(row)
        uncovered.difference_update(covered_by[row])
    return rows


def combinations_for(active, levels):
    names = [name for name in ALL if name in active and name in levels]
    if names:
        for row in pairwise([levels[name] for name in names]):
            yield dict(zip(names, row, strict=True))


def read_seed(root, name):
    story = json.loads((root / gates.STORIES / (name + ".json")).read_text())
    story.pop("known_failure", None)
    story["events"] = [
        {key: value for key, value in event.items() if key not in {"expect", "known_actual"}}
        for event in story["events"]
    ]
    return story


def reviewer_story(seed, levels):
    scope, initial, cap, bind, replacement, final, follow = seed["events"]
    run = levels.get(RUN, bind["run"])
    bind, final = dict(bind, run=run), dict(final, run=run)
    replacement = dict(replacement)
    if REF in levels:
        replacement["ref"] = levels[REF]
    events = [scope, initial, cap, bind, replacement]
    order = levels.get(ORDER)
    if order == "interposed":
        events.append(dict(final, run=replacement["run"]))
    elif order == "retry":
        events.append(dict(bind))
    events.extend((final, follow))
    if order == "late-negative":
        events.append(dict(final, run=replacement["run"], result="regression"))
    return dict(seed, events=events, max_rounds=levels.get(PHASE, seed["max_rounds"]))


def linked_variants(root, active):
    seed = read_seed(root, LINKED)
    scope, report, land = seed["events"]
    domains = {REF: (seed["ref"], land["forge_target"]), RUN: RUNS[:3]}
    for levels in combinations_for(active, domains):
        yield LINKED, levels, dict(seed, ref=levels.get(REF, seed["ref"]),
                                  events=[scope, dict(report, run=levels.get(RUN, report["run"])), land])


def variants(root, active):
    levels = {REF: REFS, RUN: RUNS, ORDER: ORDERS, PHASE: (1, 2)}
    if active:
        seed = read_seed(root, REVIEW)
        for values in combinations_for(active, levels):
            yield REVIEW, values, reviewer_story(seed, values)
    if REF in active:
        seed = read_seed(root, ALIASES)
        for ref in REFS:
            events = [dict(event, ref=ref) if "ref" in event else event for event in seed["events"]]
            yield ALIASES, {REF: ref}, dict(seed, events=events)
        yield from linked_variants(root, active)
    if RUN in active:
        seed = read_seed(root, OBSERVE)
        event, = seed["events"]
        for run in (RAW_RUN, ENCODED_RUN):
            observation = dict(event["observation"], runId=run)
            yield OBSERVE, {RUN: run}, dict(seed, events=[dict(event, observation=observation)])


@dataclass(frozen=True)
class Divergence:
    index: int
    field: str
    before: list
    after: list

    @property
    def values(self):
        return tuple(rows[self.index].get(self.field, gates.MISSING) for rows in (self.before, self.after))


def first_divergence(root, old, new, story):
    before = gates.replay_story(root, old, story)
    after = gates.replay_story(root, new, story)
    for index, (left, right) in enumerate(zip(before, after, strict=True)):
        if fields := {name for name, _, _ in gates.changed_fields(left, right)}:
            field = next(name for name in ("rc", "action", "ledger_delta", *sorted(fields)) if name in fields)
            return Divergence(index, field, before, after)
    return None


def shrink(story, divergence, probe):
    """Try chunks down to individual events, preserving the first divergence.

    Reject removals that leave a named commit or action unresolved.
    """
    events = story["events"][:divergence.index + 1]
    trigger = events[-1]
    field = divergence.field

    def check(candidate):
        try:
            result = probe(dict(story, events=candidate))
        except ValueError:
            return None
        if result and candidate[result.index] is trigger and result.field == field:
            if field not in {"rc", "action"} or result.values == divergence.values:
                return result
        return None

    granularity = 2
    while len(events) > 1:
        predecessors = len(events) - 1
        width = (predecessors + granularity - 1) // granularity
        for start in range(0, predecessors, width):
            end = min(start + width, predecessors)
            candidate = events[:start] + events[end:]
            if result := check(candidate):
                events, divergence = candidate, result
                granularity = max(2, granularity - 1)
                break
        else:
            if width == 1:
                break
            granularity *= 2
    return dict(story, events=events), divergence


def as_regression(story, divergence):
    events = [dict(event, expect={"action": row["action"]})
              for event, row in zip(story["events"], divergence.before[:len(story["events"])], strict=True)]
    events[-1]["expect"][divergence.field] = divergence.values[0]
    return dict(story, events=events)


def evaluate_variants(root, base, temp):
    old, new, start, _, changed = gates.stage_trees(root, base, temp)
    modules, active = dimensions(root, start, changed)
    cases = list(variants(root, active))
    if not cases:
        return modules, active, 0, None
    probe = partial(first_divergence, root, old, new)

    def replay(case):
        name, levels, story = case
        try:
            return probe(story)
        except ValueError as exc:
            raise ValueError(f"{name} {levels}: {exc}") from exc

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(replay, cases))
    for (name, levels, story), result in zip(cases, results, strict=True):
        if result:
            reduced, witness = shrink(story, result, probe)
            return modules, active, len(cases), (name, levels, len(story["events"]), reduced, witness)
    return modules, active, len(cases), None


def run(root, base, *, output=None, out=print, diagnostics=None):
    if diagnostics is None:
        diagnostics = partial(print, file=sys.stderr)
    command = ["python3", "tools/repo.py", "gate-fuzz", "--base", base]
    if Path.cwd() != root:
        command.extend(("--root", str(root)))
    retry = shlex.join(command)
    try:
        with tempfile.TemporaryDirectory(prefix="gate-fuzz-") as folder:
            modules, active, count, failure = evaluate_variants(root, base, Path(folder).resolve())
        if failure is None:
            if count:
                out(f"ok: gate-fuzz: {count} variants, modules {', '.join(modules)}, dimensions {', '.join(sorted(active))}")
            else:
                out("ok: gate-fuzz: no mapped gate rule changed")
            return 0
        name, levels, original, story, witness = failure
        payload = json.dumps(as_regression(story, witness), indent=2) + "\n"
        if output is None:
            out(payload.rstrip())
            source = "the JSON on stdout"
        else:
            with output.open("x", encoding="utf-8") as stream:
                stream.write(payload)
            source = str(output)
        diagnostics(f"warning: gate-fuzz: {name} {levels}, {count} variants, "
                    f"{original} -> {len(story['events'])} events; "
                    f"prefix {witness.index + 1} ({story['events'][-1]['event']}) changed {witness.field}: "
                    f"{witness.values[0]!r} -> {witness.values[1]!r}; "
                    f"action: save {source} under {gates.STORIES}, verify the expected decision, then run {retry}")
        return 1
    except (OSError, ValueError, KeyError, TypeError, IndexError, subprocess.SubprocessError, zipfile.BadZipFile) as exc:
        diagnostics(f"error: gate-fuzz: {' '.join(str(exc).splitlines())}; action: correct the inputs and run {retry}")
        return 2
