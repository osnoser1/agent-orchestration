"""Repository policy fields, defaults, and validators."""

import json
import re
import shlex


POLICY_KEYS = (
    "Implement",
    "Review",
    "PR",
    "Land",
    "High risk",
    "Models",
    "Conversations",
    "Surface",
    "Evidence",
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
    "Review-signal",
    "Review-attest",
    "Prod",
    "Prod-changes",
    "Prod-window-override",
    "Owner-language",
    "Report-acks",
    "Retro",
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


def parse_retro_policy(core, key, raw):
    if key == "Retro land":
        # Existing policies may follow the code span with directions for the verifier.
        match = re.fullmatch(r"`([^`]+)`(?: +[^`]+)?", raw)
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


def policy_bindings(core):
    _NONNEGATIVE_INT = lambda v: core._is_int(v) and 0 <= v <= 2**31 - 1  # noqa: E731 (bounded for timedelta conversions)
    _POSITIVE_INT = lambda v: _NONNEGATIVE_INT(v) and v > 0  # noqa: E731
    _CONTEXT_PERCENT = lambda v: core._is_int(v) and 1 <= v <= 100  # noqa: E731
    _NAMES = lambda v: isinstance(v, list) and all(isinstance(name, str) and re.fullmatch(r"[\w.-]+", name) for name in v)  # noqa: E731
    _LANGUAGE = lambda v: isinstance(v, str) and bool(re.fullmatch(r"[A-Za-z]{2,8}(?:-[A-Za-z0-9]{1,8})*", v))  # noqa: E731
    _RATIO = lambda v: type(v) in (int, float) and 0 <= v <= 1  # noqa: E731
    _ARGV = lambda v: isinstance(v, list) and bool(v) and all(isinstance(arg, str) and arg for arg in v)  # noqa: E731
    _FRICTION_CATEGORY = lambda v: v in core.RETRO_CATEGORIES  # noqa: E731
    _FRICTION_SEVERITY = lambda v: v in core.SEVERITIES  # noqa: E731
    _WORK_TYPE = re.compile(r"[a-z][a-z0-9_-]*")


    def _stall_bounds(value):
        return isinstance(value, dict) and all(
            isinstance(key, str) and _WORK_TYPE.fullmatch(key) and _POSITIVE_INT(minutes)
            for key, minutes in value.items()
        )


    _BOOL = lambda v: isinstance(v, bool)  # noqa: E731
    _RETRY_COUNT = lambda v: core._is_int(v) and v >= 0  # noqa: E731
    _PROCESS_CHOICES = {
        "Rebalance": ("auto", "suggest", "off"),
        "Worker-self-review": ("none", "cheap", "full"),
        "Review-attest": ("reviewer", "orchestrator-with-run-id"),
        "Prod-changes": ("delegate", "direct-on-incident", "ask"),
        "Prod-window-override": ("ask", "allow"),
    }


    def _valid_refusal_patterns(value):
        if not isinstance(value, dict):
            return False
        for key, patterns in value.items():
            if not isinstance(key, str) or not (key == "*" or core.RUN_ID.fullmatch(key)) or not _ARGV(patterns):
                return False
            try:
                for pattern in patterns:
                    re.compile(pattern)
            except re.error:
                return False
        return True


    _BOARD_PREFIXES = {
        "needs-owner": ("needs owner", "needs-owner", "owner decision"),
        "in-progress": ("in progress", "in-progress", "running", "review", "implementing", "queued"),
        "pending": ("pending", "open", "opened", "backlog", "not started", "scheduled", "observing", "waiting", "ready"),
        "done": ("done", "closed", "complete", "completed", "landed", "merged", "cancelled", "canceled", "aborted"),
        "blocked": ("blocked", "failed", "held", "quota"),
    }


    def _forge_repo(value):
        if isinstance(value, str) and re.fullmatch(core._FORGE_REPO_PATTERN, value, re.I) and value.split("/")[1] not in (".", ".."):
            return value.lower()
        return None


    def _valid_state_prefixes(value):
        if not isinstance(value, dict) or not value.keys() <= _BOARD_PREFIXES.keys():
            return False
        if not all(_ARGV(prefixes) and all(p == p.strip() and p.isprintable() and p[0].isalnum() for p in prefixes)
                   for prefixes in value.values()):
            return False
        merged = {**_BOARD_PREFIXES, **value}
        prefixes = [p.casefold() for group in merged.values() for p in group]
        return len(prefixes) == len(set(prefixes))


    _BOARD_OPTIONS = {
        "language": ("en", _LANGUAGE, "language tag"),
        "stale_hours": (24, _POSITIVE_INT, "positive integer"),
        "state_prefixes": ({}, _valid_state_prefixes, "map of item groups to distinct non-empty lists of state prefixes"),
        "default_repo": (None, lambda v: v is None or _forge_repo(v), "owner/repo or null"),
        "reconcile": (False, _BOOL, "boolean"),
        "forge_cache_ttl_seconds": (1800, _NONNEGATIVE_INT, "non-negative integer"),
        "forge_batch_size": (100, _POSITIVE_INT, "positive integer"),
        "forge_timeout_seconds": (10, _POSITIVE_INT, "positive integer"),
        "nudge_timezone": ("UTC", core._timezone_valid, "local or an IANA time zone"),
        "close_after_days": (2, _NONNEGATIVE_INT, "non-negative integer"),
        "thread_id_max_chars": (200, _POSITIVE_INT, "positive integer"),
    }

    def _review_harness_scopes(value):
        return isinstance(value, dict) and all(
            isinstance(name, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", name)
            and isinstance(options, dict) and set(options) == {"cross_family_high_risk"}
            and _BOOL(options["cross_family_high_risk"])
            for name, options in value.items()
        )


    _PROCESS_MAPS = {
        "Context": {"refresh_tokens": lambda v: v is None or _POSITIVE_INT(v),
                    "refresh_percent": lambda v: v is None or _CONTEXT_PERCENT(v)},
        "Usage": {"flag_unapproved_fast": _BOOL},
        "Ledger": {"daily_min_ratio": _RATIO, "daily_min_baseline_rows": _POSITIVE_INT, "daily_timezone": core._timezone_valid,
                   "friction_default_category": _FRICTION_CATEGORY, "friction_default_severity": _FRICTION_SEVERITY,
                   "usage_enabled": _BOOL, "usage_source_bytes": _POSITIVE_INT, "usage_max_rows": _POSITIVE_INT},
        "Tick": {"interval_minutes": _POSITIVE_INT, "jitter_seconds": _NONNEGATIVE_INT, "stall_minutes": _POSITIVE_INT,
                 "stall_minutes_by_work_type": _stall_bounds, "max_quiet_ticks": _POSITIVE_INT,
                 "pr_hold_hours": _POSITIVE_INT, "signal_timeout_seconds": _POSITIVE_INT, "signals": _NAMES},
        "Board": {key: valid for key, (_, valid, _) in _BOARD_OPTIONS.items()},
        "Supervision": {"report_progress": ("on-state-change", "always").__contains__},
        "Release": {"notify": ("active-only", "all", "none").__contains__},
        "Surface": {key: _BOOL if isinstance(default, bool) else _POSITIVE_INT
                    for key, default in core.SURFACE_DEFAULTS.items()},
        "Review-options": {"max_rounds": _POSITIVE_INT, "stop_on_regression": _BOOL,
                           "after_cap_blocking": core._review_blocking_classes,
                           "after_cap_nonblocking": core._review_nonblocking_classes, "max_self_passes": _RETRY_COUNT,
                           "cross_family_high_risk": _BOOL, "allow_authorized_exception": _BOOL, "by_harness": _review_harness_scopes},
        "Refusal": {"retries": _RETRY_COUNT, "reword_first": _BOOL, "max_families": _POSITIVE_INT},
        "Retro": {"gate_manual_clear_ratio": _RATIO, "gate_min_resolved": _POSITIVE_INT, "max_groups_per_day": _POSITIVE_INT, "min_gap_hours": lambda v: _RETRY_COUNT(v) and v <= 2**31 - 1,
                  "bypass_severity": lambda v: isinstance(v, str) and v in core.RETRO_BYPASS},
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
        "_NAMES": _NAMES,
        "_LANGUAGE": _LANGUAGE,
        "_RATIO": _RATIO,
        "_ARGV": _ARGV,
        "_FRICTION_CATEGORY": _FRICTION_CATEGORY,
        "_FRICTION_SEVERITY": _FRICTION_SEVERITY,
        "_WORK_TYPE": _WORK_TYPE,
        "_stall_bounds": _stall_bounds,
        "_BOOL": _BOOL,
        "_RETRY_COUNT": _RETRY_COUNT,
        "_PROCESS_CHOICES": _PROCESS_CHOICES,
        "_valid_refusal_patterns": _valid_refusal_patterns,
        "_BOARD_PREFIXES": _BOARD_PREFIXES,
        "_forge_repo": _forge_repo,
        "_valid_state_prefixes": _valid_state_prefixes,
        "_BOARD_OPTIONS": _BOARD_OPTIONS,
        "_review_harness_scopes": _review_harness_scopes,
        "_PROCESS_MAPS": _PROCESS_MAPS,
        "_process_option": _process_option,
    }
