"""Effort, preference and offer ranking for model selection."""

from typing import NamedTuple


TIER = {
    "trivial": {"low": "T1", "medium": "T1", "high": "T2"},
    "standard": {"low": "T2", "medium": "T2", "high": "T3"},
    "hard": {"low": "T3", "medium": "T3", "high": "T4"},
    "frontier": {"low": "T4", "medium": "T4", "high": "T4"},
}


def _instance_blocked(core, pool, emerg):
    offered = pool.get("efforts")
    if offered is None:
        return emerg
    if (not isinstance(offered, list) or not offered
            or any(not isinstance(e, str) or e.casefold() not in core.EFFORT_ORDER for e in offered)):
        return set(core.EFFORT_ORDER) | emerg
    return (set(core.EFFORT_ORDER) - {e.casefold() for e in offered}) | emerg


def _rated_efforts(core, m, emerg, max_effort=None):
    scores = m.get("scores") or {}
    cap = core.EFFORT_ORDER.get(max_effort, 99) if max_effort is not None else 99
    rated = [
        (e, v)
        for e, v in scores.items()
        if isinstance(v, (int, float))
        and not isinstance(v, bool)
        and e not in emerg
        and core.EFFORT_ORDER.get(e, 99) <= cap
    ]
    rated.sort(key=lambda kv: (core.EFFORT_ORDER.get(kv[0], 99), kv[1]))
    return rated


def best_effort(core, m, floor, emerg, max_effort=None):
    rated = _rated_efforts(core, m, emerg, max_effort=max_effort)
    for idx, (e, v) in enumerate(rated):
        if v >= floor:
            # Effort knee: if stepping down one rated effort drops <3 points and still meets the floor, take the lower effort.
            if idx > 0 and (v - rated[idx - 1][1]) < 3 and rated[idx - 1][1] >= floor:
                return rated[idx - 1]
            return e, v
    return None


def top_effort(core, m, emerg, max_effort=None):
    rated = _rated_efforts(core, m, emerg, max_effort=max_effort)
    return max(rated, key=lambda kv: (kv[1], -core.EFFORT_ORDER.get(kv[0], 99))) if rated else None


def unrated_higher_efforts(core, m, emerg, max_effort=None):
    scores = m.get("scores") or {}
    cap = core.EFFORT_ORDER.get(max_effort, 99) if max_effort is not None else 99
    rated_ranks = [
        core.EFFORT_ORDER[e]
        for e, v in scores.items()
        if isinstance(v, (int, float)) and not isinstance(v, bool) and e in core.EFFORT_ORDER and e not in emerg and core.EFFORT_ORDER[e] <= cap
    ]
    max_rated = max(rated_ranks) if rated_ranks else -1
    return [
        e
        for e, rank in sorted(core.EFFORT_ORDER.items(), key=lambda kv: kv[1])
        if max_rated < rank <= cap and e not in emerg and e not in scores
    ]


def _model_matches_need(core, m, need, floors=None, emerg=None, provider_id=None, group_name=None):
    if not isinstance(m, dict) or not need:
        return False
    n = str(need).strip().lower()
    if n in ("any", "*"):
        return True
    if n.startswith("provider:"):
        parts = [p.strip() for p in n[len("provider:"):].split("/") if p.strip()]
        if len(parts) < 2 or not provider_id or core.norm(provider_id) != core.norm(parts[0]):
            return False
        if len(parts) == 2:
            return _model_matches_need(core=core, m=m, need=parts[1], floors=floors, emerg=emerg)
        if len(parts) == 3:
            # v0.21.0/0.21.1 named a lock carrier after its model (`provider:<p>/<model>/<tier>`): match that model too.
            own = core.norm(parts[1]) in {core.norm(x) for x in [m.get("id"), m.get("name"), *(m.get("aliases") or [])] if x}
            if not own and (not group_name or core.norm(group_name) != core.norm(parts[1])):
                return False
            return _model_matches_need(core=core, m=m, need=parts[2], floors=floors, emerg=emerg)
        return False
    if n.startswith("!"):  # `!<family>/<tier>`: a model of any other family, meeting the tier
        fam, sep, tier = n[1:].partition("/")
        if not sep or not fam or tier.upper() not in core.FLOORS or core.review_family(m) in (None, fam.casefold()):
            return False
        return _model_matches_need(core=core, m=m, need=tier, floors=floors, emerg=emerg)
    t_key = n[len("tier:"):].upper() if n.startswith("tier:") else n.upper()
    if t_key in core.FLOORS:
        fl = (floors or core.FLOORS).get(t_key, core.FLOORS[t_key])
        em = emerg if emerg is not None else {"max", "ultra"}
        return best_effort(core, m, fl, em) is not None
    if core.norm(m.get("id") or "") == core.norm(n):
        return True
    if n.startswith("family:"):
        return core.review_family(m) == n[len("family:"):].casefold()
    strengths = [str(s).lower() for s in (m.get("strengths") or [])]
    if n in strengths:
        return True
    return core.review_family(m) == n.casefold()


def classify_unmet_preference(core, catalog, assets, available, need, floor, now, fail_on_low=False):
    if not need or not available:
        return "not-offered", None
    resolve = core._catalog_model_resolver(catalog)
    avoid = core._assets.model_avoid_match(assets, resolve)
    offered_exhausted = False
    times = []

    def _collect(dt):
        if dt and dt > now:
            times.append(dt)

    for pair in available:
        prov, _, mid = pair.partition(":")
        p, prov_st, _ = core.provider_state(assets, prov, now)
        m, _, _ = core._resolve_offer_model(resolve, mid, p)
        allowed, emerg = core._emergency_access(catalog, assets, m, prov, now)
        if not allowed or m.get("rating") == "unrated":
            continue
        if not _model_matches_need(core=core, m=m, need=need, emerg=_instance_blocked(core, p, {"max", "ultra"})):
            continue
        if best_effort(core, m, floor, _instance_blocked(core, p, emerg)) is None:
            continue
        if p.get("pay_per_use") or core.model_policy(p, mid, m, avoid=avoid) == "avoid":
            continue
        g = core.model_group(p, mid, m)
        st = core.group_state(g, now)[0] if g is not None else prov_st
        lock_until = core._locked(g, mid, m, now)
        if prov_st == "exhausted" or lock_until:
            st = "exhausted"
        if st == "exhausted" or (fail_on_low and st == "low"):
            offered_exhausted = True
            if g is not None and core.group_state(g, now)[0] == "exhausted":
                _collect(core._scope_exhausted_until(g, now) or (None if core._sampled_windows(g) else core.candidate_next_reset(p, g, now)))
            elif prov_st == "exhausted":
                _collect(core._scope_exhausted_until(p, now) or (None if core._sampled_windows(p) else core.provider_next_reset(p, now)))
            elif lock_until:
                _collect(lock_until)
            else:
                _collect(core.candidate_next_reset(p, g, now) if g is not None else core.provider_next_reset(p, now))

    if offered_exhausted:
        return "exhausted", (min(times).isoformat(timespec="seconds") if times else None)
    return "not-offered", None


def exhausted_tier_candidates(
    core,
    catalog,
    assets,
    available,
    tier,
    floor,
    now,
    ui_primary=False,
    prefer_family=None,
    max_effort=None,
    exclude_coordinator=False,
    review_author=None,
):
    if not available:
        return False, None, tier, []
    resolve = core._catalog_model_resolver(catalog)
    avoid = core._assets.model_avoid_match(assets, resolve)
    pref_fam = prefer_family.strip().lower() if prefer_family else None
    ex_cands = []

    for pair in available:
        prov, _, mid = pair.partition(":")
        p, prov_st, _ = core.provider_state(assets, prov, now)
        m, _, suffix_match = core._resolve_offer_model(resolve, mid, p)
        if review_author and not core._sibling_module("orch_review_policy").fresh_context_eligible(review_author, m):
            continue
        allowed, emerg = core._emergency_access(catalog, assets, m, prov, now)
        if not allowed or (exclude_coordinator and m.get("coordinator") is True) or m.get("rating") == "unrated":
            continue
        be = best_effort(core, m, floor, _instance_blocked(core, p, emerg), max_effort=max_effort)
        if be is None:
            continue
        if p.get("pay_per_use") or core.model_policy(p, mid, m, avoid=avoid) == "avoid":
            continue
        g = core.model_group(p, mid, m)
        gst = core.group_state(g, now)[0] if g is not None else "ok"
        lock_until = core._locked(g, mid, m, now)
        if prov_st != "exhausted" and gst != "exhausted" and not lock_until:
            continue

        reset_dt = core._cand_reset_dt(p=p, prov_st=prov_st, g=g, mid=mid, m=m, now=now, allow_cadence=True)
        reset_ts = reset_dt.timestamp() if reset_dt else float("inf")

        policy = core.model_policy(p, mid, m, avoid=avoid)
        pol_rank = core.POLICY.get(policy, 2)
        ui_rank = (0 if "ui-ux-review" in (m.get("strengths") or []) else 1) if ui_primary else 0
        fam_rank = (0 if _model_matches_need(core=core, m=m, need=pref_fam, emerg=_instance_blocked(core, p, {"max", "ultra"})) else 1) if pref_fam else 0
        key = (
            reset_ts,
            ui_rank,
            fam_rank,
            pol_rank,
            core.COST[m["cost"]],
            core.EFFORT_ORDER.get(be[0], 99),
            be[1],
        )
        ex_cands.append(
            {
                "pair": pair,
                "provider": prov,
                "suffix_match": suffix_match,
                "group": g.get("name") if isinstance(g, dict) and not core._is_lock_carrier(g) else None,
                "individual_only": bool(lock_until and prov_st != "exhausted" and gst != "exhausted"),
                "model": m,
                "effort": be[0],
                "score": be[1],
                "policy": policy,
                "status": "exhausted",
                "reset_dt": reset_dt,
                "resets": reset_dt.isoformat(timespec="seconds") if reset_dt else None,
                "key": key,
            }
        )

    core._ranking_routes(ex_cands)
    ex_cands.sort(key=lambda c: c["key"])
    dts_all = [c["reset_dt"] for c in ex_cands if c["reset_dt"] is not None]
    earliest_dt = min(dts_all) if dts_all else None
    ex_scopes = {(c["provider"], c["group"]) for c in ex_cands}
    indiv_models = {(c["provider"], c["model"]["id"]) for c in ex_cands}
    if ex_cands and all(c["individual_only"] for c in ex_cands) and len(indiv_models) == 1:
        resume_needs = f"provider:{ex_cands[0]['provider']}/{ex_cands[0]['model']['id']}"
    elif ex_cands and not any(c["individual_only"] for c in ex_cands) and len(ex_scopes) == 1 and ex_cands[0]["group"]:
        resume_needs = f"provider:{ex_cands[0]['provider']}/{ex_cands[0]['group']}/{tier}"
    else:
        resume_needs = tier
    return len(ex_cands) > 0, earliest_dt, resume_needs, ex_cands


def earliest_exhausted_tier_reset(core, catalog, assets, available, floor, now):
    saw, dt, _, _ = exhausted_tier_candidates(
        core=core, catalog=catalog, assets=assets, available=available, tier="T1", floor=floor, now=now,
    )
    return saw, dt


class _EligibleOffer(NamedTuple):
    pool: dict
    group: object
    model: dict
    status: str
    suffix_match: bool
    blocked_efforts: set


def _gated_reason(core, provider):
    if core.unreadable_groups(provider):
        return "unreadable groups; run check --assets <path> to repair"
    if not isinstance(provider.get("policy", "normal"), str):
        return "unreadable policy; run check --assets <path> to repair"
    return "pay-per-use/avoid, skipped"


def _eligible_offer(core, assets, catalog, resolve, avoid, now, pair, prov, mid, ppu_ask, fail_on_low,
                    exclude_coordinator, exclude_family, notes, reasons, *, review_author=None,
                    emergency="approved", allow_unrated=False):
    p, prov_st, prov_expired = core.provider_state(assets, prov, now)
    if prov_expired:
        notes.append(f"{pair}: previous exhaustion expired -> treating provider as {prov_st}")

    m, ambiguous, suffix_match = core._resolve_offer_model(resolve, mid, p)
    if review_author and m and not core._sibling_module("orch_review_policy").fresh_context_eligible(review_author, m):
        reasons["self_excluded"] = True
        if core._FULL:
            notes.append(f"{pair}: " + ("coordinator, cannot review" if m.get("coordinator") is True
                                        else "not independent of the implementer"))
        return None
    policy = core.model_policy(p, mid, m, avoid=avoid)
    if p.get("pay_per_use") or policy == "avoid":
        reason = _gated_reason(core, p)
        notes.append(f"{pair}: {reason}")
        reasons["gated"] += 1
        reasons["askable"] += bool(p.get("pay_per_use") and policy != "avoid" and ppu_ask)
        return None
    if prov_st == "exhausted":
        notes.append(f"{pair}: provider exhausted")
        reasons["exhausted"] += 1
        return None

    g = core.model_group(p, mid, m)
    if g is not None:
        st, g_expired = core.group_state(g, now)
        gname = g.get("name") or "group"
        if g_expired:
            notes.append(f"{pair}: previous exhaustion in group {gname} expired -> treating as {st}")
        if st == "exhausted":
            notes.append(f"{pair}: group {gname} exhausted")
            reasons["exhausted"] += 1
            return None
        lock = core.model_lock(g, mid, m, now)
        if lock and lock[1]:
            notes.append(f"{pair}: previous individual exhaustion expired -> treating as ok")
        elif lock:
            reason = core._sibling_module("orch_capacity").capacity_lock_note(core, g, mid, m, now, lock[0])
            notes.append(f"{pair}: {reason}")
            reasons["exhausted"] += 1
            return None
        if fail_on_low and st == "low":
            notes.append(f"{pair}: group {gname} low (blocked by pre-flight threshold)")
            reasons["threshold"] += 1
            return None
    else:
        st = prov_st
        if fail_on_low and st == "low":
            notes.append(f"{pair}: provider low (blocked by pre-flight threshold)")
            reasons["threshold"] += 1
            return None

    if not m:
        if suffix_match:
            reason = "vendor-qualified route requires a pool; declare the provider in assets.yaml"
        elif ambiguous:
            reason = "ambiguous catalog model; use an unambiguous catalog id or alias"
        else:
            reason = "not in catalog -> research once (references/research-unrated.md)"
        notes.append(f"{pair}: {reason}")
        reasons["tier"] += 1
        return None
    allowed, emerg = (True, set()) if emergency == "include" else core._emergency_access(
        catalog, assets, m, prov, now, allow_approved=emergency == "approved")
    if not allowed:
        notes.append(f"{pair}: emergency, skipped")
        reasons["gated"] += 1
        reasons["askable"] += 1
        return None
    if exclude_coordinator and m.get("coordinator") is True:
        notes.append(f"{pair}: coordinator mode excluded: adds a second coordinator under yours")
        reasons["tier"] += 1
        return None
    if m.get("rating") == "unrated" and not allow_unrated:
        notes.append(f"{pair}: unrated -> research once (references/research-unrated.md)")
        reasons["tier"] += 1
        return None
    if exclude_family and core.review_family(m) == exclude_family:
        return None
    return _EligibleOffer(pool=p, group=g, model=m, status=st, suffix_match=suffix_match, blocked_efforts=_instance_blocked(core, p, emerg))


def _candidate_offers(
    core,
    *,
    catalog,
    assets,
    available,
    floor,
    floors,
    now,
    exclude_family=None,
    fail_on_low=False,
    pick_top=False,
    task_floor=None,
    max_effort=None,
    exclude_coordinator=False,
    fixed_effort=None,
    review_author=None,
    emergency="approved",
):
    resolve = core._catalog_model_resolver(catalog)
    avoid = core._assets.model_avoid_match(assets, resolve)
    out, notes = [], []
    reasons = {"exhausted": 0, "threshold": 0, "gated": 0, "askable": 0, "tier": 0}
    ppu_ask = core._preference(assets, "pay_per_use") == "ask"
    t3_floor = floors.get("T3", core.FLOORS["T3"])
    eff_floor = task_floor if task_floor is not None else floor

    for pair in available:
        prov, _, mid = pair.partition(":")
        offer = _eligible_offer(
            core=core, assets=assets, catalog=catalog, resolve=resolve, avoid=avoid, now=now, pair=pair, prov=prov, mid=mid,
            ppu_ask=ppu_ask, fail_on_low=fail_on_low, exclude_coordinator=exclude_coordinator,
            exclude_family=exclude_family, notes=notes, reasons=reasons, review_author=review_author,
            emergency=emergency,
        )
        if offer is None:
            continue
        m = offer.model
        if (fixed_effort is None and "efforts" in offer.pool and task_floor is not None and floor < task_floor
                and best_effort(core, m, task_floor, offer.blocked_efforts, max_effort=max_effort) is None
                and best_effort(core, m, task_floor,
                                core._emergency_access(catalog, assets, m, prov, now,
                                                       allow_approved=emergency == "approved")[1],
                                max_effort=max_effort) is not None):
            notes.append(f"{pair}: no offered effort reaches {task_floor}")
            reasons["tier"] += 1
            continue

        if fixed_effort is None:
            be = top_effort(core, m, offer.blocked_efforts, max_effort=max_effort) if pick_top else best_effort(
                core, m, floor, offer.blocked_efforts, max_effort=max_effort,
            )
        else:
            score = dict(_rated_efforts(core, m, offer.blocked_efforts, max_effort=max_effort)).get(fixed_effort)
            if score is None and max_effort is None and fixed_effort not in offer.blocked_efforts | core._emergency_efforts(catalog):
                baseline = best_effort(core, m, floor, offer.blocked_efforts)
                score = baseline[1] if baseline else None
            be = (fixed_effort, score) if score is not None and score >= floor else None
        if not be:
            missing = unrated_higher_efforts(core, m, offer.blocked_efforts, max_effort=max_effort)
            cap_txt = f" (<= {max_effort})" if max_effort is not None else ""
            if missing:
                notes.append(
                    f"{pair}: no rated non-emergency effort{cap_txt} reaches {floor} (unrated efforts: {','.join(missing)} -> research once)"
                )
            else:
                notes.append(f"{pair}: no non-emergency effort{cap_txt} reaches {floor}")
            reasons["tier"] += 1
            continue

        policy = core.model_policy(offer.pool, mid, m, offer.group, avoid=avoid)
        pace, pace_missing = core._quota_pace(offer.pool, offer.group, now)
        pace_penalty = pace is not None and eff_floor >= t3_floor and policy in ("normal", "preserve")
        pace_note = pace if pace_penalty and offer.status != "low" else None
        if note := pace_note or (pace_missing if core._FULL else None):
            notes.append(f"{pair}: {note}")
        top = be if fixed_effort is not None else top_effort(core, m, offer.blocked_efforts, max_effort=max_effort) or be
        nxt = core.candidate_next_reset(offer.pool, offer.group, now)
        advisories = []
        service_tier, multiplier = core._service_tier(catalog, assets, prov, now, m, advisories)
        row = {
            "pair": pair,
            "provider": prov,
            "suffix_match": offer.suffix_match,
            "group": offer.group.get("name") if isinstance(offer.group, dict) else None,
            "model": m,
            "effort": be[0],
            "score": be[1],
            "policy": policy,
            "status": offer.status,
            "blocked_efforts": offer.blocked_efforts,
            "service_tier": service_tier,
            "tier_advisories": advisories,
            "quota_multiplier": multiplier,
            "over_pace": bool(pace),
            "pace_note": pace_note,
            "pace_missing": pace_missing,
            "resets": nxt.isoformat(timespec="seconds") if nxt else None,
        }
        out.append((row, offer.pool.get("manual_reset") is True, pace_penalty, top[1], nxt))
    if core._FULL and len(out) == 1 and out[0][0]["policy"] == "preserve" and (missing := out[0][0]["pace_missing"]):
        notes.remove(f"{out[0][0]['pair']}: {missing}")
    return out, notes, reasons


def _candidate_pace_notes(core, cands):
    sole_reserve = len(cands) == 1 and cands[0]["policy"] == "preserve"
    return [
        f"{c['pair']}: {note}" for c in cands
        if (note := c["pace_note"] or (c["pace_missing"] if core._FULL and not sole_reserve else None))
    ]


def _picked_pace_notes(core, candidate, competitors, short_reset=False):
    if candidate["policy"] == "preserve" and candidate["pace_missing"]:
        if (competitors > 1 and not core._FULL) or (competitors == 1 and short_reset):
            return [f"note: {candidate['pace_missing']}: {candidate['pair']}"]
    return []


def _fmt_cand(c):
    return (
        f"{c['provider']} / {c['model']['id']} @ {c['effort']} "
        f"(score {c['score']}, policy {c['policy']}"
        + (f", status {c['status']}" if c["status"] != "ok" else "")
        + ")"
    )


def _harness_mid(c):
    return c["pair"].partition(":")[2].strip()


def _offer_ref(provider, model, effort):
    separator = ":" if "/" in provider or ":" in model else "/"
    return f"{provider}{separator}{model} @ {effort}"


def _cand_ref(c):
    return _offer_ref(c["provider"], _harness_mid(c), c["effort"])


def _dispatch_ref(c):
    tier = c["service_tier"]
    multiplier = c["quota_multiplier"]
    quota = f", quota_multiplier={multiplier:g}" if tier == "fast" and multiplier is not None else ""
    return f"{_cand_ref(c)} (service_tier={tier}{quota})"
