"""Review follow-up matching, hold decisions, and replay for land-check."""

from __future__ import annotations

import os
import shlex
from datetime import timedelta
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from orch_core import ForgeItem


def _is_land_followup(fu):
    need = str(fu.get("needs") or "").strip()
    return bool(need) and (fu.get("kind") == "preferred-review" or (fu.get("kind") == "resume" and need.startswith("!")))


def _done_hint(core, a, all_fus, done_refs, lead="then clear it with"):
    """Name the review follow-ups that can be cleared after completion."""
    refs = list(dict.fromkeys(done_refs if isinstance(done_refs, (list, tuple)) else [done_refs]))
    clear, choose, manual = [], [], []
    for ref in refs:
        others = [x for x in all_fus if str(x.get("ref") or "") == ref and not _is_land_followup(x)]
        short = ref if len(ref) <= 40 else ref[:37] + "..."
        if others:
            kinds = ", ".join(dict.fromkeys(str(x.get("kind") or "other") for x in others))
            manual.append(f"{shlex.quote(short)} (also has {kinds})")
        elif len(core._followups_with_ref(all_fus, ref)) > 1:
            choose.append(core._followup_edit_command(a, "--done", ref))
        else:
            clear.append(core._followup_edit_command(a, "--done", ref))
    parts = ([f"{lead} " + "; ".join(clear)] if clear else [])
    if choose:
        parts.append("list the choices with " + "; ".join(choose))
    if manual:
        parts.append("remove only the review entry of " + ", ".join(manual) + " in assets.yaml")
    return "; ".join(parts) if parts else lead.replace(" with", "")


_LEGACY_REFS_BASE_ONLY = "put preferences.review.legacy_item_refs in base assets.yaml"


def _legacy_policy_key(core, ref):
    if url_key := core._legacy_pr_url_key(ref):
        return url_key
    return ref if core._LEGACY_QUALIFIED_REF.fullmatch(ref) else core._land_ref_key(ref)


def _has_scoped_legacy_item_refs(core, assets):
    missing = object()
    return any(core._preference(scope, "review.legacy_item_refs", missing) is not missing
               for scope in core._map(core._map(assets).get("harnesses")).values())


def _legacy_item_refs(core, value):
    if not isinstance(value, dict):
        return None
    by_label, targets = {}, set()
    for target, row in value.items():
        item = core.ForgeItem.parse(target) if isinstance(target, str) else None
        if (item is None or item.policy_key in targets
                or not isinstance(row, dict) or set(row) != {"repo", "ref"}
                or not all(isinstance(field, str) for field in row.values())
                or not core._typed_process_field("Repo-name", row["repo"])
                or not core._valid_policy_ref(row["ref"]) or item.policy_scope(row["ref"]) not in ("possible", "unscoped")):
            return None
        label = _legacy_policy_key(core, row["ref"])
        if not label or label == "current-task" or label in by_label:
            return None
        by_label[label] = item
        targets.add(item.policy_key)
    return by_label


class _UnscopedLandingFollowup:
    def __init__(self, core, a, followups, followup, *, association=None):
        self.ref = str(followup.get("ref") or "")
        self.entries = core._followups_with_ref(followups, self.ref)
        self.target = a.ref if core.ForgeItem.parse(a.ref) else "ITEM"
        self.association = association if len(self.entries) == 1 else None
        self.blockers = []


def _landing_hold_hints(core, a, replay, hold, gate, blockers):
    gate.hold("followup-association", followups=blockers)
    choices = list(core._followup_selectors(hold.entries))
    target = hold.target
    for selector, entry in choices:
        rekey = core._followup_edit_command(a, "--rekey", hold.ref, selector, target=target)
        done = core._followup_edit_command(a, "--done", hold.ref, selector)
        origin = core._followup_origin(entry)
        if len(choices) > 1:
            print(f"followup: {origin}; if this is its item, re-key with {rekey}; if complete, clear it with {done}")
        else:
            if _is_land_followup(entry) and not core._opt_str(a, "operation"):
                command = core._land_check_command(
                    replay, f"--clear-followup={hold.ref}", "--entry", selector, omit=("operation", "receipt"),
                )
                print(f"if stale, clear and retry: {command}")
            scope = f"re-record the follow-up under its verified item. If this is its item, run {rekey}"
            if hold.association:
                scope += f"; {hold.association}"
            core._action(f"hold landing; associate pending review {core._shown(hold.ref)!r} ({origin}): {scope}; "
                    f"if complete, clear it with {done}")
            return 3
    core._action(f"hold landing; associate pending review {core._shown(hold.ref)!r}; choose one entry using the commands above")
    return 3


def _resolve_landing_hold(core, a, replay, path, now, hold, gate, blockers, *, land_check):
    clear, selector = core._opt_str(a, "clear_followup"), core._opt_str(a, "entry")
    target = core._pick_followup(hold.entries, selector)
    if clear != hold.ref or target is None or not _is_land_followup(target):
        return _landing_hold_hints(core, a, replay, hold, gate, blockers)
    try:
        with core._edit_followups(path, now) as (_, followups):
            entries = core._followups_with_ref(followups, clear)
            if entries != hold.entries:
                raise core._FollowupEditError("the follow-up changed; rerun land-check to inspect it")
            selected = core._pick_followup(entries, selector)
            followups[:] = [entry for entry in followups if entry is not selected]
    except core._FollowupEditError as exc:
        return gate.hold("followup-clear-conflict", f"hold landing; {exc}", followups=blockers)
    except (OSError, TypeError, ValueError):
        return gate.hold("followup-clear-assets", "hold landing; check access and fix invalid YAML in the assets file",
                         followups=blockers)
    core._gate_followups_cleared(a, [selected], now)
    replay.clear_followup = replay.entry = None
    return land_check(core, replay)


def _forge_landing_followups(core, a, followups, item: ForgeItem, by_label, repo):
    matching, hold = [], None
    linked = vars(a).get("_linked_issues", ())
    live_key = core._sibling_module("orch_forge").landing_ref_key(core, item.ref, issues=linked) if linked else None
    for followup in followups:
        if not _is_land_followup(followup):
            continue
        ref = str(followup.get("ref") or "")
        scope = item.policy_scope(ref.strip())
        associated = by_label.get(_legacy_policy_key(core, ref.strip()))
        associated_here = associated is not None and associated.policy_key == item.policy_key
        if scope == "canonical" or (live_key and live_key(ref) == item.ref) or (scope != "unrelated" and associated_here):
            matching.append((followup, ref))
        elif scope in ("possible", "unscoped") and associated is None:
            if hold is None:
                association = None
                if (repo and core._valid_policy_ref(ref) and _legacy_policy_key(core, ref) != "current-task"
                        and all(target.policy_key != item.policy_key for target in by_label.values())):
                    entry = core.json.dumps({item.ref: {"repo": repo, "ref": ref}})
                    association = f"if this is its item, add {entry} to preferences.review.legacy_item_refs"
                hold = _UnscopedLandingFollowup(core, a, followups, followup, association=association)
            hold.blockers.append(followup)
    return matching, hold


def _landing_followup_inputs(core, a, preflight, policy, catalog, available):
    assets, item = policy.assets, preflight.item
    if catalog is None:
        catalog = (core.load_catalog_with_local(preflight.catalog_path, preflight.assets_path)
                   if os.path.exists(preflight.catalog_path) else {"models": []})
    exposed = core._exposed_review_models(catalog, assets, available)
    raw_hh = core._preference(assets, "land_hold_hours")
    hold_hours = float(raw_hh) if (isinstance(raw_hh, (int, float)) and not isinstance(raw_hh, bool) and raw_hh >= 0) else core.DEFAULT_LAND_HOLD_HOURS
    all_fus = [fu for fu in (assets.get("followups") or []) if isinstance(fu, dict)]
    followup_item = item or core.ForgeItem.parse(a.ref)
    if followup_item is not None:
        associations = policy.by_label if item else _legacy_item_refs(
            core, core._preference(policy.raw_assets, "review.legacy_item_refs", {}),
        )
        fus, hold = _forge_landing_followups(core, a, all_fus, followup_item, associations or {}, policy.repo)
    else:
        target_key = core._land_ref_key(a.ref)
        fus, hold = [], None
        for fu in all_fus:
            if not _is_land_followup(fu):
                continue
            key = core._land_ref_key(fu.get("ref"))
            if key == target_key:
                fus.append((fu, str(fu.get("ref") or "")))
            elif key == "current-task":
                if hold is None:
                    hold = _UnscopedLandingFollowup(core, a, all_fus, fu)
                hold.blockers.append(fu)
    return catalog, exposed, hold_hours, all_fus, fus, hold


def _landing_followup_decision(
    *, core, a, replay, assets_path, gate, blocking_followups, assets, now, available, catalog,
    approve, exposed, hold_hours, all_fus, fus, hold, land_check,
):
    lines, usable_pick, soon_dts, later_picks, all_needs, usable_refs = [], None, [], [], [], []
    cutoff = now + timedelta(hours=hold_hours)
    for fu, stored_ref in fus:
        need, fol = str(fu.get("needs") or "").strip(), fu.get("fail_on_low") is True
        usable = (core.find_usable_in_available(catalog=catalog, assets=assets, now=now, need=need, available=available, fail_on_low=fol) if available is not None
                  else core.find_usable_in_assets(catalog, assets, now, need, fail_on_low=fol))
        matched, dt = (True, None) if usable else core._earliest_need_reset(
            catalog, assets, now, need, available=available, fail_on_low=fol)
        if available is not None and not matched:
            continue
        need = core._review_need_label(need, exposed, available)
        all_needs.append(need)
        if usable:
            status = "usable now"
            usable_pick = usable_pick or need
            usable_refs.append(stored_ref)
            blocking_followups.append((fu, None))
        elif dt is not None:
            status = f"renews {dt.isoformat(timespec='seconds')}"
            if dt <= cutoff:
                soon_dts.append(dt)
                blocking_followups.append((fu, dt.isoformat()))
            else:
                later_picks.append((dt, need, stored_ref))
        else:
            status = "renews unknown" if matched else "no matching model offered"
        origin = core._followup_origin(fu)
        done = _done_hint(core, a, all_fus, stored_ref, lead="if complete, clear it with")
        lines.append(f"followup: {fu.get('kind')} {stored_ref.strip()} needs {need} — {status} ({origin}); {done}")
    if hold is not None:
        blocking_followups.extend((entry, None) for entry in hold.blockers)
    if blocking_followups:
        gate.inputs["blocking_followups"] = [(core._gate_followup(fu), reset) for fu, reset in blocking_followups]
    if hold is not None:
        return _resolve_landing_hold(
            core, a, replay, assets_path, now, hold, gate, [fu for fu, _ in blocking_followups],
            land_check=land_check,
        )
    if not lines:
        return approve()
    counts = {}
    for line in lines:
        counts[line] = counts.get(line, 0) + 1
    details = [f"{line} (×{n})" if n > 1 else line for line, n in counts.items()]
    if usable_pick is not None and not core._FULL and len(details) > 1:
        first = next(line for line in details if " — usable now (" in line)
        details = [f"{first}; {core._more(len(details) - 1)}"]
    if blocking_followups:
        reason = "review-followup-ready" if usable_refs else "review-followup-reset"
        gate.hold(reason, followups=[fu for fu, _ in blocking_followups])
    for line in core._capped(details):
        print(line)
    if usable_pick is not None:
        discovery = core._opt_str(a, "available")
        command = core._orch_command(
            a, "select", "--role", "reviewer", "--ref", a.ref, "--complexity", "<complexity>", "--risk", a.risk,
            "--implementer", "<implementer-model>", "--available", discovery or "<available>",
            preserve=("assets", "catalog"))
        print("run: " + command + ("" if discovery else " # fill <available> with discovered provider:model pairs"))
        core._action(f"hold landing; run the cross-family review, {_done_hint(core, a, all_fus, usable_refs)}")
        return 3
    if soon_dts:
        core._action(f"hold landing until {core._plus_margin(min(soon_dts))}; schedule a wakeup, run the cross-family review, then land; at the wakeup, rerun land-check")
        return 3
    if later_picks:
        dt, need, done_ref = min(later_picks, key=lambda x: x[0])
        return approve(f"land now; schedule a wakeup at {core._plus_margin(dt)} to run the cross-family review (needs {need}), fix forward on its findings, {_done_hint(core, a, all_fus, done_ref, lead='then')}")
    uniq = list(dict.fromkeys(all_needs))
    needs_str = ", ".join(uniq[:3]) + (f" (+{len(uniq) - 3} more)" if len(uniq) > 3 else "")
    return approve(f"land now; the cross-family review stays queued as a post-merge follow-up (needs {needs_str}); the next probe/followups --due shows it as due; run it then and fix forward")
