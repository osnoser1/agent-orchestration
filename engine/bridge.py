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
    try:
        document = sys.stdin.buffer.read().decode("utf-8")
        request = parse_request(document)
    except (ValueError, RecursionError):
        response = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
    else:
        command = runpy.run_path(str(script))
        response = command["_implementation"].command_dispatcher().dispatch(request)
    if response is not None:
        print(json.dumps(response, separators=(",", ":"), allow_nan=False))


if __name__ == "__main__":
    main()
