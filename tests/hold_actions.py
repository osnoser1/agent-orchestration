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
    # Target setup must precede the retry; validate the final orch command separately.
    if action == "run the setup command above, then the retry command above":
        setup = next((row for row in output.splitlines() if row.startswith("setup: ")), "")
        retry = next((row for row in output.splitlines() if row.startswith("retry: ")), "")
        if " remote set-head " not in setup or not retry:
            raise AssertionError(f"missing target setup or retry: {output}")
        action = retry.removeprefix("retry: ")
        line = "action: " + action
    elif action.startswith("add an origin remote for the target repository and fetch its default branch, then "):
        action = action.rsplit(", then ", 1)[1]
        line = "action: " + action
    elif " remote set-head " in action and " && orch.py land-check " in action:
        action = action.rsplit(" && ", 1)[1]
        line = "action: " + action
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
    "action: hold production changes; pass an existing checkout with --repo",
    "action: queue item-cap for the next batch (pool claude at cap 2/2); treat as a batch cap, not a quota wait",
    "action: queue only this step until 2026-11-20T22:02:00+00:00 (short quota reset for subscription-b); schedule a retry and continue other work",
    "action: hold until 2026-11-23T08:02:00+00:00; follow-up recorded: schedule its wakeup",
    "action: hold until 2026-11-23T08:02:00+00:00 (preferred ui-ux-review exhausted); record a resume follow-up",
    "action: ask the user once (preferred ui-ux-review exhausted: proceed provisionally with antigravity/gemini-4-neon @ low (service_tier=default) and queue a follow-up review, or wait until 2026-11-23T08:02:00+00:00)",
    "action: hold the review until 2026-11-23T08:02:00+00:00; follow-up recorded: schedule its wakeup",
    "action: hold item-user as the user asked; follow-up recorded: schedule its wakeup",
    "action: hold landing until 2026-11-20T21:32:00+00:00; schedule a wakeup, run the cross-family review, then land; at the wakeup, rerun land-check",
    "action: reconcile the printed dispatch request with the harness before sending again",
    "action: reconcile the listed dispatch requests; then run the listed report commands",
    "action: queue only this step until 2026-11-20T22:02:00+00:00 (short quota reset for pool-a-extra); schedule a retry and continue other work; evaluate the listed independent items before ending the turn",
    "action: hold until 2026-11-23T08:02:00+00:00; follow-up in place: schedule its wakeup",
    "action: hold the review until 2026-11-23T08:02:00+00:00; follow-up in place: schedule its wakeup",
}


# Outcomes the caller can apply immediately.
NON_HOLD = {
    "select": {0: r"(?:dispatch (?:reviewer )?|launch the orchestrator on |stage: dispatch Phase 1 )\S+ @ .+",
               1: r"fix --implementer \(model is not in catalog\); pass the implementing model's catalog ID and rerun select"},
    "surface": {0: r"delegate as subagent"},
    "land-check": {0: r"(?:land now|merged|queued|pass the receipt to land-check --receipt FILE --operation queue or merge)"},
    "prod-check": {0: r"apply the repository workflow for this target"},
    "defer": {5: r"(?:dispatch (?:reviewer )?|launch the orchestrator on )\S+ @ .+"},
    "review-round": {
        0: r"review complete|diff-check the text and record the result in the PR|group \d+ follow-up finding\(s\).+"
           r"|stop self-review; request the cross-family review",
    },
    "item": {
        0: r"none(?:; dispatch (?:already )?recorded)?|dispatch with the printed request ID;.+"
           r"|add Owner thread: .+ as the first field under Current state in .+"
           r"|select and prepare the next step for each listed ready item|take .+ through the existing gates",
    },
    "decide": {0: r"send the message above to .+", 1: r"send the message above to .+"},
}


def assert_gate_action(command, rc, output, parser, *, input_validation=False):
    """Check managed actions and return any exercised legacy exception."""
    if command not in NON_HOLD:
        return None
    line = output.rstrip().rpartition("\n")[-1]
    if input_validation:
        if rc != 1 or not line.startswith("action: "):
            raise AssertionError(f"input validation must exit 1 and end with a correction: {line}")
        return None
    if command == "review-round" and "; run orch.py escalate " in line:
        command_line = line.rsplit("; run ", 1)[1]
        for placeholder, value in (("<provider:model@effort>", "pool:model@high"),
                                   ("<provider:model,...>", "pool:model"),
                                   ("<complexity>", "standard"), ("<risk>", "low")):
            command_line = command_line.replace(placeholder, value)
        with redirect_stderr(StringIO()):
            parsed = parser.parse_args(shlex.split(command_line)[1:])
        if parsed.cmd != "escalate" or parsed.cause not in ("findings", "rework"):
            raise AssertionError(f"invalid review escalation command: {line}")
        return None
    if line in LEGACY_HOLDS:
        return line
    prefix = "action: "
    if not (line.startswith(prefix) and re.fullmatch(NON_HOLD[command].get(rc, r"(?!)"), line[len(prefix):])):
        assert_hold_action(line, parser)
    return None
