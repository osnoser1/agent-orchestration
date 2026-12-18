"""Compute coordinator child-health summaries from plans and ledger evidence."""

import os
import re
from collections import defaultdict


ACTION = "read the child thread and plan; reprioritise it before the owner asks (pull a tooling fix ahead, split a PR, or stop and redesign)"
REDESIGN_ACTION = ("read the child thread and plan; caps keep closing its PRs: open or route to a redesign epic, not more patches "
                   "(old-path fixes only for security leaks or P1 landing blockers)")


def action(summaries):
    return REDESIGN_ACTION if any(row["alert"] and row["cap_alert"] for row in summaries) else ACTION


def _done(core, state, options):
    return core._state_kind(state, options) == "done" or bool(re.match(r"^hecho(?:\W|$)", state.casefold().strip()))


def child_health_settings(core, assets, policy=None):
    value = core._preference(assets, "supervision.child_health", {})
    project = core._map(core._map(policy).get("Supervision")).get("child_health")
    if project == "off":
        return None
    if isinstance(project, dict):
        value = {**core._map(value), **project}
    if value == "off":
        return None
    value = core._map(value)
    defaults = {"window_hours": 24, "cap_closures": 2, "repeat_friction": 2, "escalations": 2}
    return {key: value.get(key) if core._POSITIVE_INT(value.get(key)) and (key != "repeat_friction" or value[key] >= 2) else default
            for key, default in defaults.items()}


def _header(core, plan, name):
    values = core._plans_module._plan_fields(plan["plain"][:plan["span"][1]], {name: "value"}).get("value", [])
    return values[0].strip("`") if len(values) == 1 else None


def discover_children(core, pdir, coordinator, options, known=None):
    if not coordinator:
        return []
    plans = []
    if known is None:
        known = {}
        try:
            names = os.listdir(pdir)
        except FileNotFoundError:
            return []
        for name, path, _ in core._board_paths(pdir, names):
            if path:
                try:
                    known[name] = core._read_plan(path)
                except (OSError, ValueError):
                    continue
    for name, plan in known.items():
        if not plan["span"]:
            continue
        owner = core._owning_thread(plan, {}, options["thread_id_max_chars"])
        if owner:
            plans.append((name, plan, owner))
    delegated = {thread for _, plan, owner in plans if owner == coordinator
                 for row in core._item_rows(plan) if not _done(core, row["state"], options) for thread in row["threads"]}
    return [(name, plan, owner) for name, plan, owner in plans if owner != coordinator and
            (_header(core, plan, "reports to") == coordinator or owner in delegated)]


def _row_refs(core, row, repo, options):
    refs, _ = core._forge_refs(row["ref"], repo, options["forge_batch_size"])
    for match in core._forge_matches(row["state"]):
        if match["repo"] or match["url"]:
            extra, _ = core._forge_refs(match.group(), repo, options["forge_batch_size"])
            refs.update(extra)
    return {(name.casefold(), number) for name, number in refs}


def _ledger_key(core, row, aliases, repos):
    decoded = core._refs._decode(core, row)
    if decoded and decoded[0] in ("pr", "issue", "github"):
        repo = decoded[1].removeprefix("github.com/").casefold()
        return (repo, int(decoded[2])) if decoded[2].isdigit() else None
    if "ref_identity" in row and (not decoded or decoded[0] != "local"):
        return None
    ref = decoded[2] if decoded and decoded[0] == "local" else row.get("ref")
    if not isinstance(ref, str):
        return None
    number = re.fullmatch(r"(?:PR-?|#)([1-9][0-9]*)", ref, re.I)
    if not number:
        refs, _ = core._forge_refs(ref, None, 100)
        return next(iter(refs), None) if len(refs) == 1 else None
    raw = decoded[1] if decoded and decoded[0] == "local" else row.get("repo")
    raw = core._alias_repo(core._repo_key(raw), aliases) if isinstance(raw, str) else None
    candidates = [name for name in repos if raw and core._alias_repo(core._repo_key(name), aliases) == raw]
    return (candidates[0], int(number[1])) if len(candidates) == 1 else None


def summarize(core, children, entries, assets, options, now, policy):
    config = child_health_settings(core, assets, policy)
    if not config or not children:
        return []
    aliases = core._repo_aliases(assets)
    indexed, summaries, repos = defaultdict(list), [], set()
    for name, plan, owner in children:
        rows = core._item_rows(plan)
        repo = core._plan_repo(plan, options)
        refs = {}
        done = opened = 0
        for row in rows:
            kind = core._state_kind(row["state"], options)
            spanish = row["state"].casefold().strip()
            done_state = _done(core, row["state"], options)
            parked = kind == "blocked" or bool(re.match(r"^bloqueado(?:\W|$)", spanish))
            landed = bool(re.match(r"^(?:merged|landed)(?:\W|$)", spanish))
            stamp = core._ts({"ts": row["updated"]})
            if done_state and stamp and 0 <= (now - stamp).total_seconds() <= config["window_hours"] * 3600:
                done += 1
            opened += int(not done_state)
            for ref in _row_refs(core, row, repo, options):
                old = refs.get(ref, (True, False, False))
                refs[ref] = (old[0] and done_state, old[1] or parked, old[2] or landed)
        result = {"plan": name, "thread": owner, "done": done, "open": opened,
                  "caps": set(), "escalated": set(), "escalations": 0, "frictions": defaultdict(set), "rounds": defaultdict(dict)}
        summaries.append(result)
        for ref, (closed, parked, landed) in refs.items():
            indexed[ref].append((result, closed, parked, landed))
            repos.add(ref[0])
    threshold = core._escalation_prefs(assets)["findings"]
    review = core._review_options(assets, policy)
    cap = core._sibling_module("orch_review_cap")
    for pos, row in entries:
        stamp = core._ts(row)
        if not stamp or not 0 <= (now - stamp).total_seconds() <= config["window_hours"] * 3600:
            continue
        key = _ledger_key(core, row, aliases, repos)
        for result, closed, parked, landed in indexed.get(key, ()):
            event = row.get("event")
            if event == "friction" and core._sibling_module("orch_friction_signal").valid_signature(row.get("signature")):
                result["frictions"][row["signature"]].add(key)
            elif event == "review-cap" and not landed and (closed or parked or row.get("decision") == "close-and-redesign"):
                result["caps"].add(key)
            elif event == "review-round":
                core._review_rounds.remember_round(core, result["rounds"][key], key, pos, row)
            elif (event == "escalate" and not closed and
                  (row.get("cause") in ("rework", "status") or
                   (core._is_int(row.get("findings")) and row["findings"] >= threshold))):
                result["escalated"].add(key)
                result["escalations"] += 1
    for result in summaries:
        for key, rounds in result.pop("rounds").items():
            numbered = list(cap.numbered_rounds(rounds.values(), review))
            eligible = [(closed, parked) for target, closed, parked, landed in indexed[key] if target is result and not landed]
            at_cap = numbered and numbered[-1][0] >= review["max_rounds"]
            redesign = any(core._review_outcome(row, number, review) == "redesign" for number, row in numbered)
            if eligible and (redesign or (at_cap and any(closed or parked for closed, parked in eligible))):
                result["caps"].add(key)
        repeats = sorted(sig for sig, refs in result.pop("frictions").items() if len(refs) >= config["repeat_friction"])
        result["caps"] = len(result["caps"])
        result["escalated"] = len(result["escalated"])
        result["repeated_friction"] = repeats
        result["cap_alert"] = result["caps"] >= config["cap_closures"]
        result["alert"] = (result["cap_alert"] or bool(repeats)
                           or result["escalations"] >= config["escalations"])
    return summaries


def lines(core, summaries):
    for row in summaries:
        signatures = ", ".join(row["repeated_friction"]) or "none"
        thread = row["thread"] if core._FULL else core._shown(row["thread"], 60)
        plan = row["plan"] if core._FULL else core._shown(row["plan"], 60)
        signatures = signatures if core._FULL else core._shown(signatures, 100)
        yield (f"child health: {thread} | plan {plan} | "
               f"cap {row['caps']} | escalated {row['escalated']} | escalations {row['escalations']} | friction {signatures} | "
               f"items {row['done']} done, {row['open']} open" + (" | attention" if row["alert"] else ""))


def board(core, a, pdir, assets, options, now, policy, entries, plans):
    if not child_health_settings(core, assets, policy) or not a.mine:
        return [], None
    children = discover_children(core, pdir, a.mine, options, plans)
    summaries = summarize(core, children, entries, assets, options, now, policy)
    return list(lines(core, summaries)), action(summaries) if any(row["alert"] for row in summaries) else None


def tick_batch(core, a, pdir, options, now):
    assets = options["tier_assets"]
    if not child_health_settings(core, assets, options["tier_policy"]) or not a.mine:
        return []
    children = discover_children(core, pdir, a.mine, options["board"])
    if not children:
        return []
    entries = core._sibling_module("orch_selection_history").ranking_rows(core, options["ledger"], backlog=True)
    return summarize(core, children, entries, assets, options["board"], now, options["tier_policy"])


def tick_snapshot(core, path, options, now):
    assets = options["tier_assets"]
    plan_path = path.removesuffix(core._THREAD_SNAPSHOT) + ".md"
    if not child_health_settings(core, assets, options["tier_policy"]) or not os.path.isfile(plan_path):
        return []
    plan = core._read_plan(plan_path)
    snapshot = core._read_snapshot(path)
    owner = core._owning_thread(plan, snapshot, options["board"]["thread_id_max_chars"])
    children = discover_children(core, os.path.dirname(path), owner, options["board"])
    if not children:
        return []
    entries = core._sibling_module("orch_selection_history").ranking_rows(core, options["ledger"], backlog=True)
    summaries = summarize(core, children, entries, assets, options["board"], now, options["tier_policy"])
    options["child_health_entries"] = entries
    return summaries
