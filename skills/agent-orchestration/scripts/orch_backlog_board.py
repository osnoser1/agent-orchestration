"""Board and reconciliation views of the shared backlog ranking."""

from collections import defaultdict
import os


class PlanReadError(OSError):
    """A plan cannot be read for backlog ranking."""


def item_config(backlog, item):
    if (backlog.policy_repo and backlog.policy_repo == item.ref[0]
            and (not item.qualified or item.qualified == backlog.policy_forge)):
        return backlog.priority_config
    return backlog.global_priority_config


def target_config(backlog):
    if (backlog.policy_repo and backlog.policy_repo == backlog.target
            and (not backlog.forge_target or backlog.forge_target == backlog.policy_forge)):
        return backlog.priority_config
    return backlog.global_priority_config


def _legacy_missing_notes(core, a, backlog, ranked, *, plan=None):
    scoped = {item.ref for item in ranked}
    qualified, unqualified = defaultdict(list), []
    for key, repo in sorted(backlog.missing.items()):
        if key not in scoped and (plan or key[0] != backlog.target):
            continue
        if repo:
            qualified[repo].append(f"{repo}#{key[1]}")
        else:
            unqualified.append(f"#{key[1]}")
    for repo, refs in sorted(qualified.items()):
        command = core._orch_command(a, "board", "--reconcile", "--forge-repo", repo,
                                     preserve=("assets", "ledger", "plans_dir", "now"))
        yield "missing forge observation for " + ", ".join(refs) + "; run " + command
    if unqualified:
        yield ("missing forge observation for " + ", ".join(unqualified)
               + "; run orch.py board --reconcile --forge-repo <owner/repo> for the repository")



def missing_notes(core, a, backlog, ranked, *, plan=None):
    cfg = target_config(backlog)
    if not cfg["enabled"]:
        yield from _legacy_missing_notes(core, a, backlog, ranked, plan=plan)
        return
    scoped = {item.ref for item in ranked}
    missing = [(key, repo) for key, repo in sorted(backlog.missing.items())
               if key in scoped or (not plan and key[0] == backlog.target)]
    if not missing:
        return
    known = [f"{repo}#{key[1]}" for key, repo in missing if repo]
    unknown = [f"#{key[1]}" for key, repo in missing if not repo]
    if known:
        command = core._orch_command(a, "board", "--reconcile", preserve=("assets", "ledger", "plans_dir", "now"))
        yield "missing forge observation for " + ", ".join(known) + "; run " + command
    if unknown:
        yield "identify the repository for " + ", ".join(unknown) + "; add qualified refs to a plan and run orch.py board --reconcile"


def _reconcile_board(core, a, assets, ap, now, options, plans, entries, repo):
    ranking = core._sibling_module("orch_backlog")
    forge = core._sibling_module("orch_item_refs")
    repos = {repo} if repo else {name for plan, _ in plans.values() if (name := core._plan_repo(plan, options))}
    has_signals = any(row.get("signature") for _, row in entries)
    if not repos and has_signals:
        rc, remote = core._git(a.repo or core._default_repo_dir(), "remote", "get-url", "origin")
        if not rc and (identity := core._landing_remote_repo(remote.strip())) and identity.startswith("github.com/"):
            if inferred := core._forge_repo(identity.removeprefix("github.com/")):
                repos.add(inferred)
    wanted = defaultdict(set)
    aliases = core._repo_aliases(assets)
    by_name = defaultdict(set)
    for name in repos:
        by_name[core._alias_repo(core._repo_key(name), aliases).casefold()].add(name)
    for _, row in entries:
        if (stamp := core._ts(row)) and stamp <= now and (
                parsed := ranking.issue_ref(core, ranking._stored_issue(row.get("issue")), legacy=True)):
            qualified, number = parsed
            raw_repo = row.get("repo")
            alias = core._alias_repo(core._repo_key(raw_repo), aliases).casefold() if isinstance(raw_repo, str) else None
            candidates = by_name.get(alias, ())
            qualified = core._forge_repo(qualified) or (next(iter(candidates)) if len(candidates) == 1 else None)
            if qualified and (not repo or qualified == repo):
                wanted[qualified].add(number)
    states = core._forge_states(wanted, options, ap, now)
    missing = [f"{name}#{n}" for name, numbers in sorted(wanted.items()) for n in sorted(numbers)
               if (name, n) not in states]
    repos.update(wanted)
    missing_repos = forge.reconcile_issue_signatures(core, ap, options, now, repos, core._sibling_module("orch_friction_signal").oldest_in_window(core, assets, now, entries, ranking.BLOCKING_WINDOW_DAYS)) if repo or has_signals else set()
    return [*sorted(missing_repos),
            *(["forge reconciliation incomplete for " + ", ".join(missing)] if missing else [])]


def board_ranking(core, a, assets, ap, now, options, plans):
    ranking = core._sibling_module("orch_backlog")
    repo = core._forge_repo(core._opt_str(a, "forge_repo"))
    ledger = core._opt_str(a, "ledger") or core.def_ledger(ap)
    entries = core._sibling_module("orch_selection_history").ranking_rows(
        core, ledger, backlog=True, cache_writes=getattr(a, "_read_only_query", False) is not True)
    notes = _reconcile_board(core, a, assets, ap, now, options, plans, entries, repo) if (
        a.reconcile or options["reconcile"]) else []
    backlog = ranking.load(core, a, assets, ap, now, repo=repo, entries=entries, plans=plans)
    ranked = backlog.ranked()
    items = [(f"https://github.com/{item.qualified}/issues/{item.ref[1]}" if item.qualified
              else f"{item.ref[0]}#{item.ref[1]}", item, False) for item in ranked if item.window_count > 1]
    for signature, item in backlog.signals.items():
        if item.window_count >= (1 if item.closed_ref else min(2, backlog.threshold)):
            item.finish(backlog.weights)
            items.append((signature, item, True))
    items.sort(key=lambda entry: (-entry[1].score, -entry[1].last_seen.timestamp(), entry[0]))
    lines = []
    for label, item, _ in items[:3]:
        detail = f" | {item.window_count} occurrence(s) | last seen {item.last_seen.isoformat()}"
        if not core._FULL:
            label = core._shown(label, core.PLAN_LINE_MAX - len("recurring: " + detail))
        lines.append("recurring: " + label + detail)
    if any((item.priority_config or backlog.global_priority_config)["enabled"] for item in ranked):
        promoted = []
        for item in ranked:
            effective = effective_priority(item, item.priority_config or backlog.global_priority_config)
            fresh = backlog._forge_observation(item.qualified, item.ref[1], item.ref[0]) == ("open", True)
            if ((item.priority_config or backlog.global_priority_config)["enabled"] and fresh and effective
                    and item.filed_priority and effective < item.filed_priority and item.qualified):
                promoted.append((item, effective))
        for item, effective in promoted[:3]:
            lines.append(f"note: priority: {item.qualified}#{item.ref[1]} | filed {item.filed_priority} | effective {effective}")
        if len(promoted) > 3:
            repos = dict.fromkeys(item.qualified for item, _ in promoted[3:])
            commands = [core._orch_command(a, "backlog", "--repo", repo, "--full",
                        preserve=("repo_dir", "assets", "ledger", "plans_dir", "now")) for repo in repos]
            lines.append(f"note: priority: +{len(promoted) - 3} more (run {'; '.join(commands)})")
        if getattr(a, "mine", None) and plans:
            owned = [item for item in ranked if item.scope.intersection(plans)
                     and (item.priority_config or backlog.global_priority_config)["enabled"]]
            lines.extend("backlog: " + _line(item, quiet=backlog.quiet(item)) for item in owned[:3])
            top = next((item for item in owned if item.can_dispatch()), None)
            if top:
                lines.append(f"backlog: action: dispatch #{top.ref[1]} next")
    quiet = [f"{item.qualified}#{item.ref[1]}" for item in ranked if item.qualified and backlog.quiet(item)]
    if quiet:
        lines.append("quiet: " + ", ".join(quiet[:3]) + (f" (+{len(quiet) - 3} more)" if len(quiet) > 3 else ""))
    proposal = next(((label, item.closed_ref) for label, item, unmatched in items
                     if unmatched and item.window_count >= (1 if item.closed_ref else backlog.threshold)), None)
    return lines, notes, proposal, entries


def _line(item, *, quiet=False):
    label = f"#{item.ref[1]}: " + ("unverified, " if item.stale_state else "")
    if quiet:
        label += "quiet, "
    if item.issue_reach == "skill":
        label += "skill reach, "
    if item.signatures and item.occurrences and item.last_seen:
        link = f"https://github.com/{item.qualified}/issues/{item.ref[1]}"
        return (label + f"{item.window_count} occurrence(s), decay {item.recurrence:.2f}, "
                f"last seen {item.last_seen.isoformat()} | {link}")
    return label + (", ".join(item.reasons) if item.reasons else "no ranking signals")



def effective_priority(item, cfg):
    if not cfg["enabled"] or not item.filed_priority:
        return item.filed_priority
    filed = int(item.filed_priority[1])
    return "P" + str(min([filed] + [int(level[1]) for level, minimum in cfg["thresholds"].items()
                                    if item.level_score >= minimum]))


def load_plans(core, a, ap):
    path = core._plans_dir(a, ap)
    try:
        names = os.listdir(path)
    except FileNotFoundError:
        names = []
    plans = {}
    for name, plan_file, snapshot_file in core._board_paths(path, names):
        if plan_file:
            try:
                plan = core.read_pause_plan(plan_file)
                snapshot = core._read_snapshot(snapshot_file) if snapshot_file else {}
            except FileNotFoundError:
                continue
            except (OSError, UnicodeError) as exc:
                raise PlanReadError(plan_file) from exc
            plans[name] = plan, snapshot
    return plans
