"""Ledger-only priority evidence for retrospective dispatch."""


def promotion(core, a, assets, ap, now, repo, ref, severity, events, policy):
    ranking = core._sibling_module("orch_backlog")
    aliases = core._repo_aliases(assets)
    own = policy.get("_priority_repo")
    raw_ref = core._opt_str(a, "dispatch") or ref
    parsed = ranking.issue_ref(core, raw_ref, legacy=True)
    foreign = own and core._alias_repo(core._repo_key(own), aliases) != core._alias_repo(core._repo_key(repo), aliases)
    if parsed and parsed[0] and core._forge_repo(parsed[0]):
        foreign = foreign or parsed[0] != policy.get("_priority_forge")
    if foreign:
        policy = {**policy, "Priority": {}}
    cfg = ranking.priority_config(core, assets, policy)
    if not cfg["enabled"] or not parsed or severity not in ("P0", "P1", "P2", "P3"):
        return None
    backlog = ranking.Backlog(core, assets, ap, now, repo=repo, policy=policy)
    backlog.states.clear()
    backlog.state_repos.clear()
    target = backlog.key(raw_ref, backlog.target, legacy=True)
    filings = core._sibling_module("orch_retro")._retro_filings(events)
    reservations = [row for row in filings.values() if not row.get("released")
                    and ref == (row.get("issue") or row["ref"])]
    if not any(row.get("severity") in ("P0", "P1", "P2", "P3") for row in reservations):
        return None
    row_ids = {number for row in reservations if isinstance(row.get("rows"), list)
               for number in row["rows"] if type(number) is int}
    qualified_repos = {issue[0] for row in reservations
                       if (issue := ranking.issue_ref(core, ranking._stored_issue(row.get("issue")), legacy=True)) and issue[0]}
    if parsed[0]:
        qualified_repos.add(parsed[0])
    if forge_repo := core._forge_repo(repo):
        qualified_repos.add(forge_repo)
    ledger = core._opt_str(a, "ledger") or core.def_ledger(ap)
    entries = core._sibling_module("orch_selection_history").ranking_rows(core, ledger, backlog=True, strict=True)
    dated = [(pos + 1, row, stamp) for pos, row in entries if pos + 1 in row_ids and row.get("event") == "friction"
             and (stamp := core._ts(row)) and stamp <= now]
    dated = core._sibling_module("orch_friction_signal").distinct_occurrences(core, dated, backlog.repo, backlog.signal_dedup_hours)
    item = ranking.Item(target)
    item.priority = 4 - int(severity[1])
    item.repos.add(backlog.target)
    reach = core._map(policy.get("Priority")).get("default_reach", "repo")
    if reach == "skill":
        item.skill_reach = cfg["skill_reach"]
    seen = set()
    for line, row, stamp in dated:
        issue = ranking._stored_issue(row.get("issue"))
        linked = backlog.key(issue, backlog.repo(row.get("repo")), legacy=True) if issue else None
        qualified = ranking.issue_ref(core, issue, legacy=True) if issue else None
        if issue and linked != target:
            continue
        if qualified and qualified[0] and qualified[0] not in qualified_repos:
            continue
        identity = backlog._context(row)
        if backlog.repo(row.get("repo")) != backlog.target or not identity or identity in seen:
            continue
        seen.add(identity)
        backlog._recurrence(item, stamp)
    if not item.occurrences:
        return None
    item.finish(backlog.weights)
    item.filed_priority = severity
    effective = core._sibling_module("orch_backlog_board").effective_priority(item, cfg)
    if effective >= severity:
        return None
    return {"filed": severity, "effective": effective, "occurrences": item.occurrences,
            "recurrence": item.recurrence, "reach": reach, "score": item.level_score,
            "weights": backlog.weights, "thresholds": cfg["thresholds"], "half_life_days": backlog.half_life}
