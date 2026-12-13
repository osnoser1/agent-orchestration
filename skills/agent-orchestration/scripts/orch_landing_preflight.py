"""Forge preflight and execution for an approved landing."""

from __future__ import annotations

import json
import os
import re
import select
import signal
import subprocess
import tempfile
import threading
import time
from contextlib import ExitStack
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
        return tip, remote
    head = core._review_commit(root, core._opt_str(a, "head") or "HEAD")
    base = _landing_merge_base(core, root, tip, head) if head else None
    if not base:
        raise ValueError("pass --base and a checkout containing the head and a unique merge base")
    a.base, a.head = base, head
    return tip, remote


def _landing_forge_call(core, a, operation, current=None, *, attestation=None):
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
        current = module.github_landing(request, a.merge_method or DEFAULT_GITHUB_MERGE_METHOD)
    else:
        try:
            result = subprocess.run(
                [os.path.abspath(os.path.expanduser(a.adapter))], input=json.dumps(request),
                capture_output=True, encoding="utf-8", check=True,
            )
            current = json.loads(result.stdout) if operation == "read" else None
        except (OSError, ValueError, subprocess.CalledProcessError):
            raise ValueError(f"check the forge adapter's {operation} operation before retrying") from None
    if operation != "read":
        return None
    if attestation is not None:
        if not isinstance(current, dict) or current.pop("attestation", None) != attestation:
            raise ValueError("verify the live review attestation for this forge item with the trusted executable adapter")
    if (not isinstance(current, dict) or set(current) - {"draft", "checks"} != _RANGE_FIELDS
            or not all(isinstance(current[key], str) and current[key] for key in _RANGE_FIELDS)
            or current["target"] != a.target
            or not all(re.fullmatch(r"[^\s]+", current[key]) for key in ("repo", "base_ref"))
            or not all(core.COMMIT_SHA.fullmatch(current[key]) for key in ("base", "head"))):
        raise ValueError("make the forge adapter return a canonical repo, matching target, base ref, and full base and head SHAs")
    return current


def _prepare_landing(core, a, repo_dir):
    if a.adapter == "github" and a.operation == "queue":
        raise ValueError("the built-in GitHub adapter supports direct merge only; use a trusted executable adapter "
                         "or --forge-state process that checks the receipt at queue and merge")
    if not (a.adapter or a.forge_state) or not a.target or not (a.write_receipt or a.receipt) or bool(a.receipt) != bool(a.operation):
        raise ValueError("pass --target and --adapter or --forge-state with --write-receipt, or use --adapter with --receipt and --operation")
    if a.forge_state and a.receipt:
        raise ValueError("use a live --adapter for --receipt and --operation")
    if a.adapter and a.adapter != "github":
        adapter = os.path.realpath(os.path.expanduser(a.adapter))
        root = os.path.realpath(repo_dir)
        if os.path.commonpath((root, adapter)) == root:
            raise ValueError("run a trusted executable adapter outside the candidate checkout")
        a.adapter = adapter
    if a.merge_method and a.adapter != "github":
        raise ValueError("use --merge-method with the github adapter")
    if any(core._opt_str(a, name) is not None for name in ("base", "head", "now")):
        raise ValueError("use the adapter's live range and current time for landing")
    saved = None
    if a.receipt:
        try:
            saved = core._read_json(os.path.expanduser(a.receipt))
        except (OSError, ValueError):
            raise ValueError("restore a readable landing receipt or rerun land-check --write-receipt") from None
        if (not isinstance(saved, dict) or type(saved.get("version")) is not int
                or saved["version"] != 1 or saved.get("decision") != "land"):
            raise ValueError("supply an approved receipt from land-check --write-receipt")
    current: ForgeRange = _landing_forge_call(core, a, "read")
    item = core.ForgeItem.parse(current["target"])
    if not item or item.repo != current["repo"]:
        raise ValueError("use a canonical target HOST/REPO-PATH#ITEM in the forge repository")
    _landing_checkout(core, repo_dir, item.repo)
    if a.ref != item.ref:
        raise ValueError("use the same canonical forge item for --ref and --target")
    coordinates = dict(repo=item.repo, target=item.ref, base_tip=current["base"],
                       base_ref=current["base_ref"], head=current["head"], ref=item.ref, risk=a.risk)
    if saved is not None and any(saved.get(key) != value for key, value in coordinates.items()):
        raise ValueError("receipt does not match the forge range or item; rerun land-check --write-receipt")
    base = _landing_merge_base(core, repo_dir, current["base"], current["head"])
    if not base:
        raise ValueError("fetch both forge commits and ensure they have a unique merge base")
    a.base, a.head = base, current["head"]
    return core.LandingPreflight(item, current, coordinates, saved)


def _finish_landing(core, a, prepared: LandingPreflight, repo, inputs, evidence, action, adapter_attestation, gate):
    _, current, coordinates, saved = prepared
    decision: LandingDecision = dict(version=1, decision="land", **coordinates, base=a.base, ledger_repo=repo,
                                     policy=core._landing_fingerprint(inputs), evidence=core._landing_fingerprint(evidence))
    suffix = action.removeprefix("land now")
    try:
        if saved is None:
            core._atomic_text(os.path.expanduser(a.write_receipt), json.dumps(decision, sort_keys=True) + "\n", mode=0o600)
            if a.forge_state:
                next_step = "pass the receipt to the repository's landing process"
            else:
                operation = "merge" if a.adapter == "github" else "queue or merge"
                next_step = f"pass the receipt to land-check --receipt FILE --operation {operation}"
            final_action = next_step + suffix
        else:
            if saved != decision:
                raise ValueError("receipt does not match current policy or evidence; rerun land-check --write-receipt")
            if not _same_forge_range(_landing_forge_call(core, a, "read", attestation=adapter_attestation), current):
                raise ValueError("forge range changed before execution; rerun land-check --write-receipt")
            _landing_forge_call(core, a, a.operation, current, attestation=adapter_attestation)
            final_action = ("queued" if a.operation == "queue" else "merged") + suffix
    except OSError:
        gate.inputs = None
        return gate.hold("receipt-unwritable", "hold landing; make the landing receipt path writable")
    except ValueError as exc:
        gate.inputs = None
        return gate.hold("receipt-or-forge", f"hold landing; {exc}")
    gate.passed()
    core._action(final_action)
    return 0


def _check_exited(pid):
    return os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)


def _read_check(fd, tail):
    chunk = os.read(fd, 65536)
    tail.extend(chunk)
    del tail[:-_CHECK_TAIL]
    return bool(chunk)


def _capture_check(process, tail):
    """Wait for exit without reaping the group leader. EOF only retires the pipe."""
    deadline = time.monotonic() + MERGED_RESULT_TIMEOUT
    fd = process.stdout.fileno()
    os.set_blocking(fd, False)
    reader = select.poll()
    reader.register(fd, select.POLLIN)
    while not _check_exited(process.pid):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        if reader.poll(min(50, remaining * 1000)) and not _read_check(fd, tail):
            reader.unregister(fd)
    return True


def _drain_check(fd, tail):
    # The pipe is nonblocking. Even a writer outside the group gets at most
    # 1 MiB or 50 ms of reads after the check stops.
    deadline = time.monotonic() + 0.05
    for _ in range(16):
        if time.monotonic() >= deadline:
            break
        try:
            if not _read_check(fd, tail):
                break
        except BlockingIOError:
            break


def _kill_check_group(pid):
    try:
        # An inherited SIGCHLD disposition can reap children independently.
        _check_exited(pid)
        os.killpg(pid, signal.SIGKILL)
    except OSError:
        # Also called from the signal handler, which must never unwind cleanup.
        pass


def _run_check(command, checkout, check_env, cleanup):
    """Defer operator signals through process cleanup and removal of the checkout."""
    # Workers cannot install signal handlers. Keep the operator's group there
    # so a group interrupt still reaches the check, and never kill that group.
    own_session = threading.current_thread() is threading.main_thread()
    bound_pid = None
    pending = None
    previous = {}

    def interrupted(signum, _frame):
        nonlocal pending
        pending = pending or signum
        if bound_pid is not None:
            _kill_check_group(bound_pid)

    def restore():
        for sig, handler in previous.items():
            signal.signal(sig, handler)
        if pending is not None:
            signal.raise_signal(pending)

    if own_session:
        cleanup.callback(restore)
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            if signal.getsignal(sig) is not signal.SIG_IGN:
                previous[sig] = signal.signal(sig, interrupted)

    tail = bytearray()
    try:
        process = subprocess.Popen(command, cwd=checkout, env=check_env, stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=own_session)
    except FileNotFoundError:
        return "command not found", tail
    with process.stdout:
        try:
            bound_pid = process.pid
            # A signal inside Popen could not kill the unbound check.
            timed_out = pending is None and not _capture_check(process, tail)
        finally:
            # Only this wait reaps the leader. Disarm the handler first and
            # kill the group while the leader still reserves its PID.
            bound_pid = None
            if own_session:
                _kill_check_group(process.pid)
            else:
                process.kill()
            code = process.wait()
        if pending is None:
            _drain_check(process.stdout.fileno(), tail)
    cause = f"signal {-code}" if code < 0 else f"exit {code}"
    return "timeout" if timed_out else cause, tail.lstrip(bytes(range(0x80, 0xc0)))


def _merged_result_check(root, tip, head, command, extra_env=()):
    """Run the configured command against a clean materialization of the merged tree."""
    if not command:
        return False
    cleanup = ExitStack()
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
            cause, output = _run_check(command, checkout, check_env, cleanup)
    except subprocess.TimeoutExpired:
        print("merged-result: timeout")
        return False
    except subprocess.CalledProcessError as exc:
        print(f"merged-result: git exit {exc.returncode}")
        return False
    except OSError:
        print("merged-result: command not found or could not run")
        return False
    finally:
        # Replay outside the check's exception handlers, even on spawn failure.
        cleanup.close()
    if cause == "exit 0":
        return True
    for line in output.decode("utf-8", errors="replace").splitlines()[-3:]:
        safe = "".join(c if c.isprintable() else "?" for c in line)
        print(f"merged-result: {safe[:200]}")
    print(f"merged-result: {cause}")
    return False
