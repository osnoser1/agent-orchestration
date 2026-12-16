"""Run one CLI command or JSON-RPC document per isolated Python child."""

import json
import math
import os
from pathlib import Path
import runpy
import signal
import sys


def finite_number(raw):
    value = float(raw)
    if not math.isfinite(value):
        raise ValueError("JSON number outside supported range")
    return value


def parse_request(document):
    overflow = object()
    rejected = 0

    def number(raw):
        nonlocal rejected
        try:
            return finite_number(raw) if any(c in raw for c in ".eE") else int(raw)
        except ValueError:
            rejected += 1
            return overflow

    request = json.loads(document, parse_constant=finite_number, parse_int=number, parse_float=number)
    batch = isinstance(request, list)
    items = request if batch else [request]
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        request_id = item.get("id")
        if request_id is overflow:
            rejected -= 1
            items[index] = None
        elif type(request_id) is int:
            try:
                float(request_id)
            except OverflowError:
                items[index] = None
    if rejected:
        raise ValueError("JSON number outside supported range")
    return items if batch else items[0]


def exit_signal(number, frame):
    os._exit(128 + number)


def main():
    if hasattr(signal, "SIGRTMIN"):
        for number in range(signal.SIGRTMIN, signal.SIGRTMAX + 1):
            signal.signal(number, exit_signal)
    script = Path(__file__).resolve().parents[1] / "skills/agent-orchestration/scripts/orch.py"
    if sys.argv[1:2] == ["--cli"]:
        sys.argv = [str(script), *sys.argv[2:]]
        runpy.run_path(str(script), run_name="__main__")
        return
    if sys.argv[1:] == ["--settings"]:
        assets = runpy.run_path(str(script.with_name("orch_assets.py")))
        data = assets["load_yaml"](sys.stdin.read())
        print(json.dumps(assets["daemon_settings"](data)))
        return
    if sys.argv[1:2] == ["--serve"]:
        dispatcher = runpy.run_path(str(script))["_implementation"].command_dispatcher()
        dispatcher.core._assets._worker_cache = {}
        if sys.argv[2:] == ["--durable"]:
            serve_groups(dispatcher, script)
            return
        dispatcher.core._ledger._direct_worker = True
        for line in sys.stdin.buffer:
            context, raw = line.split(b"\t", 1)
            with dispatcher.caller(json.loads(context)):
                reply = dispatch(raw, script, dispatcher)
            print(reply, flush=True)
        return
    reply = dispatch(sys.stdin.buffer.read(), script)
    if reply:
        print(reply)


def serve_groups(dispatcher, script):
    """Durability on: each frame starts with its request count and shares one barrier."""
    dispatcher.actions = True
    groups, stdin = dispatcher.core._sibling_module("orch_group"), sys.stdin.buffer
    limit = groups.capacity()
    for line in stdin:
        count, first = line.split(b"\t", 1)
        batch = [first] + [stdin.readline() for _ in range(int(count) - 1)]
        if not batch[-1].endswith(b"\n"):
            return
        try:
            for start in range(0, len(batch), limit):
                for response in run_group(groups, dispatcher, script, batch[start:start + limit]):
                    print(response, flush=True)
        except BrokenPipeError:
            os._exit(0)


def run_group(groups, dispatcher, script, batch):
    responses = []
    with groups.group_transaction(), groups.tracking(dispatcher.core._ledger) as group:
        for line in batch:
            context, raw = line.split(b"\t", 1)
            with dispatcher.caller(json.loads(context)):
                responses.append(dispatch(raw, script, dispatcher, grouped=True))
        failed = group.sync()
    for response in responses:
        for item in response if isinstance(response, list) else [response] if response else []:
            if any(item.get("result") is result for result in failed):
                del item["result"]
                item["error"] = {"code": -32000, "message": "action: restore storage access and retry with the same idempotency key"}
        yield encode_reply(response)


def dispatch(raw, script, dispatcher=None, *, grouped=False):
    try:
        document = raw.decode("utf-8")
        request = parse_request(document)
    except (ValueError, RecursionError):
        response = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
    else:
        if dispatcher is None:
            dispatcher = runpy.run_path(str(script))["_implementation"].command_dispatcher()
        response = dispatcher.dispatch(request)
    return response if grouped else encode_reply(response)


def encode_reply(response):
    return "" if response is None else json.dumps(response, separators=(",", ":"), allow_nan=False)


if __name__ == "__main__":
    main()
