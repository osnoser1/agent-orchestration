"""One JSON-RPC document per isolated child. Keep batches in dispatcher order."""

import json
import math
from pathlib import Path
import runpy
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
    if isinstance(request, list):
        for index, item in enumerate(request):
            if not isinstance(item, dict):
                continue
            request_id = item.get("id")
            if request_id is overflow:
                rejected -= 1
                request[index] = None
            elif type(request_id) is int:
                try:
                    float(request_id)
                except OverflowError:
                    request[index] = None
    if rejected:
        raise ValueError("JSON number outside supported range")
    return request


def main():
    try:
        document = sys.stdin.buffer.read().decode("utf-8")
        request = parse_request(document)
    except (ValueError, RecursionError):
        response = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
    else:
        script = Path(__file__).resolve().parents[1] / "skills/agent-orchestration/scripts/orch.py"
        command = runpy.run_path(str(script))
        response = command["_implementation"].command_dispatcher().dispatch(request)
    if response is not None:
        print(json.dumps(response, separators=(",", ":"), allow_nan=False))


if __name__ == "__main__":
    main()
