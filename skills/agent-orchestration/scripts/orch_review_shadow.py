"""Private review projection. Never used for admission or landing."""

from contextlib import suppress
import json
from pathlib import Path
import signal
import subprocess
import sys
import threading


def records(core, policy, legacy):
    if not isinstance(policy.ref, str) or not policy.ref.strip():
        raise ValueError("review summary requires a ref")
    ref = core._ledger_ref_key(policy.ref) if legacy else policy.ref
    rows = core._review_rows(policy.ledger_path, policy.repo, ref, aliases=policy.aliases,
                             names=policy.trusted_names, legacy=legacy, strict=True, validate=True)
    for row in rows:
        if "result" not in row:
            continue
        run = row.get("run_id")
        if not isinstance(run, str) or not core.RUN_ID.fullmatch(run) or row["result"] not in core.REVIEW_RESULTS:
            raise ValueError("repair the malformed review round in the review ledger")
        yield {"event": "ReviewRoundRecorded", "run_id": run, "result": row["result"]}


def entry(core, assets, native_entry):
    check = core._check_module
    engine, native, error, _, _ = check.runtime_settings(core, assets)
    if error:
        print(f"note: using Python. {error}", file=sys.stderr)
    if engine == "python":
        return None
    if native and native_entry:
        return [native_entry]
    if not check.source_available():
        print(check.SOURCE_NOTE, file=sys.stderr)
        return None
    root = Path(__file__).resolve().parents[3] / "engine"
    return [root / "node_modules/.bin/node", root / "src/cli.ts"]


def check_exit(child):
    status = child.wait()
    if status:
        raise subprocess.CalledProcessError(128 - status if status < 0 else status, child.args)


def send(child, line, *, final=False):
    try:
        child.stdin.write(line)
        if final:
            child.stdin.close()
    except BrokenPipeError as exc:
        check_exit(child)
        raise ValueError("review subscriber closed its input early") from exc


def stream(child, events):
    count = 0
    for event in events:
        line = json.dumps(event, separators=(",", ":")).encode() + b"\n"
        if len(line) > 16384:
            raise ValueError("review record exceeds 16384 bytes")
        send(child, line)
        count += 1
    send(child, json.dumps({"end": count}).encode() + b"\n", final=True)
    output = child.stdout.read(1025)
    if len(output) > 1024:
        raise ValueError("oversized review summary")
    check_exit(child)
    return json.loads(output), count


def run_child(child, events):
    def cancel(number, frame):
        child.send_signal(number)
        raise SystemExit(128 + number)

    handlers = {}
    timeout = threading.Timer(30, child.kill)
    try:
        if threading.current_thread() is threading.main_thread():
            for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
                handlers[number] = signal.signal(number, cancel)
        timeout.start()
        return stream(child, events)
    finally:
        timeout.cancel()
        for number, previous in handlers.items():
            signal.signal(number, previous)
        if child.poll() is None:
            child.kill()
        with suppress(BrokenPipeError):
            child.stdin.close()


def summary(core, assets, policy, legacy=False, native_entry=None):
    command = entry(core, assets, native_entry)
    events = records(core, policy, legacy)
    if not command:
        counts = dict.fromkeys(core.REVIEW_RESULTS, 0)
        for event in events:
            counts[event["result"]] += 1
        return counts
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          env={"AO_INTERNAL_STREAM": "reviews"}) as child:
        counts, total = run_child(child, events)
    if (not isinstance(counts, dict) or counts.keys() != set(core.REVIEW_RESULTS)
            or any(type(n) is not int or n < 0 for n in counts.values()) or sum(counts.values()) != total):
        raise ValueError("invalid review summary")
    return counts
