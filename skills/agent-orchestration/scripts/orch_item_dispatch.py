"""Dispatch receipts and successor selection for plan items."""

import hashlib
import json
import os
import re
import shlex
from pathlib import Path


def _dispatch_receipts(core, path):
    try:
        receipts = core._read_json(path + ".dispatch.json")
    except FileNotFoundError:
        return {}
    if not isinstance(receipts, dict) or any(
        not re.fullmatch(r"(launch|complete|milestone)-[0-9a-f]{32}", key) or not isinstance(record, dict)
        or any(not isinstance(record.get(field), str) for field in ("item", "step", "state"))
        or any(not isinstance(record[field], str) for field in ("thread", "harness", "run", "repo") if field in record)
        or (key.startswith("milestone-") and
            (not core._BOOL(record.get("report")) or not isinstance(record.get("event"), dict)
             or not isinstance(record.get("before"), dict) or not isinstance(record.get("changes"), dict)))
        or ("applied" in record and not core._BOOL(record["applied"]))
        or ("retired" in record and record["retired"] not in ("item closed", "no child found"))
        or (key.startswith("complete-") and
            (not isinstance(record.get("target"), str) or not isinstance(record.get("thread"), str)))
        for key, record in receipts.items()
    ):
        raise ValueError("restore the plan's dispatch receipts before retrying")
    return receipts


def _write_dispatch_receipts(core, path, receipts):
    core._atomic_text(path + ".dispatch.json", json.dumps(receipts, indent=2) + "\n")


def _transition_key(kind, *identity):
    digest = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
    return f"{kind}-{digest[:32]}"


def _unsettled_dispatch(record):
    return "thread" not in record and "retired" not in record


def _pending_dispatch(core, receipts, plan, options, item=None):
    closed = {row["id"] for row in core._item_rows(plan)
              if core._state_kind(row["state"], options) == "done" or core.plan_hold(plan, ref=row["id"])}
    return [(key, record) for key, record in receipts.items()
            if _unsettled_dispatch(record) and record["item"] not in closed
            and (item is None or record["item"] == item)]


def _retire_item_dispatches(core, path, items):
    receipts = _dispatch_receipts(core, path)
    retired = [r for r in receipts.values() if r["item"] in items and _unsettled_dispatch(r)]
    if retired:
        for record in retired:
            record["retired"] = "item closed"
        _write_dispatch_receipts(core, path, receipts)
    return len(retired)


def _reconcile_dispatch(key, workspace=""):
    print(f"request: {key}")
    if workspace:
        print(workspace)
    return "reconcile the printed dispatch request with the harness before sending again"


def _workspace_ref(value):
    return (isinstance(value, str) and bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_./-]*", value))
            and all(part and not part.startswith(".") and not part.endswith(".lock")
                    for part in value.split("/")) and ".." not in value and not value.endswith("."))


def _workspace_root(value):
    return value is None or (isinstance(value, str) and value.isprintable()
                             and (os.path.isabs(value) or value.startswith("~/")))


def _workspace_pr_commands(core, value):
    return isinstance(value, dict) and all(
        isinstance(host, str) and re.fullmatch(r"[a-z0-9][a-z0-9.-]*(?::[0-9]+)?", host)
        and core._ARGV(argv) and all(arg.isprintable() for arg in argv)
        for host, argv in value.items()
    )


def _dispatch_repo(core, row, plan, options):
    ref = row["ref"]
    canonical = re.finditer(rf"(?<![\w./-]){core._LANDING_ITEM.pattern}", ref, re.IGNORECASE)
    repos = {core._policy_forge_repo(match["repo"]) for match in canonical
             if any(char in match["repo"].split("/", 1)[0] for char in ".:")}
    repos.update(f"github.com/{repo}" for match in core._forge_matches(ref)
                 if (repo := core._forge_repo(match["url"] or match["repo"])))
    plan_repo = core._plan_repo(plan, options)
    target = f"github.com/{plan_repo}" if plan_repo else None
    if len(repos) > 1:
        if target not in repos:
            raise ValueError("use one target repository per item or set Repo: to its target")
        return target
    return next(iter(repos), target)


def _dispatch_workspace(core, repo, item, assets, ap):
    if repo is None:
        return "note: target repository unknown; add owner/repo to the ref or Repo: to the plan"
    checkout = core._default_repo_dir()
    if core._checkout_has_forge_repo(checkout, repo):
        return ""
    host, _, repo_path = repo.partition("/")
    if any(part in (".", "..") for part in repo_path.split("/")):
        raise ValueError("use a canonical target repository path")
    name = repo_path.rsplit("/", 1)[-1]
    status, common = core._git(checkout, "rev-parse", "--path-format=absolute", "--git-common-dir")
    parent = (Path(common.strip()).parent if status == 0 else Path(checkout)).parent
    source = parent / name
    root = core._preference(assets, "workspace.root")
    commands = core._preference(assets, "workspace.pr_commands", {})
    errors = [error for error in core._process_preference_errors(assets) if error.startswith("assets preferences.workspace.")]
    if errors:
        raise ValueError(f"{ap}: " + "; ".join(errors))
    path = (Path(root).expanduser() if root else parent / f"{name}-wt") / item
    url = f"https://{repo}.git"
    git = ["git", "-C", str(source)]
    remote = next(core._checkout_forge_remotes(source, repo), None)
    if remote is None and os.path.lexists(source):
        raise ValueError(f"{source} belongs to another checkout; place the {repo} checkout at that path or move the conflicting directory")
    base = core._preference(assets, "workspace.base", "HEAD")
    branch = core._preference(assets, "workspace.branch_prefix", "work/") + item
    fetch = shlex.join([*git, "fetch", "--", remote or "origin", base])
    add = [*git, "worktree", "add"]
    existing_branch = shlex.join([*git, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"])
    attach = shlex.join([*add, str(path), branch])
    create_branch = shlex.join([*add, "-b", branch, str(path), "FETCH_HEAD"])
    init = ""
    if remote is None:
        clone = shlex.join(["git", "clone", "--", url, str(source)])
        configured = shlex.join([*git, "config", "--get", "remote.origin.url"])
        source_path = shlex.quote(str(source))
        init = (f'{{ if [ -e {source_path} ] || [ -L {source_path} ]; then '
                f'[ "$({configured})" = {shlex.quote(url)} ]; else {clone}; fi; }} && ')
    worktree = ["git", "-C", str(path)]
    common_dir = ["rev-parse", "--path-format=absolute", "--git-common-dir"]
    actual = shlex.join([*worktree, *common_dir])
    expected = shlex.join([*git, *common_dir])
    actual_branch = shlex.join([*worktree, "symbolic-ref", "--quiet", "--short", "HEAD"])
    status = shlex.join([*worktree, "status", "--short"])
    reuse = (f'actual=$({actual}) && expected=$({expected}) && [ "$actual" = "$expected" ] '
             f'&& [ "$({actual_branch})" = {shlex.quote(branch)} ] && {status}')
    quoted_path = shlex.quote(str(path))
    create = (f"if [ -e {quoted_path} ] || [ -L {quoted_path} ]; then {reuse}; "
              f"else {init}if {existing_branch}; then {attach}; "
              f"else {fetch} && {create_branch}; fi; fi")
    if host in commands:
        publish = shlex.join([*commands[host], repo])
    elif host == "github.com":
        publish = shlex.join(["gh", "pr", "create", "-R", repo_path])
    else:
        raise ValueError(f"configure preferences.workspace.pr_commands for {host} before preparing dispatch")
    return (f"WORKSPACE: {repo}\n"
            f"Path: {path}\n"
            f"Create: {create}\n"
            f"PR fallback (run from the worktree): {publish}")


def _item_dispatch(core, a, plan, row, changes, options, now, gate, assets, ap, *, bind_selection=None):
    try:
        return _item_dispatch_decision(core, a, plan, row, changes, options, now, gate, assets, ap, bind_selection)
    except ValueError:
        gate.hold("dispatch-guard")
        raise


def _item_dispatch_decision(core, a, plan, row, changes, options, now, gate, assets, ap, bind_selection):
    path, item = plan["path"], row["id"]
    key = _dispatch_key(plan, row, a.dispatch)
    receipts = _dispatch_receipts(core, path)
    record = receipts.get(key)
    gate.inputs = {"step": a.dispatch, "worker": a.thread, "run": a.worker_run,
                   "harness": a.thread_harness, "state": row["state"], "owners": row["threads"],
                   "receipts": [entry for entry in receipts.values() if entry["item"] == item]}
    if a.abandon_dispatch:
        if not record or "thread" in record:
            raise ValueError("abandon a prepared dispatch without a recorded child")
        if "retired" not in record:
            record["retired"] = "no child found"
            _write_dispatch_receipts(core, path, receipts)
        gate.passed(manual="override")
        return "none; dispatch retired (" + record["retired"] + ")"
    if record and record.get("retired") == "no child found" and a.thread is not None:
        raise ValueError("use a non-abandoned dispatch when recording a child")
    if record is not None and "thread" in record:
        if a.thread is not None and a.thread != [record["thread"]]:
            raise ValueError("use the child ID already recorded for this dispatch")
        if a.worker_run and record.get("run") not in (None, a.worker_run):
            raise ValueError("use the run ID already recorded for this dispatch")
        if a.worker_run and record.get("harness") not in (None, a.thread_harness):
            raise ValueError("use the harness already recorded for this dispatch")
        register_run = bool(a.worker_run and "run" not in record)
        if (not register_run and
                (not a.thread or not a.thread_harness or row["thread_harnesses"].get(a.thread[0]) == a.thread_harness)):
            if bind_selection is not None:
                bind_selection()
            gate.passed()
            return "none; dispatch already recorded"
        if a.thread[0] not in row["threads"]:
            raise ValueError("the recorded dispatch is no longer assigned")
    if a.thread is None:
        return _prepare_item_dispatch(core, a, plan, row=row, options=options, gate=gate, assets=assets,
                                      ap=ap, path=path, item=item, key=key, receipts=receipts, record=record)
    if record is None:
        raise ValueError("prepare the dispatch with item --dispatch before recording a child")
    _record_item_dispatch(core, a, plan, row, changes, options, now, key, receipts, record, bind_selection)
    gate.passed()
    return "none; dispatch recorded"


def _record_item_dispatch(core, a, plan, row, changes, options, now, key, receipts, record, bind_selection):
    thread = a.thread[0]
    for milestone in receipts.values():
        event = milestone.get("event")
        if not event or milestone.get("applied") or event.get("request_id") != key:
            continue
        if (thread != event["worker"] or a.thread_harness not in (None, event["harness"])
                or a.worker_run not in (None, event["run_id"])):
            raise ValueError("match the worker, harness and run in the interrupted milestone")
        if bind_selection is not None:
            bind_selection()
        core._finish_milestone(plan, row, milestone, key, receipts, options, now)
        return
    update = _dispatch_assignment(core, row, record, thread, a.thread_harness, changes, options)
    if bind_selection is not None:
        bind_selection()
    if thread not in row["threads"] or "thread_harnesses" in update:
        core._apply_item(plan, row["id"], update, options, new=False)
        core._write_items(plan, core._item_rows(plan), now, options=options)
    _record_dispatch_worker(receipts, key, thread, a.thread_harness, a.worker_run)
    _write_dispatch_receipts(core, plan["path"], receipts)


def _prepare_item_dispatch(core, a, plan, *, row, options, gate, assets, ap, path, item, key, receipts, record):
    if hold := core.plan_hold(plan, ref=item):
        return hold
    closed = core._state_kind(row["state"], options) == "done"
    if record is not None:
        if reason := record.get("retired") or ("item closed" if closed else None):
            return f"none; dispatch retired ({reason})"
    elif pending := _pending_dispatch(core, receipts, plan, options, item):
        key, record = pending[0]
    if record is not None:
        workspace = _dispatch_workspace(core, record.get("repo"), item, assets, ap)
        gate.hold("dispatch-reconcile")
        return _reconcile_dispatch(key, workspace)
    core._project_items(core._item_rows(plan), options)
    if row["readiness"] not in ("ready", "active"):
        raise ValueError("resolve the item's recorded blockers before dispatch")
    repo = _dispatch_repo(core, row, plan, options)
    workspace = _dispatch_workspace(core, repo, item, assets, ap)
    receipts[key] = {"item": item, "step": a.dispatch, "state": row["state"]}
    if repo:
        receipts[key]["repo"] = repo
    _write_dispatch_receipts(core, path, receipts)
    gate.passed()
    print(f"request: {key}")
    if workspace:
        print(workspace)
    command = core._orch_command(a, "item", path, item, "--dispatch", a.dispatch,
                            "--thread=<child-id>", "--thread-harness=<harness>", "--worker-run=<run-id>",
                            "--expected=<P:M@E,tier>", "--observed=<file>",
                            preserve=("assets", "repo"))
    return ("dispatch with the printed request ID; fill the selection and returned values (omit unavailable run or observation), "
            "then run " + command)


def _plan_gate(core, a, gate, path, item, *, transition=None, assets=None, repo=None, now=None):
    # Item IDs are local to their plan. Qualify them without storing a path or title.
    scope = core._gate_digest([os.path.realpath(path), transition])[:12]
    return core._Gate(a, gate, f"{scope}:{core._gate_label(item)}", assets=assets, repo=repo, now=now)


def _dispatch_key(plan, row, step):
    return _transition_key("launch", plan["path"], row["id"], step)


def _dispatch_assignment(core, row, record, thread, harness, changes, options):
    update = {"threads": ", ".join(dict.fromkeys([*row["threads"], thread]))}
    core._update_thread_harnesses(row, update, [thread], harness)
    if (row["state"] == record["state"] and row["needs"] is False and "retired" not in record
            and core._state_kind(row["state"], options) != "done" and thread not in row["threads"]):
        update["state"] = changes.get("state", options["state_prefixes"]["in-progress"][0])
    return update


def _record_dispatch_worker(receipts, key, worker, harness, run):
    record = receipts.pop(key)
    record["thread"] = worker
    if run:
        record.update(harness=harness, run=run)
    receipts[key] = record


def _completion_key(item, thread, run):
    return _transition_key("complete", item, thread, run)


def _item_completion(core, a, plan, row, state, options, now, *, emit=True):
    path, item = plan["path"], row["id"]
    key = _completion_key(item, a.thread[0], a.complete_event)
    receipts = _dispatch_receipts(core, path)
    binding = core._current_dispatch_worker(row, a.thread[0], receipts)
    if binding and core._canonical_run_id(binding["run"]) != a.complete_event:
        raise ValueError("use the run ID recorded by item --dispatch")
    if key not in receipts:
        key = next((old_key for old_key, old in receipts.items() if old_key.startswith("complete-")
                    and old.get("item") == item and old.get("thread") == a.thread[0]
                    and core._legacy_run_id(old.get("step")) == a.complete_event), key)
    record = receipts.get(key)
    if record and record["target"] != state:
        raise ValueError("reuse the state already recorded for this completion")
    if not record:
        if a.thread[0] not in row["threads"]:
            raise ValueError("use a child assigned to this item")
        record = {"item": item, "thread": a.thread[0], "step": a.complete_event, "state": row["state"], "target": state}
        receipts[key] = record
        _write_dispatch_receipts(core, path, receipts)
    if not record.get("applied"):
        if row["state"] == record["state"] and row["state"] != state and core._state_kind(row["state"], options) != "done":
            core._apply_item(plan, item, {"state": state}, options, new=False)
            core._write_items(plan, core._item_rows(plan), now, options=options)
            plan = core._read_plan(path, strict=True)
            plan["items_written"] = True
        record["applied"] = True
        _write_dispatch_receipts(core, path, receipts)
    if core._state_kind(core._item_target(plan, item)["state"], options) == "done":
        if _retire_item_dispatches(core, path, {item}):
            receipts = _dispatch_receipts(core, path)
    if emit:
        print(f"event: {key}")
    return plan, receipts


def _ready_items(core, plan, options, receipts, skip=()):
    rows = core._item_rows(plan)
    core._project_items(rows, options)
    reserved = {record["item"] for _, record in _pending_dispatch(core, receipts, plan, options)}
    return [row for row in rows if row["readiness"] == "ready" and row["id"] not in reserved and row["id"] not in skip
            and not core.plan_hold(plan, ref=row["id"])]


def _successor_step(row):
    return _transition_key("successor", row["id"], sorted(row["after"]))


def _successor_request(plan, row):
    return _dispatch_key(plan, row, _successor_step(row))


def _unreserved_successors(plan, ready, receipts):
    return (row for row in ready if row["after"] and _successor_request(plan, row) not in receipts)


def _advance_items(core, plan, options, receipts, skip=(), *, a=None, completed=None, report=False, conflicts=False):
    pending = [(key, record) for key, record in _pending_dispatch(core, receipts, plan, options) if record["item"] not in skip]
    ready = _ready_items(core, plan, options, receipts, skip)
    lines = [f"reconcile: {core._shown(record['item'], 60)} --dispatch {core._shown(record['step'], 80)} request {key}"
             for key, record in pending]
    if completed is not None:
        ready = [row for row in _unreserved_successors(plan, ready, receipts) if completed.intersection(row["after"])]
        lines.extend("reserve: " + core._item_action(a, None, plan["path"], row["id"], "--dispatch", _successor_step(row))
                     for row in ready)
    else:
        lines.extend(f"ready: {core._shown(row['id'], 60)} {core._handoff_text(row['title'])}" for row in ready)
    for line in core._capped(lines):
        print(line)
    decisions = (["reconcile the listed dispatch requests"] if pending else []) + (
        ["select and prepare the next step for each listed ready item"] if ready else [])
    if completed is not None and ready:
        decisions[-1] = "select the next step and run its listed reservation"
    if report:
        decisions.append("run the listed report commands")
    if len(lines) > core.CAP and not core._FULL:
        decisions.append("rerun with --full for remaining items")
    if conflicts:
        decisions.append("reconcile the listed milestone conflicts and replay those events")
    decision = "; then ".join([*core.plan_holds(plan), *decisions]) or "none"
    core._action(core._item_owner_action(a, plan, options, decision))


def _selection_plan(core, a):
    if not (value := core._opt_str(a, "plan")):
        return None
    ap = core._opt_str(a, "assets") or core.def_assets()
    plan = core._read_plan(core._item_path(a, value, ap), strict=True)
    item = core._opt_str(a, "ref")
    if plan["closed"]:
        raise ValueError("select an item in an open plan")
    if not item or not (row := core._item_target(plan, item)) or row["id"] != item:
        raise ValueError("pass the current plan item's stable ID with --ref")
    return plan, core._dispatch_receipts(plan["path"])


def _selection_action(core, a, plan, decision):
    if plan is not None:
        ap = core._opt_str(a, "assets") or core.def_assets()
        options = core._board_options(core._assets_at(ap), core._project_options(None))
        source, receipts = plan
        rows = core._ready_items(source, options, receipts, [a.ref])
        for row in core._capped(rows):
            print(f"independent: {core._shown(row['id'], 60)} {core._handoff_text(row['title'])}")
        if rows:
            suffix = "; evaluate the listed independent items before ending the turn"
            if len("action: " + decision + suffix) <= core.PLAN_LINE_MAX:
                decision += suffix
            else:
                print("batch: evaluate the listed independent items before ending the turn")
    core._action(decision)
