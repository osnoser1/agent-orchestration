"""One pinned repair of an integration-only break in a spent review cycle."""

import re


def delta(core, root, source, base, head):
    """Allow a direct target merge plus linear fixes. Include manual conflict resolution."""
    if (not base or not head or core._review_commit(root, head) != head or core._review_commit(root, base) != base
            or core._landing_preflight._landing_merge_base(core, root, source["head"], base) != source["base"]):
        return None
    rc, history = core._git(root, "--no-replace-objects", "rev-list", "--first-parent", "--parents",
                            source["head"] + ".." + head, "--")
    commits = [line.split() for line in history.splitlines()]
    if (rc or not commits or commits[-1][1:] != [source["head"], base]
            or any(len(commit) != 2 for commit in commits[:-1])):
        return None
    merge_rc, merged = core._git(root, "--no-replace-objects", "merge-tree", "--write-tree", "--name-only",
                                 source["head"], base)
    tree = merged.partition("\n")[0]
    if merge_rc not in (0, 1) or not core.COMMIT_SHA.fullmatch(tree):
        return None
    rc, files = core._git(root, "--no-replace-objects", "diff", "--no-renames", "--name-only",
                          "--ignore-submodules=none", tree, head, "--")
    return (tree, files.splitlines(), merge_rc) if not rc else None


def target_policy(core, root, tip):
    loaded = core._load_repo_policy(root, check_fs=False, decode_errors="strict", base_tip=tip)
    if loaded["errors"] or loaded.get("read_error"):
        raise ValueError("repair the fetched target policy and rerun review-round --cap")
    return loaded["parsed"]


def moved_target_lands(core, policy, assets):
    """An undeclared required queue still needs adapter confirmation at landing."""
    declared = policy.get("Merge-queue")
    queue = declared == "on" if declared is not None else core._preference(assets, "landing.merge_queue") == "required"
    return queue or bool(policy.get("Merged-result check"))


def reserve(core, a, root, source, rounds, decision, authors, assets):
    """Return the repair to record, or the reason it is unavailable. Raise ValueError to hold."""
    try:
        tip, _ = core._landing_preflight._local_landing_range(core, a, root, optional=True)
    except ValueError:
        tip = None
    if not tip:
        return "the fetched default tip is unknown or excludes --base; fetch the default branch and set its remote HEAD"
    try:
        policy = target_policy(core, root, tip)
    except ValueError as exc:
        return str(exc)
    options = core._review_options(assets, policy)
    if options["merge_repair"] != "once":
        return "merge_repair is never"
    if not decision and core._sibling_module("orch_review_cap").ordinary_rounds(rounds, options) < options["max_rounds"]:
        return "the fetched target review cap has not been reached"
    if (not source or source.get("red_ci") or source.get("dirty") is not False
            or not source.get("base") or not source.get("head") or not source.get("implementer")
            or core._runs.key(source.get("run_id")) in authors
            or set(source.get("finding_classes") or {}).intersection(core._sibling_module("orch_review_cap").FINAL_BLOCKING)
            or source.get("delta_from") or core._has_range_diff(source)
            or not core._review_ranges._identified_review_run(core, source)
            or source.get("result") not in ("clean", "findings")
            or core._review_outcome(source, options["max_rounds"], options) not in ("clean", "nonblocking")
            or decision and (decision["decision"] != "final-review" or source.get("cap_decision") != "land")
            or not decision and options["on_cap"] != "final-review"):
        return "the capped review is not a clean final review or a non-blocking last round"
    if not decision and not moved_target_lands(core, policy, assets):
        return ("a repair after a non-blocking last round needs Merge-queue: on or a Merged-result check "
                "in the repo policy")
    patch = core._review_patch_id(root, source["base"], source["head"])
    if not patch or source.get("patch_id") != patch[0].decode("ascii") + ":" + patch[1].hex():
        return "the reviewed range no longer has its recorded patch"
    if tip == source["base"]:
        return "the target has not moved since the reviewed base"
    redo = (f"To repair, merge {tip} directly into {source['head']}, commit fixes after the merge, "
            f"then rerun with --base {tip}")
    if tip != a.base:
        return f"--base is not the fetched default tip. {redo}"
    if not (change := delta(core, root, source, tip, a.head)):
        return f"the head is not one merge of the fetched tip followed by fixes. {redo}"
    if not change[1]:
        return "the merge needs no repair"
    evidence = a.evidence
    if (len(evidence) != 2 or not re.fullmatch(r"(queue|merge-group|conflict):\S+", evidence[0])
            or not all(s.strip() and s.isprintable() for s in evidence)):
        raise ValueError('rerun review-round --cap --merge-repair with --evidence TRIGGER:RUN '
                         '(queue, merge-group or conflict) --evidence "reason for the changed files"')
    if evidence[0].startswith("conflict:") and change[2] != 1:
        raise ValueError("Git found no conflict. Rerun review-round --cap --merge-repair with "
                         "--evidence queue:RUN or --evidence merge-group:RUN and --evidence REASON")
    return dict(source=source["run_id"], base=source["base"], head=source["head"],
                tree=change[0], files=change[1], failure=evidence[0], reason=evidence[1])


def original(core, rounds, decision):
    repair = decision["repair"]
    for row in rounds:
        if (core._runs.same(row.get("run_id"), repair["source"])
                and (row.get("base"), row.get("head")) == (repair["base"], repair["head"])):
            return row
    raise ValueError("restore the original review from the ledger backup and run orch.py ledger-check")


def brief(core, decision):
    repair = decision["repair"]
    print(f"merge-repair: {repair['failure']} ({repair['reason']})")
    print("repair files: " + ", ".join(repair["files"]))
    merge = core.shlex.join(("git", "--no-replace-objects", "merge-tree", "--write-tree", "--name-only",
                             repair["head"], decision["base"]))
    diff = (f'git --no-replace-objects diff --ignore-submodules=none "$({merge} | head -n 1)" '
            f'{core.shlex.quote(decision["head"])} --')
    print("Fetch the PR head and target history. Verify the failure was integration-only from the cited run.")
    print(f"Review only the mechanical repair with {diff}. Block changes unrelated to the cited failure.")


def pending(core, a, root, repo, ref, source, decision):
    cap = core._sibling_module("orch_review_cap")
    if pick := decision.get("selection"):
        command = core._orch_command(a, "review-round", "--repo-dir", root, "--repo-name", repo, "--ref", ref,
                                     "--base", decision["base"], "--head", decision["head"], "--selection", pick,
                                     "--implementer", decision["implementer"], "--from-report", pick + ".md",
                                     "--evidence", pick, preserve=("assets", "ledger", "catalog"))
        return "record that review with " + command
    return cap.updated_range_action(core, a, root, repo, ref, source, decision["base"], decision["head"], repair=True)


def dispatch_repair(core, a, path, assets, root, repo, ref, role, rounds, decision, run, now, bind):
    cap = core._sibling_module("orch_review_cap")
    policy = target_policy(core, root, decision["base"])
    options = core._review_options(assets, policy)
    if (role != "reviewer" or not core._opt_bool(a, "final_review")
            or (a.base, a.head) != cap._reviewed_range(decision)):
        return cap.cap_action(core, a, ref, repo, options, root)
    source = original(core, rounds, decision)
    if decision.get("worker_run") and not core._runs.same(decision.get("selection"), core._opt_str(a, "selection")):
        return pending(core, a, root, repo, ref, source, decision)
    if core._opt_str(a, "available"):
        authors, _ = core._sibling_module("orch_cap_update").authors(
            core, root, path, repo, ref, core._repo_aliases(assets), source, a.base, a.head, a=a)
        a.review_cycle = decision["cycle"]
        return cap._filter_authors(core, a, assets, root, repo, ref, authors, policy=policy)
    if not core._opt_str(a, "selection"):
        return cap.cap_action(core, a, ref, repo, options, root)
    if bind:
        if not run or any(core._runs.same(row.get("run_id"), run) for row in rounds):
            return "rerun dispatch-check --final-review with a fresh --worker-run"
        bind(core._runs.claim(decision, a.selection, run, a.base, a.head, now.isoformat(timespec="seconds")))
    return None
