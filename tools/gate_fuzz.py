"""Generate pairwise gate stories for changed rule modules and reduce a divergence.

The module map lists each rule's input dependencies. Newly discovered modules
run all dimensions until classified.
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
                     "orch_core", "orch_core_compat", "orch_ledger", "orch_ledger_log", "orch_ledger_writes",
                     "orch_store", "orch_gate_state", "orch_gate_policy", "orch_assets", "orch_assets_models",
                     "orch_assets_yaml", "orch_capacity", "orch_decisions", "orch_dispatch_below_tier",
                     "orch_dispatch_candidates", "orch_dispatch_launch", "orch_instance_limits", "orch_gate_defer",
                     "orch_idempotency", "orch_json", "orch_projection", "orch_quota_pacing", "orch_quota_probes",
                     "orch_ranking", "orch_outcomes", "orch_selection_history", "orch_protocol_advisories",
                     "orch_retro", "orch_retro_upstream", "orch_friction_signal", "orch_handback",
                     "orch_backlog", "orch_calibration_report", "orch_policy", "orch_policy_parser",
                     "orch_policy_schema", "orch_native_entry"), ALL),
    **dict.fromkeys(("orch_repo_identity", "orch_item_refs", "orch_review_identity_reporting",
                     "orch_forge", "orch_scope", "orch_landing", "orch_landing_once"), (REF,)),
    "orch_harness": (RUN,),
    **dict.fromkeys(("orch_selection_receipts", "orch_dispatch_reviewer", "orch_dispatch_select",
                     "orch_review_candidate"), (REF, RUN, ORDER)),
    **dict.fromkeys(("orch_review_cap", "orch_review_rounds", "orch_review_receipts",
                     "orch_dispatch_check", "orch_landing_check", "orch_landing_policy",
                     "orch_landing_followups", "orch_review_inputs", "orch_review_plan",
                     "orch_review_report", "orch_review_shadow"), ALL),
    **dict.fromkeys(("orch_cap_update", "orch_review_policy", "orch_review_containment",
                     "orch_review_ranges", "orch_review_deltas", "orch_review_range_evidence",
                     "orch_landing_preflight", "orch_merge_review"), (REF, ORDER, PHASE)),
}

EXEMPT = frozenset("""
    orch_approvals orch_assets_check orch_assets_check_diagnostics orch_assets_check_selection orch_assets_edit
    orch_board orch_brief_bridge orch_calibration orch_calibration_cache orch_check orch_codex_schedule
    orch_dispatch_orchestrator orch_dispatch_quota orch_escalation orch_exhaust orch_failure orch_followups
    orch_hook orch_item orch_item_dispatch orch_item_handoff orch_item_lifecycle orch_launch_reporting
    orch_ledger_repair orch_ledger_reports orch_pause orch_plans orch_private_terms orch_probe orch_reset
    orch_retro_report orch_snapshot orch_tick orch_usage orch_usage_commands orch_usage_reports orch_usage_tiers
""".split())

EMPTY_DELTA = "empty-delta-blocking-resolution"
CAPPED_REBASE = "capped-rebase-resolution"
EXTRA_SEEDS = {
    "orch_review_receipts": (EMPTY_DELTA, CAPPED_REBASE),
    "orch_review_deltas": (EMPTY_DELTA, CAPPED_REBASE),
    "orch_review_ranges": (EMPTY_DELTA, CAPPED_REBASE),
    "orch_review_range_evidence": (EMPTY_DELTA, CAPPED_REBASE),
    "orch_merge_review": (EMPTY_DELTA, CAPPED_REBASE),
    "orch_cap_update": (CAPPED_REBASE,),
    "orch_review_policy": (CAPPED_REBASE,),
}

REPLAY_ERROR = "replay_error"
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
    modules = sorted({path.stem for path in paths | changed if path.parent == scripts and path.match("orch*.py")}
                     - EXEMPT)
    unknown = sorted(set(modules) - MODULES.keys())
    return modules, {dimension for module in modules for dimension in MODULES.get(module, ALL)}, unknown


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


def replay_prefixes(root, tree, story):
    try:
        return gates.replay_story(root, tree, story)
    except gates.StoryReplayError as exc:
        return [*exc.rows, {REPLAY_ERROR: exc.detail}]


def first_divergence(root, old, new, story):
    before = replay_prefixes(root, old, story)
    after = replay_prefixes(root, new, story)
    best = None
    for index, (left, right) in enumerate(zip(before, after)):
        if REPLAY_ERROR in left or REPLAY_ERROR in right:
            if (REPLAY_ERROR in left) != (REPLAY_ERROR in right):
                field = REPLAY_ERROR
            else:
                break
        elif fields := {name for name, _, _ in gates.changed_fields(left, right)}:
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
    modules, active, unknown = dimensions(root, start, changed)
    for module in unknown:
        diagnostics(f"warning: gate-fuzz: unmapped module {module}; running all dimensions; "
                    f"action: add {module} to MODULES or EXEMPT in tools/gate_fuzz.py")
    extra_seeds = {name for module in modules for name in EXTRA_SEEDS.get(module, ())}
    if unknown:
        extra_seeds.update((EMPTY_DELTA, CAPPED_REBASE))
    cases = list(variants(root, active, sorted(extra_seeds)))
    probe = partial(first_divergence, root, old, new)

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = pool.map(probe, (story for _, _, story in cases))
        failure = min(((case, result) for case, result in zip(cases, results, strict=True) if result),
                      key=lambda entry: entry[1].priority, default=None)
    seeds = sorted({name for name, _, _ in cases})
    if failure is None:
        return modules, active, len(cases), seeds, None
    (name, levels, story), result = failure
    reduced, witness = shrink(story, result, probe)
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
        diagnostics(f"warning: gate-fuzz: {name} {levels}, {count} variants, "
                    f"{original} -> {len(story['events'])} events; "
                    f"prefix {witness.index + 1} ({story['events'][-1]['event']}) changed {witness.field}: "
                    f"{witness.values[0]!r} -> {witness.values[1]!r}; "
                    f"action: save {source} under {gates.STORIES}, verify the expected decision, then run {retry}")
        return 1
    except (OSError, ValueError, KeyError, TypeError, IndexError, subprocess.SubprocessError, zipfile.BadZipFile) as exc:
        diagnostics(f"error: gate-fuzz: {' '.join(str(exc).splitlines())}; action: correct the inputs and run {retry}")
        return 2
