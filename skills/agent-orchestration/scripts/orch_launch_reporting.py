"""Coordinator-facing launch output for manual and compiled dispatches."""

import os
import shlex


def report_launch_dispatch(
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
    if core._opt_str(gate.a, "harness", "t3") not in ("t3", "codex"):
        act_full = f"send the text payload using the selected harness; then {verify}"
    if is_codex:
        act_full = f"run command from the payload, record thread.started.thread_id, then {verify}"
    gate.passed()
    core._action(act_full)
    return 0


def report_compiled_dispatch(core, a, gate, payload, out_path, plain, is_codex, brief_output,
                              requested, ref, selection_id, pre_notes, offer, floors):
    if brief_output:
        brief_output.write(payload["message"])
    print(offer.role_heading)
    if offer.reviewer_pick:
        core.print_reviewer(rt=offer.reviewer_tier, pick=offer.reviewer_pick,
                            impl_model=offer.reviewer_implementer, floor=floors[offer.reviewer_tier],
                            always=True, native_review=offer.native_review)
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
    review_tail = (core._reviewer_action_suffix(offer.reviewer_pick, offer.reviewer_implementer, offer.native_review)
                   if offer.reviewer_pick else "")
    if brief_output:
        core._action("run launch without --print-brief to write a dispatch payload and record its selection" + review_tail)
        return 0
    invocation = ("send the text payload using the selected harness" if plain else
                  "run command from the payload, record thread.started.thread_id" if is_codex else "call t3_thread_launch with the payload")
    gate.passed()
    core._action(f"{invocation}; then run {verify}" + ("" if selection_id else " with the launch observation") + review_tail)
    return 0
