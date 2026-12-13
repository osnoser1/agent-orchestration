"""Command-specific options, registered in CLI help order."""


import argparse


def _dispatch_arguments(core, parser, *, standalone):
    def show(help_text):
        return help_text if standalone else argparse.SUPPRESS

    expected = parser.add_mutually_exclusive_group(required=standalone)
    expected.add_argument("--selection", metavar="ID", help=show("bind the provisional receipt from select --run-id"))
    if standalone:
        parser.add_argument("--worker-run", metavar="ID", help="worker turn ID when absent from the observation")
    expected.add_argument("--expected", metavar="P:M@E[,TIER]|@RECEIPT",
                        help=show("selection from select or a JSON select ledger row"))
    parser.add_argument("--observed", metavar="FILE|-", help=show("harness JSON file or stdin"))
    parser.add_argument("--ledger", metavar="FILE", help=show("ledger path (defaults to ledger.jsonl next to assets)"))
    parser.add_argument("--pay-per-use-approved", action="store_true", help=show("owner approved metered spend for this selection"))
    parser.add_argument("--role", choices=core.VALID_ROLES, help=show("role of the selected work"))
    parser.add_argument("--complexity", choices=tuple(core.TIER), help=show("complexity of the selected work"))
    parser.add_argument("--risk", choices=tuple(core.TIER["standard"]), help=show("risk of the selected work"))
    for key in (*core._DISPATCH_FIELDS, "executed_model"):
        parser.add_argument("--" + key.replace("_", "-"), metavar=key.upper(), help=show("observed " + key.replace("_", " ")))


def _check_and_probe_options(core, n, p):
    if n == "check":
        p.add_argument("--lockfile")
        p.add_argument("--available")
    if n == "probe":
        p.add_argument("--init", action="store_true", help="create assets.yaml when it is missing")
        p.add_argument("--provider")
        p.add_argument("--low-threshold", type=float)
        p.add_argument("--exhausted-threshold", type=float)
        p.add_argument("--available")
        p.add_argument("--fresh", action="store_true", help="bypass the usage cache TTL (429 backoff still applies)")
    if n == "classify":
        for k in core.RUBRIC_KEYS:
            p.add_argument(f"--{k}", type=int, required=True, choices=[0, 1, 2])
    if n == "surface":
        p.add_argument("--phases", type=int, default=0)
        p.add_argument("--children", type=int, default=0)
        p.add_argument("--repo", metavar="NAME", help="target repository name or alias")
        p.add_argument("--expected-hours", type=float, default=0)
        p.add_argument("--stacked", action="store_true")
        p.add_argument("--owner-steers", action="store_true")
        p.add_argument("--no-conversations", action="store_true", help="harness cannot launch top-level conversations")
        p.add_argument("--approved", action="store_true", help="owner already authorized this conversation")


def _selection_options(core, n, p):
    if n in ("select", "log"):
        p.add_argument("--surface-rule", choices=core.SURFACE_RULES, metavar="RULE",
                       help=argparse.SUPPRESS if n == "log" else "from surface")
    if n in ("select", "dispatch-check"):
        p.add_argument("--final-review", action="store_true", help=argparse.SUPPRESS)
        p.add_argument("--repo-dir", metavar="DIR", help=argparse.SUPPRESS)
    if n == "dispatch-check":
        p.add_argument("--repo-name", dest="repo", metavar="NAME", help=argparse.SUPPRESS)
        p.add_argument("--ref", required=True, help="item label")
        p.add_argument("--harness", dest="current_harness", default=argparse.SUPPRESS, help="harness that reported the observation")
        p.add_argument("--resumed", action="store_true", help="resolve a mismatch in the existing thread")
        _dispatch_arguments(core, p, standalone=True)
    if n == "select":
        p.add_argument("--run-id", metavar="ID", help="record a selection receipt (use auto to generate a fresh ID)")
        p.add_argument("--rubric", metavar="SCORES", help="the six classify scores for the receipt")
        p.add_argument("--repo", metavar="NAME", help=argparse.SUPPRESS)
        p.add_argument("--plan", metavar="FILE", help=argparse.SUPPRESS)
        p.add_argument("--plans-dir", metavar="DIR", help=argparse.SUPPRESS)
        p.add_argument("--ledger", help=argparse.SUPPRESS)
        p.add_argument("--role", choices=list(core.VALID_ROLES), default=None, help=f"default: {core.DEFAULT_SELECT_ROLE}; reviewer with --implementer")
        p.add_argument("--complexity", choices=list(core.TIER))
        p.add_argument("--risk", choices=["low", "medium", "high"])
        p.add_argument("--coordination", type=int, choices=[0, 1, 2])
        p.add_argument("--available", required=True)
        p.add_argument("--ui", action="store_true")
        p.add_argument("--prefer-family")
        p.add_argument("--fallback", choices=list(core.VALID_UI_FALLBACK))
        p.add_argument("--below-tier", choices=list(core.VALID_BELOW_TIER))
        p.add_argument("--ref", help="item label; use --repo NAME for the selection ledger")
        p.add_argument("--fail-on-low", action="store_true")
        p.add_argument("--implementer")
        p.add_argument("--phase", choices=list(core.VALID_PHASES), help="orchestrator: effort for this phase (with --current)")
        p.add_argument("--current", metavar="P:M@E", help="orchestrator: its base rung (with --phase)")


def _launch_and_defer_options(core, n, p):
    if n == "launch":
        p.add_argument("--plans-dir", metavar="DIR", help="board root for a managed plan")
        p.add_argument("spec", help="path to <name>.launch.yaml")
        p.add_argument("--available", help="comma-separated provider:model pairs (overrides spec available)")
        p.add_argument("--no-probe", action="store_true", help="skip quota refresh before resolving the model")
        p.add_argument("--ledger", metavar="FILE", help=argparse.SUPPRESS)
        p.add_argument("--out", metavar="FILE", help="output JSON path (default: <spec without .launch.yaml>.payload.json)")
        p.add_argument("--conversation-language", metavar="TAG", help="owner language when assets omit it")
        p.add_argument("--harness", choices=("codex", "t3"), default="t3", help="payload format (default: t3)")
        p.add_argument("--resume", metavar="UUID", help="continue an idle Codex session")
        p.add_argument("--codex-profile", metavar="PROFILE", help="Codex profile for the selected provider instance")
        p.add_argument("--run-resume", metavar="PROMPT", help=argparse.SUPPRESS)
    if n == "schedule-codex":
        p.add_argument("job", choices=("resume", "board", "tick"))
        p.add_argument("unit", help="systemd unit name without a suffix")
        p.add_argument("--at", metavar="ISO", help="one-shot resume time with a UTC offset")
        p.add_argument("--spec", metavar="FILE", help="launch spec to resolve again when resuming")
        p.add_argument("--session", metavar="UUID", help="original Codex session UUID for resume")
        p.add_argument("--codex-profile", metavar="PROFILE", help="Codex profile for resume")
        p.add_argument("--prompt", help="override the default one-line continuation")
        p.add_argument("--calendar", metavar="EXPR", help="systemd calendar for board or tick")
        p.add_argument("--sessions", metavar="DIR", help="Codex sessions directory for tick")
        p.add_argument("--mine", metavar="ID", help="limit board or tick to an owner conversation")
        p.add_argument("--plans-dir", metavar="DIR", help="plan directory for resume, board, or tick")
        p.add_argument("--publish", metavar="FILE", help="write board JSON to a file")
        p.add_argument("--repo", metavar="DIR", help="working directory and repo policy for board or tick")
    if n in ("select", "launch"):
        p.add_argument("--paths", action="extend", nargs="+", metavar="PATH", help="changed paths for Review-skip rules")
        p.add_argument("--exclude-provider", action="append", metavar="P", help=argparse.SUPPRESS if n == "select" else "exclude this provider instance")
    if n == "defer":
        p.add_argument("--repo", metavar="NAME", help="repository name or alias used in the selection ledger")
        p.add_argument("--plan", metavar="FILE", help=argparse.SUPPRESS)
        p.add_argument("--ledger", help=argparse.SUPPRESS)
        p.add_argument("--ref", required=True, help="item or batch label")
        p.add_argument("--role", choices=list(core.VALID_ROLES))
        p.add_argument("--complexity", choices=list(core.TIER))
        p.add_argument("--risk", choices=["low", "medium", "high"])
        p.add_argument("--coordination", type=int, choices=[0, 1, 2])
        p.add_argument("--available")
        p.add_argument("--implementer")
        p.add_argument("--ui", action="store_true")
        p.add_argument("--prefer-family")
        p.add_argument("--below-tier", choices=list(core.VALID_BELOW_TIER))
        p.add_argument("--user-hold", action="store_true", help="the user explicitly asked to wait")
        p.add_argument("--needs", help="with --user-hold (required): follow-up target (e.g. provider:<id>/<tier>)")
        p.add_argument("--after", help="with --user-hold: ISO resume time")
        p.add_argument("--on-recovery", action="store_true", help="with --user-hold: due as soon as the pool recovers")
        p.add_argument("--pool-busy", metavar="POOL=N[,...]", help="running children per pool (e.g. codex=2,antigravity/Gemini=1)")
        p.add_argument("--pool-cap", type=int, default=2, metavar="N", help="max parallel children per pool (default: 2)")


def _followup_and_log_options(core, n, p):
    if n == "followups":
        p.add_argument("--ledger", help="gate ledger used by the held check")
        p.add_argument("--due", action="store_true")
        operation = p.add_mutually_exclusive_group()
        operation.add_argument("--add", action="store_true")
        operation.add_argument("--done")
        p.add_argument("--entry", metavar="ID", help="entry ID printed for an ambiguous ref")
        p.add_argument("--plans-dir", help="plan files (default: plans/ next to assets.yaml)")
        operation.add_argument("--rekey", metavar="OLD_REF", help="move follow-ups to --ref NEW_REF")
        operation.add_argument("--stale", action="store_true", help="list stale follow-ups")
        operation.add_argument("--expire", action="store_true", help="archive stale follow-ups")
        operation.add_argument("--restore", metavar="REF", help="restore archived follow-ups for this ref")
        p.add_argument("--kind", default="ui-review", choices=list(core.VALID_FOLLOWUP_KINDS))
        p.add_argument("--ref")
        p.add_argument("--needs")
        p.add_argument("--after")
        p.add_argument(
            "--on-recovery",
            action="store_true",
            help="resume: also due as soon as the needed pool is usable again (quota waits)",
        )
        p.add_argument("--available")
    if n == "handback":
        p.add_argument("--report", metavar="FILE", required=True, help="raw implementer result (text or JSON); use - for stdin")
        p.add_argument("--ref", required=True, help="reference used for the implementer's selection")
        p.add_argument("--expect-pr", action="store_true", help="the brief required a pull request")
        p.add_argument("--design-block", action="store_true", help="confirm a design decision blocked the turn")
        p.add_argument("--run-id", metavar="ID", help="worker turn ID if missing from the ledger")
        p.add_argument("--effective", metavar="P:M@E", help="observed rung if missing from the ledger")
        p.add_argument("--candidates", metavar="P:M,...", help="candidate pairs to pass to escalate as --available")
        p.add_argument("--repo", help="canonical ledger repository name")
        p.add_argument("--repo-dir", metavar="DIR", help="checkout for repository and ref resolution")
        p.add_argument("--ledger", metavar="FILE")
    if n == "log":
        p.add_argument("--ledger", help=argparse.SUPPRESS)
        p.add_argument("--catalog", help=argparse.SUPPRESS)
        p.add_argument("--event", choices=core.LOG_EVENTS, help=argparse.SUPPRESS)
        p.add_argument("--failure-stage", choices=["dispatch", "delegate"], help=argparse.SUPPRESS)
        p.add_argument("--pr-head", metavar="SHA", help=argparse.SUPPRESS)
        p.add_argument("--revert-sha", metavar="SHA", help=argparse.SUPPRESS)
        p.add_argument("--phase", choices=["start"], help=argparse.SUPPRESS)
        p.add_argument("--if-due", action="store_true", help=argparse.SUPPRESS)
        p.add_argument("--claim", help=argparse.SUPPRESS)
        p.add_argument("--repo-dir", metavar="DIR", help=argparse.SUPPRESS)
        p.add_argument("--defer-rows", help=argparse.SUPPRESS)
        p.add_argument("--closed-issue", action="append", help=argparse.SUPPRESS)
        p.add_argument("--complexity", choices=list(core.TIER), help="select: required with --risk/--provider/--model/--effort; complete: inherited from its select")
        p.add_argument("--risk", choices=["low", "medium", "high"])
        p.add_argument("--ui", action="store_true", help=argparse.SUPPRESS)
        p.add_argument("--surface", choices=list(core.VALID_SURFACES), default=None, help=argparse.SUPPRESS)
        p.add_argument("--provider")
        p.add_argument("--model")
        p.add_argument("--effort")
        p.add_argument("--service-tier", help=argparse.SUPPRESS)
        p.add_argument("--reviewer")
        p.add_argument("--outcome", choices=list(core.VALID_OUTCOMES))
        p.add_argument("--run-id", metavar="ID", help=argparse.SUPPRESS)
        p.add_argument("--findings", type=int)
        p.add_argument("--unflagged", type=int, metavar="N", help="orchestrator: findings exposing a gap in its brief or plan")
        p.add_argument("--handback", action="store_true", help=argparse.SUPPRESS)
        p.add_argument("--repo", help=argparse.SUPPRESS)
        p.add_argument("--provisional", action="store_true",
                       help="work ran below the required tier (below_tier or ui_fallback proceed); needs a tier-meeting re-review")
        p.add_argument("--ref", help="short item label (no paths); makes retries countable")
        p.add_argument("--failure-class", choices=list(core.VALID_FAILURE_CLASSES))
        p.add_argument("--role", choices=list(core.VALID_ROLES))
        p.add_argument("--rubric", metavar="K=N,...")
        p.add_argument("--requested", metavar="P:M@E")
        p.add_argument("--effective", metavar="P:M@E")
        for k in ("category", "severity", "note", "component"):
            p.add_argument(f"--{k}", help=argparse.SUPPRESS)
        issue_link = p.add_mutually_exclusive_group()
        issue_link.add_argument("--issue", help=argparse.SUPPRESS)
        issue_link.add_argument("--unlinked", action="store_true", help=argparse.SUPPRESS)


def _usage_and_history_options(core, n, p):
    if n == "usage":
        p.add_argument("--from", dest="source", required=True, choices=["claude", "codex", "manual", "t3"])
        p.add_argument("--run-id", metavar="ID", help="stable identity for single-run capture")
        p.add_argument("--role", choices=core.VALID_ROLES, help="role for single-run capture")
        p.add_argument("--input", metavar="FILE", help="local Codex rollout or T3 thread read/list")
        p.add_argument("--sessions", metavar="DIR", help="Claude projects or Codex sessions directory")
        p.add_argument("--since", metavar="ISO", help="bulk Claude or Codex: earliest timestamp, with UTC offset")
        p.add_argument("--map-from", nargs="+", metavar=("HARNESS", "FILE"),
                       help="bulk Claude or Codex: t3 FILE [FILE ...]")
        p.add_argument("--plans-dir", metavar="DIR", help="thread attribution (default: plans/ next to assets)")
        p.add_argument("--ref", metavar="ITEM", help="item label for single-run capture")
        p.add_argument("--model", help="model ID when the source omits it")
        p.add_argument("--estimate", action="append", metavar="FIELD=N", help="fill a missing metric (repeatable)")
        p.add_argument("--quality", action="append", metavar="SIGNAL=N", help="assessed rework, stall, or missed_notice count")
        refresh = p.add_mutually_exclusive_group()
        refresh.add_argument("--refresh", action="store_true", help="first turn after a refresh with no measured predecessor")
        refresh.add_argument("--refresh-from", metavar="SOURCE:ID", help="link the turn immediately before the refresh")
        p.add_argument("--repo", metavar="DIR", help="checkout for Ledger policy")
        p.add_argument("--ledger", metavar="FILE", help=argparse.SUPPRESS)
        p.add_argument("--skip-incomplete", action="store_true", help="with --map-from: omit incomplete transcript files")
    if n == "export-sessions":
        p.add_argument("--from", required=True, choices=("t3",), help="session export adapter")
        p.add_argument("--state-db", metavar="FILE", default="~/.t3/userdata/statev2.sqlite",
                       help="local T3 state database (default: ~/.t3/userdata/statev2.sqlite)")
        p.add_argument("--out", required=True, metavar="FILE", help="local JSON for usage --map-from t3")
    if n == "history":
        p.add_argument("--ledger", help=argparse.SUPPRESS)
        usage_view = p.add_mutually_exclusive_group()
        usage_view.add_argument("--calibration", action="store_true", help="estimate implementer quality (add --check for walk-forward metrics)")
        p.add_argument("--check", action="store_true", help=argparse.SUPPRESS)
        usage_view.add_argument("--pacing", action="store_true", help="project quota from current probe readings")
        usage_view.add_argument("--by-skill-version", action="store_true", help=argparse.SUPPRESS)
        usage_view.add_argument("--gates", action="store_true", help="show gate holds, resolutions, and median waits")
        usage_view.add_argument("--compare", metavar="A,B", help="compare implementer outcomes by model[@effort]")
        p.add_argument("--since", metavar="ISO", help="earliest hold or compared outcome, with UTC offset")
        p.add_argument("--complexity", choices=core.TIER, help="filter comparisons to one complexity")
        p.add_argument("--risk", choices=("low", "medium", "high"), help="filter comparisons to one risk")
        p.add_argument("--repo", metavar="NAME", help="with --gates: repository name or alias")
        usage_view.add_argument("--usage", action="store_true", help="summarize the recorded usage metrics and provenance")
        usage_view.add_argument("--context", action="store_true", help="compare refresh costs and quality for orchestrator turns")
        p.add_argument("--quality-events", action=argparse.BooleanOptionalAction, help="include event-weighted quality with --context")
        p.add_argument("--hide-amounts", action="store_true", help="show coverage without usage amounts")
        p.add_argument("--plans-dir", metavar="DIR", help="plan ownership for --context")
        p.add_argument("--ref", help="one item label (no paths)")
        p.add_argument("--last", type=int, metavar="N", help="only the N most recent refs or usage rows")
        p.add_argument("--role", choices=(*core.VALID_ROLES, "unknown"), metavar="ROLE",
                       help="filter to one role")
        p.add_argument("--by", metavar="GROUP",
                       help="model with --usage, model,effort by role; --by-skill-version counts events by version")


def _escalation_and_landing_options(core, n, p):
    if n == "escalate":
        p.add_argument("--repo-name", metavar="NAME", help="repository name used in the review ledger")
        p.add_argument("--role", required=True, choices=list(core.VALID_ROLES))
        p.add_argument("--ref", required=True, help="short item label (no paths)")
        p.add_argument("--current", required=True, metavar="P:M@E", help="the rung that fell short")
        p.add_argument("--cause", required=True, choices=list(core.VALID_CAUSES), help="use --findings with findings; status means STATUS: ESCALATE")
        p.add_argument("--available", required=True)
        p.add_argument("--findings", type=int, metavar="N", help="important review findings (orchestrator: unflagged ones)")
        p.add_argument("--complexity", choices=list(core.TIER))
        p.add_argument("--risk", choices=["low", "medium", "high"])
        p.add_argument("--coordination", type=int, choices=[0, 1, 2])
        p.add_argument("--implementer", metavar="P:M", help="reviewer: the implementing model (never escalated to)")
        p.add_argument("--dry-run", action="store_true", help="print the decision without logging it")
        p.add_argument("--approved", action="store_true", help="the user approved an ask: log the switch to --to")
        p.add_argument("--to", metavar="P:M@E", help="with --approved: the approved rung")
        p.add_argument("--ledger")
    if n == "scope":
        p.add_argument("--base", required=True, help="git ref to diff against (the merge-base with the selected head is used)")
        p.add_argument("--head", metavar="SHA", help="inspect a committed range instead of the working tree")
        p.add_argument("--max-files", type=int)
        p.add_argument("--max-lines", type=int)
        p.add_argument("--expect", action="extend", nargs="+", metavar="GLOB", help="paths the task should touch")
        p.add_argument("--repo", metavar="DIR", help="repository directory (default: the current directory)")
        p.add_argument("--role", choices=core.VALID_ROLES, help="current role when routing --task")
        p.add_argument("--task", choices=("implementation", "confirmation"), help="route work before editing")
        p.add_argument("--risk", choices=("low", "medium", "high"))
        p.add_argument("--outcome", help="one-line intended outcome")
        p.add_argument("--stop", help="one-line measurement or stop criterion")
        p.add_argument("--ref", help="stable item reference for the author receipt")
        p.add_argument("--author", metavar="P:M@E", help="effective author of the committed range")
        p.add_argument("--author-role", choices=("implementer", "orchestrator"))
        p.add_argument("--ledger", help=argparse.SUPPRESS)
    if n == "land-check":
        p.add_argument("--plan", action="store_true", help="preview the next review commands without approving landing")
        p.add_argument("--repo-name", metavar="NAME", help="repository name or alias used in the review ledger")
        p.add_argument("--ref", required=True, help="item or PR label")
        p.add_argument("--risk", required=True, choices=["low", "medium", "high"], help="task risk level")
        p.add_argument("--available", help="comma-separated provider:model pairs (or @file)")
        p.add_argument("--repo", metavar="DIR", help="checkout governing the landing policy")
        p.add_argument("--base", metavar="SHA", help="current merge-base for review evidence")
        p.add_argument("--head", metavar="SHA", help="current PR head (range check defaults to checkout HEAD)")
        p.add_argument("--attestation", metavar="FILE", help="review signal evidence from the forge (JSON)")
        source = p.add_mutually_exclusive_group()
        source.add_argument("--adapter", metavar="EXECUTABLE", help="github (gh CLI), or a forge adapter executable (JSON over stdin)")
        source.add_argument("--forge-state", metavar="FILE", help="live forge range JSON from the repository integration")
        p.add_argument("--target", help="canonical forge item (HOST/REPO-PATH#ITEM); use the same --ref")
        receipt = p.add_mutually_exclusive_group()
        receipt.add_argument("--write-receipt", metavar="FILE", help="write the approved landing decision as JSON")
        receipt.add_argument("--receipt", metavar="FILE", help="validate a previous decision before --operation")
        p.add_argument("--operation", choices=("queue", "merge"), help="forge operation requiring a current receipt")
        p.add_argument("--merge-method", choices=("squash", "merge", "rebase"),
                       help=f"GitHub direct merge method (default: {core.DEFAULT_GITHUB_MERGE_METHOD})")
        p.add_argument("--ledger", help=argparse.SUPPRESS)
        p.add_argument("--clear-followup", metavar="REF", help=argparse.SUPPRESS)
        p.add_argument("--entry", metavar="ID", help=argparse.SUPPRESS)


def _failure_and_item_options(core, n, p):
    if n == "failure":
        p.add_argument("message", help="the child's error text")
        p.add_argument("--ref", required=True, help="short item label (no paths)")
        p.add_argument("--known", action="append", metavar="REGEX=>ACTION", help="repo `Known failures:` pattern, checked first")
        p.add_argument("--repo", metavar="DIR", help="repository directory to load Known failures from (default: cwd)")
        p.add_argument("--dry-run", action="store_true", help="classify without writing friction")
        p.add_argument("--ledger")
        p.add_argument("--provider", help="effective provider instance")
        p.add_argument("--model", help="effective model ID")
        p.add_argument("--role", choices=core.VALID_ROLES,
                       help="worker role from the selection receipt (required unless inferred from an active selection with instance caps)")
        p.add_argument("--run-id", help="refused run ID for idempotent logging")
        p.add_argument("--long-running", action="store_true", help="refused child was a long-running thread (e.g. deploy)")
        p.add_argument("--select", metavar="ARGS", help="refusal: the original select arguments, to rerun with exclusions")
    if n == "plan-check":
        p.add_argument("--multi-item", action="store_true", help="require a board-visible plan with stable item IDs")
        p.add_argument("--plans-dir", metavar="DIR", help="board root (default: plans/ next to assets.yaml)")
        p.add_argument("--assets", help=argparse.SUPPRESS)
        p.add_argument("plan", help="user-local plan file (<slug>.md)")
        p.add_argument("--max-lines", type=int, default=core.PLAN_MAX_LINES, help=f"Current state section bound (default {core.PLAN_MAX_LINES})")
        p.add_argument("--max-kb", type=int, default=core.PLAN_MAX_KB, help=f"whole-file bound in KB (default {core.PLAN_MAX_KB})")
    if n == "item":
        p.add_argument("plan", help="plan file/slug, lifecycle, sync, ready, or handoff")
        p.add_argument("item", metavar="id-or-title", nargs="?", help="item ID/title, or plan for item modes")
        p.add_argument("--repo", metavar="DIR", help=argparse.SUPPRESS)
        p.add_argument("--plans-dir", metavar="DIR", help="plan files (default: plans/ next to assets.yaml)")
        p.add_argument("--new", action="store_true", help="allow a new single-token title")
        p.add_argument("--state", help="state beginning with a configured prefix (new items default to pending)")
        p.add_argument("--note", help="replace the item note")
        p.add_argument("--ref", metavar="REFS", help="replace the issue and PR refs")
        owner = p.add_mutually_exclusive_group()
        owner.add_argument("--needs-owner", metavar="TEXT", help="record a decision for the owner")
        owner.add_argument("--no-needs-owner", action="store_true", help="clear the owner decision")
        p.add_argument("--after", metavar="ID,...", help="replace prerequisites (empty clears them)")
        p.add_argument("--thread", action="append", metavar="ID", help="replace assignments (repeatable; empty clears them)")
        p.add_argument("--owner-thread", metavar="ID", help=argparse.SUPPRESS)
        p.add_argument("--thread-harness", metavar="ID", help="harness for supplied --thread IDs (e.g. t3 or codex)")
        p.add_argument("--replace-thread", metavar="OLD-ID", help="replace only OLD-ID with the single --thread value")
        p.add_argument("--json", action="store_true", help="output the item as JSON")
        p.add_argument("--apply", action="store_true", help="apply verified corrections from item sync")
        p.add_argument("--receipt", action="store_true", help=argparse.SUPPRESS)
        lifecycle = p.add_mutually_exclusive_group()
        lifecycle.add_argument("--event-file", metavar="JSON", help=argparse.SUPPRESS)
        lifecycle.add_argument("--snapshot", metavar="JSON", help=argparse.SUPPRESS)
        p.add_argument("--worker-run", metavar="RUN", help=argparse.SUPPRESS)
        p.add_argument("--only", metavar="ID", help=argparse.SUPPRESS)
        p.add_argument("--dispatch", metavar="STEP", help="reserve a dispatch; record with --thread, --expected and --observed")
        p.add_argument("--catalog", help=argparse.SUPPRESS)
        _dispatch_arguments(core, p, standalone=False)
        p.add_argument("--abandon-dispatch", action="store_true", help=argparse.SUPPRESS)
        p.add_argument("--multi-item", action="store_true", help=argparse.SUPPRESS)
        p.add_argument("--check-plan", action="store_true", help=argparse.SUPPRESS)
        p.add_argument("--complete-event", metavar="RUN", help=argparse.SUPPRESS)
        p.add_argument("--from", dest="relayed_from", metavar="THREAD", help="classify an update from this child")
        p.add_argument("--source", metavar="THREAD", help=argparse.SUPPRESS)
        p.add_argument("--failure-class", choices=(*core.VALID_FAILURE_CLASSES, "none"), help=argparse.SUPPRESS)
        p.add_argument("--skip", metavar="ID", action="append", default=[], help=argparse.SUPPRESS)


def _plan_and_snapshot_options(core, n, p):
    if n in ("pause", "resume"):
        p.add_argument("--plan", required=True, help="plan file or slug")
        scope = p.add_mutually_exclusive_group()
        scope.add_argument("--item", help="item ID or title")
        scope.add_argument("--ref", help="work or forge ref")
        p.add_argument("--plans-dir", help="plan files (default: plans/ next to assets.yaml)")
        if n == "pause":
            p.add_argument("--reason", required=True, help="reason for the indefinite hold")
            p.add_argument("--available", help="model discovery for listing due follow-ups")
    if n == "plan":
        p.add_argument("operation", choices=("close", "reopen"))
        p.add_argument("plan", help="plan file or slug")
        p.add_argument("--note", help="reason for closing the plan")
        p.add_argument("--outcome", choices=("done", "dropped"), help=f"closure state for open rows (default: {core.DEFAULT_PLAN_CLOSE_OUTCOME})")
        p.add_argument("--repo", metavar="DIR", help="repository policy for the plan")
        p.add_argument("--plans-dir", metavar="DIR", help="plan files (default: plans/ next to assets.yaml)")
    if n == "decide":
        p.add_argument("plan", help="plan file or slug")
        p.add_argument("item", metavar="id", help="existing item ID")
        p.add_argument("decision", nargs="?", help="the owner's decision")
        p.add_argument("--reject", action="store_true", help="dismiss existing advice for the open question")
        p.add_argument("--reuse", help=argparse.SUPPRESS)
        p.add_argument("--source", metavar="THREAD", help="conversation where the owner answered")
        p.add_argument("--repo", metavar="DIR", help="repository policy for the plan")
        p.add_argument("--plans-dir", metavar="DIR", help="plan files (default: plans/ next to assets.yaml)")
    if n in ("board", "tick"):
        p.add_argument("--mine", metavar="THREAD", help="show work owned by this conversation")
    if n == "board":
        p.add_argument("--ack-version", metavar="VERSION", help="acknowledge reading this installed skill version")
    if n in ("snapshot", "tick"):
        p.add_argument("--from", dest="harness", choices=core._LISTING_ADAPTERS,
                       help="normalize saved harness observations")
    if n == "snapshot":
        p.add_argument("listings", nargs="+", metavar="LISTING", help="T3 listing pages or Codex rollout files/session directories")
        p.add_argument("--out", metavar="FILE", help="write reusable snapshot JSON")
        p.add_argument("--repo", metavar="DIR", help="repository policy to use for conversation IDs")
    if n in ("board", "report", "review-round"):
        p.add_argument("--available", help=argparse.SUPPRESS if n == "review-round" else
                       "current harness discovery (provider:model pairs or @file)")
    if n == "board":
        p.add_argument("--plans-dir", metavar="DIR", help="plan files (default: plans/ next to assets.yaml)")
        p.add_argument("--json", action="store_true", help="one budgeted JSON page for a dashboard")
        p.add_argument("--publish", metavar="FILE", help="atomically write the JSON board to a local file")
        p.add_argument("--repo", metavar="DIR", help="checkout policy, or OWNER/REPO filter with --json (use --repo-dir for a checkout)")
        p.add_argument("--reconcile", action="store_true", help="check refs against the forge")
        p.add_argument("--forge-repo", metavar="OWNER/REPO", help="reconcile issues and signature markers in this repository")
        p.add_argument("--ledger", metavar="FILE", help="use a local decision ledger")
        p.add_argument("--nudge", action="store_true", help="claim daily nudges for delivery by the caller")
    if n == "tick":
        p.add_argument("--managed", action="store_true", help="reconcile completions against a single managed plan")
        p.add_argument("snapshot", nargs="*", metavar="FILE", help="single-plan snapshot or harness input with --from")
        p.add_argument("--plans-dir", metavar="DIR", help="plans to join with --snapshot")
        p.add_argument("--snapshot", dest="batch_snapshot", metavar="FILE", help="one conversation snapshot for all plans")
        p.add_argument("--repo", metavar="DIR", help="repository policy to use for supervision")
    if n == "rebalance":
        p.add_argument("snapshot", help="user-local thread snapshot (<slug>.threads.json)")
        p.add_argument("--available", required=True, help="provider:model pairs (or @file)")
        p.add_argument("--repo", metavar="DIR", help="repository policy to use for rebalancing")


def _review_command_options(core, n, p):
    if n == "review-round":
        p.add_argument("--repo", "--repo-name", dest="repo", metavar="NAME", help="canonical repo name")
        p.add_argument("--repo-dir", metavar="DIR", help="target checkout for review policy")
        p.add_argument("--ref", required=True, help="stable item or PR label across rounds")
        p.add_argument("--run-id", help="reviewer run ID or unique self-review pass ID")
        p.add_argument("--forge-state", metavar="FILE", help="existing landing adapter JSON with checks for the reviewed head")
        p.add_argument("--result", choices=core.REVIEW_RESULTS, metavar="RESULT", help=f"default: {core.DEFAULT_REVIEW_RESULT}")
        p.add_argument("--finding-class", action="append", default=[], metavar="CLASS[=COUNT]",
                       help=", ".join(core.REVIEW_FINDING_CLASSES) + " (repeatable)")
        p.add_argument("--from-report", metavar="FILE", help="read VERDICT: RESULT and FINDINGS: CLASS=COUNT ...")
        p.add_argument("--self", dest="self_review", action="store_true", help="record an implementer's self-review pass")
        p.add_argument("--text-only", action="store_true",
                       help="check PR text, or check a committed delta with --base, --head and --delta-from")
        p.add_argument("--brief", action="store_true", help=argparse.SUPPRESS)
        p.add_argument("--cap", action="store_true", help=argparse.SUPPRESS)
        p.add_argument("--close-and-redesign", action="store_true", help=argparse.SUPPRESS)
        p.add_argument("--base", metavar="SHA", help="full reviewed merge-base")
        p.add_argument("--head", metavar="SHA", help="reviewed commit or tree SHA from git write-tree before full review. For a tree, use --brief with --base")
        p.add_argument("--delta-from", metavar="SHA", help="previous head with a round already recorded on this base")
        p.add_argument("--rebase-from", metavar="SHA|BASE..HEAD", help="previous range for a range-diff review (combine with --delta-from REBASED_SHA to review a fix on top)")
        p.add_argument("--merge-from", metavar="SHA|BASE..HEAD", help="previous range for a merge resolution review")
        p.add_argument("--resolves", action="append", default=[], metavar="RUN_ID", help="verified earlier findings (repeatable, same run ID adds resolutions)")
        p.add_argument("--evidence", action="append", default=[], metavar="RESULT", help="command result label or URL (repeatable)")
        p.add_argument("--dirty", action="store_true", help="mark evidence from an uncommitted tree")
        p.add_argument("--reviewer", metavar="P:M@E", help="reviewer's effective instance, model, and effort")
        p.add_argument("--implementer", metavar="MODEL", help="effective implementing model")
        p.add_argument("--report", metavar="URL", help="link to the independent review report")
        p.add_argument("--ledger", help=argparse.SUPPRESS)
    if n == "prod-check":
        p.add_argument("--repo", metavar="DIR", help="checkout with the production policy")
        p.add_argument("--target", required=True, metavar="PATH_OR_HOST", help="production path or host")
        p.add_argument("--landed", action="store_true", help="verify the change is on the fetched default branch")
        p.add_argument("--revision", default="HEAD", metavar="SHA", help="landed commit to verify (default: HEAD)")
        p.add_argument("--remote", metavar="NAME", help="target remote for the landed revision (default: origin)")
        p.add_argument("--active-incident", metavar="ID", help="active scoped incident named in the plan")
        p.add_argument("--plan-exception", action="store_true", help="the plan records an explicit landing exception")
        p.add_argument("--observation-until", metavar="ISO", help="observation window's end from the plan")
        p.add_argument("--window-approved", action="store_true", help="owner authorized shortening the window")
        p.add_argument("--change-approved", action="store_true", help="owner authorized the production change")
    if n == "report":
        p.add_argument("--repo", metavar="DIR", help="checkout containing the reporting policy")
        p.add_argument("--event", required=True, metavar="ID", help="stable event identifier for deduplication")
        p.add_argument("--kind", required=True, choices=core.REPORT_KINDS)
        p.add_argument("--conversation-language", metavar="TAG", help="language of the owner's messages")
        p.add_argument("--ledger")
        p.add_argument("--plan", metavar="FILE", help="plan file/slug for an update")
        p.add_argument("--item", help="item ID or title for a state change")
        p.add_argument("--state", help="new state to record for the item")


def _ledger_and_policy_options(core, n, p):
    if n == "ledger-check":
        p.add_argument("--repo", metavar="NAME", help="limit the audit to one canonical repo")
        p.add_argument("--repo-dir", metavar="DIR", help="repository policy for daily thresholds")
        p.add_argument("--migrate", action="store_true", help="rewrite mapped repo aliases in the entire ledger")
    if n == "backlog":
        p.add_argument("--repo", required=True, metavar="NAME", help="repository name or alias")
        p.add_argument("--plan", metavar="PLAN", help="limit candidates to a plan file or slug")
        p.add_argument("--ledger", metavar="FILE", help="use a local decision ledger")
        p.add_argument("--plans-dir", metavar="DIR", help="plan files (default: plans/ next to assets.yaml)")
    if n == "retro-check":
        p.add_argument("--repo", required=True, help="repository name, as logged with --repo")
        p.add_argument("--repo-dir", metavar="DIR", help="checkout containing the retro policy")
        modes = p.add_mutually_exclusive_group()
        modes.add_argument("--dispatch", metavar="ITEM", help="check the daily cap and classify paths with the Retro lanes policy")
        modes.add_argument("--file", metavar="GROUP", help="reserve a group or associate its filed issue")
        modes.add_argument("--landing-lane", choices=core.RETRO_LANES, metavar="LANE",
                           help="recheck the lane before landing")
        modes.add_argument("--upstream", metavar="TRACKING-ISSUE", help=argparse.SUPPRESS)
        p.add_argument("--target-repo", metavar="OWNER/REPO", help=argparse.SUPPRESS)
        p.add_argument("--upstream-issue", metavar="URL", help=argparse.SUPPRESS)
        p.add_argument("--base", help="full SHA of the fetched target base for --landing-lane")
        p.add_argument("--head", help="full SHA of the final PR head for --landing-lane")
        p.add_argument("--paths", action="extend", nargs="*", metavar="PATH", help="repo-relative finding paths for --dispatch (empty for pathless findings)")
        p.add_argument("--issue-body", metavar="FILE", help="Markdown for --dispatch or --upstream (see references/improvement.md)")
        p.add_argument("--owner-approved", metavar="EVIDENCE-REF",
                       help="record the owner's approval reference for an owner-decision dispatch")
        p.add_argument("--claim", metavar="ID", help="active session's retro claim")
        p.add_argument("--severity", choices=core.SEVERITIES, help="priority for a new --file reservation")
        filing = p.add_mutually_exclusive_group()
        filing.add_argument("--rows", metavar="N,...", help="ledger line numbers to reserve for a filing group")
        filing.add_argument("--issue", metavar="REF", help="issue actually filed for this reserved group")
        filing.add_argument("--release", action="store_true", help="release a reservation without a filed issue")
        p.add_argument("--closed-issue", metavar="REF", action="append", default=[], help="verified closed issue (repeatable)")
    if n in ("ledger-check", "retro-check"):
        p.add_argument("--plans-dir", metavar="DIR", help="thread snapshots (default: plans/ next to assets.yaml)")
        p.add_argument("--ledger", help=argparse.SUPPRESS if n == "retro-check" else None)
    if n == "policy":
        p.add_argument("--repo", metavar="DIR", help="repository directory (default: the current directory)")
        mode = p.add_mutually_exclusive_group()
        mode.add_argument("--check", action="store_true", help="verify relative links and linked SKILL.md files exist")
        mode.add_argument("--review-required", choices=("yes", "no"), help="print the item publish mode for its review requirement")
        mode.add_argument("--context-tokens", type=int, metavar="N", help="compare observed input tokens with the effective refresh threshold")
        context = p.add_mutually_exclusive_group()
        context.add_argument("--context-window", type=int, metavar="N", help="observed context-window size")
        context.add_argument("--context-model", metavar="MODEL", help="resolve the window from the catalog")


def _exhaust_and_status_options(core, n, p):
    if n in ("exhaust", "status"):
        p.add_argument("provider")
    if n == "exhaust":
        p.add_argument("--run-id", help="identity for deduplicating reports")
        p.add_argument("--ledger", metavar="FILE", help=argparse.SUPPRESS)
        p.add_argument("--repo", metavar="NAME", help="repository name or alias used in the selection ledger")
        p.add_argument("message")
        p.add_argument("--group")
        p.add_argument("--model")
        p.add_argument("--self", dest="is_self", action="store_true", help="orchestrator's own conversation hit quota (uses --coordination)")
        p.add_argument("--schedule", metavar="ID", help="with --self: the recurring supervision schedule to pause on a hold")
        p.add_argument("--coordination", type=int, choices=[0, 1, 2])
        p.add_argument("--complexity", choices=list(core.TIER))
        p.add_argument("--risk", choices=["low", "medium", "high"])
        p.add_argument("--available")
        p.add_argument("--role", choices=list(core.VALID_ROLES))
        p.add_argument("--implementer")
        p.add_argument("--ui", action="store_true")
        p.add_argument("--below-tier", choices=list(core.VALID_BELOW_TIER))
        p.add_argument("--ref")
    if n == "status":
        p.add_argument("state", choices=["ok", "low"])
