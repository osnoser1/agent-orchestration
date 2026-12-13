"""Isolated stdin probe for the hook entry point."""

import sys


def main(argv):
    if argv in (["-h"], ["--help"]):
        print("usage: python3 -S orch.py hook probe < event.json\nexample: python3 skills/agent-orchestration/scripts/orch.py hook probe < event.json")
        return 0
    if argv != ["probe"]:
        print("usage: python3 -S orch.py hook probe < event.json", file=sys.stderr)
        return 2
    import json

    # Exercise the stdin path without installing a hook or recording event data.
    try:
        event = sys.stdin.read(16_385)
        if len(event) > 16_384 or not isinstance(json.loads(event), dict):
            return 1
    except (ValueError, OSError, RecursionError):
        return 1
    return 0
