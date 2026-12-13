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


def main():
    try:
        document = sys.stdin.buffer.read().decode("utf-8")
        request = json.loads(document, parse_constant=finite_number, parse_float=finite_number)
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
