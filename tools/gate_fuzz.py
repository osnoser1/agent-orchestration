"""Generate pairwise gate stories for changed rule modules and reduce a divergence.

Seed probes measure which modules both archived CLIs reach. The module map
narrows dimensions only for observed rules with known input dependencies.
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
INPUT = "input"
ALL = (REF, RUN, ORDER, PHASE, INPUT)
MODULES = {
    **dict.fromkeys(("orch_repo_identity", "orch_item_refs", "orch_review_identity_reporting",
                     "orch_forge", "orch_scope", "orch_landing", "orch_landing_once"), (REF,)),
    "orch_harness": (RUN,),
    **dict.fromkeys(("orch_selection_receipts", "orch_dispatch_reviewer", "orch_review_candidate"), (REF, RUN, ORDER)),
    "orch_dispatch_select": (REF, RUN, ORDER, INPUT),
    **dict.fromkeys(("orch_cap_update", "orch_review_policy", "orch_review_containment",
                     "orch_review_ranges", "orch_review_deltas", "orch_review_range_evidence",
                     "orch_merge_review"), (REF, ORDER, PHASE)),
    "orch_landing_preflight": (REF, ORDER, PHASE, INPUT),
}

EMPTY_DELTA = "empty-delta-blocking-resolution"
CAPPED_REBASE = "capped-rebase-resolution"
BLOCKING_REPORT = "blocking-report-verdict"
EXTRA_SEEDS = {
    "orch_review_receipts": (EMPTY_DELTA, CAPPED_REBASE),
    "orch_review_deltas": (EMPTY_DELTA, CAPPED_REBASE),
    "orch_review_ranges": (EMPTY_DELTA, CAPPED_REBASE),
    "orch_review_range_evidence": (EMPTY_DELTA, CAPPED_REBASE),
    "orch_merge_review": (EMPTY_DELTA, CAPPED_REBASE),
    "orch_cap_update": (CAPPED_REBASE,),
    "orch_review_policy": (CAPPED_REBASE,),
    "orch_review_report": (BLOCKING_REPORT,),
    "orch_review_rounds": (BLOCKING_REPORT,),
}

REPLAY_ERROR = "replay_error"
PROFILE = Path(__file__).with_name("gate_profile.py")
REVIEW = "reviewer-replacement"
OBSERVE = "percent-encoded-run"
ALIASES = "alias-switch"
LINKED = "linked-issue-landing"
TARGET = "target-fresh"

RAW_RUN = "run:thread:mcp:launch:abc:ordinal:1"
ENCODED_RUN = "run:thread:mcp%3Alaunch%3Aabc:ordinal:1"
REFS = ("example#7", "github.com/team/example#7",
        "https://github.com/team/example/pull/7", "https://github.com/team/example/issues/7")
RUNS = ("final", RAW_RUN, ENCODED_RUN, "initial")
ORDERS = ("interposed", "seed", "late-negative", "retry")
# Inputs that target fact gathering cannot resolve. See the input-* stories. Inputs on which the
# base's land-check raises, such as missing target objects, have stories that stop at review-round.
INPUTS = ("head-tree", "head-blob", "head-unfetched", "head-missing-ref", "base-unfetched", "non-utf8-path",
          "no-remote", "undecodable-remote", "unreadable-policy")


def changed_modules(root, start, changed):
    scripts = gates.SKILL / "scripts"
    tracked = gates.git(root, "diff", "--name-only", "--no-renames", "-z", start, "--", str(scripts))
    paths = {Path(os.fsdecode(path)) for path in tracked.split(b"\0") if path}
    return sorted({path.stem for path in paths | changed if path.parent == scripts and path.match("orch*.py")})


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
    events = story.get("events") if isinstance(story, dict) else None
    if not isinstance(events, list) or not events or not all(isinstance(event, dict) for event in events):
        raise ValueError(f"{name}: set events to a nonempty list of event objects")
    story.pop("known_failure", None)
    story["events"] = [
        {key: value for key, value in event.items() if key not in {"expect", "known_actual"}}
        for event in events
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


def input_story(seed, level):
    """Give the target seed's select, report and land-check one input that target facts cannot resolve."""
    if level.startswith(("head-", "base-")):
        field, shape = level.split("-", 1)
        return dict(seed, events=[event if event["event"] == "scope" else dict(event, **{f"{field}_input": shape})
                                  for event in seed["events"]])
    if level == "non-utf8-path":
        # Scope cannot record a path that is not valid UTF-8 on either tree, so the variant starts at select.
        return dict(seed, non_utf8_path=True, events=[event for event in seed["events"] if event["event"] != "scope"])
    if level == "no-remote":
        # As in target-local: no remote and no remote-tracking refs.
        refs = {ref: None for ref in ("refs/remotes/origin/HEAD", "refs/remotes/origin/main")}
        return dict(seed, topology=dict(seed["topology"], remotes={}, branches=refs))
    if level == "undecodable-remote":
        # A second remote whose name is not valid UTF-8 beside origin.
        return dict(seed, non_utf8_remote=".")
    if level == "unreadable-policy":
        return dict(seed, unreadable_target_policy=True, head_policy=seed["target_policy"])
    raise ValueError(f"unknown input {level}")


def variants(root, active, extra_seeds=()):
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
    if INPUT in active:
        seed = read_seed(root, TARGET)
        for level in INPUTS:
            yield TARGET, {INPUT: level}, input_story(seed, level)
    for name in extra_seeds:
        yield name, {}, read_seed(root, name)


@dataclass(frozen=True)
class Divergence:
    index: int
    field: str
    before: list
    after: list

    @property
    def values(self):
        return tuple(rows[self.index].get(self.field, gates.MISSING) for rows in (self.before, self.after))

    @property
    def priority(self):
        if self.field in {"rc", "action"}:
            return 0
        return 1 if self.field == REPLAY_ERROR else 2


def replay_prefixes(root, tree, story, *, invoke=None):
    try:
        return gates.replay_story(root, tree, story, invoke=invoke)
    except gates.ReplayError as exc:
        return [*exc.rows, {REPLAY_ERROR: exc.detail}]


def seed_profiles(root, trees):
    """Cache seed prefix results per archived tree and story for this run."""
    seeds = {path.stem: read_seed(root, path.stem) for path in sorted((root / gates.STORIES).glob("*.json"))}
    if not seeds:
        raise ValueError(f"add a seed story under {gates.STORIES}")

    def profile(case):
        tree, (name, story) = case
        modules = set()

        def invoke(script, *args, cwd, **kwargs):
            report = cwd / "gate-profile.txt"
            report.unlink(missing_ok=True)
            result = gates.behaviour.call_orch(PROFILE, str(script), str(report), *args, cwd=cwd, **kwargs)
            for line in report.read_text().splitlines():
                path = Path(line)
                if path.parent == Path("scripts") and path.match("orch*.py"):
                    modules.add(path.stem)
            return result

        rows = replay_prefixes(root, tree, story, invoke=invoke)
        return (tree, json.dumps(story, sort_keys=True)), name, rows, modules

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(profile, product(trees, seeds.items())))
    cache, reached = {}, {}
    for key, name, rows, modules in results:
        cache[key] = rows
        reached.setdefault(name, set()).update(modules)
    return cache, reached


def first_divergence(before, after):
    best = None
    for index, (left, right) in enumerate(zip(before, after)):
        if REPLAY_ERROR in left or REPLAY_ERROR in right:
            if (REPLAY_ERROR in left) != (REPLAY_ERROR in right):
                field = REPLAY_ERROR
            else:
                break
        elif fields := gates.compare_decisions(left, right)[0]:
            field = next(name for name in ("rc", "action", "ledger_delta", *sorted(fields)) if name in fields)
        else:
            continue
        result = Divergence(index, field, before, after)
        if result.priority == 0:
            return result
        if best is None or result.priority < best.priority:
            best = result
    return best


def shrink(story, divergence, probe):
    """Try chunks down to individual events, preserving the selected divergence.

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
        if (result and candidate[result.index] is trigger and result.field == field
                and result.values == divergence.values):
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
    rows = divergence.before
    if REPLAY_ERROR in rows[divergence.index]:
        rows = divergence.after
    events = [dict(event, expect={"action": row["action"]})
              for event, row in zip(story["events"], rows[:len(story["events"])], strict=True)]
    trigger = rows[divergence.index]
    if divergence.field == REPLAY_ERROR and "rc" in trigger:
        events[-1]["expect"]["rc"] = trigger["rc"]
    events[-1]["expect"][divergence.field] = trigger.get(divergence.field, gates.MISSING)
    return dict(story, events=events)


def evaluate_variants(root, base, temp, diagnostics):
    old, new, start, _, changed = gates.stage_trees(root, base, temp)
    modules = changed_modules(root, start, changed)
    if not modules:
        return modules, set(), 0, [], None
    cache, reached = seed_profiles(root, (old, new))
    observed = set().union(*reached.values())
    unseen = sorted(set(modules) - observed)
    active = {dim for module in modules for dim in (MODULES.get(module, ALL) if module in observed else ALL)}
    if unseen:
        diagnostics(f"warning: gate-fuzz: seed probes did not reach {', '.join(unseen)}; running all dimensions; "
                    f"action: add a story reaching those modules under {gates.STORIES}")
    extra_seeds = {name for module in modules for name in EXTRA_SEEDS.get(module, ())}
    unrestricted = set(modules) - MODULES.keys()
    extra_seeds.update(name for name, covered in reached.items() if unseen or covered & unrestricted)
    cases_by_input = {}
    for name, levels, story in variants(root, active, sorted(extra_seeds)):
        cases_by_input.setdefault((name, json.dumps(story, sort_keys=True)), (name, levels, story))
    cases = list(cases_by_input.values())

    def compare(story):
        key = json.dumps(story, sort_keys=True)
        return tuple(cache[(tree, key)] if (tree, key) in cache else replay_prefixes(root, tree, story)
                     for tree in (old, new))

    with ThreadPoolExecutor(max_workers=4) as pool:
        replays = list(pool.map(compare, (story for _, _, story in cases)))
    complete, stopped, failure = 0, [], None
    for case, (before, after) in zip(cases, replays, strict=True):
        name, levels, story = case
        base_error = before[-1].get(REPLAY_ERROR)
        branch_error = after[-1].get(REPLAY_ERROR)
        if base_error is None and branch_error is None:
            complete += 1
        elif base_error is not None and branch_error is not None and len(before) == len(after):
            stopped.append((f"{name} {levels} prefix {len(before)}", base_error))
        if (result := first_divergence(before, after)) and (failure is None or result.priority < failure[1].priority):
            failure = case, result
    if stopped:
        affected = ", ".join(name for name, _ in stopped)
        diagnostics(f"warning: gate-fuzz: {len(stopped)} of {len(cases)} variants stopped on both trees "
                    f"({affected}); first error: {stopped[0][1]!r}; action: fix the shared replay failure "
                    f"using python3 tools/repo.py gate-diff --base {shlex.quote(base)} --root {shlex.quote(str(root))}")
    if failure is None and complete != len(cases):
        raise ValueError(f"comparison incomplete: {complete} of {len(cases)} variants reached the end on both trees")
    seeds = sorted({name for name, _, _ in cases})
    if failure is None:
        return modules, active, len(cases), seeds, None
    (name, levels, story), result = failure
    reduced, witness = shrink(story, result, lambda candidate: first_divergence(*compare(candidate)))
    return modules, active, len(cases), seeds, (name, levels, len(story["events"]), reduced, witness)


def run(root, base, *, output=None, out=print, diagnostics=None):
    if diagnostics is None:
        diagnostics = partial(print, file=sys.stderr)
    command = ["python3", "tools/repo.py", "gate-fuzz", "--base", base]
    if Path.cwd() != root:
        command.extend(("--root", str(root)))
    retry = shlex.join(command)
    try:
        with tempfile.TemporaryDirectory(prefix="gate-fuzz-") as folder:
            modules, active, count, seeds, failure = evaluate_variants(root, base, Path(folder).resolve(), diagnostics)
        if failure is None:
            if count:
                out(f"ok: gate-fuzz: {count} variants, modules {', '.join(modules)}, "
                    f"dimensions {', '.join(sorted(active))}, seeds {', '.join(seeds)}")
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
        diagnostics(f"warning: gate-fuzz: {name} {levels}, {count} variants, modules {', '.join(modules)}, "
                    f"{original} -> {len(story['events'])} events; "
                    f"prefix {witness.index + 1} ({story['events'][-1]['event']}) changed {witness.field}: "
                    f"{witness.values[0]!r} -> {witness.values[1]!r}; "
                    f"action: save {source} under {gates.STORIES}, verify the expected decision, then run {retry}")
        return 1
    except (OSError, ValueError, KeyError, TypeError, IndexError, subprocess.SubprocessError, zipfile.BadZipFile) as exc:
        diagnostics(f"error: gate-fuzz: {' '.join(str(exc).splitlines())}; action: correct the inputs and run {retry}")
        return 2
