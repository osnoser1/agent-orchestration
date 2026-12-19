"""Repository policy fields, defaults, and validators."""

from functools import partial
import json
import re
import shlex


POLICY_KEYS = (
    "Implement",
    "Review",
    "PR",
    "Land",
    "Merge-queue",
    "Merged-result check",
    "Merged-result env",
    "High risk",
    "Models",
    "Conversations",
    "Surface",
    "Evidence",
    "Verification",
    "Checkpoints",
    "Known failures",
    "Retro land",
    "Retro lanes",
    "Repo-name",
    "Ledger",
    "Usage",
    "Context",
    "Tick",
    "Board",
    "Supervision",
    "Release",
    "Review-options",
    "Refusal",
    "Review-skip",
    "Rebalance",
    "Worker-self-review",
    "Publish-mode",
    "Review-signal",
    "Review-attest",
    "Prod",
    "Prod-remote",
    "Prod-changes",
    "Prod-window-override",
    "Owner-language",
    "Report-acks",
    "Retro",
    "Worktrees",
    "Priority",
)
POLICY_KEY_MAP = {k.lower(): k for k in POLICY_KEYS}
REVIEW_GATE_FIELDS = ("Review-signal", "Review-attest", "Review-options")
_POLICY_GATE_NAME = (
    r"(?<![a-z0-9])review[\s_*`-]*("
    + "|".join(re.escape(field.removeprefix("Review-")) for field in REVIEW_GATE_FIELDS)
    + r")(?![a-z0-9])"
)
_POLICY_GATE_MENTION = re.compile(_POLICY_GATE_NAME, re.I)
_POLICY_GATE_DECLARATION = re.compile(r"^\s*(?:\|\s*)?[*_`]*" + _POLICY_GATE_NAME + r"[*_`]*\s*[:|]", re.I)
POLICY_LINK_RE = re.compile(r"!?\[[^\]]*\]\(\s*<?([^)\s>]+)>?(?:\s+\"[^\"]*\")?\s*\)")
POLICY_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")


RETRO_LANES = ("direct", "reviewed-pr", "owner-decision")
RETRO_DEFAULT_LANE = "reviewed-pr"
RETRO_POLICY_FIELDS = ("Retro lanes", "Retro land")
_WORK_TYPE = re.compile(r"[a-z][a-z0-9_-]*")


def parse_retro_policy(core, key, raw):
    if key == "Retro land":
        match = re.fullmatch(r"`([^`]+)`", raw)
        command = match[1].strip() if match else raw
        try:
            argv = shlex.split(command)
        except ValueError:
            return None
        return command if command.isprintable() and "`" not in command and argv and argv[0] else None

    def unique_rules(pairs):
        rules = dict(pairs)
        if len(rules) != len(pairs):
            raise ValueError("duplicate retro lane glob")
        return rules

    try:
        rules = json.loads(raw, object_pairs_hook=unique_rules)
        if not isinstance(rules, dict) or any(lane not in RETRO_LANES for lane in rules.values()):
            return None
        for glob in rules.keys() - {"default"}:
            if not glob or "\\" in glob or not glob.isprintable():
                return None
            matches, _, errors = core._parse_high_risk_field(glob, None, check_fs=False)
            if errors or matches != [{"kind": "glob", "value": glob}]:
                return None
            core._glob_re(glob.removeprefix("./"))
    except (ValueError, re.error, RecursionError):
        return None
    return rules


def _nonnegative_int(core, v):
    # Keep the value bounded for timedelta conversions.
    return core._is_int(v) and 0 <= v <= 2**31 - 1


def _positive_int(core, v):
    return _nonnegative_int(core, v) and v > 0


def _child_health(core, value):
    return value == "off" or (isinstance(value, dict) and
                              all(key in ("window_hours", "cap_closures", "repeat_friction", "escalations") and
                                  _positive_int(core, item) and (key != "repeat_friction" or item >= 2)
                                  for key, item in value.items()))


def _context_percent(core, v):
    return core._is_int(v) and 1 <= v <= 100


def _names(v):
    return isinstance(v, list) and all(isinstance(name, str) and re.fullmatch(r"[\w.-]+", name) for name in v)


def _review_text_path(value):
    return (isinstance(value, str)
            and all(re.fullmatch(r"[\w.-]+", part) and part not in (".", "..")
                    for part in value.rstrip("/").split("/")))


def _language(v):
    return isinstance(v, str) and bool(re.fullmatch(r"[A-Za-z]{2,8}(?:-[A-Za-z0-9]{1,8})*", v))


def _ratio(v):
    return type(v) in (int, float) and 0 <= v <= 1


def _argv(v):
    return isinstance(v, list) and bool(v) and all(isinstance(arg, str) and arg for arg in v)


def _friction_category(core, v):
    return v in core.RETRO_CATEGORIES


def _friction_severity(core, v):
    return v in core.SEVERITIES


def _stall_bounds(core, value):
    return isinstance(value, dict) and all(
        isinstance(key, str) and _WORK_TYPE.fullmatch(key) and _positive_int(core, minutes)
        for key, minutes in value.items()
    )


def _bool(v):
    return isinstance(v, bool)


def _retry_count(core, v):
    return core._is_int(v) and v >= 0


def _valid_refusal_patterns(core, value):
    if not isinstance(value, dict):
        return False
    for key, patterns in value.items():
        if not isinstance(key, str) or not (key == "*" or core.RUN_ID.fullmatch(key)) or not _argv(patterns):
            return False
        try:
            for pattern in patterns:
                re.compile(pattern)
        except re.error:
            return False
    return True


def _forge_repo(core, value):
    if isinstance(value, str) and re.fullmatch(core._FORGE_REPO_PATTERN, value, re.I) and value.split("/")[1] not in (".", ".."):
        return value.lower()
    return None


def _valid_state_prefixes(board_prefixes, value):
    if not isinstance(value, dict) or not value.keys() <= board_prefixes.keys():
        return False
    if not all(_argv(prefixes) and all(p == p.strip() and p.isprintable() and p[0].isalnum() for p in prefixes)
               for prefixes in value.values()):
        return False
    merged = {**board_prefixes, **value}
    prefixes = [p.casefold() for group in merged.values() for p in group]
    return len(prefixes) == len(set(prefixes))


def _cross_family_high_risk(value):
    return _bool(value) or value == "strict"


def _review_harness_scopes(value):
    return isinstance(value, dict) and all(
        isinstance(name, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", name)
        and isinstance(options, dict) and set(options) == {"cross_family_high_risk"}
        and _cross_family_high_risk(options["cross_family_high_risk"])
        for name, options in value.items()
    )


def policy_bindings(core):
    _NONNEGATIVE_INT = partial(_nonnegative_int, core)
    _POSITIVE_INT = partial(_positive_int, core)
    _CONTEXT_PERCENT = partial(_context_percent, core)
    _RATIO = _ratio
    _FRICTION_CATEGORY = partial(_friction_category, core)
    _FRICTION_SEVERITY = partial(_friction_severity, core)
    _RETRY_COUNT = partial(_retry_count, core)
    stall_bounds = partial(_stall_bounds, core)
    valid_refusal_patterns = partial(_valid_refusal_patterns, core)
    forge_repo = partial(_forge_repo, core)

    _PROCESS_CHOICES = {
        "Merge-queue": ("on", "off"),
        "Rebalance": ("auto", "suggest", "off"),
        "Worker-self-review": ("none", "cheap", "full"),
        "Publish-mode": ("draft+hold", "ready+hold", "queue-on-publish"),
        "Review-attest": ("reviewer", "orchestrator-with-run-id"),
        "Prod-changes": ("delegate", "direct-on-incident", "ask"),
        "Prod-window-override": ("ask", "allow"),
    }

    _BOARD_PREFIXES = {
        "needs-owner": ("needs owner", "needs-owner", "owner decision"),
        "in-progress": ("in progress", "in-progress", "running", "review", "implementing", "queued"),
        "pending": ("pending", "open", "opened", "backlog", "not started", "scheduled", "observing", "waiting", "ready"),
        "done": ("done", "closed", "complete", "completed", "landed", "merged", "cancelled", "canceled", "aborted"),
        "blocked": ("blocked", "failed", "held", "quota"),
    }

    valid_state_prefixes = partial(_valid_state_prefixes, _BOARD_PREFIXES)

    _BOARD_OPTIONS = {
        "language": ("en", _language, "language tag"),
        "stale_hours": (24, _POSITIVE_INT, "positive integer"),
        "owner_question_reminder_hours": (24, _POSITIVE_INT, "positive integer"),
        "state_prefixes": ({}, valid_state_prefixes, "map of item groups to distinct non-empty lists of state prefixes"),
        "default_repo": (None, lambda v: v is None or forge_repo(v), "owner/repo or null"),
        "reconcile": (False, _bool, "boolean"),
        "forge_cache_ttl_seconds": (1800, _NONNEGATIVE_INT, "non-negative integer"),
        "forge_batch_size": (100, _POSITIVE_INT, "positive integer"),
        "forge_timeout_seconds": (10, _POSITIVE_INT, "positive integer"),
        "nudge_timezone": ("UTC", core._timezone_valid, "local or an IANA time zone"),
        "close_after_days": (2, _NONNEGATIVE_INT, "non-negative integer"),
        "thread_id_max_chars": (200, _POSITIVE_INT, "positive integer"),
    }

    _PROCESS_MAPS = {
        "Context": {"refresh_tokens": lambda v: v is None or _POSITIVE_INT(v),
                    "refresh_percent": lambda v: v is None or _CONTEXT_PERCENT(v)},
        "Usage": {"flag_unapproved_fast": _bool},
        "Ledger": {"daily_min_ratio": _RATIO, "daily_min_baseline_rows": _POSITIVE_INT, "daily_timezone": core._timezone_valid,
                   "friction_default_category": _FRICTION_CATEGORY, "friction_default_severity": _FRICTION_SEVERITY,
                   "usage_enabled": _bool, "usage_source_bytes": _POSITIVE_INT, "usage_max_rows": _POSITIVE_INT},
        "Tick": {"interval_minutes": _POSITIVE_INT, "jitter_seconds": _NONNEGATIVE_INT, "stall_minutes": _POSITIVE_INT,
                 "stall_minutes_by_work_type": stall_bounds, "max_quiet_ticks": _POSITIVE_INT,
                 "pr_hold_hours": _POSITIVE_INT, "signal_timeout_seconds": _POSITIVE_INT, "signals": _names},
        "Worktrees": {"retire": ("advise", "auto", "off").__contains__,
                      "min_idle_hours": _NONNEGATIVE_INT, "advise_over": _NONNEGATIVE_INT},
        "Board": {key: valid for key, (_, valid, _) in _BOARD_OPTIONS.items()},
        "Supervision": {"report_progress": ("on-state-change", "always").__contains__,
                        "child_health": partial(_child_health, core)},
        "Release": {"notify": ("active-only", "all", "none").__contains__},
        "Surface": {key: _bool if isinstance(default, bool) else _POSITIVE_INT
                    for key, default in core.SURFACE_DEFAULTS.items()},
        "Review-options": {"max_rounds": _POSITIVE_INT, "stop_on_regression": _bool,
                           "round_counting": ("patch", "review").__contains__,
                           "on_cap": lambda value: value in ("final-review", "close-and-redesign", "ask"),
                           "block_followups_before_cap": _bool, "reviewer_runs_ci_suites": _bool,
                           "followup_target": core._sibling_module("orch_review_policy").valid_followup_target,
                           "chain_automatic_merges": _bool,
                           "changelog_fragment_dir": _review_text_path,
                           "text_only_paths": lambda v: isinstance(v, list) and all(map(_review_text_path, v)),
                           "after_cap_blocking": core._review_blocking_classes,
                           "after_cap_nonblocking": core._review_nonblocking_classes, "max_self_passes": _RETRY_COUNT,
                           "cross_family_high_risk": _cross_family_high_risk, "allow_authorized_exception": _bool, "by_harness": _review_harness_scopes},
        "Refusal": {"retries": _RETRY_COUNT, "reword_first": _bool, "max_families": _POSITIVE_INT},
        "Priority": {"enabled": _bool, "default_reach": ("repo", "skill").__contains__,
                     "skill_reach": lambda v: _POSITIVE_INT(v) and v > 1,
                     "thresholds": lambda v: isinstance(v, dict) and v.keys() <= {"P0", "P1", "P2"}
                     and all(type(n) in (int, float) and 0 < n < 1e100 for n in v.values())},
        "Retro": {"advise_on_land": _bool, "advise_on_item_done": _bool, "gate_manual_clear_ratio": _RATIO, "gate_min_resolved": _POSITIVE_INT, "max_groups_per_day": _POSITIVE_INT, "min_gap_hours": lambda v: _RETRY_COUNT(v) and v <= 2**31 - 1,
                  "bypass_severity": lambda v: isinstance(v, str) and v in core.RETRO_BYPASS,
                  "hold_dedupe_minutes": lambda v: _NONNEGATIVE_INT(v) and v <= 2**31 - 1,
                  "cap_exempt_severity": core.RETRO_CAP_EXEMPT.__contains__},
    }

    def _process_option(override, key, value, default, valid=_POSITIVE_INT):
        return override.get(key, value if valid(value) else default)

    return {
        "POLICY_KEYS": POLICY_KEYS,
        "RETRO_POLICY_FIELDS": RETRO_POLICY_FIELDS,
        "RETRO_DEFAULT_LANE": RETRO_DEFAULT_LANE,
        "RETRO_LANES": RETRO_LANES,
        "parse_retro_policy": lambda key, raw: parse_retro_policy(core, key, raw),
        "POLICY_KEY_MAP": POLICY_KEY_MAP,
        "REVIEW_GATE_FIELDS": REVIEW_GATE_FIELDS,
        "_POLICY_GATE_NAME": _POLICY_GATE_NAME,
        "_POLICY_GATE_MENTION": _POLICY_GATE_MENTION,
        "_POLICY_GATE_DECLARATION": _POLICY_GATE_DECLARATION,
        "POLICY_LINK_RE": POLICY_LINK_RE,
        "POLICY_SCHEME_RE": POLICY_SCHEME_RE,
        "_NONNEGATIVE_INT": _NONNEGATIVE_INT,
        "_POSITIVE_INT": _POSITIVE_INT,
        "_CONTEXT_PERCENT": _CONTEXT_PERCENT,
        "_NAMES": _names,
        "_LANGUAGE": _language,
        "_RATIO": _RATIO,
        "_ARGV": _argv,
        "_FRICTION_CATEGORY": _FRICTION_CATEGORY,
        "_FRICTION_SEVERITY": _FRICTION_SEVERITY,
        "_WORK_TYPE": _WORK_TYPE,
        "_stall_bounds": stall_bounds,
        "_BOOL": _bool,
        "_RETRY_COUNT": _RETRY_COUNT,
        "_PROCESS_CHOICES": _PROCESS_CHOICES,
        "_valid_refusal_patterns": valid_refusal_patterns,
        "_BOARD_PREFIXES": _BOARD_PREFIXES,
        "_forge_repo": forge_repo,
        "_valid_state_prefixes": valid_state_prefixes,
        "_BOARD_OPTIONS": _BOARD_OPTIONS,
        "_review_harness_scopes": _review_harness_scopes,
        "_PROCESS_MAPS": _PROCESS_MAPS,
        "_process_option": _process_option,
    }
