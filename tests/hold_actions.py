"""Assertions for CLI gate tests. Parsing checks the command without running it."""

from contextlib import redirect_stderr
from io import StringIO
import re
import shlex


OWNER_ACTION = re.compile(
    r"action: (?:(?:ask|have) the (?:owner|user) to (?:decide|choose|authorize|approve)\b.+"
    r"|(?:the )?owner must (?:decide|choose|authorize|approve)\b.+)", re.I
)


def assert_hold_action(output, parser):
    line = output.rstrip().rpartition("\n")[-1]
    if OWNER_ACTION.fullmatch(line):
        return
    action = line.removeprefix("action: ")
    if line != action and not re.search(r"[<>]|\$|\x60", action):
        try:
            args = shlex.split(action)
            if args and args[0] in {"python3", "python"}:
                args.pop(0)
            if (len(args) > 1 and args[0].rsplit("/", 1)[-1] == "orch.py"
                    and not re.search(r"[;&|]", action) and not {"-h", "--help"}.intersection(args[1:])):
                with redirect_stderr(StringIO()):
                    parsed = parser.parse_args(args[1:])
                if parsed.cmd:
                    return
        except (SystemExit, ValueError):
            pass
    raise AssertionError(f"hold must end with an executable orch.py command or explicit owner decision: {line}")


# Exact legacy outputs tracked by #201. Changed hold text must pass the assertion.
LEGACY_HOLDS = {
    "action: queue only this step until 2026-11-20T22:02:00+00:00 (short quota reset for subscription-b); schedule a retry and continue other work",
    "action: hold until 2026-11-23T08:02:00+00:00; follow-up recorded: schedule its wakeup",
    "action: hold until 2026-11-23T08:02:00+00:00 (preferred ui-ux-review exhausted); record a resume follow-up",
    "action: ask the user once (preferred ui-ux-review exhausted: proceed provisionally with antigravity/gemini-4-neon @ low (service_tier=default) and queue a follow-up review, or wait until 2026-11-23T08:02:00+00:00)",
    "action: hold the review until 2026-11-23T08:02:00+00:00; follow-up recorded: schedule its wakeup",
    "action: hold item-user as the user asked; follow-up recorded: schedule its wakeup",
    "action: hold landing until 2026-11-20T21:32:00+00:00; schedule a wakeup, run the cross-family review, then land; at the wakeup, rerun land-check",
    "action: hold production changes; pass an existing checkout with --repo",
    "action: reconcile the printed dispatch request with the harness before sending again",
    "action: reconcile the listed dispatch requests",
    "action: queue only this step until 2026-11-20T22:02:00+00:00 (short quota reset for pool-a-extra); schedule a retry and continue other work; evaluate the listed independent items before ending the turn",
    "action: hold landing; select --role reviewer --risk high --implementer engine-a --ref forge.example/test/checkout#41 with the current offers; record a review from outside family-a at 8b2baffcf985433d537d542586eebc51d4c7d637, or rerun on quota recovery",
    "action: hold until 2026-11-23T08:02:00+00:00; follow-up in place: schedule its wakeup",
    "action: hold the review until 2026-11-23T08:02:00+00:00; follow-up in place: schedule its wakeup",
}


def assert_gate_action(command, rc, output, parser):
    action = output.rstrip().rpartition("\n")[-1]
    managed = {"select", "surface", "land-check", "prod-check", "defer", "review-round", "item", "decide"}
    hold = action.startswith(("action: hold ", "action: queue only ", "action: reconcile "))
    if command in managed and (rc in {3, 4} or hold) and action not in LEGACY_HOLDS:
        assert_hold_action(action, parser)
