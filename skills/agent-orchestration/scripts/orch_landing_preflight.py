"""Forge preflight and execution for an approved landing."""

from __future__ import annotations

import json
import os
import re
import selectors
import subprocess
import tempfile
import threading
import time
from hashlib import sha256
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from orch_core import ForgeRange, LandingDecision, LandingPreflight


DEFAULT_GITHUB_MERGE_METHOD = "squash"
DEFAULT_CI_ADVISORY_CACHE_LIMIT = 500
MERGED_RESULT_TIMEOUT = 300
_CHECK_TAIL = 8192
_RANGE_FIELDS = {"repo", "target", "base", "base_ref", "head"}


_CHECK_STATUS_ALIASES = {
    "success": "passed",
    "failure": "failed",
    "error": "failed",
    "cancelled": "failed",
    "timed_out": "failed",
    "neutral": "skipped",
}


def _forge_range(state):
    return {key: state[key] for key in _RANGE_FIELDS}


def _same_forge_range(left, right):
    return _forge_range(left) == _forge_range(right)


def _report_forge_ci(state, *, draft_skips_only=False, landing_advisory=False, emit=print):
    checks = state.get("checks")
    if not isinstance(checks, list) or (draft_skips_only and state.get("draft") is not True):
        return [], {}, None
    advisories = {}
    groups = {"passed": set(), "failed": set(), "skipped": set(), "pending": set()}
    failures = set()
    unknown_status = False
    for check in checks:
        if not isinstance(check, dict):
            continue
        name, raw_status = check.get("name"), check.get("status")
        if not isinstance(name, str) or not name.strip() or not name.isprintable():
            continue
        status = raw_status.casefold() if isinstance(raw_status, str) else None
        status = _CHECK_STATUS_ALIASES.get(status, status)
        required = check.get("required")
        if "required" in check and not isinstance(required, bool):
            advisories[f"CI check {name!r} has invalid required value {required!r}"] = (
                f"set required to a JSON boolean for CI check {name!r} in the forge response (got {required!r})")
        if status not in groups:
            unknown_status = True
            advisories[f"CI check {name!r} has unknown status {raw_status!r}"] = (
                f"map CI check {name!r} to passed, failed, skipped, or pending in the forge response (got {raw_status!r})")
            continue
        groups[status].add(name)
        if status == "failed" and required is not False:
            failures.add(name if required is True else f"{name} (required status unknown)")
    green = groups["passed"] and not (unknown_status or groups["pending"])
    red_ci = True if failures else False if green else None
    if draft_skips_only:
        groups = {"skipped": groups["skipped"]}
    elif not landing_advisory:
        del groups["pending"]
    if any(groups.values()) or not draft_skips_only:
        summary = "; ".join(f"{status}: {', '.join(sorted(names)) or 'none'}" for status, names in groups.items())
        emit(f"CI at {state['head']}: {summary}")
    if landing_advisory and (failed := groups.get("failed")):
        print(f"advisory: CI failed for {', '.join(sorted(failed))} at {state['head']}")
    return sorted(failures), advisories, red_ci


def _new_forge_ci_advisories(core, ledger_path, state, advisories):
    """Remember advisory fingerprints outside the landing gate and receipt."""
    path = os.path.realpath(ledger_path) + ".ci-advisories.json"
    try:
        limit = int(os.environ.get("AGENT_ORCHESTRATION_CI_ADVISORY_CACHE_LIMIT", DEFAULT_CI_ADVISORY_CACHE_LIMIT))
    except ValueError:
        limit = DEFAULT_CI_ADVISORY_CACHE_LIMIT
    if limit < 1:
        limit = DEFAULT_CI_ADVISORY_CACHE_LIMIT
    fingerprints = {
        sha256(json.dumps([state["target"], state["head"], message]).encode()).hexdigest(): message
        for message in advisories
    }
    try:
        with core._file_lock(path + ".lock"):
            try:
                cached = core._read_json(path)
            except (OSError, ValueError, RecursionError):
                cached = []
            seen = dict.fromkeys(entry for entry in cached if isinstance(entry, str)) if isinstance(cached, list) else {}
            new = [digest for digest in fingerprints if digest not in seen]
            updated = [*seen, *new][-limit:]
            if updated != cached:
                core._atomic_text(path, json.dumps(updated) + "\n", mode=0o600)
            return [message for digest, message in fingerprints.items() if digest not in seen or core._FULL]
    except OSError:
        return list(advisories)


def _report_landing_forge_ci(core, state, ledger_path):
    _, advisories, _ = _report_forge_ci(state, draft_skips_only=True)
    if advisories:
        for message in _new_forge_ci_advisories(core, ledger_path, state, advisories):
            print(f"advisory: CI at {state['head']}: {message}; {advisories[message]}")


def _report_github_landing_ci(core, replay, prepared):
    item, state = prepared.item, prepared.state
    head = state["head"]
    cached = getattr(replay, "_github_check_rollup", None)
    if cached is not None:
        prior_item, prior_head, checks = cached
        if (prior_item, prior_head) == (item, head) and checks is not None:
            state["checks"] = checks
        return

    checks, unavailable = core._sibling_module("orch_landing").github_check_evidence(item, head)
    replay._github_check_rollup = (item, head, None if unavailable else checks)
    if unavailable:
        print(f"advisory: GitHub CI for {item.ref} at {head} unavailable ({unavailable}); "
              "check the PR's Checks tab for that head")
    else:
        state["checks"] = checks
        _report_forge_ci(state, landing_advisory=True)


def _review_forge_ci(core, path, ref, head, *, emit):
    if path is None:
        return [], [], None
    try:
        try:
            state = core._read_json(os.path.expanduser(path))
        except OSError:
            raise ValueError(f"unreadable file {path!r}") from None
        except (ValueError, RecursionError):
            raise ValueError(f"invalid JSON in {path!r}") from None
        if not isinstance(state, dict):
            raise ValueError(f"expected a JSON object in {path!r}")
        if head is None:
            raise ValueError(f"no reviewed head for {path!r}")
        if state.get("head") != head:
            raise ValueError(f"head {state.get('head')!r} does not match reviewed head {head}")
        if state.get("target") != ref:
            raise ValueError(f"target {state.get('target')!r} does not match reviewed ref {ref!r}")
        checks = state.get("checks")
        if not isinstance(checks, list):
            raise ValueError(f"checks value {checks!r} is not a list")
    except ValueError as exc:
        emit(f"advisory: --forge-state ignored ({exc})")
        exact_head = head or "the commit passed with --head"
        return [], [f"pass --forge-state {core.shlex.quote(path)} with a readable JSON object for "
                    f"{ref!r} at {exact_head} and a checks array"], None
    failures, advisories, red_ci = _report_forge_ci(state, emit=emit)
    for message in advisories:
        emit(f"advisory: {message}")
    return failures, list(advisories.values()), red_ci


def _landing_checkout(core, root, repo):
    if not core._checkout_has_forge_repo(root, repo):
        raise ValueError("choose a checkout remote whose effective fetch URL matches the canonical forge repository")


def _landing_merge_base(core, root, tip, head):
    rc, out = core._git(root, "--no-replace-objects", "merge-base", "--all", tip, head)
    base = out.strip()
    return base if rc == 0 and core.COMMIT_SHA.fullmatch(base) else None


def _local_default_branch_hint(core, root, remote="origin"):
    if core._git(root, "remote", "get-url", "--", remote)[0] == 0:
        remote = core.shlex.quote(remote)
        return f"run git fetch {remote} and git remote set-head {remote} --auto, or pass --base"
    return None


def _local_landing_range(core, a, root, *, optional=False):
    """Infer only from a fetched remote default; the adapter owns live and non-default targets."""
    item = core.ForgeItem.parse(a.ref)
    remotes = tuple(core._checkout_forge_remotes(root, item.repo)) if item else ("origin",)
    tips = {}
    for remote in remotes:
        prefix = f"refs/remotes/{remote}/"
        rc, ref = core._git(root, "symbolic-ref", "--quiet", prefix + "HEAD")
        if rc or not ref.strip().startswith(prefix):
            continue
        rc, tip = core._git(root, "--no-replace-objects", "rev-parse", "--verify", ref.strip() + "^{commit}")
        if rc == 0 and core.COMMIT_SHA.fullmatch(tip.strip()):
            tips.setdefault(tip.strip(), remote)
    if len(tips) != 1:
        if not tips and optional:
            return None, None
        if not tips and remotes and item:
            hint = _local_default_branch_hint(core, root, remotes[0])
            if hint:
                raise ValueError(hint.removesuffix(", or pass --base"))
        if item or tips:
            raise ValueError("use a matching remote with a unique fetched default branch or supply --forge-state")
        return None, None
    tip, remote = next(iter(tips.items()))
    if optional:
        base = core._opt_str(a, "base")
        # _landing_review rejects HEAD and unresolved bases with their own recovery instructions.
        if base not in (tip, "HEAD") and (commit := core._review_commit(root, base)):
            rc, _ = core._git(root, "--no-replace-objects", "merge-base", "--is-ancestor", commit, tip)
            if rc:
                fetch = core.shlex.join(("git", "-C", root, "fetch", remote))
                mode = ("--plan",) if core._opt_bool(a, "plan") else ()
                retry = core._land_check_command(a, *mode, omit=("base",))
                raise ValueError(f"cannot verify --base as an ancestor of the fetched tip; run {fetch}, then run {retry}")
        return tip, remote
    head = core._review_commit(root, core._opt_str(a, "head") or "HEAD")
    base = _landing_merge_base(core, root, tip, head) if head else None
    if not base:
        raise ValueError("pass --base and a checkout containing the head and a unique merge base")
    a.base, a.head = base, head
    return tip, remote


def _landing_forge_call(core, a, operation, current=None, *, attestation=None, recover_queue=False):
    request = {"operation": operation, "target": a.target}
    if attestation is not None:
        request["attestation"] = attestation
    if current is not None:
        request.update(repo=current["repo"], expected_base=current["base"], expected_base_ref=current["base_ref"],
                       expected_head=current["head"])
    if a.forge_state:
        try:
            current = core._read_json(os.path.expanduser(a.forge_state))
        except (OSError, ValueError):
            raise ValueError("supply a readable --forge-state JSON file") from None
    elif a.adapter == "github":
        module = core._sibling_module("orch_landing")
        if _one_call(a):
            request["one_call"] = True
            if operation == "read" and (vars(a).get("_observed_landing") or (None,))[0] == "merged":
                request["merged"] = True
        if operation == "status":
            request["admitted"] = current["decision"] == "queued"
            request["enqueued_at"] = current.get("enqueued_at")
        current = module.github_landing(request, a.merge_method or DEFAULT_GITHUB_MERGE_METHOD)
    else:
        try:
            result = subprocess.run(
                [os.path.abspath(os.path.expanduser(a.adapter))], input=json.dumps(request),
                capture_output=True, encoding="utf-8", check=True,
            )
            current = json.loads(result.stdout) if operation in ("read", "status") else None
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            if operation in ("queue", "merge"):
                module = core._sibling_module("orch_landing")
                error = module.LandingRetry
                if recover_queue and not module.adapter_queue_rejected(exc):
                    error = module.QueueOutcomeUnknown
                detail = module._command_error(exc, "adapter", redact=core._ledger.redact_secret_values)
                raise error(f"forge adapter {operation} failed: {detail}") from None
            raise ValueError(f"check the forge adapter's {operation} operation before retrying") from None
    if operation != "read":
        return current
    if attestation is not None:
        if not isinstance(current, dict) or current.pop("attestation", None) != attestation:
            raise ValueError("verify the live review attestation for this forge item with the trusted executable adapter")
    if (not isinstance(current, dict) or set(current) - {"draft", "checks", "merge_queue", "linked_issues"} != _RANGE_FIELDS
            or not all(isinstance(current[key], str) and current[key] for key in _RANGE_FIELDS)
            or not isinstance(current.get("merge_queue", False), bool)
            or current["target"] != a.target
            or not all(re.fullmatch(r"[^\s]+", current[key]) for key in ("repo", "base_ref"))
            or not all(core.COMMIT_SHA.fullmatch(current[key]) for key in ("base", "head"))):
        raise ValueError("make the forge adapter return a canonical repo, matching target, base ref, and full base and head SHAs")
    issues = current.get("linked_issues", [])
    if not isinstance(issues, list) or any(not isinstance(ref, str) or not core.ForgeItem.parse(ref) for ref in issues):
        path = a.forge_state or a.adapter
        if _one_call(a) and path:
            a._landing_recovery = '"${EDITOR:-vi}" ' + core.shlex.quote(path)
        raise ValueError("make the forge adapter return linked_issues as canonical HOST/REPO-PATH#ITEM strings")
    return current


def _validate_adapter(a, repo_dir):
    if a.adapter and a.adapter != "github":
        adapter = os.path.realpath(os.path.expanduser(a.adapter))
        root = os.path.realpath(repo_dir)
        if os.path.commonpath((root, adapter)) == root:
            raise ValueError("run a trusted executable adapter outside the candidate checkout")
        a.adapter = adapter


def _one_call(a):
    options = vars(a)
    return options.get("operation") == "merge" and not (options.get("receipt") or options.get("write_receipt"))


def _read_landing_range(core, a, repo_dir, one_call):
    if one_call:
        once = core._sibling_module("orch_landing_once")
        target = core.ForgeItem.parse(a.target)
        if target is None:
            raise ValueError("pass a canonical --target HOST/REPO-PATH#ITEM")
        _landing_checkout(core, repo_dir, target.repo)
        if a.adapter == "github":
            live_head, live_branch, a._linked_issues = once._github_landing_state(core, a)
    try:
        current: ForgeRange = _landing_forge_call(core, a, "read")
    except ValueError as exc:
        retry = _landing_retry(core, a, exc)
        if one_call and a.adapter == "github":
            a._landing_recovery = retry
            once._github_landing_state(core, a)
        elif retry:
            raise ValueError(f"{exc}; retry with {retry}") from None
        raise
    item = core.ForgeItem.parse(current["target"])
    if not item or item.repo != current["repo"]:
        raise ValueError("use a canonical target HOST/REPO-PATH#ITEM in the forge repository")
    _landing_checkout(core, repo_dir, item.repo)
    if one_call:
        if a.adapter == "github":
            if (live_head, live_branch) != (current["head"], current["base_ref"]):
                raise ValueError("PR head or target changed while reading the live range")
        else:
            once._adapter_admission(core, a, current)
            a._linked_issues = tuple(current.get("linked_issues", ()))
        key = core._sibling_module("orch_forge").landing_ref_key(core, item.ref, issues=a._linked_issues)
        if key(a.ref) != key(item.ref):
            raise ValueError("use the PR ref or a forge-confirmed linked issue with --ref")
    elif a.ref != item.ref:
        raise ValueError("use the same canonical forge item for --ref and --target")
    return item, current


def _prepare_landing(core, a, repo_dir):
    one_call = _one_call(a)
    if one_call and not (a.adapter and a.target):
        once = core._sibling_module("orch_landing_once")
        if not a.target:
            once.missing_target(core, a, repo_dir)
        else:
            a._landing_recovery = once.receipt_preflight(core, a)
        raise ValueError("one-call landing needs a live adapter and a canonical --target")
    if not one_call and (not (a.adapter or a.forge_state) or not a.target or not (a.write_receipt or a.receipt)
                         or bool(a.receipt) != bool(a.operation)):
        raise ValueError("pass --target and --adapter or --forge-state with --write-receipt, or use --adapter with --receipt and --operation")
    if a.forge_state and a.receipt:
        raise ValueError("use a live --adapter for --receipt and --operation")
    _validate_adapter(a, repo_dir)
    if a.merge_method and a.adapter != "github":
        raise ValueError("use --merge-method with the github adapter")
    if core._opt_str(a, "now") is not None:
        raise ValueError("use the adapter's live range and current time for landing")
    saved = None
    if a.receipt:
        try:
            saved = core._read_json(os.path.expanduser(a.receipt))
        except (OSError, ValueError):
            raise ValueError("restore a readable landing receipt or rerun land-check --write-receipt") from None
        if (not isinstance(saved, dict) or type(saved.get("version")) is not int
                or saved["version"] != 1 or saved.get("decision") not in ("land", "queued")):
            raise ValueError("supply an approved receipt from land-check --write-receipt")
    item, current = _read_landing_range(core, a, repo_dir, one_call)
    coordinates = dict(repo=item.repo, target=item.ref, base_tip=current["base"],
                       base_ref=current["base_ref"], head=current["head"], ref=item.ref, risk=a.risk)
    if saved is not None and any(saved.get(key) != value for key, value in coordinates.items()
                                 if key != "base_tip" or saved.get("queue") is not True):
        raise ValueError("receipt does not match the forge range or item; rerun land-check --write-receipt")
    base = _landing_merge_base(core, repo_dir, current["base"], current["head"])
    if not base:
        if one_call:
            remote = next(core._checkout_forge_remotes(repo_dir, item.repo), "origin")
            refs = ((current["base"], f"refs/pull/{item.item_id}/head")
                    if a.adapter == "github" and vars(a).get("_observed_landing") else ())
            a._landing_recovery = core.shlex.join(("git", "-C", repo_dir, "fetch", remote, *refs))
        raise ValueError("fetch both forge commits and ensure they have a unique merge base")
    if any(value is not None and value.lower() != live for value, live in
           ((core._opt_str(a, "base"), base), (core._opt_str(a, "head"), current["head"]))):
        command = core._land_check_command(a, "--base", base, "--head", current["head"], omit=("base", "head"))
        raise ValueError(f"live review range is {base}..{current['head']}; rerun with {command}")
    removal = vars(a).get("retry_removed")
    a._landing_retry_command = core._land_check_command(a, *(("--retry-removed", removal) if removal else ()))
    a.base, a.head = base, current["head"]
    return core.LandingPreflight(item, current, coordinates, saved)


def _landing_retry(core, a, exc):
    module = core._sibling_module("orch_landing")
    if isinstance(exc, module.LandingRetry):
        return vars(a).get("_landing_retry_command") or core._land_check_command(a)
    return None


def _finish_landing(core, a, prepared: LandingPreflight, repo, inputs, evidence, action, adapter_attestation, gate):
    _, current, coordinates, saved = prepared
    use_queue = inputs.get("enqueue") is True
    if _one_call(a):
        return core._sibling_module("orch_landing_once")._execute_one_call(
            core, a, current, use_queue, adapter_attestation, gate,
        )
    decision: LandingDecision = dict(version=1, decision="land", **coordinates, base=a.base, ledger_repo=repo,
                                     policy=core._landing_fingerprint(inputs), evidence=core._landing_fingerprint(evidence))
    if use_queue:
        decision["queue"] = True
    suffix = action.removeprefix("land now")
    try:
        if saved is None:
            core._atomic_text(os.path.expanduser(a.write_receipt), json.dumps(decision, sort_keys=True) + "\n", mode=0o600)
            if a.forge_state:
                next_step = "pass the receipt to the repository's landing process"
                if use_queue:
                    manual_queue(core, a.ref, current["head"], {"Land": inputs["land"]})
                    next_step += " for queue admission and status"
            else:
                operation = "merge" if use_queue or a.adapter == "github" else "queue or merge"
                next_step = f"pass the receipt to land-check --receipt FILE --operation {operation}"
            final_action = next_step + suffix
        else:
            if use_queue and saved.get("queue") is True:
                saved = dict(saved, base_tip=current["base"])
            if saved["decision"] == "queued":
                if not use_queue or a.operation != "merge" or a.adapter == "github":
                    raise ValueError("already queued; run " + _status_command(core, a))
                decision["decision"] = "queued"
            if saved != decision:
                raise ValueError("receipt does not match current policy or evidence; rerun land-check --write-receipt")
            status = adapter_attestation and adapter_attestation.get("signal", "").startswith("status:review/cross-family/")
            live = _landing_forge_call(core, a, "read", attestation=None if status else adapter_attestation)
            if not _same_forge_range(live, current) or live.get("merge_queue") != current.get("merge_queue"):
                raise ValueError("forge range changed before execution; rerun land-check --write-receipt")
            if saved["decision"] == "queued":
                gate.passed()
                core._action("receipt confirms queued; check current status with " + _status_command(core, a) + suffix)
                return 0
            operation = "queue" if use_queue else a.operation
            if use_queue:
                queue_receipt = core._sibling_module("orch_landing_queue_receipt")
                print("status: " + _status_command(core, a))
                if a.adapter == "github":
                    core._sibling_module("orch_landing").check_adapter_pending(live)
                    result = _landing_forge_call(core, a, operation, current, attestation=adapter_attestation)
                    queue_receipt.save_queued_receipt(core, a, decision, result)
                    final_action = "queued; run the status command above" + suffix
                else:
                    final_action = queue_receipt.queue_with_executable(
                        core, a, current, live, saved, decision, adapter_attestation,
                    ) + suffix
            else:
                _landing_forge_call(core, a, operation, current, attestation=adapter_attestation)
                final_action = ("queued" if operation == "queue" else "merged") + suffix
    except OSError:
        gate.inputs = None
        return gate.hold("receipt-unwritable", "hold landing; make the landing receipt path writable")
    except ValueError as exc:
        gate.inputs = None
        retry = _landing_retry(core, a, exc)
        pending = isinstance(exc, core._sibling_module("orch_landing").PendingRequiredChecks)
        return gate.hold("checks-pending" if pending else "receipt-or-forge",
                         f"hold landing; {exc}" + (f"; retry with {retry}" if retry else ""))
    gate.passed()
    core._action(final_action)
    return 0


def _pump_check(stream, ready, tail, stop):
    """Keep the last bytes of the check's output; stop soon after the check exits, not at EOF.

    The reader owns the read end and closes it when it returns, so no other descriptor can take
    its number while it still reads.
    """
    try:
        fd = stream.fileno()
        os.set_blocking(fd, False)
        ready.register(fd, selectors.EVENT_READ)
        drained = 0
        while True:
            if stop.is_set():
                # A writer that outlives the check gets at most 16 reads, then EPIPE once the
                # pipe is closed.
                drained += 1
                if drained > 16:
                    return
            if not ready.select(0 if stop.is_set() else 0.05):
                if stop.is_set():
                    return
                continue
            try:
                chunk = os.read(fd, 65536)
            except BlockingIOError:
                continue
            if not chunk:
                return
            tail.extend(chunk)
            del tail[:-_CHECK_TAIL]
    finally:
        ready.close()
        stream.close()


def _check_processes():
    """Read PID, parent, state, start time and name from Linux or macOS ps."""
    try:
        result = subprocess.run(["ps", "-A", "-o", "pid=", "-o", "ppid=", "-o", "stat=", "-o", "lstart=", "-o", "ucomm="],
                                env={"PATH": os.defpath, "LC_ALL": "C"}, capture_output=True,
                                text=True, errors="replace", timeout=0.5, check=True)
    except (OSError, subprocess.SubprocessError):
        return {}
    processes = {}
    for line in result.stdout.splitlines():
        fields = line.split(None, 8)
        if len(fields) != 9:
            continue
        pid, parent, state, *start, name = fields
        try:
            processes[int(pid)] = (int(parent), state, tuple(start), name)
        except ValueError:
            continue
    return processes


def _observe_check_descendants(process, stop, leftovers):
    """Keep observed identities across reparenting and check them again at exit."""
    observed = {}
    while not stop.is_set():
        processes = _check_processes()
        children = {}
        for pid, (parent, _, _, _) in processes.items():
            children.setdefault(parent, []).append(pid)

        # Compare start times so PID reuse is less likely to produce a false match.
        roots = [pid for pid, start in observed.items() if pid in processes and processes[pid][2] == start]
        leader = processes.get(process.pid)
        if process.returncode is None and leader and leader[0] == os.getpid():
            roots.append(process.pid)
        visited = {process.pid}
        while roots:
            pid = roots.pop()
            for child in children.get(pid, ()):
                if child not in visited:
                    visited.add(child)
                    observed[child] = processes[child][2]
                    roots.append(child)
        stop.wait(0.5)

    if observed:
        for pid, (_, state, start, name) in sorted(_check_processes().items()):
            if observed.get(pid) == start and not state.startswith("Z"):
                leftovers.append((pid, name))


def _run_check(command, checkout, check_env):
    """Run the check like subprocess.run(timeout=...), but wait for exit instead of end of output.

    The deadline, kill and Ctrl-C handling follow subprocess.run: Popen.wait(timeout) plus
    `except: kill; raise` inside `with Popen`, and a check that ends after the deadline is a timeout.
    A reader thread only drains the pipe, so a background process that keeps the output open
    cannot delay the result. The check stays in the operator's process group, so group signals
    reach it as before.
    """
    tail = bytearray()
    deadline = time.monotonic() + MERGED_RESULT_TIMEOUT
    # Created before the check starts: if it fails, the check fails at once instead of timing out.
    ready = selectors.DefaultSelector()
    try:
        process = subprocess.Popen(command, cwd=checkout, env=check_env, stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    except BaseException as exc:
        ready.close()
        if isinstance(exc, FileNotFoundError):
            return "command not found", tail, []
        raise
    stop = threading.Event()
    reader = None
    observer = None
    leftovers = []
    timed_out = False

    def read_output():
        nonlocal observer
        if os.name == "posix" and not stop.is_set():
            try:
                observer = threading.Thread(target=_observe_check_descendants,
                                            args=(process, stop, leftovers), daemon=True)
                observer.start()
            except (OSError, RuntimeError):
                observer = None
        _pump_check(stream, ready, tail, stop)

    with process:
        stream, process.stdout = process.stdout, None
        try:
            reader = threading.Thread(target=read_output, daemon=True)
            reader.start()
            try:
                process.wait(timeout=MERGED_RESULT_TIMEOUT)
            except subprocess.TimeoutExpired:
                timed_out = True
                process.kill()
                process.wait()
        except BaseException:
            process.kill()
            raise
        finally:
            stop.set()
            if reader is not None and reader.ident is not None:
                reader.join()
            else:
                ready.close()
                stream.close()
    timed_out = timed_out or time.monotonic() > deadline
    if observer is not None:
        observer.join()
    output = bytes(tail)
    code = process.returncode
    cause = f"signal {-code}" if code < 0 else f"exit {code}"
    return "timeout" if timed_out else cause, output.lstrip(bytes(range(0x80, 0xc0))), leftovers


def _merged_result_check(root, tip, head, command, extra_env=()):
    """Run the configured command against a clean materialization of the merged tree."""
    if not command:
        return False
    try:
        with tempfile.TemporaryDirectory(prefix="orch-merged-result-") as directory:
            env = {key: os.environ[key] for key in ("PATH", "LANG") if key in os.environ}
            env.update(HOME=os.path.join(directory, "home"), TMPDIR=os.path.join(directory, "tmp"),
                       GIT_INDEX_FILE=os.path.join(directory, "index"))
            os.mkdir(env["HOME"])
            os.mkdir(env["TMPDIR"])

            def git(*args):
                return subprocess.run(["git", "-C", root, "--no-replace-objects", *args], env=env,
                                      capture_output=True, text=True, check=True, timeout=60)
            try:
                tree = git("merge-tree", "--write-tree", tip, head).stdout.strip()
            except subprocess.CalledProcessError as exc:
                print("merged-result: conflict" if exc.returncode == 1 else f"merged-result: git exit {exc.returncode}")
                return False
            if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", tree):
                print("merged-result: invalid merge tree")
                return False
            checkout = os.path.join(directory, "checkout")
            os.mkdir(checkout)
            git("read-tree", tree)
            git("checkout-index", "--all", "--prefix=" + checkout + "/")
            check_env = {key: os.environ[key] for key in extra_env if key in os.environ}
            check_env.update(env)
            check_env.pop("GIT_INDEX_FILE", None)
            cause, output, leftovers = _run_check(command, checkout, check_env)
            for pid, name in leftovers:
                safe = "".join(c if c.isprintable() else "?" for c in name)
                print(f"warning: Merged-result check left PID {pid} ({safe[:120]}) running")
            if leftovers:
                print("warning: The Merged-result check must not leave background processes behind. "
                      "Edit the check to stop and wait for every process it starts.")
    except subprocess.TimeoutExpired:
        print("merged-result: timeout")
        return False
    except subprocess.CalledProcessError as exc:
        print(f"merged-result: git exit {exc.returncode}")
        return False
    except OSError:
        print("merged-result: command not found or could not run")
        return False
    if cause == "exit 0":
        return True
    for line in output.decode("utf-8", errors="replace").splitlines()[-3:]:
        safe = "".join(c if c.isprintable() else "?" for c in line)
        print(f"merged-result: {safe[:200]}")
    print(f"merged-result: {cause}")
    return False


def queue_enabled(core, a, preflight, assets, policy):
    mode = core._preference(assets, "landing.merge_queue", "auto")
    if mode not in ("auto", "off", "required"):
        raise ValueError("set preferences.landing.merge_queue to auto, off or required in assets.yaml")
    declared = policy.get("Merge-queue")
    if declared is not None:
        enabled = declared == "on"
    else:
        enabled = mode != "off" and _detected_queue(core, a, preflight)
        if mode == "required" and not enabled:
            raise ValueError("confirm the queue with --adapter and --target or set preferences.landing.merge_queue to auto")
    if (core._opt_str(a, "operation") == "queue" and not enabled
            and (a.adapter == "github" or mode == "off")):
        raise ValueError("queue disabled or unavailable; rerun land-check with --operation merge")
    return enabled


def _detected_queue(core, a, preflight):
    if not preflight.prepared:
        return False
    if a.adapter != "github":
        return preflight.prepared.state.get("merge_queue", False)
    branch = preflight.prepared.state["base_ref"]
    cache = getattr(preflight.replay, "_branch_queues", {})
    key = (preflight.item.repo, branch)
    if key not in cache:
        cache[key] = core._sibling_module("orch_landing").github_queue(preflight.item, branch)
        preflight.replay._branch_queues = cache
        if cache[key] is None:
            if _one_call(a):
                query = core._sibling_module("orch_landing").GITHUB_QUEUE_QUERY
                host, owner, name = preflight.item.repo.split("/")
                a._landing_recovery = core.shlex.join(("gh", "api", "--hostname", host, "graphql",
                                                      "-f", f"query={query}", "-f", f"owner={owner}",
                                                      "-f", f"name={name}", "-f", f"branch={branch}"))
                raise ValueError("verify GitHub queue availability before landing")
            retry = core._land_check_command(preflight.replay, "--write-receipt", a.write_receipt or a.receipt,
                                             omit=("write_receipt", "receipt", "operation"))
            print(f"warning: GitHub queue detection unavailable. Retry detection with {retry}")
    return cache[key] is True


def _status_command(core, a):
    return core._land_check_command(a, "--status", omit=("operation", "base", "head", "write_receipt"))


def queue_status(core, a):
    core._begin(a)
    try:
        item = core.ForgeItem.parse(a.ref)
        if (not a.adapter or not item or a.target != item.ref or not a.receipt or a.operation
                or a.plan or a.clear_followup):
            raise ValueError("use --status --adapter ADAPTER --target ITEM --ref ITEM --risk LEVEL --receipt FILE alone")
        root = core._default_repo_dir(os.path.expanduser(a.repo or "."))
        _validate_adapter(a, root)
        _landing_checkout(core, root, item.repo)
        saved = core._read_json(os.path.expanduser(a.receipt))
        if (not isinstance(saved, dict) or saved.get("version") != 1 or saved.get("risk") != a.risk
                or saved.get("target") != item.ref or saved.get("repo") != item.repo
                or saved.get("queue") is not True or saved.get("decision") not in ("queued", "land")
                or not isinstance(saved.get("base_ref"), str)
                or not all(isinstance(saved.get(key), str) and core.COMMIT_SHA.fullmatch(saved[key])
                           for key in ("head", "base_tip"))):
            raise ValueError("pass the queue receipt for this item with --receipt FILE")
        state = dict(saved, base=saved["base_tip"])
        result = _landing_forge_call(core, a, "status", state)
        status = result.get("status") if isinstance(result, dict) else None
        checks_error = result.get("checks_error") if a.adapter == "github" else None
        if checks_error:
            print(f"note: GitHub checks unreadable: {checks_error}")
        if status == "merged" and isinstance(result.get("sha"), str) and core.COMMIT_SHA.fullmatch(result["sha"]):
            sha = result["sha"]
            command = core.shlex.join(("git", "-C", root, "fetch", "--all"))
            core._action(f"merged at {sha}; {command}")
        elif status == "not admitted":
            module = core._sibling_module("orch_landing")
            reason = module._forge_message(result.get("reason")) if isinstance(result.get("reason"), str) else ""
            if a.adapter == "github" and (pending := result.get("pending_checks")):
                reason = f"required checks pending on {state['head']} ({', '.join(pending)})"
            if checks_error:
                recovery = ("grant the token read access to check runs and commit statuses, then recheck with "
                            + _status_command(core, a))
            elif saved["decision"] == "queued" or (a.adapter == "github" and result.get("range_changed") is True):
                recovery = "run " + core._land_check_command(a, "--write-receipt", a.receipt, omit=("receipt", "head", "base"))
            else:
                recovery = "run " + core._land_check_command(a, "--operation", "merge", omit=("head", "base"))
            core._action(f"not admitted; {reason or 'the adapter reports no queue entry'}; {recovery}")
        elif status == "pending":
            core._action("pending; recheck with " + _status_command(core, a))
        elif status == "removed" and isinstance(result.get("reason"), str) and result["reason"].strip():
            print("removed: " + core._shown(" ".join(result["reason"].split()), 200))
            retry = core._land_check_command(a, "--write-receipt", a.receipt, omit=("receipt", "head", "base"))
            core._action("resolve the removal reason, then run " + retry)
        else:
            raise ValueError("make the adapter return pending, merged with sha, or removed with reason")
    except (ValueError, OSError, KeyError) as exc:
        core._action(f"hold landing; {exc}; retry with {_status_command(core, a)}")
        return 3
    return 0


def manual_queue(core, ref, head, policy):
    item = core.ForgeItem.parse(ref)
    print(f"enqueue: use the repository Land process for {ref} at {head}")
    land = policy.get("Land") or "add - Land: <command> to the target policy before admission"
    print("Land: " + " ".join(land.split()))
    if item and item.repo.startswith("github.com/") and item.item_id.isdecimal() and item.repo.count("/") == 2:
        host, owner, name = item.repo.split("/")
        query = ("query($owner:String!, $name:String!, $number:Int!) { repository(owner:$owner, name:$name) { "
                 "pullRequest(number:$number) { headRefOid mergeQueueEntry { id } merged mergeCommit { oid } } } }")
        print("status: " + core.shlex.join(("gh", "api", "--hostname", host, "graphql", "-f", "query=" + query,
                                           "-f", "owner=" + owner, "-f", "name=" + name, "-F", "number=" + item.item_id)))
    else:
        print("status: check the item timeline for admission, removal or merge")
