"""Quality escalation decisions and recovery rungs."""

import argparse
import os
from typing import Callable, NamedTuple, Optional


VALID_CAUSES = ("rework", "findings", "status")  # quality-escalation triggers (references/escalation.md)


def _rung_score(m, eff):
    """Catalog score of model `m` at effort `eff`, or None: an unrated rung's score is unknown, never 0."""
    v = ((m or {}).get("scores") or {}).get(eff)
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _effort_step(core, usable, current, m_cur, cur_sc, max_effort=None, floor=0):
    """The next higher rated non-emergency effort (<= max_effort) of the current pair, when that pair is in `usable`, scoring
    above `cur_sc` (any rated score when `cur_sc` is unknown) and meeting `floor`; None otherwise."""
    prov, mid, eff = current
    offers = [c for c in usable if c["provider"].casefold() == prov.casefold() and c["model"]["id"] == m_cur["id"]]
    matching = [c for c in offers if core._harness_mid(c) == mid]
    cur_c = next((c for c in matching if c["provider"] == prov), matching[0] if matching else None)
    if cur_c is None and len(offers) == 1 and "/" not in mid and ":" not in mid:
        cur_c = offers[0]
    hit = next(((e, v) for e, v in core._rated_efforts(m_cur, cur_c["blocked_efforts"], max_effort=max_effort)
                if core.EFFORT_ORDER.get(e, 99) > core.EFFORT_ORDER.get(eff, 99) and v >= floor and (cur_sc is None or v > cur_sc)), None) if cur_c else None
    return {**cur_c, "effort": hit[0], "score": hit[1], "from_score": cur_sc} if hit else None


def escalation_target(core, catalog, assets, avail, floors, tier, now, current, exclude_model=None, *, ctx=None):
    """Next worker rung above `current` `(provider, model, effort)`, or None. (1) The same model's next higher rated effort
    meeting `floors[tier]` and scoring higher, while usable (skipped for a reviewer on `exclude_model`).
    (2) Only when the current score is known: a tier-meeting model scoring strictly higher in precedence order (same
    provider first), or for a reviewer in the reviewer fallback order (tier-meeting different/same family, then below-tier
    effort step or different/same family only when no tier-meeting candidate exists), never the implementer's."""
    m_cur = core._rung_model(catalog, current[1])
    if not m_cur:
        return None
    cur_sc, floor = _rung_score(m_cur, current[2]), floors[tier]
    ctx = ctx or core.RankingContext(catalog, assets, now, role="reviewer" if exclude_model else "implementer")
    usable = []
    below_ranked, _, _ = core.rank_candidates(
        avail, ctx, floor=0, floors=floors,
        pick_top=True, task_floor=floor, order="score", discovery=usable,
    )
    can_step = not (exclude_model and m_cur["id"] == exclude_model["id"])
    if can_step:
        step = _effort_step(core, usable, current, m_cur, cur_sc, floor=floor)
        if step:
            return step
    keep = lambda c: not (core.norm(c["provider"]) == core.norm(current[0]) and c["model"]["id"] == m_cur["id"]) and not (
        exclude_model and c["model"]["id"] == exclude_model["id"])
    ranked, _, _ = core.rank_candidates(
        avail, ctx, floor=floor, floors=floors,
    )
    meet = [c for c in ranked if keep(c)]
    if cur_sc is None:
        if exclude_model and can_step and not meet:
            return _effort_step(core, usable, current, m_cur, None, floor=0)
        return None

    def up(c, start):
        emerg = c["blocked_efforts"]
        hit = next(((e, v) for e, v in core._rated_efforts(c["model"], emerg) if core.EFFORT_ORDER.get(e, 99) >= start and v > cur_sc), None)
        return {**c, "effort": hit[0], "score": hit[1], "from_score": cur_sc} if hit else None

    if exclude_model:
        diff = lambda c: c["model"]["family"] != exclude_model["family"]
        hit = next((t for pred in (diff, lambda c: not diff(c)) for c in meet if pred(c)
                    for t in [up(c, core.EFFORT_ORDER.get(c["effort"], 99))] if t), None)
        if hit or meet:
            return hit
        if can_step:
            step = _effort_step(core, usable, current, m_cur, cur_sc, floor=0)
            if step:
                return step
        below = [c for c in below_ranked if keep(c)]
        return next((t for pred in (diff, lambda c: not diff(c)) for c in below if pred(c)
                     for t in [up(c, 0)] if t), None)
    ups = [t for c in meet for t in [up(c, core.EFFORT_ORDER.get(c["effort"], 99))] if t]
    return next((c for c in ups if core.norm(c["provider"]) == core.norm(current[0])), ups[0] if ups else None)


def _emergency_higher(core, catalog, assets, avail, now, cur_sc, exclude_model=None):
    """`provider:model@effort` of an offered model in a usable pool that beats `cur_sc` only at an emergency effort, or of an
    emergency model (`@<effort>` when unrated); None when there is none."""
    resolve = core._catalog_model_resolver(catalog)
    avoid = core._assets.model_avoid_match(assets, resolve)
    for pair in avail:
        prov, _, mid = pair.partition(":")
        p, st, _ = core.provider_state(assets, prov, now)
        m, _, _ = core._resolve_offer_model(resolve, mid, p)
        if not m or st == "exhausted" or p.get("pay_per_use") or core.model_policy(p, mid, m, avoid=avoid) == "avoid" or (exclude_model and m["id"] == exclude_model["id"]):
            continue
        g = core.model_group(p, mid, m)
        if g is not None and (core.group_state(g, now)[0] == "exhausted" or core._locked(g, mid, m, now)):
            continue
        allowed, emerg = core._emergency_access(catalog, assets, m, prov, now)
        em_model = not allowed
        blocked = core._sibling_module("orch_dispatch_candidates")._instance_blocked(core, p, set())
        nums = [(e, v) for e, v in (m.get("scores") or {}).items() if e not in blocked and (em_model or e in emerg) and isinstance(v, (int, float)) and not isinstance(v, bool)]
        hit = next((e for e, v in nums if v > cur_sc), "<effort>" if em_model and not nums and "efforts" not in p else None)
        if hit:
            return f"{prov}:{mid.strip()}@{hit}"
    return None


def _orchestrator_escalation(core, catalog, assets, avail, floors, coord, now, current, m_cur, cur_sc, *, ctx):
    """`(rung, cross_provider, notes)`: with an unknown current score only the same model's next higher rated effort (<=
    max_effort, meeting the tier floor); for explicit ladders search all surviving entries (same provider first); for auto
    ladders take the effort step first, then every usable tier-meeting same-provider candidate in rank order (no slice),
    then other-provider tier-meeting candidates in rank order."""
    oprefs, _ = core._orchestrator_prefs(assets)
    tier, max_effort = oprefs["tiers"][coord], oprefs["max_effort"]
    floor, prov = floors[tier], current[0]
    if cur_sc is None:
        usable, notes, _ = core.rank_candidates(
            avail, ctx, floor=0, floors=floors,
            pick_top=True, max_effort=max_effort, exclude_coordinator=True, order="discovery",
        )
        return _effort_step(core, usable, current, m_cur, None, max_effort=max_effort, floor=floor), False, notes
    if oprefs["ladder"] != "auto":
        surviving, exp_notes = core._eval_explicit_ladder(
            ladder_items=oprefs["ladder"], catalog=catalog, assets=assets, avail=avail,
            tier=tier, floor=floor, floors=floors, max_effort=max_effort, now=now, ctx=ctx,
        )
        if surviving:
            same_ok = lambda r: not (r["model"]["id"] == m_cur["id"] and core.EFFORT_ORDER.get(r["effort"], 99) <= core.EFFORT_ORDER.get(current[2], 99))
            hit = next((r for r in surviving if core.norm(r["provider"]) == core.norm(prov) and r["score"] > cur_sc and same_ok(r)), None)
            if hit:
                return hit, False, []
            hit = next((r for r in surviving if core.norm(r["provider"]) != core.norm(prov) and r["score"] > cur_sc), None)
            return hit, True, exp_notes
    usable, _, _ = core.rank_candidates(
        avail, ctx, floor=0, floors=floors,
        pick_top=True, max_effort=max_effort, exclude_coordinator=True, order="discovery",
    )
    step = _effort_step(core, usable, current, m_cur, cur_sc, max_effort=max_effort, floor=floor)
    if step:
        return step, False, []
    cands, notes, _ = core.rank_candidates(
        avail, ctx, floor=floor, floors=floors,
        max_effort=max_effort, exclude_coordinator=True,
    )

    def up(c):
        emerg = c["blocked_efforts"]
        hit = next(((e, v) for e, v in core._rated_efforts(c["model"], emerg, max_effort=max_effort) if v >= floor and v > cur_sc), None)
        return {**c, "effort": hit[0], "score": hit[1], "from_score": cur_sc} if hit else None

    own = next((t for c in cands if core.norm(c["provider"]) == core.norm(prov) and c["model"]["id"] != m_cur["id"] for t in [up(c)] if t), None)
    if own:
        return own, False, []
    other = next((t for c in cands if core.norm(c["provider"]) != core.norm(prov) for t in [up(c)] if t), None)
    return other, True, notes


class _EscalationInputs(NamedTuple):
    avail: list
    cur: tuple
    m_cur: dict
    ref: str
    to: Optional[tuple]
    m_to: Optional[dict]
    impl: Optional[dict]
    coord: Optional[int]
    tier: Optional[str]
    cur_offer: str
    here: str
    cur_sc: Optional[float]
    resolve: Callable



def _escalation_inputs(*, core, a, catalog, role, cause, findings, approved, to_raw, fix):
    avail = [x.strip() for x in (core._opt_str(a, "available") or "").split(",") if x.strip()]
    bad = core.bad_available_entries(avail, catalog)
    if bad:
        return fix("--available entries are not provider:model: " + ", ".join(core._capped([core._show_entry(x) for x in bad])),
                   "--available (comma-separated <provider>:<model-id> pairs as discovery lists them)")
    cur_raw = core._opt_str(a, "current") or ""
    cur = core._parse_pme(cur_raw, allow_slash=True)
    resolve = core._catalog_model_resolver(catalog)
    m_cur = resolve(cur[1])[0] if cur else None
    if not m_cur:
        return fix("--current is not a catalog provider:model@effort", "--current (provider:model@effort, as log --requested takes it)")
    ref = core._opt_str(a, "ref")
    if role not in core.VALID_ROLES or cause not in VALID_CAUSES or not ref:
        return fix("--role, --cause and --ref are required", "--role implementer|reviewer|orchestrator, --cause rework|findings|status and --ref ITEM")
    if role != "implementer" and cause == "findings" and findings is None:
        return fix("--findings N is required for --cause findings", "--findings (required for --cause findings)")
    to = core._parse_pme(to_raw, allow_slash=True) if to_raw else None
    m_to = resolve(to[1])[0] if to else None
    if approved != bool(to_raw) or (to_raw and not m_to):
        return fix("--approved and --to (a catalog provider:model@effort) go together", "--approved --to <provider:model@effort> (the rung the user approved)")
    impl = coord = tier = None
    if role == "orchestrator":
        coord = core._opt_int(a, "coordination")
        if coord not in (0, 1, 2):
            return fix("--coordination 0|1|2 is required for --role orchestrator", "--coordination (0|1|2 required for --role orchestrator)")
    else:
        complexity, risk = core._opt_str(a, "complexity"), core._opt_str(a, "risk")
        if complexity not in core.TIER or risk not in ("low", "medium", "high"):
            return fix(f"--complexity and --risk are required for --role {role}", f"--complexity/--risk (required for --role {role})")
        tier = core.TIER[complexity][risk]
        if role == "reviewer":
            tier = core.reviewer_tier(tier, risk)
            impl = core.resolve_implementer(catalog, core._opt_str(a, "implementer") or "")
            if not impl:
                return fix("--implementer (the implementing model) is required for --role reviewer and must be in the catalog",
                           "--implementer (required for --role reviewer; the implementing <model-id>)")
    cur_offer, ambiguous = core._match_catalog_offer(avail, resolve, cur[0], cur[1])
    if ambiguous:
        return fix("--current pair is ambiguous", "--current (an exact provider:model@effort from --available)")
    if cur_offer is None:
        return fix("--current does not match current discovery", "--current or run select with current discovery")
    provider, _, raw_mid = cur_offer.partition(":")
    cur = (provider, raw_mid.strip(), cur[2])
    here = core._offer_ref(*cur)
    cur_sc = _rung_score(m_cur, cur[2])
    return _EscalationInputs(
        avail=avail,
        cur=cur,
        m_cur=m_cur,
        ref=ref,
        to=to,
        m_to=m_to,
        impl=impl,
        coord=coord,
        tier=tier,
        cur_offer=cur_offer,
        here=here,
        cur_sc=cur_sc,
        resolve=resolve,
    )


def _capacity_wait(end, now):
    minutes = (int((end - now).total_seconds()) + 59) // 60
    return f"wait for capacity backoff until {end.isoformat(timespec='seconds')} ({minutes}m remaining), then rerun escalate"


def _finish_escalation(*, core, a, inputs, catalog, assets, floors, now, role, cause, findings,
                       approved, ref, ledger_path, done, cap, to_offer, target_provider, target_mid, grant_notes, cap_action):
    def action(decision):
        for note in core._capped(grant_notes):
            print(note)
        core._action(decision)

    avail = inputs.avail
    cur = inputs.cur
    m_cur = inputs.m_cur
    to = inputs.to
    impl = inputs.impl
    coord = inputs.coord
    tier = inputs.tier
    cur_offer = inputs.cur_offer
    here = inputs.here
    cur_sc = inputs.cur_sc
    rerun = "; once approved, rerun this escalate with --approved --to "
    if to_offer:
        target_ref = core._offer_ref(target_provider, target_mid.strip(), to[2])
        target_canon = core._canon_pme(f"{to_offer}@{to[2]}", catalog)
        cross = role == "orchestrator" and target_provider.casefold() != cur[0].casefold()
    else:
        ctx = core.RankingContext(catalog, assets, now, role=role,
                                  complexity=core._opt_str(a, "complexity"), risk=core._opt_str(a, "risk"))
        if role == "orchestrator":
            target, cross, notes = _orchestrator_escalation(core, catalog, assets, avail, floors, coord, now, cur, m_cur, cur_sc, ctx=ctx)
            if cause == "findings" and cur_sc is not None and (target is None or cross):
                action(f"no same-provider rung above {here}: continue on it "
                        "(the findings trigger asks for a provider switch only when the user requests one)")
                return 0
            ask = None
        else:
            target, cross = escalation_target(core, catalog, assets, avail, floors, tier, now, cur, exclude_model=impl, ctx=ctx), False
            notes = [] if target else core.rank_candidates(
                avail, ctx, floor=floors[tier], floors=floors,
            )[1]
            ask = None if target or cur_sc is None else _emergency_higher(core, catalog, assets, avail, now, cur_sc, exclude_model=impl)
        if target:
            target_ref = core._cand_ref(target)
            target_canon = core._canon_pme(f"{target['pair']}@{target['effort']}", catalog)
            to_sc = _rung_score(target["model"], target["effort"])
            assert to_sc is not None and (to_sc > cur_sc if cur_sc is not None else target["model"]["id"] == m_cur["id"]
                                          and core.EFFORT_ORDER.get(target["effort"], 99) > core.EFFORT_ORDER.get(cur[2], 99)), "escalate never steps down"
            if cross:
                action(f"ask the user once before switching the orchestrator's provider to {target_ref} (phase boundary only){rerun}{target_canon}")
                return 3
        else:
            core._print_notes([note for note in notes if "capacity backoff (" not in note])
            capacity = core._sibling_module("orch_capacity")
            ends = [end for pair in avail if (end := capacity.remaining(core, assets, catalog, pair, now))]
            if ends:
                action(_capacity_wait(min(ends), now))
                return 3
            if cur_sc is None:
                action(f"ask the user once (current rung {here} has no rated score, so no higher rung can be proven){rerun}<P:M@E>")
            elif ask:
                action(f"ask the user once (only emergency models or efforts are higher: {ask}){rerun}{ask}")
            else:
                action(f"no higher rung; {cap_action}")
                return 2
            return 3
    destination = target_provider if to_offer else target["provider"]
    model = inputs.m_to if to_offer else target["model"]
    if core._has_conditional_fast_grant(assets, destination):
        service_tier, _ = core._service_tier(catalog, assets, destination, now, model)
        target_ref += f" (service_tier={service_tier})"
    dry_run = core._opt_bool(a, "dry_run")
    repo = None if dry_run else _escalation_repo(core, a, core._repo_aliases(assets))
    if not dry_run and not repo:
        action("set Repo-name in repo policy or rerun escalate from the target checkout")
        return 1
    if not dry_run:
        entry = {"ts": now.isoformat(timespec="seconds"), "event": "escalate", "repo": repo, "role": role, "ref": ref,
                 "from": core._canon_pme(f"{cur_offer}@{cur[2]}", catalog), "to": target_canon, "cause": cause}
        if findings is not None:
            entry["findings"] = findings
        if approved:
            entry["approved"] = True
        try:
            core._append_ledger(ledger_path, entry)
        except OSError:
            print(f"error: cannot record escalation in {ledger_path}")
            action(f"restore write access to the ledger and its lock at {ledger_path} and rerun escalate")
            return 1
    print(f"escalate: {role} {here} -> {target_ref} (cause {cause}; escalation {done + 1} of {cap}{'; approved' if approved else ''})")
    if dry_run:
        print("note: dry run: nothing logged")
    else:
        core._detail(f"logged escalate ({repo}) -> {ledger_path}")
    action(("at this phase boundary " if cross else "") + f"switch the {role} in place to {target_ref} "
            "(references/harnesses.md, Switch model in place) and continue; re-review after the change")
    return 0


def _escalation_repo(core, a, aliases):
    return core._log_repo(argparse.Namespace(repo=core._opt_str(a, "repo_name")), aliases,
                          core._default_repo_dir(core._opt_str(a, "repo")))


def _status_handback_action(core, a, inputs, assets, ledger_path, now, ref):
    policy = core._sibling_module("orch_ranking")
    limit, hours = policy.early_handback_settings(core, assets)
    if not limit:
        return None
    repo = _escalation_repo(core, a, core._repo_aliases(assets))
    count = policy.scoped_handback_count(core, ledger_path, inputs.resolve, now, hours, assets=assets,
                                         limit=limit, effective=inputs.here, repo=repo, ref=ref)
    if not count:
        return None
    if not policy.handback_limit_reached(count, limit):
        continuation = policy.handback_continuation(count, limit)
        return (f"{continuation} on {inputs.here}; if it hands back early again, "
                "log the continued turn with a new --run-id and rerun escalate")
    if any(pair != inputs.cur_offer for pair in inputs.avail):
        return f"remove {inputs.cur_offer} from --available and rerun select --role implementer for the next candidate"
    return None


def _report_cap(core, a, path, now, role, ref, cap, repo, action):
    if core._ledger_writes().may_write(a):
        friction = core._sibling_module("orch_friction_signal")
        friction.append_signal(core, path, friction.signal(
            core, "escalate", ("cap", "escalate", role), now.isoformat(timespec="seconds"), repo=repo, ref=ref))
    print(f"escalation cap reached ({cap} of {cap}) for {ref}")
    core._action(action)
    return 3


def _escalation_write_error(core, path):
    print(f"error: cannot record escalation in {path}")
    core._action(f"restore write access to the ledger and its lock at {path} and rerun escalate")
    return 1


def _review_cap_action(core, a, assets, ref, path, entries):
    cap = core._sibling_module("orch_review_cap")
    root = core._default_repo_dir(core._opt_str(a, "repo"))
    repo = _escalation_repo(core, a, core._repo_aliases(assets))
    options = core._review_options(assets, core._project_options(root))
    rounds, decision, _ = cap.history(core, path, repo, ref, assets, entries)
    capped = bool(decision) or len(rounds) >= options["max_rounds"]
    ref = cap.recorded_ref(rounds, decision, core._clean_ref(ref))
    if not capped:
        return repo, False, cap.exhausted_escalation_action(core, a, ref, repo, options)
    checkout = root if core._opt_str(a, "repo") and os.path.isdir(root) else None
    return repo, True, cap.cap_action(core, a, ref, repo, options, checkout, decision.get("decision"))


def _approved_target(core, a, inputs, assets, catalog, now, fix):
    cur, to, m_cur, m_to, impl, cur_sc, avail, resolve = (
        inputs.cur, inputs.to, inputs.m_cur, inputs.m_to, inputs.impl, inputs.cur_sc, inputs.avail, inputs.resolve,
    )
    if not m_to:
        return None, None, None
    capacity = core._sibling_module("orch_capacity")
    to_offer, ambiguous = core._match_catalog_offer(avail, resolve, to[0], to[1])
    if not to_offer:
        reason = "is ambiguous" if ambiguous else "does not match current discovery"
        return fix(f"--to pair {reason}", "--to (an exact provider:model@effort from --available)")
    to_sc = _rung_score(m_to, to[2])
    if cur_sc is not None and to_sc is not None and to_sc <= cur_sc:
        return fix(f"--to scores {to_sc}, not above the current {cur_sc}", "--to (a rung scoring above --current)")
    if m_to["id"] == m_cur["id"] and core.EFFORT_ORDER[to[2]] <= core.EFFORT_ORDER[cur[2]]:
        return fix("--to is the current model at the same or a lower effort", "--to (a higher effort or another model)")
    if end := capacity.remaining(core, assets, catalog, to_offer, now):
        core._action(_capacity_wait(end, now))
        return 3
    target_provider, _, target_mid = to_offer.partition(":")
    pool, _, _ = core.provider_state(assets, target_provider, now)
    if core.unreadable_groups(pool) or not isinstance(pool.get("policy", "normal"), str):
        core._action(f"repair unreadable groups or policy for {core._show_entry(target_provider)}; run check --assets <path> and rerun escalate")
        return 1
    if core._resolve_offer_model(resolve, target_mid, pool)[0] is None:
        return fix(f"--to pair {to_offer} needs a provider entry in assets.yaml", "assets.yaml and --to")
    if impl and m_to["id"] == impl["id"]:
        return fix("--to is the implementer's model", "--to (a model other than the implementer's)")
    return to_offer, target_provider, target_mid


def escalate_cmd(core, a):
    """Quality escalation for any role: on rework, too many findings, or a child's `STATUS: ESCALATE`, the next rung strictly
    above --current (effort, then model; never down), capped per item and role, logged with its cause. An ask (unknown
    score, emergency-only, orchestrator provider switch) logs only on the rerun with --approved --to."""
    core._begin(a)
    now = core.get_now(core._opt_str(a, "now"))
    ap = core._opt_str(a, "assets") or core.def_assets()
    catalog = core.load_catalog_with_local(core._opt_str(a, "catalog") or core.DEF_CATALOG, ap)
    assets = core._assets_at(ap, validate=True) if os.path.exists(ap) else None
    ledger_path = core._opt_str(a, "ledger") or core.def_ledger(ap)
    try:
        entries = core._sibling_module("orch_selection_history").ranking_rows(core, ledger_path, strict=True)
    except (OSError, UnicodeError):
        return _escalation_write_error(core, ledger_path)
    assets = core._sibling_module("orch_capacity").overlay(core, assets, catalog, ledger_path, now, rows=entries)
    floors = {**core.FLOORS, **(core._preference(assets, "tier_floors") or {})}
    role, cause, findings = core._opt_str(a, "role") or "implementer", core._opt_str(a, "cause"), core._opt_int(a, "findings")
    approved, to_raw = core._opt_bool(a, "approved"), core._opt_str(a, "to")

    def fix(problem, what):
        print("error: " + problem)
        core._action(f"fix {what} and rerun escalate")
        return 1

    inputs = _escalation_inputs(core=core, a=a, catalog=catalog, role=role, cause=cause,
                                findings=findings, approved=approved, to_raw=to_raw, fix=fix)
    if isinstance(inputs, int):
        return inputs
    capacity = core._sibling_module("orch_capacity")
    for pair in dict.fromkeys(inputs.avail):
        if end := capacity.remaining(core, assets, catalog, pair, now):
            minutes = (int((end - now).total_seconds()) + 59) // 60
            print(f"note: {pair}: capacity backoff ({minutes}m remaining)")
    m_cur = inputs.m_cur
    ref = inputs.ref
    here = inputs.here
    target = _approved_target(core, a, inputs, assets, catalog, now, fix)
    if isinstance(target, int):
        return target
    to_offer, target_provider, target_mid = target
    review_repo, capped, cap_action = _review_cap_action(core, a, assets, ref, ledger_path, entries)
    if capped and role in ("implementer", "reviewer"):
        core._action(cap_action)
        return 3
    grant_notes = {}
    assets = core._ranking_context(
        catalog, assets, now, role=role, complexity=core._opt_str(a, "complexity"), risk=core._opt_str(a, "risk"), notes=grant_notes,
    ).assets
    orch_ignored = ("implementer",) if hasattr(assets, "approval_context") else ("complexity", "risk", "implementer")
    cross_role = {"implementer": ("coordination", "implementer"), "reviewer": ("coordination",), "orchestrator": orch_ignored}
    ignored = [f"--{k}" for k in cross_role[role] if (core._opt_int(a, k) is not None if k == "coordination" else core._opt_str(a, k))]
    if ignored:
        print(f"note: ignored for --role {role}: {', '.join(ignored)}")

    oprefs, eprefs = core._orchestrator_prefs(assets)[0], core._escalation_prefs(assets)
    threshold = oprefs["unflagged_findings"] if role == "orchestrator" else eprefs["findings"]
    if cause == "findings" and findings is None:
        try:
            aliases = core._repo_aliases(assets)
            repo = _escalation_repo(core, a, aliases)
            findings = core._finding_total(ledger_path, repo, ref, m_cur["id"], aliases)
        except (OSError, UnicodeError, ValueError):
            core._action("restore ledger access before reading review findings")
            return 1
    if cause == "findings" and findings < threshold:
        core._action(f"no escalation (findings below threshold: {findings} < {threshold}); continue on {here}")
        return 0
    cap = oprefs["max_escalations"] if role == "orchestrator" else eprefs["max"]
    ref = core._clean_ref(ref)
    if role == "implementer" and cause == "status" and not approved:
        if action := _status_handback_action(core, a, inputs, assets, ledger_path, now, ref):
            core._action(action)
            return 0
    aliases = core._repo_aliases(assets)
    explicit_repo = _escalation_repo(core, a, aliases) if core._opt_str(a, "repo_name") else None
    done = sum(1 for _, e in core._ledger.backend(ledger_path).iter_entries()
               if e.get("event") == "escalate" and isinstance(e.get("ref"), str) and core._clean_ref(e["ref"]) == ref and core._entry_role(e) == role
               and (not explicit_repo or core._alias_repo(e.get("repo"), aliases) == explicit_repo))
    if done >= cap:
        return _report_cap(core, a, ledger_path, now, role, ref, cap, review_repo, cap_action)

    return _finish_escalation(
        core=core, a=a, inputs=inputs, catalog=catalog, assets=assets, floors=floors, now=now,
        role=role, cause=cause, findings=findings, approved=approved, ref=ref, ledger_path=ledger_path,
        done=done, cap=cap, to_offer=to_offer, target_provider=target_provider, target_mid=target_mid, grant_notes=grant_notes,
        cap_action=cap_action,
    )
