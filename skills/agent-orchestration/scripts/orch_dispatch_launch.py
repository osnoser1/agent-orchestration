"""Launch briefs, model settings and dispatch payloads."""

import argparse
import hashlib
import json
import os
import shlex
import sys
from contextlib import contextmanager, redirect_stdout
from datetime import timezone
from typing import NamedTuple


LAUNCH_KEYS = ("version", "role", "title", "repo", "brief", "brief_inputs", "rubric", "ladder", "implementer", "available", "workspace", "caps", "plan", "multi_item")


EFFORT_KEY_PREFIXES = (("claudeAgent", "effort"), ("codex", "reasoningEffort"), ("antigravity", "thought_level"))


def _default_payload_path(spec_path):
    base = os.path.abspath(spec_path)
    for ext in (".launch.yaml", ".launch.yml", ".yaml", ".yml"):
        if base.endswith(ext):
            return base[: -len(ext)] + ".payload.json"
    return base + ".payload.json"


def _effort_option_key(core, assets, prov):
    p = core._provider_config(assets, prov)
    ek = p.get("effort_key")
    return ek.strip() if isinstance(ek, str) and ek.strip() else next((key for pfx, key in EFFORT_KEY_PREFIXES if prov.startswith(pfx) or p.get("id", "").startswith(pfx)), None)


def _t3_selection_options(core, catalog, assets, provider, effort_key, effort, tier):
    options = [{"id": effort_key, "value": effort}]
    tier_key = core._provider_quirk(catalog=catalog, assets=assets, provider=provider, field="t3_tier_option")
    if not tier_key and (provider.startswith("codex") or tier == "fast"):
        tier_key = "serviceTier"
    if tier_key:
        options.append({"id": tier_key, "value": tier == "fast" if tier_key == "fastMode" else tier})
    return options


def _launch_spec_workspace(spec, errs, _is_str):
    raw_ws, ws = spec.get("workspace"), {"strategy": "root", "present": False}
    if raw_ws is not None and not isinstance(raw_ws, dict):
        errs.append("workspace: must be a map")
    elif isinstance(raw_ws, dict):
        ws["present"] = True
        errs.extend(f"workspace: unknown key {wk!r}" for wk in raw_ws if wk not in ("strategy", "base", "children", "worktree_path", "branch"))
        strat = raw_ws.get("strategy")
        if strat not in ("worktree", "root", "existing_worktree"):
            errs.append(f"workspace.strategy: bad value {strat!r} (expected worktree|root|existing_worktree)")
        else:
            ws["strategy"] = strat
        for req_s, key in (("worktree", "base"), ("existing_worktree", "worktree_path")):
            val = raw_ws.get(key)
            if strat == req_s and not _is_str(val):
                errs.append(f"workspace.{key}: required when strategy is {req_s}")
            elif val is not None and not _is_str(val):
                errs.append(f"workspace.{key}: must be a non-empty string")
            elif _is_str(val):
                ws[key] = val.strip()
        ch = raw_ws.get("children")
        if ch is not None and ch not in ("shared", "worktree"):
            errs.append(f"workspace.children: bad value {ch!r} (expected shared|worktree)")
        elif ch:
            ws["children"] = ch
        if raw_ws.get("branch") is not None:
            if _is_str(raw_ws.get("branch")):
                ws["branch"] = raw_ws["branch"].strip()
            else:
                errs.append("workspace.branch: must be a non-empty string")
    return ws


def _launch_spec_caps(spec, errs, _is_str, _nonneg):
    raw_caps, caps = spec.get("caps"), {"max_escalations": None, "max_children_per_pool": None, "budget": None}
    if raw_caps is not None and not isinstance(raw_caps, dict):
        errs.append("caps: must be a map")
    elif isinstance(raw_caps, dict):
        errs.extend(f"caps: unknown key {ck!r}" for ck in raw_caps if ck not in ("max_escalations", "max_children_per_pool", "budget"))
        me, mc, bg = raw_caps.get("max_escalations"), raw_caps.get("max_children_per_pool"), raw_caps.get("budget")
        if me is not None and (not _nonneg(me) or me > 3):
            errs.append(f"caps.max_escalations: bad value {me!r} (expected int 0..3)")
        elif me is not None:
            caps["max_escalations"] = me
        if mc is not None and not _nonneg(mc):
            errs.append(f"caps.max_children_per_pool: bad value {mc!r} (expected non-negative int)")
        elif mc is not None:
            caps["max_children_per_pool"] = mc
        if bg is not None and (not isinstance(bg, dict) or not bg):
            errs.append("caps.budget: must be a non-empty map of provider: non-negative int")
        elif isinstance(bg, dict):
            errs.extend(f"caps.budget[{bk}]: bad value {bv!r} (expected non-negative int)" for bk, bv in bg.items() if not _is_str(bk) or not _nonneg(bv))
            if all(_is_str(bk) and _nonneg(bv) for bk, bv in bg.items()):
                caps["budget"] = {bk.strip(): bv for bk, bv in bg.items()}
    return caps


def _launch_spec_offers(core, spec, errs, _is_str, role, cli_available, catalog):
    raw_ladder, ladder = spec.get("ladder"), None
    if raw_ladder == "auto":
        ladder = "auto"
    elif raw_ladder is not None:
        if not isinstance(raw_ladder, list) or not raw_ladder:
            errs.append(f"ladder: bad value {raw_ladder!r} (expected auto or list of provider:model@effort)")
        else:
            bad_l = [idx for idx, item in enumerate(raw_ladder) if not core._parse_pme(item)]
            errs.extend(f"ladder[{idx}]: bad entry {raw_ladder[idx]!r} (expected provider:model@effort)" for idx in bad_l)
            ladder = list(raw_ladder) if not bad_l else None

    raw_impl = spec.get("implementer")
    if role == "reviewer":
        if not _is_str(raw_impl):
            errs.append("implementer: required for role reviewer")
        elif core.resolve_implementer(catalog, raw_impl) is None:
            label = f"{raw_impl!r} is" if cli_available is None else "model is"
            errs.append(f"implementer: {label} not in catalog.yaml")
    elif raw_impl is not None and not _is_str(raw_impl):
        errs.append("implementer: must be a non-empty string")

    avail, ra = [], spec.get("available")
    if cli_available is not None:
        avail = [x.strip() for x in cli_available.split(",") if x.strip()]
    elif isinstance(ra, list):
        avail = [str(x).strip() for x in ra if str(x).strip()]
    elif isinstance(ra, str):
        avail = [x.strip() for x in ra.split(",") if x.strip()]
    elif ra is not None:
        errs.append("available: must be a list of provider:model pairs")
    if not avail:
        errs.append("available: provide available in the spec or --available on the CLI")
    else:
        bad_av = core.bad_available_entries(avail, catalog)
        if bad_av:
            errs.append("available: malformed provider:model entries: " + ", ".join(core._show_entry(x) for x in bad_av))
    return ladder, raw_impl, avail


def _validate_launch_spec(core, spec_path, cli_available, catalog):
    if not os.path.isfile(spec_path):
        return [f"spec file not found: {spec_path}"], None
    try:
        spec = core.load_file(spec_path)
    except OSError as exc:
        return [f"cannot read {spec_path}: {exc}"], None
    if not isinstance(spec, dict) or not spec:
        return [f"{spec_path}: must be a non-empty YAML map"], None

    errs = [f"unknown top-level key {k!r}" for k in spec if k not in LAUNCH_KEYS]
    _is_str = lambda v: isinstance(v, str) and bool(v.strip())
    _nonneg = lambda v: isinstance(v, int) and not isinstance(v, bool) and v >= 0
    ver = spec.get("version", 1)
    if ver is not None and (isinstance(ver, bool) or ver != 1):
        errs.append(f"version: bad value {ver!r} (expected 1)")
    role = spec.get("role") if isinstance(spec.get("role"), str) and spec.get("role") in core.VALID_ROLES else None
    if role is None:
        errs.append(f"role: bad value {spec.get('role')!r} (expected {'|'.join(core.VALID_ROLES)})")
    for k in ("title", "repo"):
        if spec.get(k) is not None and not _is_str(spec.get(k)):
            errs.append(f"{k}: must be a non-empty string")
    title = spec["title"].strip() if _is_str(spec.get("title")) else os.path.basename(spec_path)

    compiled = "brief_inputs" in spec
    if compiled and "brief" in spec:
        errs.append("use brief_inputs or brief, not both")
    raw_brief, brief_text = spec.get("brief_inputs" if compiled else "brief"), None
    if not _is_str(raw_brief):
        errs.append("brief: required relative path to a non-empty brief file")
    else:
        bpath = raw_brief.strip() if os.path.isabs(raw_brief.strip()) else os.path.join(os.path.dirname(os.path.abspath(spec_path)), raw_brief.strip())
        if not os.path.isfile(bpath):
            errs.append(f"brief: file not found: {raw_brief.strip()}")
        else:
            try:
                with open(bpath, encoding="utf-8") as fh:
                    brief_text = fh.read()
            except OSError as exc:
                errs.append(f"brief: cannot read {raw_brief.strip()}: {exc}")
            if brief_text is not None and not brief_text.strip():
                errs.append(f"brief: file is empty: {raw_brief.strip()}")

    raw_rubric, rubric = spec.get("rubric"), None
    if not isinstance(raw_rubric, dict) or set(raw_rubric.keys()) != set(core.RUBRIC_KEYS) or any(
        isinstance(raw_rubric[k], bool) or not isinstance(raw_rubric[k], int) or raw_rubric[k] not in (0, 1, 2) for k in core.RUBRIC_KEYS
    ):
        errs.append(f"rubric: must be a map with all six keys ({', '.join(core.RUBRIC_KEYS)}) in 0..2")
    else:
        rubric = {k: raw_rubric[k] for k in core.RUBRIC_KEYS}

    ladder, raw_impl, avail = _launch_spec_offers(
        core=core, spec=spec, errs=errs, _is_str=_is_str, role=role, cli_available=cli_available, catalog=catalog,
    )

    ws = _launch_spec_workspace(spec, errs, _is_str)

    caps = _launch_spec_caps(spec, errs, _is_str, _nonneg)

    plan, multi_item = spec.get("plan"), spec.get("multi_item", False)
    if not isinstance(multi_item, bool):
        errs.append("multi_item: use true or false")
    if (plan is not None or multi_item) and (role != "orchestrator" or not _is_str(plan)):
        errs.append("plan: give a plan file for role orchestrator")
    if errs:
        return errs, None
    return [], {
        "plan": plan, "multi_item": multi_item,
        "role": role, "title": title, "repo": spec["repo"].strip() if _is_str(spec.get("repo")) else None,
        "brief_text": brief_text, "compiled": compiled, "rubric": rubric, "ladder": ladder,
        "implementer": raw_impl.strip() if _is_str(raw_impl) else None,
        "available": avail, "workspace": ws, "caps": caps,
    }


def _report_launch_spec_errors(core, errs, spec_path, command, *, stale_payload=None):
    for line in core._capped(["error: " + e for e in errs]):
        print(line)
    _cleanup_stale_payload(stale_payload)
    print(f"error: {len(errs)} problem(s); action: fix {spec_path} and rerun {command}")


def _launch_plan_path(spec_path, plan):
    return os.path.realpath(os.path.join(os.path.dirname(os.path.abspath(spec_path)), os.path.expanduser(plan)))


def _launch_repo_dir(spec_path, repo):
    spec_dir = os.path.dirname(os.path.abspath(spec_path))
    return os.path.normpath(os.path.join(spec_dir, os.path.expanduser(repo))) if repo else None


def _is_launch_payload(path):
    """True only for a JSON payload an earlier `launch` wrote (so a mistyped --out never deletes a spec or brief)."""
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return False
    return isinstance(data, dict) and "modelSelection" in data and "clientRequestId" in data


def _cleanup_stale_payload(out_path):
    if out_path and os.path.isfile(out_path) and _is_launch_payload(out_path):
        if os.path.islink(out_path):
            print(f"warning: stale payload at {out_path} is a symlink; remove or replace it before dispatch")
            return
        try:
            os.remove(out_path)
            print(f"note: removed stale payload {out_path}")
        except OSError:
            pass


def _cleanup_launch_assets_error(core, a):
    if a.cmd == "launch" and a.spec and not core._opt_bool(a, "print_brief") and core._opt_str(a, "run_resume") is None:
        _cleanup_stale_payload(core._opt_str(a, "out") or _default_payload_path(a.spec))


@contextmanager
def _launch_assets_guard(core, a):
    try:
        yield
    except (core._policy_module.PolicyReadError, core._AssetsChoiceError, core._AssetsReadError, core._AssetsProviderLayoutError,
            core._harness_config().ProviderConfigurationError):
        _cleanup_launch_assets_error(core, a)
        raise


def _build_launch_header(core, role, cand, same_rungs, switch_rung, max_esc, caps, ws, rubric_str, complexity, risk, deg_line=None, thresholds=(3, 3)):
    lines = [f"{role.upper()} — repeat this block, updated, at every phase boundary"]
    if role == "orchestrator":
        lines.append("supervision: run orch.py board --mine <your-thread-id> at each phase boundary and follow its action")
        lines.append(f"model: {core._cand_ref(cand)} (rung 1 of {len(same_rungs)})")
        lines.append("ladder: " + " -> ".join(core._cand_ref(r) for r in same_rungs))
        if switch_rung:
            lines.append(f"provider switch (phase boundary, ask the user first): {core._cand_ref(switch_rung)}")
        esc_noun = "escalation" if max_esc == 1 else "escalations"
        lines.append(
            f"escalate on (orch.py escalate): outcome rework | {thresholds[1]}+ findings exposing a gap in your brief or plan "
            f"(references/escalation.md) (workers: {thresholds[0]}+) | a child's STATUS: ESCALATE"
        )
        lines.append(f"escalation cap: at most {max_esc} {esc_noun}; never step down mid-phase")
    else:
        lines.append(f"model: {core._cand_ref(cand)}")
        if deg_line:
            lines.append(deg_line)
    cap_parts = ([f"children per pool {caps['max_children_per_pool']}"] if caps.get("max_children_per_pool") is not None else []) + (
        ["budget " + ", ".join(f"{k} {v}" for k, v in caps["budget"].items())] if caps.get("budget") else []
    )
    if cap_parts:
        lines.append("caps: " + "; ".join(cap_parts))
    if ws.get("present"):
        strat = ws["strategy"]
        ws_txt = f"worktree from {ws['base']}" if strat == "worktree" else f"existing_worktree at {ws['worktree_path']}" if strat == "existing_worktree" else "root"
        lines.append(f"workspace: {ws_txt}" + (f"; children {ws['children']}" if ws.get("children") else ""))
    lines.append(f"SERVICE_TIER: {cand['service_tier']}; native subagents inherit this tier")
    lines.append(f"rubric: {rubric_str} ({complexity}/{risk})")
    lines.append("verify: use dispatch-check after dispatch (references/harnesses.md#verify-dispatch)")
    return lines


def _codex_workdir(workspace, repo_dir):
    if workspace["strategy"] == "worktree":
        raise ValueError("create the requested Git worktree and set workspace.strategy to existing_worktree before launching Codex")
    if workspace["strategy"] == "existing_worktree":
        repo_dir = os.path.join(repo_dir, os.path.expanduser(workspace["worktree_path"]))
    workdir = os.path.abspath(repo_dir)
    if not os.path.isdir(workdir):
        raise ValueError("pass an existing repository or worktree directory in the launch spec")
    return workdir


def _codex_launch(core, a, payload, cand, assets, now, repo_dir, workspace):
    provider = cand["provider"]
    pool, _, _ = core.provider_state(assets, provider, now)
    probe_config = core._map(core._infer_probe(pool or {"id": provider}))
    profile = a.codex_profile
    if cand["model"].get("family") != "openai" and probe_config.get("kind") != "codex":
        raise ValueError("rerun launch with Codex discovery and dispatch through this harness")
    configured_home = probe_config.get("codex_home") if probe_config.get("kind") == "codex" else None
    if provider != "codex" and not (profile or configured_home):
        raise ValueError("pass --codex-profile for the selected Codex instance, or rerun with the active instance's offers")
    workdir = _codex_workdir(workspace, repo_dir or os.getcwd())
    argv = ["codex", "exec"]
    if profile:
        argv.extend(("--profile", profile))
    if a.resume:
        argv.append("resume")
    else:
        argv.extend(("-C", workdir))
    argv.extend(("--json", "--model", core._harness_mid(cand),
                 "-c", "model_reasoning_effort=" + json.dumps(cand["effort"])))
    argv.extend(("-c", "service_tier=" + json.dumps(cand["service_tier"])))
    argv.append("--")
    if a.resume:
        argv.append(a.resume)
    argv.append(a.run_resume if a.run_resume is not None else payload["message"])
    launch_env = []
    if codex_home := configured_home or os.environ.get("CODEX_HOME"):
        home = os.path.abspath(os.path.expanduser(codex_home))
        payload["codexHome"] = home
        launch_env = ["env", f"CODEX_HOME={home}"]
    payload.update(harness="codex", cwd=workdir, argv=argv,
                   command="cd " + shlex.quote(workdir) + " && " + shlex.join([*launch_env, *argv]) + " < /dev/null")


class _LaunchOffer(NamedTuple):
    candidate: dict
    role_heading: str
    same_rungs: list
    switch_rung: object
    max_escalations: int
    notes: list
    reviewer_pick: object
    reviewer_tier: object
    reviewer_implementer: object
    native_review: bool


def _report_launch_dispatch(
    core, ap, role, out_path, gate, is_codex, floors, pre_notes, complexity, risk, rubric_str,
    offer, prov, h_mid, slug, phase_ref, repo_base,
):
    cand = offer.candidate
    req_str = f"{prov}:{h_mid}@{cand['effort']}"
    print(offer.role_heading)
    print(f"requested: {req_str} (service_tier={cand['service_tier']})")
    if role == "orchestrator":
        print(
            "ladder: " + " -> ".join(core._cand_ref(r) for r in offer.same_rungs)
            + (f" ; provider switch: {core._cand_ref(offer.switch_rung)}" if offer.switch_rung else "")
        )
        for r in (offer.same_rungs if core._FULL else ()):
            core._detail(f"  rung: {core._fmt_cand(r)}")
        if core._FULL and offer.switch_rung:
            core._detail(f"  switch: {core._fmt_cand(offer.switch_rung)}")
    elif role == "reviewer":
        core.print_reviewer(
            rt=offer.reviewer_tier, pick=offer.reviewer_pick, impl_model=offer.reviewer_implementer,
            floor=floors[offer.reviewer_tier], always=True, native_review=offer.native_review,
        )
    else:
        core._detail(f"  candidate: {core._fmt_cand(cand)}")
    for pn in pre_notes:
        print(pn)
    core._print_notes(offer.notes)
    print(f"payload: {out_path}")
    # Optional flags (log defaults: --event select, --repo = cwd
    # basename, --surface subagent) are dropped in this order only to keep the line within the output contract.
    optional = [("--event", "select"), ("--surface", "conversation"), ("--repo", shlex.quote(repo_base))]
    if phase_ref and os.path.realpath(ap) != os.path.realpath(core.def_assets()):
        optional.insert(0, ("--assets", shlex.quote(os.path.abspath(os.path.expanduser(ap)))))
    tier_flag = f" --service-tier {cand['service_tier']}" if cand["service_tier"] != "default" else ""
    required = (
        f"--role {role} --complexity {complexity} --risk {risk} --provider {prov} --model {h_mid} "
        f"--effort {cand['effort']}{tier_flag} --rubric {rubric_str} --requested {req_str} --ref {phase_ref or slug}"
    )
    dropped = []
    while True:
        log_line = "log: orch.py log " + "".join(f"{k} {v} " for k, v in optional) + required
        if len(log_line) <= 350 or not optional:
            break
        dropped.append(optional.pop(0))
    lost = [f"{k} {v}" for k, v in dropped if k != "--event"]
    if lost:
        print("note: the log: line omits " + ", ".join(lost) + " to fit; add them when you run it")
    print(log_line)
    review_tail = (
        core._reviewer_action_suffix(offer.reviewer_pick, offer.reviewer_implementer, offer.native_review)
        if offer.reviewer_pick else ""
    )
    verify = f"run dispatch-check with the launch observation and requested selection{review_tail}"
    act_full = f"call t3_thread_launch with the JSON in {out_path}; then {verify}"
    if len("action: " + act_full) > 350:
        act_full = f"call t3_thread_launch with the JSON in the payload: path above; then {verify}"
    if is_codex:
        act_full = f"run command from the payload, record thread.started.thread_id, then {verify}"
    gate.passed()
    core._action(act_full)
    return 0


def _finish_launch_dispatch(
    core, a, ap, now, catalog, assets, policy, parsed, role, repo_dir, plan_path, out_path, gate,
    is_codex, run_resume, resume, conversation, floors, pre_notes, complexity, risk, rubric_str, offer, brief_output,
):
    cand = offer.candidate
    prov = cand["provider"]
    effort_key = "model_reasoning_effort" if is_codex else _effort_option_key(core, assets, prov)
    if not effort_key and core._opt_str(a, "harness", "t3") == "t3" and not brief_output:
        print(f"error: no effort option key for {prov}: set effort_key on it in assets.yaml")
        _cleanup_stale_payload(out_path)
        print(f"error: 1 problem(s); action: set effort_key on {prov} in assets.yaml and rerun launch")
        return 1

    deg_why = (
        core._reviewer_why(
            offer.reviewer_tier, offer.reviewer_pick, offer.reviewer_implementer,
            floors[offer.reviewer_tier], native_review=offer.native_review,
        )
        if offer.reviewer_pick else None
    )
    deg_header = f"reviewer degraded: {deg_why} (step {offer.reviewer_pick[0]}); state it in the report" if deg_why else None
    h_mid = core._harness_mid(cand)
    options = _t3_selection_options(
        core=core, catalog=catalog, assets=assets, provider=prov, effort_key=effort_key, effort=cand["effort"],
        tier=cand["service_tier"],
    ) if effort_key else []
    ws = parsed["workspace"]

    header_lines = _build_launch_header(
        core=core, role=role, cand=cand, same_rungs=offer.same_rungs, switch_rung=offer.switch_rung,
        max_esc=offer.max_escalations, caps=parsed["caps"], ws=ws, rubric_str=rubric_str, complexity=complexity,
        risk=risk, deg_line=deg_header,
        thresholds=(core._escalation_prefs(assets)["findings"], core._orchestrator_prefs(assets)[0]["unflagged_findings"]),
    )
    if role == "implementer" and not parsed["compiled"]:
        mode = core._worker_self_review(core._map(assets), policy)
        header_lines.append(f"worker self-review: {mode} (references/brief-template.md)")
    if plan_path:
        flags = ["--multi-item" if parsed["multi_item"] else "--check-plan"]
        if plans_dir := core._opt_str(a, "plans_dir"):
            flags.extend(("--plans-dir", os.path.abspath(os.path.expanduser(plans_dir))))
        handoff = core._item_action(a, "handoff", plan_path, None, *flags, portable=True)
        header_lines.append(f"resume: run {handoff} and follow its action")
    owner_language = core._owner_language(core._map(assets), policy, conversation)
    header_lines.append(f"OWNER_LANGUAGE: {owner_language}")
    slug = core.norm(parsed["title"])[:48].strip("-") or "task"
    ts_tag = now.astimezone(timezone.utc).strftime("%Y%m%d%H%M")
    request_id = f"launch-{slug}-{prov}-{h_mid}-{cand['effort']}-{ts_tag}"
    repo_base = os.path.basename((repo_dir or os.getcwd()).rstrip("/\\")) or "unknown"
    if parsed["compiled"] or core._sibling_module("orch_instance_limits").configured_caps(core, assets):
        repo_base = core._log_repo(None, core._repo_aliases(assets), repo_dir) or repo_base
    phase_ref = None
    if role == "orchestrator":
        phase_ref = (core._opt_str(a, "ref") if parsed["compiled"] else None) or "orch-" + hashlib.sha256(request_id.encode()).hexdigest()[:24]
        log_args = ["--role", role, "--ref", phase_ref, "--repo", repo_base]
        if os.path.realpath(ap) != os.path.realpath(core.def_assets()):
            log_args.extend(("--assets", os.path.abspath(os.path.expanduser(ap))))
        header_lines.append("phase close or handback: run orch.py log " + shlex.join(log_args) + " --outcome <outcome> [--handback]")
        header_lines.append("completion: handle native notices in the same turn; route non-notifying workers through the snapshot tick")
    if plan_path and parsed["multi_item"]:
        ready = core._item_action(a, "ready", plan_path, None, portable=True)
        header_lines.append(f"stage or hold: give select/defer --plan {shlex.quote(plan_path)} and --ref <item-id>; apply the wakeup and advance independent items")
        header_lines.append(f"ready work: run {ready} and follow its action")
        header_lines.append("completion: commit the verified result with item --complete-event <run-id> --thread <child-id> --state <state>; follow its action")
        header_lines.append("fallback: use tick --managed with the plan's thread snapshot; see references/supervision.md")
    message = "\n".join(header_lines) + "\n\n" + parsed["brief_text"]
    selection_id = None
    if parsed["compiled"] and run_resume is None:
        bridge = core._sibling_module("orch_brief_bridge")
        ref = core._opt_str(a, "ref") or phase_ref or slug
        try:
            meta, repo = bridge.compile_payload(core, a, gate, policy, parsed, repo_dir or os.getcwd(),
                                                ref, f"{prov}:{h_mid}@{cand['effort']}", header_lines)
            message = meta["brief"]
        except (OSError, UnicodeError, ValueError) as exc:
            _cleanup_stale_payload(out_path)
            core._action(str(exc))
            return 1
    payload = {
        "title": parsed["title"],
        "message": message,
        "modelSelection": {"instanceId": prov, "model": h_mid, "options": options},
        "workspaceStrategy": _t3_workspace_strategy(ws),
        "clientRequestId": request_id,
    }
    if is_codex and not brief_output:
        try:
            _codex_launch(core=core, a=a, payload=payload, cand=cand, assets=assets, now=now, repo_dir=repo_dir, workspace=ws)
        except ValueError as exc:
            _cleanup_stale_payload(out_path)
            core._action(str(exc))
            return 1
        if run_resume is not None:
            gate.passed()
            return core._run_scheduled_codex_resume(resume, payload)
    plain = core._opt_str(a, "harness", "t3") not in ("codex", "t3")
    if _write_launch_payload(core, out_path, payload, plain):
        return 1
    if parsed["compiled"]:
        try:
            selection_id = bridge.record_brief_selection(core, a, gate, meta, repo, ref, role, complexity, risk, parsed["rubric"], offer)
        except (OSError, ValueError) as exc:
            _cleanup_stale_payload(out_path)
            core._action(str(exc) if isinstance(exc, ValueError) else "restore selection ledger access and rerun launch")
            return 1
    if not (brief_output or plain or selection_id):
        return _report_launch_dispatch(
            core=core, ap=ap, role=role, out_path=out_path, gate=gate, is_codex=is_codex, floors=floors,
            pre_notes=pre_notes, complexity=complexity, risk=risk, rubric_str=rubric_str, offer=offer, prov=prov,
            h_mid=h_mid, slug=slug, phase_ref=phase_ref, repo_base=repo_base,
        )
    return _report_compiled_dispatch(core, a, gate, payload, out_path, plain, is_codex, brief_output,
                                     f"{prov}:{h_mid}@{cand['effort']} (service_tier={cand['service_tier']})",
                                     core._opt_str(a, "ref") or phase_ref or slug, selection_id, pre_notes, offer)


def _t3_workspace_strategy(ws):
    if ws["strategy"] == "worktree":
        return {"type": "worktree", "baseRef": ws["base"], "startFromOrigin": "/" in ws["base"], **({"branch": ws["branch"]} if ws.get("branch") else {})}
    if ws["strategy"] == "existing_worktree":
        return {"type": "existing_worktree", "worktreePath": ws["worktree_path"]}
    return {"type": "root"}


def _write_launch_payload(core, out_path, payload, plain):
    try:
        if out_path:
            os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
            with open(out_path, "w", encoding="utf-8") as fh:
                fh.write(payload["message"] if plain else json.dumps(payload, indent=2) + "\n")
    except OSError as exc:
        reason = exc.strerror or str(exc)
        print(f"error: cannot write payload to {out_path}: {reason}")
        _cleanup_stale_payload(out_path)
        print("error: 1 problem(s); action: pass a writable file path to --out and rerun launch")
        return 1

    return 0


def _report_compiled_dispatch(core, a, gate, payload, out_path, plain, is_codex, brief_output,
                              requested, ref, selection_id, pre_notes, offer):
    if brief_output:
        brief_output.write(payload["message"])
    print(f"requested: {requested}")
    if out_path:
        print(f"payload: {out_path}")
    for note in pre_notes:
        print(note)
    core._print_notes(offer.notes)
    verify = "dispatch-check with the requested selection"
    if selection_id:
        print(f"selection: {selection_id}")
        verify = core._orch_command(a, "dispatch-check", "--ref=" + ref, "--selection=" + selection_id,
                                    preserve=("assets", "ledger", "catalog"))
        verify += " --harness " + shlex.quote(core._opt_str(a, "harness", "t3"))
        verify += ' --observed "$DISPATCH_OBSERVATION"'
    invocation = "send the compiled brief using the selected harness"
    if not brief_output:
        invocation = ("send the text payload using the selected harness" if plain else
                      "run command from the payload" if is_codex else "call t3_thread_launch with the payload")
    gate.passed()
    core._action(f"{invocation}; then run {verify}" + ("" if selection_id else " with the launch observation"))
    return 0


def _select_launch_offer(core, a, catalog, assets, avail, now, parsed, role, out_path, gate, floors, pre_notes, rubric, complexity, risk, orch_tier, avail_arg, history):
    grant_notes = {}
    ctx = core._ranking_context(catalog, assets, now, role=role, complexity=complexity, risk=risk, notes=grant_notes)

    def _fail_non_dispatch(notes_list, sel_cmd):
        pre_notes.extend(core._capped(grant_notes))
        for pn in pre_notes:
            print(pn)
        core._print_notes(notes_list)
        _cleanup_stale_payload(out_path)
        return gate.hold("no-dispatchable-model",
                         f"run {sel_cmd} and follow its action line; launch only resolves a dispatchable model")

    same_rungs, switch_rung, max_esc, notes, rev_pick, rev_rt, rev_impl = [], None, 2, [], None, None, None
    native_review = False
    if role == "orchestrator":
        cand, same_rungs, switch_rung, notes, info = core._compute_orchestrator_ladder(
            catalog=catalog, assets=ctx.assets, avail=avail, floors=floors, coord=rubric["coordination"], now=now,
            ladder_override=parsed["ladder"], max_escalations_override=parsed["caps"]["max_escalations"], ctx=ctx,
        )
        if info["rc"] != 0 or not cand:
            return _fail_non_dispatch(notes, f"select --role orchestrator --coordination {rubric['coordination']} --available {avail_arg}")
        max_esc = info["max_escalations"]
        role_head = f"role: orchestrator · {complexity}/{risk} · tier {orch_tier} (coordination {rubric['coordination']})"
    elif role == "implementer":
        tier = core.TIER[complexity][risk]
        family = core._catalog_family(catalog, core._preference(assets, "implementer_family"))
        cands, notes, _ = core.rank_candidates(
            avail, ctx, floor=floors[tier], floors=floors,
            prefer_family=family, history=history,
            lines=pre_notes, demote_handbacks=True, measured_cost=True, detail=pre_notes.append if core._FULL else None,
        )
        if not cands or core._short_reset_target(
            catalog=catalog, assets=ctx.assets, avail=avail, meet=cands, pick=cands[0], tier=tier, floor=floors[tier],
            now=now,
        ):
            return _fail_non_dispatch(notes, f"select --complexity {complexity} --risk {risk} --available {avail_arg}")
        cand, role_head = cands[0], f"role: implementer · {complexity}/{risk} · tier {tier}"
    else:
        assets = ctx.assets
        tier, rev_rt = core.TIER[complexity][risk], core.reviewer_tier(core.TIER[complexity][risk], risk)
        rev_impl = core.resolve_implementer(catalog, parsed["implementer"])
        exposed = core._exposed_review_models(catalog, assets, core._review_discovery(a))
        native_review = len(core._review_families(exposed)) == 1
        impl_provider = core._implementer_provider(catalog, parsed["implementer"], avail, rev_impl)
        _, emerg = core._emergency_access(catalog, assets, rev_impl, impl_provider, now)
        emerg = core._sibling_module("orch_dispatch_candidates")._instance_blocked(core, core._provider_config(assets, impl_provider), emerg)
        impl_baseline = core.best_effort(rev_impl, floors[tier], emerg)
        rev_pick, _, meet, notes, _ = core.choose_reviewer(
            catalog=catalog, assets=assets, avail=avail, floors=floors, rt=rev_rt, now=now, impl_model=rev_impl,
            fail_on_low=False, risk=risk, below_tier_mode=core._preference(assets, "below_tier") or "stage",
            impl_below_tier=impl_baseline is None, complexity=complexity,
        )
        known = exposed is None or rev_impl in exposed
        impl_arg = parsed["implementer"] if exposed is None else rev_impl["id"] if known else "<implementing-model>"
        if not rev_pick or (not rev_pick[2] and core._short_reset_target(
            catalog=catalog, assets=assets, avail=avail, meet=meet, pick=rev_pick[1], tier=rev_rt,
            floor=floors[rev_rt], now=now, implementer=rev_impl,
        )):
            return _fail_non_dispatch(notes, f"select --role reviewer --complexity {complexity} --risk {risk} --implementer {impl_arg} --available {avail_arg}")
        impl_label = rev_impl["id"] if known else "previous implementation"
        cand, role_head = rev_pick[1], f"role: reviewer · {complexity}/{risk} · tier {rev_rt} (implementer {impl_label})"
    pre_notes.extend(core._capped(grant_notes))
    return _LaunchOffer(
        candidate=cand, role_heading=role_head, same_rungs=same_rungs, switch_rung=switch_rung,
        max_escalations=max_esc, notes=notes, reviewer_pick=rev_pick, reviewer_tier=rev_rt,
        reviewer_implementer=rev_impl, native_review=native_review,
    )


def _launch_probe_notes(core, a, ap, cat_path, avail):
    pre_notes = []
    if not core._opt_bool(a, "no_probe"):
        if not os.path.exists(ap):
            pre_notes.append("note: no assets file: probe skipped (run orch.py probe --init)")
        else:
            import contextlib, io
            probe_ns = argparse.Namespace(
                assets=ap, catalog=cat_path, now=core._opt_str(a, "now"), provider=None,
                low_threshold=None, exhausted_threshold=None, available=",".join(avail), fresh=False, full=False,
            )
            try:
                with contextlib.redirect_stdout(io.StringIO()):
                    p_rc = core._probe(probe_ns, ap)
                if p_rc:
                    pre_notes.append(f"note: probe failed (exit {p_rc}); resolving on the last known quota")
            except Exception as exc:
                reason = str(exc).splitlines()[0][:80] if str(exc) else exc.__class__.__name__
                pre_notes.append(f"note: probe failed ({reason}); resolving on the last known quota")
    return pre_notes


def launch_cmd(core, a):
    core._begin(a)
    if core._opt_str(a, "check_brief") is not None:
        return core._sibling_module("orch_brief_bridge").check_brief_file(core, a)
    if not a.spec:
        core._action("pass SPEC to launch or use launch --check-brief FILE")
        return 1
    if core._opt_bool(a, "print_brief"):
        if a.out or a.run_resume or a.resume or a.codex_profile:
            core._action("use --print-brief without --out or Codex execution options")
            return 1
        output = sys.stdout
        with redirect_stdout(sys.stderr):
            return _launch(core, a, output)
    return _launch(core, a, None)


def _launch(core, a, brief_output):
    now = core.get_now(core._opt_str(a, "now"))
    ap = core._opt_str(a, "assets") or core.def_assets()
    cat_path = core._opt_str(a, "catalog") or core.DEF_CATALOG
    run_resume = core._opt_str(a, "run_resume")
    resume = core._opt_str(a, "resume")
    default_out = _default_payload_path(a.spec)
    if core._opt_str(a, "harness", "t3") not in ("t3", "codex"):
        default_out = default_out.removesuffix(".json") + ".txt"
    out_path = None if run_resume is not None or brief_output else core._opt_str(a, "out") or default_out
    conversation = core._opt_str(a, "conversation_language")
    is_codex = core._opt_str(a, "harness") == "codex"
    if run_resume is not None and (not is_codex or resume is None):
        core._action("pass --harness codex and the original UUID to run a scheduled resume")
        return 1
    if not is_codex and (resume is not None or core._opt_str(a, "codex_profile") is not None):
        _cleanup_stale_payload(out_path)
        core._action("pass --harness codex with --resume or --codex-profile")
        return 1
    if resume is not None and not core._codex_session_id(resume):
        _cleanup_stale_payload(out_path)
        core._action("pass the original Codex session UUID with --resume")
        return 1
    if conversation is not None and not core._LANGUAGE(conversation):
        _cleanup_stale_payload(out_path)
        core._action("pass a language tag with --conversation-language")
        return 1
    if run_resume is not None and not core._opt_bool(a, "no_probe"):
        try:
            core._validate_scheduled_codex_assets(ap)
        except (ValueError, OSError) as exc:
            core._action(str(exc))
            return 1
    catalog = core.load_catalog_with_local(cat_path, ap)
    errs, parsed = _validate_launch_spec(core, a.spec, core._opt_str(a, "available"), catalog)
    if errs:
        _report_launch_spec_errors(core, errs, a.spec, "launch", stale_payload=out_path)
        return 1

    if (brief_output or core._opt_str(a, "run_id")) and not parsed["compiled"]:
        core._action("use brief_inputs to point to the three authored blocks before running launch --print-brief")
        return 1
    role = parsed["role"]
    plan_path = None
    if parsed["plan"]:
        plan_path = _launch_plan_path(a.spec, parsed["plan"])
    if hold := core.work_hold(a, ap, path=plan_path, ref=core._opt_str(a, "ref") or core.norm(parsed["title"])[:48].strip("-"), thread=resume):
        _cleanup_stale_payload(out_path)
        core._action(hold)
        return 0
    if plan_path:
        if not core._check_managed_plan(a, plan_path, ap, parsed["multi_item"], stale_payload=out_path):
            return 1
    repo_dir = _launch_repo_dir(a.spec, parsed["repo"])
    policy = core._project_options(repo_dir)
    gate = core._Gate(
        a=a, gate="launch", ref="spec-" + core._gate_digest(os.path.realpath(a.spec))[:20], root=repo_dir, now=now,
    )
    excluded = set(core._opt_list(a, "exclude_provider"))
    assets = core._assets_at(ap, validate=True) if os.path.exists(ap) else None
    avail = core._harness_offers(assets, parsed["available"])
    if not avail:
        _cleanup_stale_payload(out_path)
        gate.inputs = {"offers": []}
        gate.hold("no-offers", "discover a model in a pool exposed by this harness and rerun launch")
        return 2
    avail = [pair for pair in avail if pair.partition(":")[0] not in excluded]
    if role == "reviewer":
        avail = core._review_availability(a, avail, policy)
    pre_notes = _launch_probe_notes(core, a, ap, cat_path, avail)

    assets = core._assets_at(ap, validate=True) if os.path.exists(ap) else None
    history = core._ranking_history(a, ap)
    assets = core._sibling_module("orch_capacity").overlay(core, assets, catalog, history[0], now, rows=history[1]())
    floors = {**core.FLOORS, **(core._preference(assets, "tier_floors") or {})}
    rubric = parsed["rubric"]
    if role != "orchestrator":
        ign = [k for k, v in (("ladder", parsed["ladder"] not in (None, "auto")), ("caps.max_escalations", parsed["caps"]["max_escalations"] is not None)) if v]
        if ign:
            pre_notes.append(f"note: ignored for role {role}: {', '.join(ign)}")
    complexity, risk, orch_tier, _, rubric_str = core._classify_rubric(rubric, assets)
    avail_csv = ",".join(avail)
    avail_arg = avail_csv if len(avail_csv) <= 80 else "<available>"
    gate.assets = assets
    gate.inputs = lambda: {"offers": avail, "role": role, "rubric": rubric, "models": catalog.get("models"),
                           "providers": core._map(assets).get("providers"), "policy": policy}

    offer = _select_launch_offer(
        core=core, a=a, catalog=catalog, assets=assets, avail=avail, now=now, parsed=parsed, role=role,
        out_path=out_path, gate=gate, floors=floors, pre_notes=pre_notes, rubric=rubric, complexity=complexity,
        risk=risk, orch_tier=orch_tier, avail_arg=avail_arg, history=history,
    )

    if isinstance(offer, int):
        return offer
    return _finish_launch_dispatch(
        core=core, a=a, ap=ap, now=now, catalog=catalog, assets=assets, policy=policy, parsed=parsed, role=role,
        repo_dir=repo_dir, plan_path=plan_path, out_path=out_path, gate=gate, is_codex=is_codex,
        run_resume=run_resume, resume=resume, conversation=conversation, floors=floors, pre_notes=pre_notes,
        complexity=complexity, risk=risk, rubric_str=rubric_str, offer=offer, brief_output=brief_output,
    )
