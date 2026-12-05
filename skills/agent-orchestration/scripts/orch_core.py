"""Optional, dependency-free helper for the agent-orchestration skill (Python 3.9+).
  orch.py check     [--available provider:model[,...]] [--catalog F] [--assets F] [--now ISO] [--lockfile F]
  orch.py probe     [--fresh] [--provider P] [--low-threshold N] [--exhausted-threshold N] [--available ...] [--assets F] [--now ISO]
  orch.py classify  --size N --uncertainty N --deps N --consequences N --verification N --coordination N [--assets F]
  orch.py surface   [--phases N] [--children N] [--repo NAME] [--expected-hours N] [--stacked] [--owner-steers]
  orch.py [--harness NAME] select --available provider:model[,...] [--role R] [--complexity C --risk R | --coordination 0|1|2]
                    [--ref TEXT] [--implementer M] [--phase plan|review|supervise --current P:M@E] (see select --help)
  orch.py dispatch-check --ref ITEM --expected P:M@E[,TIER]|@RECEIPT [--observed FILE|- | setting flags]
  orch.py launch    <spec> [--harness t3|codex] [--resume UUID] [--available provider:model[,...]] [--no-probe] [--out FILE] [--assets F] [--catalog F] [--now ISO]
  orch.py schedule-codex <resume|board|tick> <unit> [--at ISO | --calendar EXPR] [--spec FILE --session UUID]
  orch.py defer     --ref ITEM [--role implementer|reviewer|orchestrator] [--complexity C --risk R | --coordination 0|1|2]
                    --available ... [--implementer M] [--ui] [--prefer-family F] [--below-tier M]
                    [--pool-busy POOL=N[,...]] [--pool-cap N]
                    [--user-hold --needs N [--after ISO] [--on-recovery]] [--catalog F] [--assets F] [--now ISO]
  orch.py followups [--due] [--add --kind K --ref R --needs N [--after ISO]] [--done R | --stale | --expire | --restore R] [--available ...] [--catalog F] [--assets F] [--now ISO]
  orch.py log       --event select --ref ITEM --complexity C --risk R --provider P --model M --effort E [--service-tier T --requested P:M@E --effective P:M@E]
                    --event complete --ref ITEM [--role R] --outcome O (inherits selection fields from its select)
                    --event friction --ref ITEM --note TEXT [--repo NAME] [--category SLUG] [--severity P0-P3] | --event retro --repo NAME [--repo-dir DIR] [--phase start [--if-due [--closed-issue REF]] | --claim ID [--defer-rows N,...]]
  orch.py usage     --from SOURCE (--run-id ID --role R [--input FILE] | --sessions DIR [--since ISO] | --input FILE)
  orch.py export-sessions --from t3 --out FILE [--state-db FILE]
  orch.py history   [--usage | --context | --gates [--since ISO]] [--ref ITEM] [--last N] [--role implementer|reviewer|orchestrator [--by model,effort]] [--ledger F] [--assets F] [--catalog F]
  orch.py escalate  --role R --ref ITEM --current P:M@E --cause rework|findings|status --available ... [--findings N]
                    [--complexity C --risk R | --coordination 0|1|2] [--implementer P:M] [--approved --to P:M@E] [--dry-run]
                    [--ledger F] [--assets F] [--catalog F] [--now ISO]
  orch.py exhaust   <provider> "<quota error message>" [--group G | --model M]
                    [--self --coordination 0|1|2 --available ... [--schedule ID] | --role orchestrator --coordination 0|1|2 --available ...
                     | --complexity C --risk R --available ... [--role implementer|reviewer] [--implementer M]]
                    [--catalog F] [--assets F] [--now ISO]
  orch.py status    <provider> ok|low [--assets F] [--now ISO]
  orch.py failure   "<error text>" --ref ITEM [--provider P --model M --run-id ID] [--known REGEX=>ACTION ...] [--repo DIR] [--ledger F]
  orch.py scope     --base REF [--max-files N] [--max-lines N] [--expect GLOB ...] [--repo DIR]
  orch.py land-check --ref R --risk low|medium|high [--base SHA [--head SHA]] [--available ...]
  orch.py policy    [--repo DIR] [--check | --context-tokens N] [--catalog F] [--assets F]
  orch.py item      <plan> <id-or-title> [--state STATE] | item sync <plan> [--apply] | item handoff <plan>
  orch.py decide    <plan> <id> "<decision>" [--source THREAD]
  orch.py plan      close <plan> --note TEXT | plan reopen <plan> | orch.py plan-check <plan.md> [--max-lines N] [--max-kb N]
  orch.py ledger-check [--repo NAME] [--repo-dir DIR] [--migrate] [--plans-dir DIR] [--ledger F] [--assets F] [--now ISO]
  orch.py retro-check --repo NAME [--dispatch ITEM | --file GROUP --claim ID [--rows N,... | --issue REF | --release]]
  orch.py snapshot  --from t3|codex <input>... [--out F]
  orch.py tick      <plan.threads.json> [--repo DIR] [--assets F] [--now ISO] | [--plans-dir DIR] (--snapshot F | --from t3|codex <input>...) [--mine THREAD]
  orch.py rebalance <plan.threads.json> --available provider:model[,...] [--repo DIR]
  orch.py review-round --ref ITEM [--run-id ID --result RESULT --base SHA --head SHA --evidence RESULT | --self --run-id ID | --text-only]
  orch.py prod-check --target PATH_OR_HOST [--landed | --active-incident ID | --plan-exception] [--observation-until ISO]
  orch.py report    --event ID --kind update|ack|resource-release|no-reply [--conversation-language TAG]
  orch.py board     [--mine THREAD] [--plans-dir DIR] [--publish F] [--json] [--repo DIR] [--assets F] [--now ISO]
Exit codes (only the final `action:` line carries the decision):
  0  ok;  1  validation or invocation error
  2  no candidate meets the required tier (select / exhaust with selection args), no reviewer is usable, or no higher rung (escalate)
  3  quota, escalation, conversation authorization, landing or production hold, or a dispatch mismatch
  4  quota hit (probe >= exhausted_threshold, or select / exhaust found only exhausted providers)
  5  defer refused: a usable model exists (dispatch or stage now)
Output caps lists at 10 by default. Use `--full` for every detail. `<command> --help` shows one example (tests/test_output_contract.py).
"""
import argparse, fnmatch, glob, hashlib, json, os, re, shutil, subprocess, sys, tempfile
from collections import Counter
from statistics import median
from difflib import SequenceMatcher, get_close_matches
import io
import posixpath
from pathlib import Path
import shlex
import stat
import uuid
from collections import Counter
from contextlib import contextmanager, redirect_stderr, suppress
from datetime import datetime, timedelta, timezone, date
from functools import lru_cache
from importlib.util import module_from_spec, spec_from_file_location
from typing import Literal, NamedTuple, Optional, TypedDict
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

HERE = os.path.dirname(os.path.abspath(__file__))
DEF_CATALOG = os.path.join(HERE, "..", "catalog.yaml")
ANTHROPIC_USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
DEFAULT_LOW_THRESHOLD = 85
DEFAULT_EXHAUSTED_THRESHOLD = 98
DEFAULT_LAND_HOLD_HOURS = 4
USAGE_SOURCE_BYTES = 64 * 1024 * 1024
USAGE_MAX_ROWS = 10000
USAGE_LIVE_SECONDS = 300
CONTEXT_UNKNOWN_WINDOW_RATIO = 0.5
PACE_MIN_USED = 25
PACE_MARGIN = 1.5
SHORT_RESET_WAIT = timedelta(minutes=90)
WINDOW_RESET_TOLERANCE = timedelta(minutes=2)
DEFAULT_RELATIVE_RESET_LAG_MINUTES = 60
VALID_UI_FALLBACK = ("proceed", "defer", "ask")
VALID_BELOW_TIER = ("stage", "wait", "proceed")
VALID_PAY_PER_USE = ("never", "ask")
VALID_NEW_CONVERSATIONS = ("ask", "allow")
VALID_DESIGN_CHECKPOINTS = ("ask", "delegate")
LOG_EVENTS = ("select", "complete", "friction", "retro")
SERVICE_TIERS = ("default", "fast")
SERVICE_TIER_POLICIES = (*SERVICE_TIERS, "fast-when-approved")
VALID_OUTCOMES = ("ok", "failed", "quota", "stall", "rework", "incomplete")
VALID_SURFACES = ("subagent", "conversation")
VALID_ROLES = ("implementer", "reviewer", "orchestrator")
DEFAULT_SELECT_ROLE = "implementer"
DEFAULT_REFUSAL_ROLE = "reviewer"
DEFAULT_GITHUB_MERGE_METHOD = "squash"
DEFAULT_PLAN_CLOSE_OUTCOME = "done"
DEFAULT_REVIEW_RESULT = "findings"
VALID_CAUSES = ("rework", "findings", "status")  # quality-escalation triggers (references/escalation.md)
VALID_PHASES = ("plan", "review", "supervise")  # orchestrator per-phase effort (references/orchestrator.md)
ORCH_TIERS_DEFAULT = {0: "T1", 1: "T2", 2: "T3"}
ORCH_EFFORTS = ("none", "low", "medium", "high")
RUBRIC_KEYS = ("size", "uncertainty", "deps", "consequences", "verification", "coordination")
LAUNCH_KEYS = ("version", "role", "title", "repo", "brief", "rubric", "ladder", "implementer", "available", "workspace", "caps", "plan", "multi_item")
EFFORT_KEY_PREFIXES = (("claudeAgent", "effort"), ("codex", "reasoningEffort"), ("antigravity", "thought_level"))
VALID_FAILURE_CLASSES = ("quota", "infra", "refusal", "context-cap", "tool", "unknown")
RETRY_CLASSES = ("context-cap", "tool", "unknown")  # the only classes that count toward the retry limit
MAX_RETRIES = 2
VALID_FOLLOWUP_KINDS = ("ui-review", "preferred-review", "resume")
RESUME_MARGIN = timedelta(minutes=2)
STALE_INSTALL_DAYS = 7
RETRO_CATEGORIES = ("navigation", "automated-checks", "coding-standards", "agents-md", "tool-economy", "no-ops", "information-access", "refusal", "unknown")
FRICTION_ALIASES = {"instructions": "agents-md"}
FAILURE_CATEGORIES = {"infra": "no-ops", "tool": "tool-economy", "refusal": "refusal"}
CONTEXT_REFRESH_PERCENT = 75
EARLY_HANDBACK_LIMIT = 2
EARLY_HANDBACK_WINDOW_HOURS = 24
SEVERITIES = ("P0", "P1", "P2", "P3")
RETRO_MIN_ROWS = 3  # minimum new friction rows when the configured severity bypass does not apply
RETRO_DAILY_CAP = 3  # default shared filing and dispatch cap per repo
RETRO_START_TIMEOUT = timedelta(hours=6)
NOTE_MAX = 160
SURFACE_DEFAULTS = {
    "delegate_high_risk": False,
    "orchestrator_min_phases": 3,
    "orchestrator_min_children": 4,
    "orchestrator_min_hours": 4,
    "orchestrator_on_stacked": True,
    "orchestrator_on_other_repo": True,
    "orchestrator_on_owner_steers": True,
}
CONVERSATION_RULES = ("owner-steers", "other-repo", "stacked", "phases", "children", "hours")
SURFACE_RULES = (*CONVERSATION_RULES, "bounded-work", "harness")
PREFERENCE_KEYS = (
    "surface.orchestrator_min_phases", "surface.orchestrator_min_children", "surface.orchestrator_min_hours",
    "surface.delegate_high_risk", "surface.orchestrator_on_stacked", "surface.orchestrator_on_other_repo", "surface.orchestrator_on_owner_steers",
    "approved_emergency", "approved_fast", "below_tier", "design_checkpoints", "dispatch.verify", "escalation.findings", "escalation.max",
    "context.refresh_tokens", "context.refresh_percent", "evidence", "exhausted_threshold", "implementer_family", "land_hold_hours", "low_threshold", "new_conversations",
    "orchestrator.defaults", "orchestrator.ladder", "orchestrator.max_effort", "orchestrator.max_escalations",
    "orchestrator.phase_effort", "orchestrator.tiers", "orchestrator.unflagged_findings", "pay_per_use", "tier_floors",
    "ui_fallback", "usage_cache_ttl_seconds", "usage.flag_unapproved_fast",
    "workspace.root", "workspace.pr_commands", "workspace.branch_prefix", "workspace.base",
    "board.language", "board.stale_hours", "board.state_prefixes", "board.default_repo", "board.reconcile",
    "board.forge_cache_ttl_seconds", "board.forge_batch_size", "board.forge_timeout_seconds", "board.nudge_timezone", "board.thread_id_max_chars", "ledger.repo_aliases", "review.max_rounds", "tick.interval_minutes",
    "tick.max_quiet_ticks", "tick.pr_hold_hours", "tick.signal_timeout_seconds", "tick.signals", "tick.stall_minutes",
    "tick.stall_minutes_by_work_type",
    "ledger.daily_min_baseline_rows", "ledger.daily_min_ratio", "ledger.daily_timezone", "tick.jitter_seconds",
    "ledger.friction_default_category", "ledger.friction_default_severity", "ledger.rotate_bytes",
    "ledger.usage_enabled", "ledger.usage_source_bytes", "ledger.usage_max_rows",
    "ledger.usage_live_seconds", "ledger.context_unknown_window_ratio", "ledger.session_export_skip_ratio",
    "history.quality_window_minutes", "history.quality_min_turns", "history.quality_signals", "history.quality_events",
    "select.early_handback_limit", "select.early_handback_window_hours",
    "rebalance", "refusal.retries", "refusal.reword_first", "refusal.max_families", "refusal.patterns", "refusal.text_patterns", "review.attest", "review.signal", "review.stop_on_regression", "worker_self_review",
    "review.after_cap_blocking", "review.after_cap_nonblocking", "review.max_self_passes",
    "review.cross_family_high_risk", "review.allow_authorized_exception", "review.authorized_exceptions", "review.legacy_item_refs",
    "owner_language", "prod_changes", "prod_window_override", "report_acks",
    "retro.gate_manual_clear_ratio", "retro.gate_min_resolved", "retro.bypass_severity", "retro.max_groups_per_day", "retro.min_gap_hours",
    "relative_reset_lag_minutes", "quota_reset_timezone",
    "board.close_after_days", "supervision.report_progress", "release.notify", "followups.expire_after_days",
)
QUALITY_CLAIM_EVENTS = ("stalled-tick", "board-nudge")
NON_ATTEMPT_EVENTS = (*QUALITY_CLAIM_EVENTS, "escalate", "friction", "retro", "dispatch", "dispatch-check", "filing", "review-round", "self-review", "report", "implementation", "usage", "gate")
REVIEW_RESULTS = ("clean", "findings", "regression", "design-gap")
REVIEW_BLOCKING_CLASSES = ("regression-vs-base", "security", "data-loss")
REVIEW_NONBLOCKING_CLASSES = ("follow-up", "accepted-risk")
REVIEW_FINDING_CLASSES = (*REVIEW_BLOCKING_CLASSES, *REVIEW_NONBLOCKING_CLASSES, "other")
REPORT_KINDS = ("update", "ack", "resource-release", "no-reply")
RETRO_BYPASS = {"off": 0, "critical": 1, "high": 2, "medium": 3, "low": 4}
COMMIT_SHA = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
RUN_ID = re.compile(r"[A-Za-z0-9._:/-]+")
POOL_ID = re.compile(r"[A-Za-z0-9._/-]+")
APPROVAL_RESET = re.compile(r"reset(?::[A-Za-z0-9][A-Za-z0-9_-]*)?")


def def_assets():
    return os.environ.get("AGENT_ORCHESTRATION_ASSETS") or os.path.expanduser(
        "~/.config/agent-orchestration/assets.yaml"
    )


def def_ledger(assets_path=None):
    ap = assets_path or def_assets()
    return os.path.join(os.path.dirname(os.path.abspath(ap)), "ledger.jsonl")


def _opt_str(a, name, default=None):
    v = getattr(a, name, None)
    return v if isinstance(v, str) else default


def _opt_bool(a, name, default=False):
    v = getattr(a, name, default)
    return v if isinstance(v, bool) else default


def _opt_list(a, name):
    value = getattr(a, name, None)
    return value if isinstance(value, list) else []


def _opt_int(a, name, default=None):
    v = getattr(a, name, None)
    return v if (isinstance(v, int) and not isinstance(v, bool)) else default


def _opt_num(a, name, default=None):
    v = getattr(a, name, None)
    return v if (isinstance(v, (int, float)) and not isinstance(v, bool)) else default


# ---------- output contract (tests/test_output_contract.py is the source of truth) ----------
# Compact by default: one `action:` or `ok:` line, repeated notes grouped by reason, lists capped at CAP.
# `--full` prints every detail line and removes the caps.
CAP = 10
_FULL = False
PROVIDER_LEVEL_NOTES = (  # notes about a whole provider: group by provider; any other note names its model
    "provider exhausted",
    "pay-per-use/avoid, skipped",
    "previous exhaustion expired -> treating provider as ok",
    "provider low (blocked by pre-flight threshold)",
)


def _begin(a):
    """Read `--full` once per command; helpers below read the module flag."""
    global _FULL
    _FULL = _opt_bool(a, "full")
    return _FULL


def _more(n):
    return f"… {n} more (rerun with --full)"


def _capped(items, limit=CAP):
    """`items` limited to `limit` (default CAP) unless --full, plus a trailing `… N more` entry when some were cut."""
    items = list(items)
    if _FULL or len(items) <= limit:
        return items
    return items[:limit] + [_more(len(items) - limit)]


def _detail(text):
    """Print a line only under --full."""
    if _FULL:
        print(text)


def _note_lines(notes):
    """`note:` lines for select's candidate notes: grouped by reason (compact) or one per candidate (--full)."""
    if _FULL:
        return ["  note: " + n for n in notes]
    groups = {}
    for n in notes:
        pair, sep, reason = n.partition(": ")
        if not sep:
            pair, reason = "", n
        label = pair.partition(":")[0] if reason in PROVIDER_LEVEL_NOTES else pair
        counts = groups.setdefault(reason, {})
        counts[label] = counts.get(label, 0) + 1
    lines = []
    for reason, counts in groups.items():
        items = [f"{k} ({v})" if v > 1 else k for k, v in counts.items() if k]
        lines.append(f"note: {reason}" + (": " + ", ".join(_capped(items)) if items else ""))
    return _capped(lines)


def _print_notes(notes):
    for line in _note_lines(notes):
        print(line)


def _due_line(fu, usable, need):
    return (
        f"followup due: [{fu.get('kind', 'review')}] {fu.get('ref', '')} "
        f"(needs {need}; usable via {', '.join(usable)})"
    )


# ---------- mini YAML: block maps, '- ' lists of maps, one-line {..} / [..], # comments ----------
def _strip(line):
    out, q = [], None
    for i, c in enumerate(line):
        if q:
            if c == q:
                q = None
        elif c in "\"'" and (i == 0 or line[i - 1] in " [{,:"):
            q = c
        elif c == "#" and (i == 0 or line[i - 1] == " "):
            break
        out.append(c)
    return "".join(out).rstrip()


def _scalar(s):
    s = s.strip()
    if s == "" or s in ("null", "~"):
        return None
    if s[0] in "\"'" and s[-1] == s[0] and len(s) > 1:
        return s[1:-1]
    if s in ("true", "false"):
        return s == "true"
    if re.fullmatch(r"-?\d+", s):
        return int(s)
    if re.fullmatch(r"-?\d+\.\d+", s):
        return float(s)
    return s


def _split(s):
    parts, depth, cur, q = [], 0, "", None
    for c in s:
        if q:
            cur += c
            if c == q:
                q = None
        elif c in "\"'":
            q = c
            cur += c
        elif c in "[{":
            depth += 1
            cur += c
        elif c in "]}":
            depth -= 1
            cur += c
        elif c == "," and depth == 0:
            parts.append(cur)
            cur = ""
        else:
            cur += c
    if cur.strip():
        parts.append(cur)
    return parts


def _split_kv(p):
    q = None
    for i, c in enumerate(p):
        if q:
            if c == q:
                q = None
        elif c in "\"'":
            q = c
        elif c == ":":
            return p[:i], p[i + 1 :]
    return p, ""


def _unquote_key(k):
    k = k.strip()
    return k[1:-1] if len(k) > 1 and k[0] in "\"'" and k[-1] == k[0] else k


def _value(s):
    s = s.strip()
    if s.startswith("{") and s.endswith("}"):
        d = {}
        for p in _split(s[1:-1]):
            k, v = _split_kv(p)
            d[_unquote_key(k)] = _value(v)
        return d
    if s.startswith("[") and s.endswith("]"):
        return [_value(p) for p in _split(s[1:-1])]
    return _scalar(s)


def load_yaml(text):
    lines = []
    for raw in text.splitlines():
        l = _strip(raw)
        if l.strip():
            lines.append((len(l) - len(l.lstrip(" ")), l.strip()))

    def block(i, ind):
        if lines[i][1].startswith("- "):
            res = []
            while i < len(lines) and lines[i][0] == ind and lines[i][1].startswith("- "):
                body = lines[i][1][2:]
                lines[i] = (ind + 2, body)
                if re.match(r"^[^\s\"'{\[][^:]*:(\s|$)", body):
                    v, i = block(i, ind + 2)
                else:
                    v, i = _value(body), i + 1
                res.append(v)
            return res, i
        d = {}
        while i < len(lines) and lines[i][0] == ind and not lines[i][1].startswith("- "):
            k, v = _split_kv(lines[i][1])
            k, v = _unquote_key(k), v.strip()
            i += 1
            if v == "":
                if i < len(lines) and lines[i][0] > ind:
                    d[k], i = block(i, lines[i][0])
                elif i < len(lines) and lines[i][0] == ind and lines[i][1].startswith("- "):
                    d[k], i = block(i, ind)
                else:
                    d[k] = None
            else:
                d[k] = _value(v)
        return d, i

    return block(0, lines[0][0])[0] if lines else {}


def load_file(path):
    with open(path, encoding="utf-8") as f:
        return load_yaml(f.read())


def _preference(assets, key, default=None):
    if key not in PREFERENCE_KEYS:
        raise KeyError(f"unregistered preference {key!r}")
    return _preference_value(assets, key, default)


def _preference_value(assets, key, default=None):
    value = assets
    for part in ("preferences", *key.split(".")):
        if not isinstance(value, dict) or part not in value:
            return default
        value = value[part]
    return value


def _invalid_preference_namespaces(assets):
    paths = {key.rsplit(".", i)[0] for key in PREFERENCE_KEYS for i in range(1, key.count(".") + 1)}
    return [path for path in sorted(paths) if (v := _preference_value(assets, path)) is not None and not isinstance(v, dict)]


def _map(value):
    return value if isinstance(value, dict) else {}


class _AssetsReadError(Exception):
    pass


class _AssetsProviderLayoutError(ValueError):
    pass


class _AssetsChoiceError(Exception):
    pass


def _print_assets_choice_errors(path, errors):
    for error in errors:
        print(f"error: {error}")
    print(f"error: {len(errors)} problem(s); action: fix {path} and rerun")


def _provider_choice_errors(path, assets):
    providers = _map(assets).get("providers")
    if not isinstance(providers, list):
        return
    fields = {
        "policy": ("normal", (*POLICY, "avoid")),
        "status": ("ok", ("ok", "low", "exhausted")),
        "service_tier": ("default", SERVICE_TIER_POLICIES),
    }
    for index, provider in enumerate(providers):
        if not isinstance(provider, dict):
            continue
        key = provider.get("id", index)
        for field, (default, choices) in fields.items():
            value = provider.get(field, default)
            if value not in choices:
                yield f"{path}: providers[{key}].{field}: {value!r} not in {'|'.join(choices)}"
        groups = provider.get("groups")
        if isinstance(groups, list):
            for group in groups:
                if isinstance(group, dict) and group.get("name"):
                    status = group.get("status", "ok")
                    choices = fields["status"][1]
                    if status not in choices:
                        yield f"{path}: providers[{key}].groups[{group['name']}].status: {status!r} not in {'|'.join(choices)}"


def _read_assets(path, *, validate=False):
    try:
        assets = load_file(path)
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeError) as exc:
        raise _AssetsReadError(path) from exc
    if validate:
        errors = list(_provider_choice_errors(path, assets))
        if errors:
            raise _AssetsChoiceError(path, errors)
    return assets


_CURRENT_HARNESS = None


@lru_cache(maxsize=1)
def _harness_config():
    spec = spec_from_file_location("orch_harness", os.path.join(HERE, "orch_harness.py"))
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@lru_cache(maxsize=1)
def _usage_module():
    spec = spec_from_file_location("orch_usage", os.path.join(HERE, "orch_usage.py"))
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _asset_view(raw):
    raw = _map(raw)
    providers = raw.get("providers")
    if _CURRENT_HARNESS or "harnesses" in raw or (isinstance(providers, list) and any("aliases" in _map(p) for p in providers)):
        return _harness_config().effective_assets(raw, _CURRENT_HARNESS)
    return raw


def _assets_at(path, *, validate=False):
    return _asset_view(_read_assets(path, validate=validate))


def _pool_id(assets, pid):
    canonical = getattr(assets, "canonical_provider", None)
    return canonical(pid) if canonical else pid


def _harness_offers(assets, available):
    scope = getattr(assets, "offers", None)
    return scope(available) if scope else list(available)


def _provider_config(assets, pid):
    pid = _pool_id(assets, pid)
    return next((p for p in (assets or {}).get("providers") or [] if _map(p).get("id") == pid), {})


def _atomic_text(path, text, *, mode=None):
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(os.path.abspath(path)), prefix=".orch-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(text)
        if mode is not None:
            os.chmod(tmp, mode)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


@contextmanager
def _file_lock(path):
    # A process exit releases the OS lock, including when an atomic replace fails.
    while True:
        with open(path, "a+b") as lock:
            if os.name == "nt":
                import msvcrt
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
            else:
                import fcntl
                fcntl.flock(lock, fcntl.LOCK_EX)
                # A closed tick can retire the POSIX lock while a caller is waiting on its inode.
                try:
                    if not os.path.samestat(os.fstat(lock.fileno()), os.stat(path)):
                        continue
                except FileNotFoundError:
                    continue
            yield
            return


# ---------- model data ----------
COST = {"cheap": 0, "normal": 1, "expensive": 2, "emergency": 3}
POLICY = {"ending": 0, "spend-first": 1, "normal": 2, "preserve": 3}
STATUS_RANK = {"ok": 0, "low": 1, "exhausted": 2}
FLOORS = {"T1": 20, "T2": 40, "T3": 50, "T4": 57}
EFFORT_ORDER = {"none": 0, "low": 1, "medium": 2, "high": 3, "xhigh": 4, "max": 5, "ultra": 6}
_WINDOW_ALIAS = {"weekly": "7d", "seven_day": "7d", "five_hour": "5h", "5h": "5h", "7d": "7d"}
WINDOW_DURATIONS = {"session": "5h", "daily": "1d"}
TIER = {
    "trivial": {"low": "T1", "medium": "T1", "high": "T2"},
    "standard": {"low": "T2", "medium": "T2", "high": "T3"},
    "hard": {"low": "T3", "medium": "T3", "high": "T4"},
    "frontier": {"low": "T4", "medium": "T4", "high": "T4"},
}
norm = lambda s: re.sub(r"[^a-z0-9]+", "-", str(s).lower()).strip("-")


def get_now(iso_arg=None):
    base = datetime.now(timezone.utc).astimezone()
    if not iso_arg:
        return base
    parsed = parse_time(iso_arg, base)
    return parsed if parsed else base


def parse_time(s, now):
    if s is None:
        return None
    if isinstance(s, (date, datetime)):
        s = str(s)
    text = str(s).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        try:
            d = date.fromisoformat(text)
            return datetime(d.year, d.month, d.day, 23, 59, 59, tzinfo=now.tzinfo)
        except ValueError:
            return None
    try:
        d = datetime.fromisoformat(text)
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=now.tzinfo)


def parse_cadence_or_time(val, now):
    if val is None:
        return None
    s = str(val).strip()
    if not s:
        return None
    dt = parse_time(s, now)
    if dt:
        return dt
    low = s.lower()
    cadences = {
        "session": timedelta(hours=5),
        "5h": timedelta(hours=5),
        "daily": timedelta(days=1),
        "24h": timedelta(days=1),
        "weekly": timedelta(days=7),
        "7d": timedelta(days=7),
        "monthly": timedelta(days=30),
        "30d": timedelta(days=30),
    }
    if low in cadences:
        return now + cadences[low]
    return None


def _window_label(label):
    label = str(label or "").strip().lower()
    return _WINDOW_ALIAS.get(label, WINDOW_DURATIONS.get(label, label))


def _window_seconds(label, reset):
    label = _window_label(label)
    if label == "monthly":
        if reset is None or (reset.year == 1 and reset.month == 1):
            return None
        previous = reset.replace(day=1) - timedelta(days=1)
        start = previous.replace(day=min(reset.day, previous.day))
        return reset.timestamp() - start.timestamp()
    match = re.fullmatch(r"([1-9][0-9]{0,5})([mhdw])", label)
    if not match:
        return None
    count, unit = match.groups()
    return int(count) * {"m": 60, "h": 3600, "d": 86400, "w": 604800}[unit]


def _sampled_windows(scope):
    windows = scope.get("windows")
    return [w for w in windows if isinstance(w, dict)] if isinstance(windows, list) else []


def _window_active(window, now):
    reset = parse_time(window.get("resets_at"), now)
    return reset is None or reset > now


def _window_usage(window):
    used = window.get("used_percent")
    return used if isinstance(used, (float, int)) and not isinstance(used, bool) and 0 <= used <= 100 else None


def _window_at_reset(windows, reset, now, relative_lag_minutes=None):
    if reset is None or reset <= now:
        return None
    if relative_lag_minutes:
        matches = [
            window for window in windows
            if (recorded := parse_time(window.get("resets_at"), now)) is not None and recorded > now
            and -relative_lag_minutes * 60 <= (recorded - reset).total_seconds() <= WINDOW_RESET_TOLERANCE.total_seconds()
        ]
        return matches[0] if len(matches) == 1 else None
    closest, closest_gap = None, WINDOW_RESET_TOLERANCE
    for window in windows:
        recorded = parse_time(window.get("resets_at"), now)
        if recorded is None or recorded <= now:
            continue
        gap = abs(recorded - reset)
        if gap < closest_gap or (closest is None and gap == closest_gap):
            closest, closest_gap = window, gap
    return closest


def _confirm_exhausted_window(scope, reset, now, relative_lag_minutes):
    windows = _sampled_windows(scope)
    recorded = windows or ([scope] if scope.get("window") else [])
    matched = _window_at_reset(recorded, reset, now, relative_lag_minutes)
    if matched is None:
        return None, reset
    matched["status"] = "exhausted"
    if relative_lag_minutes is not None:
        reset = parse_time(matched["resets_at"], now)
    return windows, reset


def _scope_exhausted_until(scope, now):
    windows = [w for w in _sampled_windows(scope) if w.get("status") == "exhausted"]
    resets = [parse_time(w.get("resets_at"), now) for w in windows]
    if None in resets:
        return None
    lock = parse_time(scope.get("exhausted_until") or (None if windows else scope.get("resets_at")), now)
    return max(resets + ([lock] if lock else []), default=None)


def _scope_state(scope, now):
    st = scope.get("status", "ok")
    if st == "exhausted":
        until = _scope_exhausted_until(scope, now)
        if until and until <= now:
            low = any(w.get("status") == "low" and _window_active(w, now) for w in _sampled_windows(scope))
            return ("low" if low else "ok"), True
    return st, False


def provider_next_reset(p, now):
    if not p:
        return None
    if p.get("policy") == "ending" and p.get("renews"):
        dt = parse_cadence_or_time(p.get("renews"), now)
        if dt and dt > now:
            return dt
    times = []
    for k in ("resets_at", "resets", "renews"):
        dt = parse_cadence_or_time(p.get(k), now)
        if dt and dt > now:
            times.append(dt)
    return min(times) if times else None


def load_catalog_with_local(catalog_path, assets_path):
    cat = load_file(catalog_path)
    local_path = os.path.join(os.path.dirname(os.path.abspath(assets_path)), "catalog.local.yaml")
    if not os.path.exists(local_path):
        return cat
    loc = load_file(local_path)
    if not isinstance(loc, dict):
        return cat
    merged = dict(cat)
    merged["index_versions"] = {
        **(cat.get("index_versions") or {}),
        **(loc.get("index_versions") or {}),
    }
    if "refusal_patterns" in loc:
        base = dict(_map(cat.get("refusal_patterns")))
        extra = loc["refusal_patterns"]
        if isinstance(extra, dict):
            for key, patterns in extra.items():
                previous = base.get(key, [])
                if isinstance(previous, list) and isinstance(patterns, list) and all(isinstance(p, str) for p in previous + patterns):
                    patterns = list(dict.fromkeys(previous + patterns))
                base[key] = patterns
            merged["refusal_patterns"] = base
        else:
            merged["refusal_patterns"] = extra
    if loc.get("emergency_efforts"):
        merged["emergency_efforts"] = list(
            dict.fromkeys((cat.get("emergency_efforts") or []) + list(loc.get("emergency_efforts") or []))
        )
    if "quirks" in loc:
        merged["quirks"] = {**_map(cat.get("quirks")), **loc["quirks"]} if isinstance(loc["quirks"], dict) else loc["quirks"]
    by_id = {}
    order = []
    for m in (cat.get("models") or []):
        k = norm(m["id"])
        by_id[k] = m
        order.append(k)
    for m in (loc.get("models") or []):
        k = norm(m["id"])
        if k not in by_id:
            order.append(k)
        else:
            prev = by_id[k]
            if "coordinator" in prev and "coordinator" not in m:
                m = {**m, "coordinator": prev["coordinator"]}
        by_id[k] = m
    merged["models"] = [by_id[k] for k in order]
    return merged


def provider_state(assets, pid, now):
    p = _provider_config(assets, pid)
    st, expired = _scope_state(p, now)
    return p, st, expired


def partitions_quota(p):
    """True when the provider's groups split one account into separate pools (Antigravity probe groups).

    Other providers' groups are per-model caps layered on the account-level status
    (seeded by `exhaust --model`), so provider status stays independent of them.
    """
    p = p or {}
    if ((_infer_probe(p) or {}).get("kind")) == "antigravity":
        return True
    return any(isinstance(g, dict) and (g.get("window") or _sampled_windows(g)) for g in (p.get("groups") or []))


def _model_keys(mid, model_obj=None):
    """Normalised spellings of a model: the given id plus the catalog id, name, and aliases."""
    keys = {norm(mid)}
    if isinstance(model_obj, dict):
        for k in [model_obj.get("id"), model_obj.get("name")] + list(model_obj.get("aliases") or []):
            if k:
                keys.add(norm(k))
    return keys


def _catalog_model_resolver(catalog):
    """Resolve each spelling from longest to shortest, returning the model and whether the match was ambiguous."""
    exact = {m["id"]: m for m in (catalog or {}).get("models") or [] if m.get("id")}
    spellings = {}
    for mid, model in exact.items():
        for key in _model_keys(mid, model):
            spellings.setdefault(key, {})[mid] = model

    def resolve(raw, *, allow_prefixes=True):
        raw = raw.strip()
        head = raw.split(maxsplit=1)[0] if raw else ""
        suffixes = (raw[i + 1:] for i, ch in enumerate(head) if ch in ":/") if allow_prefixes else ()
        for spelling in (raw, *suffixes):
            if spelling in exact:
                return exact[spelling], False
            matches = spellings.get(norm(spelling))
            if matches:
                return (next(iter(matches.values())), False) if len(matches) == 1 else (None, True)
        return None, False

    return resolve


def _resolve_offer_model(resolve, mid, pool):
    """Suffix-only matches require a configured pool before they are eligible to dispatch."""
    model, ambiguous = resolve(mid)
    suffix_match = model is not None and resolve(mid, allow_prefixes=False)[0] is None
    return (None if suffix_match and not pool else model), ambiguous, suffix_match


def _catalog_family(catalog, value):
    if not isinstance(value, str) or not (family := value.strip().lower()):
        return None
    families = {str(model.get("family") or "").lower() for model in catalog.get("models") or []}
    return family if family in families else None


def _match_catalog_offer(available, resolve, provider, mid):
    """An exact route, or the single offer of the requested catalog model in this provider."""
    offers = {}
    provider_key = provider.casefold()
    for pair in available:
        advertised, _, raw = pair.partition(":")
        if advertised.casefold() != provider_key:
            continue
        raw = raw.strip()
        if advertised == provider or raw not in offers:
            offers[raw] = pair
    if mid in offers:
        return offers[mid], False
    model, ambiguous = resolve(mid, allow_prefixes=False)
    if not model:
        return None, ambiguous
    matches = [pair for raw, pair in offers.items() if resolve(raw)[0] == model]
    return (matches[0], False) if len(matches) == 1 else (None, len(matches) > 1)


def model_group(p, mid, model_obj=None):
    groups = (p or {}).get("groups")
    if not isinstance(groups, list) or not groups:
        return None
    keys = _model_keys(mid, model_obj)
    for g in groups:
        if not isinstance(g, dict):
            continue
        models = g.get("models")
        if isinstance(models, list) and models:
            if any(norm(gm) in keys for gm in models):
                return g
        elif g.get("name") and norm(g["name"]) in keys:
            return g
    return None


def group_state(g, now):
    return _scope_state(g, now)


def model_lock(g, mid, model_obj, now):
    """`(until, expired)` of the model's own lock in group `g` (`exhaust` on an "individual quota" message), else None."""
    locks = (g or {}).get("exhausted_models")
    if not isinstance(locks, dict):
        return None
    keys = _model_keys(mid, model_obj)
    matches = [parse_time(v, now) for k, v in locks.items() if norm(k) in keys]
    if not matches:
        return None
    valid = [dt for dt in matches if dt is not None]
    until = max(valid) if valid else None
    return until, until is None or until <= now


def _is_lock_carrier(g):
    """A group entry holding only individual-quota locks (no pool data): seeded by `exhaust`, kept by `probe`, never a pool."""
    return isinstance(g, dict) and bool(g.get("exhausted_models")) and not any(
        k in g for k in ("status", "used_percent", "window", "windows", "exhausted_until", "resets_at"))


def _locked(g, mid, model_obj, now):
    """The unexpired individual lock's end time, else None."""
    lock = model_lock(g, mid, model_obj, now) if g is not None else None
    return lock[0] if lock and not lock[1] else None


def candidate_next_reset(p, g, now):
    if not p:
        return None
    if p.get("policy") == "ending" and p.get("renews"):
        dt = parse_cadence_or_time(p.get("renews"), now)
        if dt and dt > now:
            return dt
    if g is None:
        return provider_next_reset(p, now)
    times = []
    for val in (g.get("resets_at"), p.get("resets"), p.get("renews")):
        dt = parse_cadence_or_time(val, now)
        if dt and dt > now:
            times.append(dt)
    return min(times) if times else None


def _emergency_efforts(catalog):
    return set((catalog or {}).get("emergency_efforts", ["max", "ultra"]))


def _parse_approval(entry, key, models, emergency_efforts):
    if isinstance(entry, dict):
        extra = entry.keys() - {"target", "until"}
        if extra:
            raise ValueError("unknown field(s) " + ", ".join(sorted(extra)))
        target, until = entry.get("target"), entry.get("until")
        if "until" in entry and not (isinstance(until, str) and APPROVAL_RESET.fullmatch(until)):
            stamp = until[:-1] + "+00:00" if isinstance(until, str) and until.endswith("Z") else until
            try:
                until = datetime.fromisoformat(stamp)
            except (TypeError, ValueError):
                until = None
            if until is None or until.tzinfo is None:
                raise ValueError("until must be an ISO 8601 timestamp with offset, reset, or reset:<window>")
    else:
        target, until = entry, None
    if not isinstance(target, str):
        raise ValueError("expected a string target")
    if key == "approved_fast":
        if not POOL_ID.fullmatch(target):
            raise ValueError("expected a provider instance ID")
    else:
        mid, _, effort = target.rpartition("@")
        if not (target in models or (mid in models and effort in emergency_efforts)
                or (target.endswith(":*") and POOL_ID.fullmatch(target[:-2]))):
            raise ValueError("expected a catalog model-id, model-id@emergency-effort, or provider-id:*")
    return target, until


def _approval_lists(assets):
    return {
        "approved_emergency": _preference(assets, "approved_emergency", []),
        "approved_fast": _preference(assets, "approved_fast", []),
    }


def _approval_entries(catalog, key, entries):
    if not isinstance(entries, list):
        yield None, None, None, "must be a list of targets or maps with target and optional until"
        return
    if not entries:
        return
    models = {m["id"]: m for m in (catalog or {}).get("models") or [] if isinstance(m, dict) and m.get("id")}
    emergency = _emergency_efforts(catalog)
    for entry in entries:
        try:
            target, until = _parse_approval(entry, key, models, emergency)
        except ValueError as exc:
            yield entry, None, None, f"invalid {entry!r} ({exc})"
            continue
        model = models.get(target.rsplit("@", 1)[0]) if key == "approved_emergency" else None
        yield entry, target, until, model


def _approval_scopes(assets, target, model):
    for pool in (assets or {}).get("providers") or []:
        if not isinstance(pool, dict):
            continue
        groups = [g for g in pool.get("groups") or [] if isinstance(g, dict) and not _is_lock_carrier(g)]
        if model is None:
            if pool.get("id") == _pool_id(assets, target.removesuffix(":*")):
                yield pool
                yield from groups
            continue
        group = model_group(pool, model["id"], model)
        if group is not None and not _is_lock_carrier(group):
            yield group
            if not partitions_quota(pool):
                yield pool
        elif not partitions_quota(pool) and _provider_inferred_family(pool) in (None, model.get("family")):
            yield pool


def _approval_window_key(window):
    return _window_seconds(window, None) or _window_label(window)


def _approval_samples(assets, target, model):
    for scope in _approval_scopes(assets, target, model):
        yield scope
        yield from _sampled_windows(scope)


def _known_approval_window(assets, target, model, window):
    if _window_label(window) in {*_WINDOW_ALIAS.values(), *WINDOW_DURATIONS.values(), "monthly"}:
        return True
    key = _approval_window_key(window)
    return any(_approval_window_key(sample.get("window")) == key for sample in _approval_samples(assets, target, model))


def _approval_reset(assets, target, model, window, now):
    """Find the next observed reset of a grant that probe has yet to bind."""
    label = _approval_window_key(window)
    return min(
        (dt for sample in _approval_samples(assets, target, model)
         if (not label or _approval_window_key(sample.get("window")) == label)
         and (dt := parse_time(sample.get("resets_at"), now)) is not None and dt > now),
        default=None,
    )


def _active_approvals(catalog, assets, key, now):
    # Probe must persist a reset deadline before a grant can authorize dispatch.
    return {
        target for _, target, until, _ in _approval_entries(catalog, key, _approval_lists(assets)[key])
        if target is not None and (until is None or now is not None and isinstance(until, datetime) and now < until)
    }


def _emergency_access(catalog, assets, model, provider, now):
    """Whether a model is eligible and which emergency efforts still need approval."""
    emergency = _emergency_efforts(catalog)
    if model is None:
        return False, emergency
    approved = _active_approvals(catalog, assets, "approved_emergency", now)
    approved_pools = {_pool_id(assets, target.removesuffix(":*")) for target in approved if target.endswith(":*")}
    if model["id"] in approved or (provider and _pool_id(assets, provider) in approved_pools):
        return True, set()
    if model.get("cost") == "emergency":
        return False, emergency
    return True, {e for e in emergency if f"{model['id']}@{e}" not in approved}


def _fast_multiplier(catalog, assets, provider, now):
    pool, _, _ = provider_state(assets, provider, now)
    backend = _map(_infer_probe(pool or {"id": provider})).get("kind")
    quirks = _map((catalog or {}).get("quirks"))
    for key in (provider, _pool_id(assets, provider), backend):
        value = _map(quirks.get(key)).get("fast_quota_multiplier")
        if _valid_fast_multiplier(value):
            return value
    return None


def _provider_quirk(catalog, assets, provider, field, *, backend=None, family=None):
    pool = _provider_config(assets, provider) or {"id": provider}
    backend = backend or _map(_infer_probe(pool)).get("kind")
    quirks = _map(catalog.get("quirks"))
    driver_family = _provider_inferred_family({"id": backend}) if backend else None
    for key in (provider, _pool_id(assets, provider), backend, driver_family, _provider_inferred_family(pool), family):
        values = _map(quirks.get(key))
        if field in values:
            return values[field]
    return None


def _fast_approved(catalog, assets, provider, now=None):
    """Check standing approval alone or include temporary grants valid at now."""
    if _provider_config(assets, provider).get("service_tier") == "fast":
        return True
    return any(_pool_id(assets, provider) == _pool_id(assets, target)
               for target in _active_approvals(catalog, assets, "approved_fast", now))


def _is_fast_tier(catalog, assets, provider, tier, *, backend=None, family=None):
    names = _provider_quirk(catalog, assets, provider, "standard_service_tiers", backend=backend, family=family)
    if not isinstance(tier, str) or not tier.strip():
        return False
    standard = names if isinstance(names, list) else ("default", "standard", "auto")
    return tier.strip().casefold() not in {name.casefold() for name in standard if isinstance(name, str)}


def _native_tier_pools(assets, source):
    pools = [p for p in _map(assets).get("providers") or []
             if _map(_infer_probe(_map(p))).get("kind") == source and _map(p).get("id")]
    return pools or [{"id": source, "probe": {"kind": source}}]


def _native_usage_provider(assets, source, path):
    if source not in ("codex", "claude"):
        return None
    pools = _native_tier_pools(assets, source)
    if len(pools) == 1:
        return pools[0]["id"]
    if path is None and source == "claude":
        path = os.path.join(_harness_config().probe_account_home({}, source), "projects")
    if path:
        path = os.path.realpath(os.path.expanduser(path))
        matches = []
        directory = "sessions" if source == "codex" else "projects"
        for pool in pools:
            home = _harness_config().probe_account_home(_map(_infer_probe(pool)), source)
            root = os.path.realpath(os.path.join(home, directory))
            if path == root or path.startswith(root + os.sep):
                matches.append(pool["id"])
        if len(matches) == 1:
            return matches[0]
    return None


def _configured_codex_tier(handle):
    try:
        import tomllib
    except ImportError:  # Python 3.9–3.10: recognize simple root and profile assignments.
        config, profiles, scope = {}, {}, None
        for line in handle.read().decode("utf-8").splitlines():
            if line.lstrip().startswith("["):
                match = re.fullmatch(r'\s*\[profiles\.(?:"([^"]+)"|([\w-]+))\]\s*(?:#.*)?', line)
                scope = profiles.setdefault(match[1] or match[2], {}) if match else None
                if scope is None:
                    scope = {}
            elif match := re.fullmatch(r"""\s*(profile|service_tier)\s*=\s*(["'])([\w-]+)\2\s*(?:#.*)?""", line):
                (config if scope is None else scope)[match[1]] = match[3]
        config["profiles"] = profiles
    else:
        config = tomllib.load(handle)
    profile = config.get("profile")
    if isinstance(profile, str):
        selected = _map(_map(config.get("profiles")).get(profile))
        if "service_tier" in selected:
            label = profile if profile.isprintable() else ascii(profile)[1:-1]
            return f"profiles.{_shown(label, 50)}.service_tier", selected["service_tier"]
    return "service_tier", config.get("service_tier")


def _fast_provider_defaults(catalog, assets):
    for backend, filename, field, standard in (
        ("codex", "config.toml", "service_tier", "default"),
        ("claude", "settings.json", "fastMode", "false"),
    ):
        for pool in _native_tier_pools(assets, backend):
            provider = pool["id"]
            home = _harness_config().probe_account_home(_map(_infer_probe(pool)), backend)
            path = os.path.abspath(os.path.join(home, filename))
            try:
                with open(path, "rb") as handle:
                    if backend == "codex":
                        config_field, tier = _configured_codex_tier(handle)
                    else:
                        config_field = field
                        tier = "fast" if _map(json.load(handle)).get(field) is True else None
            except (OSError, ValueError, RecursionError):
                continue
            if _is_fast_tier(catalog, assets, provider, tier, backend=backend):
                yield provider, path, config_field, standard, tier


def _fast_default_actions(catalog, assets, now, defaults=None):
    if defaults is None:
        defaults = _fast_provider_defaults(catalog, assets)
    approvals = list(_approval_entries(catalog, "approved_fast", _preference(assets, "approved_fast", [])))
    actions, notes = [], []
    for provider, path, field, standard, tier in defaults:
        grants = [until for _, target, until, _ in approvals
                  if target and _pool_id(assets, target) == _pool_id(assets, provider)]
        label = _shown(provider, 70)
        location = shlex.quote(ascii(path)[1:-1] if not path.isprintable() else path)
        if len(location) > 140:
            location = f"<{os.path.basename(path)} for {label}>"
        deadlines = [until for until in grants if isinstance(until, datetime)]
        expiry = max(deadlines, default=None)
        if _fast_approved(catalog, assets, provider, now):
            grant = (f"; approval {label} expires {expiry.isoformat()}"
                     if expiry and not _fast_approved(catalog, assets, provider) else "")
            value = _shown(tier.strip(), 48) if tier.isprintable() else "<fast tier>"
            notes.append(f"note: {location} sets {value} globally{grant}; apply fast per dispatch instead")
            continue
        reason = (f"approval for {label} expired at {expiry.isoformat()}"
                  if expiry else f"unapproved fast tier for {label}")
        actions.append(f"restore {location} {field} to {standard} ({reason})")
    for line in _capped(list(dict.fromkeys(notes))):
        print(line)
    return actions


def _valid_fast_multiplier(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and 0 < value < float("inf")


def _service_tier(catalog, assets, provider, now):
    pool, _, _ = provider_state(assets, provider, now)
    pref = pool.get("service_tier", "default")
    if pref in ("fast", "fast-when-approved") and _fast_approved(catalog, assets, provider, now):
        multiplier = _fast_multiplier(catalog, assets, provider, now)
        if multiplier is not None or _provider_quirk(catalog, assets, provider, "t3_tier_option"):
            return "fast", multiplier
    return "default", 1


def _rated_efforts(m, emerg, max_effort=None):
    scores = m.get("scores") or {}
    cap = EFFORT_ORDER.get(max_effort, 99) if max_effort is not None else 99
    rated = [
        (e, v)
        for e, v in scores.items()
        if isinstance(v, (int, float))
        and not isinstance(v, bool)
        and e not in emerg
        and EFFORT_ORDER.get(e, 99) <= cap
    ]
    rated.sort(key=lambda kv: (EFFORT_ORDER.get(kv[0], 99), kv[1]))
    return rated


def best_effort(m, floor, emerg, max_effort=None):
    rated = _rated_efforts(m, emerg, max_effort=max_effort)
    for idx, (e, v) in enumerate(rated):
        if v >= floor:
            # Effort knee: if stepping down one rated effort drops <3 points and still meets the floor, take the lower effort.
            if idx > 0 and (v - rated[idx - 1][1]) < 3 and rated[idx - 1][1] >= floor:
                return rated[idx - 1]
            return e, v
    return None


def top_effort(m, emerg, max_effort=None):
    rated = _rated_efforts(m, emerg, max_effort=max_effort)
    return max(rated, key=lambda kv: (kv[1], -EFFORT_ORDER.get(kv[0], 99))) if rated else None


def unrated_higher_efforts(m, emerg, max_effort=None):
    scores = m.get("scores") or {}
    cap = EFFORT_ORDER.get(max_effort, 99) if max_effort is not None else 99
    rated_ranks = [
        EFFORT_ORDER[e]
        for e, v in scores.items()
        if isinstance(v, (int, float)) and not isinstance(v, bool) and e in EFFORT_ORDER and e not in emerg and EFFORT_ORDER[e] <= cap
    ]
    max_rated = max(rated_ranks) if rated_ranks else -1
    return [
        e
        for e, rank in sorted(EFFORT_ORDER.items(), key=lambda kv: kv[1])
        if max_rated < rank <= cap and e not in emerg and e not in scores
    ]


def _model_matches_need(m, need, floors=None, emerg=None, provider_id=None, group_name=None):
    if not isinstance(m, dict) or not need:
        return False
    n = str(need).strip().lower()
    if n in ("any", "*"):
        return True
    if n.startswith("provider:"):
        parts = [p.strip() for p in n[len("provider:"):].split("/") if p.strip()]
        if len(parts) < 2 or not provider_id or norm(provider_id) != norm(parts[0]):
            return False
        if len(parts) == 2:
            return _model_matches_need(m, parts[1], floors=floors, emerg=emerg)
        if len(parts) == 3:
            # v0.21.0/0.21.1 named a lock carrier after its model (`provider:<p>/<model>/<tier>`): match that model too.
            own = norm(parts[1]) in {norm(x) for x in [m.get("id"), m.get("name"), *(m.get("aliases") or [])] if x}
            if not own and (not group_name or norm(group_name) != norm(parts[1])):
                return False
            return _model_matches_need(m, parts[2], floors=floors, emerg=emerg)
        return False
    if n.startswith("!"):  # `!<family>/<tier>`: a model of any other family, meeting the tier
        fam, sep, tier = n[1:].partition("/")
        if not sep or not fam or tier.upper() not in FLOORS or str(m.get("family") or "").lower() == fam:
            return False
        return _model_matches_need(m, tier, floors=floors, emerg=emerg)
    t_key = n[len("tier:"):].upper() if n.startswith("tier:") else n.upper()
    if t_key in FLOORS:
        fl = (floors or FLOORS).get(t_key, FLOORS[t_key])
        em = emerg if emerg is not None else {"max", "ultra"}
        return best_effort(m, fl, em) is not None
    if norm(m.get("id") or "") == norm(n):
        return True
    if n.startswith("family:"):
        return str(m.get("family") or "").lower() == n[len("family:"):]
    strengths = [str(s).lower() for s in (m.get("strengths") or [])]
    if n in strengths:
        return True
    return str(m.get("family") or "").lower() == n


def _pool_need(assets, need):
    if isinstance(need, str) and need.lower().startswith("provider:"):
        pid, slash, suffix = need[9:].partition("/")
        if slash:
            return f"provider:{_pool_id(assets, pid)}{slash}{suffix}"
    return need


def _provider_inferred_family(p):
    if p.get("family"):
        return str(p["family"]).strip().lower()
    probe_cfg = p.get("probe") if isinstance(p.get("probe"), dict) else {}
    kind = str(probe_cfg.get("kind") or "").lower()
    pid = str(p.get("id") or "").lower()
    if kind == "claude" or "claude" in pid or "anthropic" in pid:
        return "anthropic"
    if kind == "codex" or "codex" in pid or "openai" in pid:
        return "openai"
    if kind == "antigravity" or "gemini" in pid or "google" in pid:
        return "google"
    return None


def find_usable_in_available(catalog, assets, now, need, available, fail_on_low=False):
    if not need or not available:
        return []
    resolve = _catalog_model_resolver(catalog)
    floors = {**FLOORS, **(_preference(assets, "tier_floors") or {})}
    usable = []
    seen = set()

    def _add(label):
        if label not in seen:
            seen.add(label)
            usable.append(label)

    for pair in available:
        prov, _, mid = pair.partition(":")
        p, prov_st, _ = provider_state(assets, prov, now)
        m, _, _ = _resolve_offer_model(resolve, mid, p)
        allowed, emerg = _emergency_access(catalog, assets, m, prov, now)
        if not allowed or m.get("rating") == "unrated":
            continue
        blocked = ("exhausted", "low") if fail_on_low else ("exhausted",)
        if p.get("pay_per_use") or p.get("policy") == "avoid" or prov_st in blocked:
            continue
        g = model_group(p, mid, m)
        real_g = g if isinstance(g, dict) and not _is_lock_carrier(g) else None
        gname = real_g.get("name") if real_g is not None else None
        if not _model_matches_need(m, _pool_need(assets, need), floors=floors, emerg=emerg,
                                   provider_id=_pool_id(assets, prov), group_name=gname):
            continue
        if g is not None:
            gst, _ = group_state(g, now)
            if gst in blocked or _locked(g, mid, m, now):
                continue
            _add(f"{prov} ({real_g.get('name') or 'group'})" if real_g is not None else prov)
        else:
            _add(prov)

    return usable


def find_usable_in_assets(catalog, assets, now, need, fail_on_low=False):
    if not need:
        return []
    cat = {norm(m["id"]): m for m in (catalog or {}).get("models") or []}
    floors = {**FLOORS, **(_preference(assets, "tier_floors") or {})}
    usable = []
    seen = set()

    def _add(label):
        if label not in seen:
            seen.add(label)
            usable.append(label)

    for p in (assets or {}).get("providers") or []:
        if not isinstance(p, dict) or not p.get("id"):
            continue
        if p.get("pay_per_use") or p.get("policy") == "avoid":
            continue
        pid = p["id"]
        _, prov_st, _ = provider_state(assets, pid, now)
        blocked = ("exhausted", "low") if fail_on_low else ("exhausted",)
        if prov_st in blocked:
            continue
        groups = p.get("groups")
        real_groups = [g for g in groups if isinstance(g, dict) and not _is_lock_carrier(g)] if isinstance(groups, list) else []
        if real_groups and partitions_quota(p):
            for g in real_groups:
                gst, _ = group_state(g, now)
                if gst in blocked:
                    continue
                for mid in g.get("models") or []:
                    m = cat.get(norm(mid))
                    allowed, emerg = _emergency_access(catalog, assets, m, pid, now)
                    if (
                        allowed
                        and m.get("rating") != "unrated"
                        and not _locked(g, mid, m, now)
                        and _model_matches_need(
                            m, need, floors=floors, emerg=emerg, provider_id=pid, group_name=g.get("name")
                        )
                    ):
                        _add(f"{pid} ({g.get('name') or 'group'})")
                        break
        else:
            fam = _provider_inferred_family(p)
            if fam:
                for m in (catalog or {}).get("models") or []:
                    allowed, emerg = _emergency_access(catalog, assets, m, pid, now)
                    cap = model_group(p, m["id"], m)
                    if cap is not None and (group_state(cap, now)[0] in blocked or _locked(cap, m["id"], m, now)):
                        continue
                    if (
                        str(m.get("family") or "").lower() == fam
                        and allowed
                        and m.get("rating") != "unrated"
                        and _model_matches_need(
                            m,
                            need,
                            floors=floors,
                            emerg=emerg,
                            provider_id=pid,
                            group_name=cap.get("name") if cap is not None and not _is_lock_carrier(cap) else None,
                        )
                    ):
                        _add(pid)
                        break

    return usable


def _resume_not_yet(fu, now):
    """A `kind: resume` entry waits for its `after` time, unless it waits on an exhausted pool (`on_recovery`).

    Quota waits become due as soon as a matching model is usable again, because pools can renew early;
    deferrals on a renewing (not exhausted) provider keep waiting for `after`.
    """
    if fu.get("kind") != "resume" or not fu.get("after") or fu.get("on_recovery") is True:
        return False
    after = parse_time(fu.get("after"), now)
    return bool(after and after > now)


def _followup_date(followup):
    dates = [_ts({"ts": followup.get(key)}) for key in ("recorded_at", "after", "seen_at")]
    return max(filter(None, dates), default=None)


def _expired_followup(followup, assets, now):
    days = _preference(assets, "followups.expire_after_days")
    days = days if _NONNEGATIVE_INT(days) else 7
    stamp = _followup_date(followup)
    return bool(days and stamp and (now - stamp).total_seconds() > days * 86400)


def due_followups(catalog, assets, now, available=None):
    if not available:
        return []
    due = []
    for fu in (assets or {}).get("followups") or []:
        if not isinstance(fu, dict) or _expired_followup(fu, assets, now) or _resume_not_yet(fu, now):
            continue
        usable = find_usable_in_available(
            catalog, assets, now, fu.get("needs"), available, fail_on_low=fu.get("fail_on_low") is True
        )
        if usable:
            due.append((fu, usable))
    return due


def pending_ready_followups(catalog, assets, now):
    ready = []
    for fu in (assets or {}).get("followups") or []:
        if not isinstance(fu, dict) or _expired_followup(fu, assets, now) or _resume_not_yet(fu, now):
            continue
        usable = find_usable_in_assets(catalog, assets, now, fu.get("needs"), fail_on_low=fu.get("fail_on_low") is True)
        if usable:
            ready.append((fu, usable))
    return ready


def _due_lines(due, catalog, assets, available):
    """`followup due:` lines: one per follow-up under --full, else one per (kind, usable pool) listing its refs."""
    if _FULL and due:
        exposed = _exposed_review_models(catalog, assets, available)
        return [_due_line(fu, usable, _review_need_label(str(fu.get("needs") or ""), exposed, available))
                for fu, usable in due]
    groups = {}
    for fu, usable in due:
        groups.setdefault((fu.get("kind", "review"), ", ".join(usable)), []).append(str(fu.get("ref", "")))
    return _capped([f"followup due: [{kind}] via {pool}: " + ", ".join(_capped(refs)) for (kind, pool), refs in groups.items()])


def _print_due(catalog, assets, now, available):
    """Print the due follow-ups (capped); return how many are due."""
    due = due_followups(catalog, assets, now, available=available)
    for line in _due_lines(due, catalog, assets, available):
        print(line)
    return len(due)


def _pending_line(fu, usable=None, *, need=None):
    head = f"followup pending: needs {need if need is not None else fu.get('needs')} — [{fu.get('kind', 'review')}] {fu.get('ref', '')} "
    if usable:
        return head + f"(usable in assets via {', '.join(usable)}; pass --available to check this harness)"
    return head + f"(after {fu.get('after') or 'next reset'})"


def print_followups_status(catalog, assets, now, available=None, due_only=True):
    """Print follow-up lines (capped); return how many are due for this harness (0 without `available`)."""
    all_fus = [x for x in (assets or {}).get("followups") or []
               if isinstance(x, dict) and not _expired_followup(x, assets, now)]
    lines, n_due = [], 0
    if available is not None:
        due = due_followups(catalog, assets, now, available=available)
        n_due = len(due)
        lines += _due_lines(due, catalog, assets, available)
        if not due_only:
            exposed = _exposed_review_models(catalog, assets, available)
            due_ids = {id(fu) for fu, _ in due}
            for fu in all_fus:
                if id(fu) in due_ids:
                    continue
                need = str(fu.get("needs") or "")
                matched, _ = _earliest_need_reset(catalog, assets, now, need, available=available,
                                                  fail_on_low=fu.get("fail_on_low") is True)
                if matched:
                    lines.append(_pending_line(fu, need=_review_need_label(need, exposed, available)))
            if not lines:
                lines.append("no followups")
    else:
        ready_map = {id(fu): usable for fu, usable in pending_ready_followups(catalog, assets, now)}
        if due_only:
            lines += [_pending_line(fu, usable) for fu in all_fus for usable in [ready_map.get(id(fu))] if usable]
        else:
            lines += [_pending_line(fu, ready_map.get(id(fu))) for fu in all_fus]
            if not all_fus:
                lines.append("no followups")
    for line in _capped(lines):
        print(line)
    return n_due


def classify_unmet_preference(catalog, assets, available, need, floor, now, fail_on_low=False):
    if not need or not available:
        return "not-offered", None
    resolve = _catalog_model_resolver(catalog)
    offered_exhausted = False
    times = []

    def _collect(dt):
        if dt and dt > now:
            times.append(dt)

    for pair in available:
        prov, _, mid = pair.partition(":")
        p, prov_st, _ = provider_state(assets, prov, now)
        m, _, _ = _resolve_offer_model(resolve, mid, p)
        allowed, emerg = _emergency_access(catalog, assets, m, prov, now)
        if not allowed or m.get("rating") == "unrated":
            continue
        if not _model_matches_need(m, need):
            continue
        if best_effort(m, floor, emerg) is None:
            continue
        if p.get("pay_per_use") or p.get("policy") == "avoid":
            continue
        g = model_group(p, mid, m)
        st = group_state(g, now)[0] if g is not None else prov_st
        lock_until = _locked(g, mid, m, now)
        if prov_st == "exhausted" or lock_until:
            st = "exhausted"
        if st == "exhausted" or (fail_on_low and st == "low"):
            offered_exhausted = True
            if g is not None and group_state(g, now)[0] == "exhausted":
                _collect(_scope_exhausted_until(g, now) or (None if _sampled_windows(g) else candidate_next_reset(p, g, now)))
            elif prov_st == "exhausted":
                _collect(_scope_exhausted_until(p, now) or (None if _sampled_windows(p) else provider_next_reset(p, now)))
            elif lock_until:
                _collect(lock_until)
            else:
                _collect(candidate_next_reset(p, g, now) if g is not None else provider_next_reset(p, now))

    if offered_exhausted:
        return "exhausted", (min(times).isoformat(timespec="seconds") if times else None)
    return "not-offered", None


def exhausted_tier_candidates(
    catalog,
    assets,
    available,
    tier,
    floor,
    now,
    ui_primary=False,
    prefer_family=None,
    max_effort=None,
    exclude_coordinator=False,
):
    if not available:
        return False, None, tier, []
    resolve = _catalog_model_resolver(catalog)
    pref_fam = prefer_family.strip().lower() if prefer_family else None
    ex_cands = []

    for pair in available:
        prov, _, mid = pair.partition(":")
        p, prov_st, _ = provider_state(assets, prov, now)
        m, _, suffix_match = _resolve_offer_model(resolve, mid, p)
        allowed, emerg = _emergency_access(catalog, assets, m, prov, now)
        if not allowed or (exclude_coordinator and m.get("coordinator") is True) or m.get("rating") == "unrated":
            continue
        be = best_effort(m, floor, emerg, max_effort=max_effort)
        if be is None:
            continue
        if p.get("pay_per_use") or p.get("policy") == "avoid":
            continue
        g = model_group(p, mid, m)
        gst = group_state(g, now)[0] if g is not None else "ok"
        lock_until = _locked(g, mid, m, now)
        if prov_st != "exhausted" and gst != "exhausted" and not lock_until:
            continue

        reset_dt = _cand_reset_dt(p, prov_st, g, mid, m, now, allow_cadence=True)
        reset_ts = reset_dt.timestamp() if reset_dt else float("inf")

        policy = p.get("policy", "normal")
        pol_rank = POLICY.get(policy, 2)
        ui_rank = (0 if "ui-ux-review" in (m.get("strengths") or []) else 1) if ui_primary else 0
        fam_rank = (0 if _model_matches_need(m, pref_fam) else 1) if pref_fam else 0
        key = (
            reset_ts,
            ui_rank,
            fam_rank,
            pol_rank,
            COST[m["cost"]],
            EFFORT_ORDER.get(be[0], 99),
            be[1],
        )
        ex_cands.append(
            {
                "pair": pair,
                "provider": prov,
                "suffix_match": suffix_match,
                "group": g.get("name") if isinstance(g, dict) and not _is_lock_carrier(g) else None,
                "individual_only": bool(lock_until and prov_st != "exhausted" and gst != "exhausted"),
                "model": m,
                "effort": be[0],
                "score": be[1],
                "policy": policy,
                "status": "exhausted",
                "reset_dt": reset_dt,
                "resets": reset_dt.isoformat(timespec="seconds") if reset_dt else None,
                "key": key,
            }
        )

    _prefer_direct_routes_in_ties(ex_cands)
    ex_cands.sort(key=lambda c: c["key"])
    dts_all = [c["reset_dt"] for c in ex_cands if c["reset_dt"] is not None]
    earliest_dt = min(dts_all) if dts_all else None
    ex_scopes = {(c["provider"], c["group"]) for c in ex_cands}
    indiv_models = {(c["provider"], c["model"]["id"]) for c in ex_cands}
    if ex_cands and all(c["individual_only"] for c in ex_cands) and len(indiv_models) == 1:
        resume_needs = f"provider:{ex_cands[0]['provider']}/{ex_cands[0]['model']['id']}"
    elif ex_cands and not any(c["individual_only"] for c in ex_cands) and len(ex_scopes) == 1 and ex_cands[0]["group"]:
        resume_needs = f"provider:{ex_cands[0]['provider']}/{ex_cands[0]['group']}/{tier}"
    else:
        resume_needs = tier
    return len(ex_cands) > 0, earliest_dt, resume_needs, ex_cands


def earliest_exhausted_tier_reset(catalog, assets, available, floor, now):
    saw, dt, _, _ = exhausted_tier_candidates(catalog, assets, available, "T1", floor, now)
    return saw, dt


def _quota_pace(p, g, now):
    if p.get("manual_reset") is True:
        return None, None
    scopes = (g,) if g and partitions_quota(p) and not _sampled_windows(p) else (p, g)
    over_pace = []
    complete = False
    for scope in filter(None, scopes):
        for w in _sampled_windows(scope) or [scope]:
            used = _window_usage(w)
            label = w.get("window")
            reset = parse_time(w.get("resets_at"), now)
            duration = _window_seconds(label, reset)
            observed = parse_time(w.get("observed_at", scope.get("observed_at")), now)
            if not duration or not reset or not observed or used is None:
                continue
            remaining = reset.timestamp() - now.timestamp()
            window_start = reset.timestamp() - duration
            if remaining <= 0 or not window_start <= observed.timestamp() <= now.timestamp():
                continue
            complete = True
            elapsed = 100 * (duration - remaining) / duration
            excess = used - PACE_MARGIN * elapsed
            if used >= PACE_MIN_USED and excess > 0:
                over_pace.append((excess, f"over pace: {_fmt_pct(used)}% used, {elapsed:.0f}% of {label} elapsed"))
    if over_pace:
        return max(over_pace)[1], None
    if not complete and (p or g):
        return None, "pace unavailable"
    return None, None


def _prefer_direct_routes_in_ties(rows):
    """Prefer direct catalog spellings within tied routes while keeping each pool's discovery positions."""
    slots = {}
    for i, row in enumerate(rows):
        key = (row["provider"], row["model"]["id"], row["key"])
        slots.setdefault(key, []).append(i)
    for positions in slots.values():
        if len(positions) > 1:
            ranked = sorted((rows[i] for i in positions), key=lambda row: row["suffix_match"])
            for i, row in zip(positions, ranked):
                rows[i] = row


def candidates(
    catalog,
    assets,
    available,
    floor,
    floors,
    now,
    exclude_family=None,
    ui_primary=False,
    prefer_family=None,
    fail_on_low=False,
    pick_top=False,
    task_floor=None,
    max_effort=None,
    exclude_coordinator=False,
):
    resolve = _catalog_model_resolver(catalog)
    out, notes = [], []
    reasons = {"exhausted": 0, "threshold": 0, "gated": 0, "askable": 0, "tier": 0}
    ppu_ask = _preference(assets, "pay_per_use") == "ask"
    t3_floor = floors.get("T3", FLOORS["T3"])
    eff_floor = task_floor if task_floor is not None else floor
    pref_fam = prefer_family.strip().lower() if prefer_family else None

    for pair in available:
        prov, _, mid = pair.partition(":")
        p, prov_st, prov_expired = provider_state(assets, prov, now)
        if prov_expired:
            notes.append(f"{pair}: previous exhaustion expired -> treating provider as {prov_st}")

        # Filter provider and quota-group gates BEFORE catalog/unrated checks.
        if p.get("pay_per_use") or p.get("policy") == "avoid":
            notes.append(f"{pair}: pay-per-use/avoid, skipped")
            reasons["gated"] += 1
            reasons["askable"] += bool(p.get("pay_per_use") and p.get("policy") != "avoid" and ppu_ask)
            continue
        if prov_st == "exhausted":
            notes.append(f"{pair}: provider exhausted")
            reasons["exhausted"] += 1
            continue

        m, ambiguous, suffix_match = _resolve_offer_model(resolve, mid, p)
        g = model_group(p, mid, m)
        if g is not None:
            st, g_expired = group_state(g, now)
            gname = g.get("name") or "group"
            if g_expired:
                notes.append(f"{pair}: previous exhaustion in group {gname} expired -> treating as {st}")
            if st == "exhausted":
                notes.append(f"{pair}: group {gname} exhausted")
                reasons["exhausted"] += 1
                continue
            lock = model_lock(g, mid, m, now)
            if lock and lock[1]:
                notes.append(f"{pair}: previous individual exhaustion expired -> treating as ok")
            elif lock:
                notes.append(f"{pair}: model individually exhausted (until {lock[0].isoformat(timespec='seconds')})")
                reasons["exhausted"] += 1
                continue
            if fail_on_low and st == "low":
                notes.append(f"{pair}: group {gname} low (blocked by pre-flight threshold)")
                reasons["threshold"] += 1
                continue
        else:
            st = prov_st
            if fail_on_low and st == "low":
                notes.append(f"{pair}: provider low (blocked by pre-flight threshold)")
                reasons["threshold"] += 1
                continue

        if not m:
            if suffix_match:
                reason = "vendor-qualified route requires a pool; declare the provider in assets.yaml"
            elif ambiguous:
                reason = "ambiguous catalog model; use an unambiguous catalog id or alias"
            else:
                reason = "not in catalog -> research once (references/research-unrated.md)"
            notes.append(f"{pair}: {reason}")
            reasons["tier"] += 1
            continue
        allowed, emerg = _emergency_access(catalog, assets, m, prov, now)
        if not allowed:
            notes.append(f"{pair}: emergency, skipped")
            reasons["gated"] += 1
            reasons["askable"] += 1
            continue
        if exclude_coordinator and m.get("coordinator") is True:
            notes.append(f"{pair}: coordinator mode excluded: adds a second coordinator under yours")
            reasons["tier"] += 1
            continue
        if m.get("rating") == "unrated":
            notes.append(f"{pair}: unrated -> research once (references/research-unrated.md)")
            reasons["tier"] += 1
            continue
        if exclude_family and m["family"] == exclude_family:
            continue

        be = top_effort(m, emerg, max_effort=max_effort) if pick_top else best_effort(m, floor, emerg, max_effort=max_effort)
        if not be:
            missing = unrated_higher_efforts(m, emerg, max_effort=max_effort)
            cap_txt = f" (<= {max_effort})" if max_effort is not None else ""
            if missing:
                notes.append(
                    f"{pair}: no rated non-emergency effort{cap_txt} reaches {floor} (unrated efforts: {','.join(missing)} -> research once)"
                )
            else:
                notes.append(f"{pair}: no non-emergency effort{cap_txt} reaches {floor}")
            reasons["tier"] += 1
            continue

        policy = p.get("policy", "normal")
        pol_rank = POLICY.get(policy, 2)
        pace, pace_missing = _quota_pace(p, g, now)
        pace_penalty = pace is not None and eff_floor >= t3_floor and policy in ("normal", "preserve")
        pace_note = pace if pace_penalty and st != "low" else None
        if note := pace_note or (pace_missing if _FULL else None):
            notes.append(f"{pair}: {note}")
        low_pen = int((st == "low" or pace_penalty) and eff_floor >= t3_floor and p.get("manual_reset") is not True)
        # Weak on T3+ work: a low-confidence score, or a best rated score (<= max_effort) less than 3 points above the floor.
        top = top_effort(m, emerg, max_effort=max_effort) or be
        weak = 1 if eff_floor >= t3_floor and (m.get("confidence") == "low" or top[1] < eff_floor + 3) else 0
        nxt = candidate_next_reset(p, g, now)
        reset_ts = nxt.timestamp() if nxt else float("inf")
        ui_rank = (0 if "ui-ux-review" in (m.get("strengths") or []) else 1) if ui_primary else 0
        fam_rank = (0 if _model_matches_need(m, pref_fam) else 1) if pref_fam else 0
        key = (
            ui_rank,
            fam_rank,
            low_pen,
            weak,
            pol_rank,
            reset_ts,
            COST[m["cost"]],
            EFFORT_ORDER.get(be[0], 99),
            be[1],
        )
        service_tier, multiplier = _service_tier(catalog, assets, prov, now)
        out.append(
            {
                "pair": pair,
                "provider": prov,
                "suffix_match": suffix_match,
                "group": g.get("name") if isinstance(g, dict) else None,
                "model": m,
                "effort": be[0],
                "score": be[1],
                "policy": policy,
                "status": st,
                "blocked_efforts": emerg,
                "service_tier": service_tier,
                "quota_multiplier": multiplier,
                "over_pace": bool(pace),
                "pace_note": pace_note,
                "pace_missing": pace_missing,
                "resets": nxt.isoformat(timespec="seconds") if nxt else None,
                "key": key,
            }
        )
    if _FULL and len(out) == 1 and out[0]["policy"] == "preserve" and (missing := out[0]["pace_missing"]):
        notes.remove(f"{out[0]['pair']}: {missing}")
    _prefer_direct_routes_in_ties(out)
    return out, notes, reasons


def _candidate_pace_notes(cands):
    sole_reserve = len(cands) == 1 and cands[0]["policy"] == "preserve"
    return [
        f"{c['pair']}: {note}" for c in cands
        if (note := c["pace_note"] or (c["pace_missing"] if _FULL and not sole_reserve else None))
    ]


def _picked_pace_notes(candidate, competitors, short_reset=False):
    if candidate["policy"] == "preserve" and candidate["pace_missing"]:
        if (competitors > 1 and not _FULL) or (competitors == 1 and short_reset):
            return [f"note: {candidate['pace_missing']}: {candidate['pair']}"]
    return []


def _fmt_cand(c):
    return (
        f"{c['provider']} / {c['model']['id']} @ {c['effort']} "
        f"(score {c['score']}, policy {c['policy']}"
        + (f", status {c['status']}" if c["status"] != "ok" else "")
        + ")"
    )


def _harness_mid(c):
    return c["pair"].partition(":")[2].strip()


def _offer_ref(provider, model, effort):
    separator = ":" if "/" in provider or ":" in model else "/"
    return f"{provider}{separator}{model} @ {effort}"


def _cand_ref(c):
    return _offer_ref(c["provider"], _harness_mid(c), c["effort"])


def _dispatch_ref(c):
    tier = c["service_tier"]
    multiplier = c["quota_multiplier"]
    quota = f", quota_multiplier={multiplier:g}" if tier == "fast" and multiplier is not None else ""
    return f"{_cand_ref(c)} (service_tier={tier}{quota})"


def _action(text):
    """Print the final `action:` line: the one next step for the outcome `select` just decided (SKILL.md Step 3)."""
    print("action: " + text)


def _orch_command(a, command, *args, preserve=(), executable=("orch.py",)):
    values = [str(value) for value in args]
    if (command == "followups" and "ledger" not in preserve
            and any(value == "--done" or value.startswith("--done=") for value in values)):
        preserve = (*preserve, "ledger")
    for name in preserve:
        if (value := _opt_str(a, name)) is not None:
            values.extend(("--" + name.replace("_", "-"), value))
    harness = ["--harness", current] if (current := _opt_str(a, "current_harness")) else []
    return shlex.join([*executable, *harness, command, *values])


def _plus_margin(when):
    """ISO text for `when` (datetime or ISO string) plus the resume margin; None when unknown or unparseable."""
    if isinstance(when, str):
        try:
            when = datetime.fromisoformat(when)
        except ValueError:
            return None
    return (when + RESUME_MARGIN).isoformat(timespec="seconds") if when else None


def _gate_cause(reasons):
    """Why a `select` exit `3` dispatched nothing: `low` (--fail-on-low), `ask` (emergency or pay-per-use under `ask`), or `excluded`."""
    return "low" if reasons["threshold"] > 0 else "ask" if reasons["askable"] > 0 else "excluded"


def _stop_action_text(rc, resume_iso, who="", cause="", notes=(), recorded=True):
    """`action:` text for a `select` exit that dispatches nothing (2, 3 or 4); `who` names a held step such as the review."""
    if rc == 2:
        research = any("research-unrated" in n for n in notes)
        return "no tier match: " + ("run references/research-unrated.md or ask the user" if research else "ask the user")
    if rc == 4:
        fu_msg = (
            "follow-up in place: schedule its wakeup"
            if recorded == "in_place"
            else "follow-up recorded: schedule its wakeup"
            if recorded
            else "no follow-up was recorded (no --ref): add one with followups --add --kind resume"
        )
        return f"hold {who + ' ' if who else ''}until {resume_iso or 'the earliest reset (time unknown)'}; {fu_msg}"
    if cause == "low":
        return (
            "rerun select without --fail-on-low and dispatch its " + ("reviewer" if who else "candidate")
            + " (hold only if the user asked to preserve this pool)"
        )
    if cause == "ask":
        return "ask the user once (only emergency or pay-per-use models remain, and spending them needs approval)"
    return "no usable model: report to the user (pay-per-use under `never` and `policy: avoid` stay excluded)"


def _stop_action(rc, resume_iso, who="", cause="", notes=(), recorded=True):
    """Print the `action:` line for a `select` exit that dispatches nothing (2, 3 or 4)."""
    _action(_stop_action_text(rc, resume_iso, who=who, cause=cause, notes=notes, recorded=recorded))


def reviewer_tier(tier, risk):
    return tier if risk != "high" else "T" + str(min(4, int(tier[1]) + 1))


def _higher_review_effort(candidate, impl_effort):
    rank = EFFORT_ORDER[impl_effort]
    for effort, score in _rated_efforts(candidate["model"], candidate["blocked_efforts"]):
        if EFFORT_ORDER.get(effort, -1) > rank and score >= candidate["score"]:
            return {**candidate, "effort": effort, "score": score}
    return None


def _pick_reviewer(meet, anyc, impl_model, floor, impl_effort=None):
    """Return `(stage, candidate, below_tier)` for the first usable reviewer, or None.

    Try all reviewers meeting the floor first. Below the floor, take the best score
    from a different family if available, then from the implementer's family.
    """
    fam, mid = impl_model["family"], impl_model["id"]
    diff = lambda c: c["model"]["family"] != fam
    same_fam = lambda c: c["model"]["family"] == fam and c["model"]["id"] != mid
    same_model = lambda c: c["model"]["id"] == mid
    order = (
        (1, meet, diff),
        (2, meet, same_fam),
        (3, meet, same_model),
        (4, anyc, diff),
        (5, anyc, lambda c: c["model"]["family"] == fam),
    )
    for stage, pool, pred in order:
        if stage == 3 and impl_effort in EFFORT_ORDER:
            hit = next((higher for c in pool if pred(c) and (higher := _higher_review_effort(c, impl_effort))), None)
            if hit is not None:
                return stage, hit, hit["score"] < floor
        hit = next((c for c in pool if pred(c)), None)
        if hit is not None:
            return stage, hit, hit["score"] < floor
    return None


def _reviewer_why(rt, pick, impl_model, floor, native_review=False):
    stage, c, below = pick
    if stage == 1 or native_review:
        return None
    reasons = {
        2: f"no different-family candidate meets {rt}; using a different model with fresh context",
        3: f"no other model meets {rt}; using the implementer's model in a fresh conversation",
        4: f"no candidate meets {rt}; using the best different-family score",
        5: f"no candidate meets {rt} and no different-family candidate is usable; using the best same-family score",
    }
    return reasons[stage] + (f" (below {rt}: score {c['score']} < {floor})" if below else "")


def _reviewer_lines(rt, pick, impl_model, floor, always=False, native_review=False):
    """Reviewer lines; the degradation note shows in compact mode only when the reviewer is the output (`always`)."""
    stage, c, _ = pick
    labels = {
        1: "different family",
        2: "same family, different model, fresh context",
        3: "same model, fresh conversation",
        4: "different family, below tier",
        5: ("same model, fresh conversation, below tier" if c["model"]["id"] == impl_model["id"]
            else "same family, different model, fresh context, below tier"),
    }
    lines = []
    if _FULL:
        lines.append(f"reviewer ({rt}, {labels[stage]}): {_fmt_cand(c)}")
    why = _reviewer_why(rt, pick, impl_model, floor, native_review=native_review)
    if why and (always or _FULL):
        lines.append(f"[note] reviewer degraded: {why}. State this in the report.")
    return lines


def print_reviewer(rt, pick, impl_model, floor, always=False, native_review=False):
    """Print the reviewer lines and return any degradation reason."""
    for line in _reviewer_lines(rt, pick, impl_model, floor, always=always, native_review=native_review):
        print(line)
    return _reviewer_why(rt, pick, impl_model, floor, native_review=native_review)


def _review_relation(author_family, reviewer_family):
    return "same-family" if author_family == reviewer_family else "cross-family"


def _reviewer_action_suffix(pick, impl_model, native_review):
    if pick[1]["model"]["family"] != impl_model["family"]:
        return "; state the reviewer degradation in the report" if not native_review and pick[0] != 1 else ""
    fresh = "; use a fresh review context"
    return fresh if native_review else fresh + "; state the reviewer degradation in the report"


def _resume_ref(ref_arg, assets_exists):
    return ref_arg or ("current-task" if assets_exists else None)


def _record_resume_lines(ap, ref, needs, after_iso, now, on_recovery=True, fail_on_low=False):
    """Record one `kind: resume` entry per ref; return `(status, line)`."""
    if not ref:
        return False, "[note] no assets file and no --ref; pass --ref to record the resume follow-up"
    entry = {"kind": "resume", "ref": ref, "needs": needs}
    if after_iso:
        entry["after"] = after_iso
    if on_recovery:
        entry["on_recovery"] = True
    if fail_on_low:
        entry["fail_on_low"] = True
    existing = find_existing_followup(ap, "resume", ref)
    after_txt = f", after {after_iso}" if after_iso else ""
    if existing and _followup_date(existing) and {k: v for k, v in existing.items() if k not in ("recorded_at", "seen_at")} == entry:
        return "in_place", f"followup already scheduled: [resume] {ref} (needs {needs}{after_txt})"
    record_followup(ap, entry, now=now)
    if existing:
        return "in_place", f"followup updated: [resume] {ref} (needs {needs}{after_txt}); reschedule its wakeup"
    return "recorded", f"followup recorded: [resume] {ref} (needs {needs}{after_txt})"


def _record_resume(ap, ref, needs, after_iso, now, on_recovery=True, fail_on_low=False):
    """Record one `kind: resume` entry per ref; refresh it when its fields changed."""
    status, line = _record_resume_lines(
        ap, ref, needs, after_iso, now, on_recovery=on_recovery, fail_on_low=fail_on_low
    )
    print(line)
    return status


def _schedule_resume_line(label, earliest_dt):
    """Return `(resume_iso, optional_detail_line)` for SCHEDULE_RESUME."""
    if not earliest_dt:
        return None, (f"SCHEDULE_RESUME: all usable {label} exhausted (reset time unknown)." if _FULL else None)
    earliest_iso = earliest_dt.isoformat(timespec="seconds")
    resume_iso = (earliest_dt + RESUME_MARGIN).isoformat(timespec="seconds")
    line = (
        f"SCHEDULE_RESUME: all usable {label} exhausted (earliest reset: {earliest_iso}; schedule resume at {resume_iso})."
        if _FULL
        else None
    )
    return resume_iso, line


def _schedule_resume(label, earliest_dt):
    """Print the SCHEDULE_RESUME line; return the resume time (earliest reset + margin) or None."""
    resume_iso, line = _schedule_resume_line(label, earliest_dt)
    if line:
        print(line)
    return resume_iso


def _known_window_blocker(scope, now):
    windows = _sampled_windows(scope) or [scope]
    blocking = [w for w in windows if w.get("status") == "exhausted" and _window_active(w, now)]
    until = parse_time(scope.get("exhausted_until"), now)
    if until and until > now and _is_error_exhaustion(scope):
        matched = _window_at_reset(windows, until, now)
        if scope.get("unparsed") or matched is None or matched not in blocking:
            return False
    for window in blocking:
        reset = parse_time(window.get("resets_at"), now)
        if not reset or not _window_seconds(window.get("window"), reset) or _window_usage(window) is None:
            return False
    return bool(blocking)


def _confirmed_short_blocker(scope, reset, now):
    return (_is_error_exhaustion(scope) and not scope.get("unparsed")
            and parse_time(scope.get("exhausted_until"), now) == reset)


def _short_reset_target(catalog, assets, avail, meet, pick, tier, floor, now, *, ui=False, prefer_family=None,
                        implementer=None, allow_unknown_pace=False):
    """An equivalent tier-meeting spend-first offer whose current window limits clear soon."""
    family = pick["model"]["family"]
    unknown = allow_unknown_pace and len(meet) == 1 and pick["pace_missing"]
    if not meet or any(c["policy"] != "preserve" or c["model"]["family"] != family for c in meet):
        return None
    if (ui and not _model_matches_need(pick["model"], "ui-ux-review")) or (prefer_family and not _model_matches_need(pick["model"], prefer_family)):
        return None
    _, _, _, blocked = exhausted_tier_candidates(catalog, assets, avail, tier, floor, now)
    for c in blocked:
        reset, model = c["reset_dt"], c["model"]
        if model["family"] != family or not reset or reset - now > SHORT_RESET_WAIT:
            continue
        if ui and not _model_matches_need(model, "ui-ux-review"):
            continue
        if implementer and model["id"] == implementer["id"] != pick["model"]["id"]:
            continue
        p, st, _ = provider_state(assets, c["provider"], now)
        g = model_group(p, model["id"], model)
        if p.get("manual_reset") is True or _locked(g, model["id"], model, now):
            continue
        scopes = []
        if g is not None and group_state(g, now)[0] == "exhausted":
            scopes.append(g)
        mirrors_group = scopes and partitions_quota(p) and not _sampled_windows(p) and not _is_error_exhaustion(p)
        if st == "exhausted" and not mirrors_group:
            scopes.append(p)
        if (scopes and all(x["over_pace"] or x["pace_missing"] for x in meet)
                and all(_confirmed_short_blocker(scope, reset, now) for scope in scopes)):
            return {**c, "confirmed_short_reset": True}
        if (scopes and c["policy"] == "spend-first"
                and all(x["over_pace"] or unknown for x in meet)
                and all(_confirmed_short_blocker(scope, reset, now) or _known_window_blocker(scope, now) for scope in scopes)):
            return c
    return None


def _queue_short_reset(target, lines, ap, ref, now, record):
    when = (target["reset_dt"] + RESUME_MARGIN).isoformat(timespec="seconds")
    provider = target["provider"]
    if record:
        _, line = _record_resume_lines(ap, ref, f"provider:{provider}/{target['model']['id']}", when, now)
        lines.append(line)
    return {
        "rc": 0,
        "kind": "queue_step",
        "lines": lines,
        "action": f"queue only this step until {when} (short quota reset for {provider}); schedule a retry and continue other work",
        "candidate": None,
        "provider": None,
        "reviewer_stage": None,
        "provisional": False,
        "resume_iso": when,
    }


def choose_reviewer(catalog, assets, avail, floors, rt, now, impl_model, fail_on_low, risk, below_tier_mode,
                    impl_below_tier=False, impl_effort=None):
    """Return `(pick, wait, meet, notes, reasons)` from the reviewer candidate scans."""
    floor = floors[rt]
    meet, _, _ = candidates(catalog, assets, avail, floor, floors, now, fail_on_low=fail_on_low)
    anyc, notes, reasons = candidates(catalog, assets, avail, 0, floors, now, fail_on_low=fail_on_low,
                                      pick_top=True, task_floor=floor)
    ranked = sorted(meet, key=lambda c: c["key"])
    anyc.sort(key=lambda c: (-c["score"], c["key"]))
    if risk == "high" and (below_tier_mode == "stage" or (below_tier_mode == "proceed" and impl_below_tier)):
        pick = _pick_reviewer(ranked, (), impl_model, floor, impl_effort)
        if pick:
            return pick, None, meet, notes, reasons
        saw, earliest_dt, needs, _ = exhausted_tier_candidates(catalog, assets, avail, rt, floor, now)
        if saw:
            return None, (earliest_dt, needs), meet, notes, reasons
    return _pick_reviewer(ranked, anyc, impl_model, floor, impl_effort), None, meet, notes, reasons


def _show_entry(pair):
    """An --available entry on one output line: control characters escaped."""
    return pair if pair.isprintable() else repr(pair)


def bad_available_entries(pairs, catalog=None):
    """Reject malformed `provider:model` pairs. Allow whitespace inside a model's display name."""
    known = set(_catalog_name_map(catalog)) if catalog else set()
    resolve = _catalog_model_resolver(catalog)
    bad = []
    for pair in pairs:
        prov, sep, mid = pair.partition(":")
        mid = mid.strip()
        extra = mid.split()[1:]
        joined = any(":" in t or norm(t) in known for t in extra) and not any(resolve(mid))
        if not sep or not prov or any(ch.isspace() for ch in prov) or not mid or ";" in pair or not pair.isprintable() or joined:
            bad.append(pair)
    return bad


def resolve_implementer(catalog, impl_id):
    """Catalog model for `--implementer`: a model id, name, or alias, optionally prefixed `provider:` or `provider/`
    and suffixed `@ effort` as select prints it. Longer candidates win, so a slash model id beats its last segment."""
    base = re.sub(r"\s*@\s*\S+$", "", impl_id.strip())
    return _catalog_model_resolver(catalog)(base)[0]


def _implementer_provider(catalog, impl_id, available, model):
    base = re.sub(r"\s*@\s*\S+$", "", impl_id.strip())
    resolve = _catalog_model_resolver(catalog)
    offered = [(prov, mid.strip()) for pair in available for prov, _, mid in [pair.partition(":")]
               if resolve(mid)[0] == model]
    explicit = {p for p, mid in offered if base in (f"{p}:{mid}", f"{p}/{mid}")}
    if explicit:
        return next(iter(explicit)) if len(explicit) == 1 else None
    matching = {p for p, mid in offered if base == mid}
    if matching:
        return next(iter(matching)) if len(matching) == 1 else None
    keys = _model_keys(model["id"], model)
    if norm(base) not in keys:
        prov, _, mid = base.partition(":" if ":" in base else "/")
        if resolve(mid)[0] == model:
            return prov
    providers = {p for p, _ in offered}
    return next(iter(providers)) if len(providers) == 1 else None


def _review_discovery(a):
    raw = _opt_str(a, "review_discovery", _opt_str(a, "available"))
    return [pair.strip() for pair in raw.split(",") if pair.strip()] if raw is not None else None


def _exposed_review_models(catalog, assets, available):
    if available is None:
        return None
    resolve = _catalog_model_resolver(catalog)
    models = []
    for pair in available:
        provider, _, mid = pair.partition(":")
        model, _, _ = _resolve_offer_model(resolve, mid, _provider_config(assets, provider))
        if model is not None:
            models.append(model)
    return models


def _review_families(models):
    return {model["family"] for model in models or () if model.get("family") and model.get("rating") != "unrated"}


def _review_need_label(need, models, available=()):
    if models is not None and need.startswith("!"):
        family, _, tier = need[1:].partition("/")
        if not any(model and model.get("family") == family for model in models):
            return f"another family at {tier}"
    if models is not None and need.startswith("provider:"):
        provider = need.removeprefix("provider:").partition("/")[0]
        if not any(pair.partition(":")[0] == provider for pair in available):
            return "a matching model"
    return need


def _review_implementer_effort(impl_id, baseline):
    stated = impl_id.rpartition("@")[2].strip().lower()
    return stated if stated in EFFORT_ORDER else baseline[0] if baseline else None


def _eval_select_reviewer(
    a, catalog, assets, avail, floors, tier, impl_id, now, ap=None, below_tier_mode="stage", assets_exists=False, record_followups=True
):
    """Evaluate the reviewer step without printing; return structured result dict."""
    lines = []
    detail = lambda s: lines.append(s) if _FULL else None
    exposed = _exposed_review_models(catalog, assets, _review_discovery(a))
    native_review = len(_review_families(exposed)) == 1
    m = resolve_implementer(catalog, impl_id)
    if not m:
        if exposed is None:
            detail(f"implementer {impl_id}: not in catalog")
        label = f" ({_show_entry(impl_id)})" if exposed is None else " (model is not in catalog)"
        return {
            "rc": 1,
            "kind": "error",
            "lines": lines,
            "action": f"fix --implementer{label}; pass the implementing model's catalog ID and rerun select",
            "candidate": None,
            "provider": None,
            "reviewer_stage": None,
            "provisional": False,
            "resume_iso": None,
        }
    rt = reviewer_tier(tier, a.risk)
    fail_on_low = bool(a.fail_on_low)
    ref = _resume_ref(_opt_str(a, "ref"), assets_exists)
    impl_provider = _implementer_provider(catalog, impl_id, avail, m)
    _, emerg = _emergency_access(catalog, assets, m, impl_provider, now)
    impl_baseline = best_effort(m, floors[tier], emerg)
    impl_effort = _review_implementer_effort(impl_id, impl_baseline)
    detail(f"tier {tier} (>= {floors[tier]}); reviewer tier {rt} (>= {floors[rt]})")
    detail(f"implementer (given): {m['family']} / {m['id']}" if exposed is None or m in exposed
           else "implementer: previous implementation")
    avail = _review_availability(a, avail)
    pick, wait, meet, notes, reasons = choose_reviewer(
        catalog, assets, avail, floors, rt, now, m, fail_on_low, a.risk, below_tier_mode,
        impl_below_tier=impl_baseline is None, impl_effort=impl_effort,
    )
    if pick:
        target = None
        if not pick[2]:
            lines.extend(_note_lines(_candidate_pace_notes(meet)))
            if not fail_on_low:
                target = _short_reset_target(catalog, assets, avail, meet, pick[1], rt, floors[rt], now,
                                             implementer=m, allow_unknown_pace=True)
                if target and (target.get("confirmed_short_reset") or all(c["over_pace"] for c in meet)):
                    return _queue_short_reset(target, lines, ap, ref, now, record_followups)
        lines.extend(_picked_pace_notes(pick[1], len(meet), short_reset=bool(target)))
        lines.extend(_reviewer_lines(rt, pick, m, floors[rt], always=True, native_review=native_review))
        reviewer_suffix = _reviewer_action_suffix(pick, m, native_review)
        act = f"dispatch reviewer {_dispatch_ref(pick[1])} now{reviewer_suffix}"
        fu_suffix = ""
        if a.risk == "high" and pick[0] != 1 and record_followups and not native_review:
            needs = f"!{m['family']}/{rt}"
            shown_need = _review_need_label(needs, exposed)
            if ref:
                record_followup(ap, {"kind": "preferred-review", "ref": ref, "needs": needs}, now=now)
                lines.append(f"followup recorded: [preferred-review] {ref} (needs {shown_need})")
                fu_suffix = "; a cross-family re-review follow-up was recorded"
            elif shown_need == needs:
                fu_suffix = ("; no assets file and no --ref, so no follow-up was recorded: queue the cross-family re-review "
                             f"with followups --add --kind preferred-review --ref <item> --needs '{needs}'")
            else:
                fu_suffix = "; pass --ref to record the cross-family review follow-up"
        act += fu_suffix
        return {
            "rc": 0,
            "kind": "dispatch_reviewer",
            "lines": lines,
            "action": act,
            "followup_suffix": fu_suffix,
            "reviewer_suffix": reviewer_suffix,
            "candidate": pick[1],
            "provider": pick[1]["provider"],
            "reviewer_stage": pick[0],
            "provisional": False,
            "resume_iso": None,
        }
    if wait:
        earliest_dt, needs = wait
        detail(
            f"NO REVIEWER: high-risk work under below_tier={below_tier_mode} takes a reviewer meeting {rt} (>= {floors[rt]}); "
            "wait for one to renew"
        )
        resume_iso, sched_line = _schedule_resume_line(f"{rt} reviewers", earliest_dt)
        if sched_line:
            lines.append(sched_line)
        rec = False
        if record_followups:
            rec, rline = _record_resume_lines(ap, ref, needs, resume_iso, now, fail_on_low=fail_on_low)
            lines.append(rline)
        return {
            "rc": 4,
            "kind": "hold",
            "lines": lines,
            "action": _stop_action_text(4, resume_iso, "the review", recorded=rec),
            "candidate": None,
            "provider": None,
            "reviewer_stage": None,
            "provisional": False,
            "resume_iso": resume_iso,
        }
    detail("NO REVIEWER: no non-excluded model remains (quota recovery order in references/harnesses.md)")
    lines.extend(_note_lines(notes))
    if reasons["threshold"] > 0 or (reasons["gated"] > 0 and reasons["exhausted"] == 0):
        cause = _gate_cause(reasons)
        return {
            "rc": 3,
            "kind": "ask" if cause == "ask" else "stop",
            "lines": lines,
            "action": _stop_action_text(3, None, "the review", cause),
            "candidate": None,
            "provider": None,
            "reviewer_stage": None,
            "provisional": False,
            "resume_iso": None,
        }
    if reasons["exhausted"] > 0:
        saw, earliest_dt, needs, _ = exhausted_tier_candidates(catalog, assets, avail, rt, floors[rt], now)
        label = f"{rt} reviewers"
        if not saw:
            _, earliest_dt, _, _ = exhausted_tier_candidates(catalog, assets, avail, "any", 0, now)
            needs, label = "any", "reviewers"
        resume_iso, sched_line = _schedule_resume_line(label, earliest_dt)
        if sched_line:
            lines.append(sched_line)
        rec = False
        if record_followups:
            rec, rline = _record_resume_lines(ap, ref, needs, resume_iso, now, fail_on_low=fail_on_low)
            lines.append(rline)
        return {
            "rc": 4,
            "kind": "hold",
            "lines": lines,
            "action": _stop_action_text(4, resume_iso, "the review", recorded=rec),
            "candidate": None,
            "provider": None,
            "reviewer_stage": None,
            "provisional": False,
            "resume_iso": resume_iso,
        }
    return {
        "rc": 2,
        "kind": "stop",
        "lines": lines,
        "action": _stop_action_text(2, None, notes=notes),
        "candidate": None,
        "provider": None,
        "reviewer_stage": None,
        "provisional": False,
        "resume_iso": None,
    }


def _parse_pme(val, allow_slash=False, allow_unknown=False):
    """Parse `provider:model@effort` (and `provider/model @ effort` if `allow_slash`) -> `(provider, model, effort)` or None."""
    if not isinstance(val, str) or not val.strip() or not val.isprintable() or ";" in val:
        return None
    pair, sep, eff = val.strip().rpartition("@")
    if not sep:
        return None
    pair = pair.strip()
    if ":" in pair:
        prov, _, mid = pair.partition(":")
    elif allow_slash and "/" in pair:
        prov, _, mid = pair.partition("/")
    else:
        return None
    prov, mid, eff = prov.strip(), mid.strip(), eff.strip().lower()
    if not prov or not mid or any(c.isspace() for c in prov) or (eff not in EFFORT_ORDER and not (allow_unknown and eff == "unknown")):
        return None
    return prov, mid, eff


def _canon_pme(val, catalog, key=False, allow_unknown=False):
    """Parse `--requested`/`--effective` to `provider:model-id@effort` or None. The provider id stays verbatim (it must match
    assets.yaml and the harness); `key=True` normalises it for comparing and grouping rows (old lowercase and verbatim alike)."""
    parsed = _parse_pme(val, allow_slash=True, allow_unknown=allow_unknown)
    if not parsed:
        return None
    prov, mid, eff = parsed
    resolve = _catalog_model_resolver(catalog)
    model, _ = resolve(mid, allow_prefixes=False)
    if model:
        canon_mid = norm(model["id"])
    elif resolve(mid)[0]:
        canon_mid = mid  # Preserve the vendor route in dispatch and attestation records.
    else:
        canon_mid = norm(mid)
    return f"{norm(prov) if key else prov}:{canon_mid}@{eff}"


def _parse_rubric(val):
    """Parse `size=N,uncertainty=N,deps=N,consequences=N,verification=N,coordination=N` -> dict or None."""
    if not isinstance(val, str) or not val.strip():
        return None
    found = {}
    for part in val.split(","):
        k, sep, v = part.partition("=")
        k, v = k.strip(), v.strip()
        if not sep or k not in RUBRIC_KEYS or k in found or v not in ("0", "1", "2"):
            return None
        found[k] = int(v)
    if len(found) != len(RUBRIC_KEYS):
        return None
    return {k: found[k] for k in RUBRIC_KEYS}


def _parse_orch_tier_key(k):
    if isinstance(k, bool):
        return None
    if isinstance(k, int) and k in (0, 1, 2):
        return k
    if isinstance(k, str) and k.strip() in ("0", "1", "2"):
        return int(k.strip())
    return None


def _orchestrator_prefs(assets):
    """Return `(cfg, notes)` for `preferences.orchestrator` with safe defaults and clamping."""
    notes, tiers, defaults = [], dict(ORCH_TIERS_DEFAULT), {}
    configured_tiers = _preference(assets, "orchestrator.tiers")
    if isinstance(configured_tiers, dict):
        for k, v in configured_tiers.items():
            ik = _parse_orch_tier_key(k)
            if ik is not None and isinstance(v, str) and v in FLOORS:
                tiers[ik] = v
    max_effort = "high"
    configured_effort = _preference(assets, "orchestrator.max_effort")
    if configured_effort is not None:
        if isinstance(configured_effort, str) and configured_effort in ORCH_EFFORTS:
            max_effort = configured_effort
        else:
            notes.append(f"preferences.orchestrator.max_effort: value {configured_effort!r} invalid or above high -> capped at high")
    configured_defaults = _preference(assets, "orchestrator.defaults")
    if isinstance(configured_defaults, dict):
        for k, v in configured_defaults.items():
            if not isinstance(k, str) or not k.strip():
                continue
            if not isinstance(v, str) or v not in ORCH_EFFORTS:
                notes.append(f"preferences.orchestrator.defaults[{k}]: invalid effort {v!r} -> ignored")
            elif EFFORT_ORDER[v] > EFFORT_ORDER[max_effort]:
                notes.append(f"preferences.orchestrator.defaults[{k}]: {v!r} exceeds max_effort {max_effort} -> capped at {max_effort}")
                defaults[k.strip()] = max_effort
            else:
                defaults[k.strip()] = v
    esc = _preference(assets, "orchestrator.max_escalations")
    max_escalations = esc if isinstance(esc, int) and not isinstance(esc, bool) and 0 <= esc <= 3 else 2
    lad = _preference(assets, "orchestrator.ladder")
    ladder = list(lad) if isinstance(lad, list) and lad else "auto"
    unf = _preference(assets, "orchestrator.unflagged_findings")
    return {
        "tiers": tiers, "max_effort": max_effort, "defaults": defaults, "max_escalations": max_escalations, "ladder": ladder,
        "unflagged_findings": unf if _is_int(unf) and unf >= 1 else 3,
        "phase_effort": "on" if _preference(assets, "orchestrator.phase_effort") == "on" else "off",
    }, notes


_is_int = lambda v: isinstance(v, int) and not isinstance(v, bool)  # noqa: E731


def _escalation_prefs(assets):
    """`preferences.escalation` for workers with defaults: `findings` (trigger threshold, >= 1) and `max` (cap, 0..3)."""
    f = _preference(assets, "escalation.findings")
    m = _preference(assets, "escalation.max")
    return {"findings": f if _is_int(f) and f >= 1 else 3, "max": m if _is_int(m) and 0 <= m <= 3 else 2}


def _classify_rubric(rubric, assets=None):
    """Pure rubric math shared by `classify` and `launch`: `(complexity, risk, orch_tier, total, rubric_str)`."""
    oprefs, _ = _orchestrator_prefs(assets)
    total = rubric["size"] + rubric["uncertainty"] + rubric["deps"] + rubric["verification"]
    complexity = "trivial" if total <= 1 else "standard" if total <= 3 else "hard" if total <= 6 else "frontier"
    risk = ("low", "medium", "high")[rubric["consequences"]]
    orch_tier = oprefs["tiers"][rubric["coordination"]]
    rubric_str = ",".join(f"{k}={rubric[k]}" for k in RUBRIC_KEYS)
    return complexity, risk, orch_tier, total, rubric_str


def classify_cmd(a):
    _begin(a)
    ap = _opt_str(a, "assets") or def_assets()
    assets = _assets_at(ap) if os.path.exists(ap) else None
    rubric = {k: getattr(a, k) for k in RUBRIC_KEYS}
    complexity, risk, orch_tier, total, rubric_str = _classify_rubric(rubric, assets)
    print(f"complexity: {complexity} (size {a.size} + uncertainty {a.uncertainty} + deps {a.deps} + verification {a.verification} = {total})")
    print(f"risk: {risk} (consequences {a.consequences})")
    print(f"orchestrator: {orch_tier} (coordination {a.coordination})")
    print(f"rubric: {rubric_str}")
    _action(
        f"select --complexity {complexity} --risk {risk} for workers and "
        f"select --role orchestrator --coordination {a.coordination} for the orchestrator; "
        "pass --rubric <rubric> to log"
    )
    return 0


def _eval_explicit_ladder(ladder_items, catalog, assets, avail, tier, floor, floors, max_effort, now, fail_on_low=False):
    """Filter explicit `provider:model@effort` ladder entries via `candidates()` plus effort/floor checks."""
    resolve = _catalog_model_resolver(catalog)

    usable, cnotes, _ = candidates(
        catalog, assets, avail, 0, floors, now,
        fail_on_low=fail_on_low, pick_top=True, max_effort=max_effort, exclude_coordinator=True,
    )
    by_pair = {c["pair"]: c for c in usable}
    reason_by_pair = {}
    for n in cnotes:
        p, sep, r = n.partition(": ")
        if sep and p not in reason_by_pair:
            reason_by_pair[p] = r

    surviving, notes = [], []
    for item in ladder_items:
        parsed = _parse_pme(item)
        if not parsed:
            notes.append("invalid configured provider:model@effort rung")
            continue
        prov, mid, eff = parsed
        pair, ambiguous = _match_catalog_offer(avail, resolve, prov, mid)
        if not pair:
            notes.append("configured rung is ambiguous" if ambiguous else "configured rung is not in --available")
            continue
        c = by_pair.get(pair)
        if not c:
            notes.append(f"{item}: {reason_by_pair.get(pair, 'not usable')}")
            continue
        emerg = c["blocked_efforts"]
        if eff in emerg or EFFORT_ORDER.get(eff, 99) > EFFORT_ORDER[max_effort]:
            notes.append(f"{item}: effort {eff} exceeds max_effort {max_effort}")
            continue
        sc = (c["model"].get("scores") or {}).get(eff)
        if not isinstance(sc, (int, float)) or isinstance(sc, bool):
            notes.append(f"{item}: effort {eff} is not rated")
            continue
        if sc < floor:
            notes.append(f"{item}: score {sc} below {tier} floor {floor}")
            continue
        surviving.append({**c, "effort": eff, "score": sc})
    return surviving, notes


def _compute_orchestrator_ladder(
    catalog, assets, avail, floors, coord, now, fail_on_low=False, ladder_override=None, max_escalations_override=None
):
    """Pure orchestrator ladder solver -> `(start_rung, same_rungs, switch_rung, notes, stop)`."""
    oprefs, pref_notes = _orchestrator_prefs(assets)
    if ladder_override is not None:
        oprefs = {**oprefs, "ladder": ladder_override}
    if max_escalations_override is not None:
        oprefs = {**oprefs, "max_escalations": max_escalations_override}
    tier, max_effort = oprefs["tiers"][coord], oprefs["max_effort"]
    floor = floors[tier]

    same_rungs, switch_rung, extra_notes = [], None, list(pref_notes)
    if oprefs["ladder"] != "auto":
        surviving, exp_notes = _eval_explicit_ladder(
            oprefs["ladder"], catalog, assets, avail, tier, floor, floors, max_effort, now, fail_on_low=fail_on_low
        )
        extra_notes.extend(exp_notes)
        if surviving:
            start_prov = surviving[0]["provider"]
            same_rungs = [r for r in surviving if r["provider"] == start_prov][: oprefs["max_escalations"] + 1]
            switch_rung = next((r for r in surviving if r["provider"] != start_prov), None)
        else:
            extra_notes.append("explicit orchestrator ladder had no usable entry; falling back to auto")

    if not same_rungs:
        cands, notes, reasons = candidates(
            catalog, assets, avail, floor, floors, now,
            fail_on_low=fail_on_low, max_effort=max_effort, exclude_coordinator=True,
        )
        cands.sort(key=lambda c: c["key"])
        extra_notes.extend(notes)
        if not cands:
            saw_ex_tier, earliest_dt, resume_needs, ex_cands = exhausted_tier_candidates(
                catalog, assets, avail, tier, floor, now, max_effort=max_effort, exclude_coordinator=True,
            )
            if saw_ex_tier and reasons["threshold"] == 0:
                if not resume_needs.lower().startswith("provider:") and ex_cands:
                    resume_needs = f"provider:{ex_cands[0]['provider']}/{ex_cands[0]['model']['id']}"
                return None, [], None, extra_notes, {"rc": 4, "tier": tier, "floor": floor, "earliest_dt": earliest_dt, "resume_needs": resume_needs, "cause": ""}
            if reasons["threshold"] > 0 or (reasons["gated"] > 0 and reasons["tier"] == 0 and reasons["exhausted"] == 0):
                return None, [], None, extra_notes, {"rc": 3, "tier": tier, "floor": floor, "earliest_dt": None, "resume_needs": None, "cause": _gate_cause(reasons)}
            return None, [], None, extra_notes, {"rc": 2, "tier": tier, "floor": floor, "earliest_dt": None, "resume_needs": None, "cause": ""}

        start_c = cands[0]
        start_prov, start_e, start_sc = start_c["provider"], start_c["effort"], start_c["score"]
        rated_start = _rated_efforts(start_c["model"], start_c["blocked_efforts"], max_effort=max_effort)
        rated_map = dict(rated_start)
        def_e = oprefs["defaults"].get(start_prov) or next((v for k, v in oprefs["defaults"].items() if norm(k) == norm(start_prov)), None)
        if def_e and def_e in rated_map and EFFORT_ORDER[def_e] > EFFORT_ORDER[start_e] and rated_map[def_e] >= floor:
            start_e, start_sc = def_e, rated_map[def_e]

        same_rungs, cur_max = [{**start_c, "effort": start_e, "score": start_sc}], start_sc
        for e, sc in rated_start:
            if EFFORT_ORDER[e] > EFFORT_ORDER[start_e] and sc > cur_max:
                same_rungs.append({**start_c, "effort": e, "score": sc})
                cur_max = sc
        for c in cands[1:]:
            if c["provider"] != start_prov or c["pair"] == start_c["pair"]:
                continue
            emerg = c["blocked_efforts"]
            for e, sc in _rated_efforts(c["model"], emerg, max_effort=max_effort):
                if sc > cur_max:
                    same_rungs.append({**c, "effort": e, "score": sc})
                    cur_max = sc
        same_rungs = same_rungs[: oprefs["max_escalations"] + 1]

        ladder_top = max(r["score"] for r in same_rungs)
        others = [c for c in cands if c["provider"] != start_prov]
        for c in others:
            emerg = c["blocked_efforts"]
            hit = next(((e, sc) for e, sc in _rated_efforts(c["model"], emerg, max_effort=max_effort) if sc > ladder_top), None)
            if hit:
                switch_rung = {**c, "effort": hit[0], "score": hit[1]}
                break
        if not switch_rung and others:
            scored = [
                (te[1], -idx, c, te[0]) for idx, c in enumerate(others)
                for te in [top_effort(c["model"], c["blocked_efforts"], max_effort=max_effort)]
                if te
            ]
            if scored:
                sc, _, c, e = max(scored)
                switch_rung = {**c, "effort": e, "score": sc}
                extra_notes.append(f"provider switch is not an escalation (score {sc} <= ladder top {ladder_top})")

    return same_rungs[0], same_rungs, switch_rung, extra_notes, {"rc": 0, "tier": tier, "floor": floor, "max_escalations": oprefs["max_escalations"]}


def _orch_action_suffix(switch_rung, name_rung=False):
    """Suffixes of select's orchestrator `action:` line, reused by `defer` refusals and `exhaust --self`; those pass
    `name_rung` so the clause names the phase-boundary provider-switch rung and is not read as a gate on the self-switch."""
    if switch_rung and name_rung:
        sw = f"; ask the user before the phase-boundary provider switch to {_cand_ref(switch_rung)}"
    else:
        sw = "; ask the user before the provider switch" if switch_rung else ""
    return sw + "; log it with --role orchestrator --rubric <rubric>"


def _eval_select_orchestrator(a, catalog, assets, avail, floors, now, ap=None, assets_exists=False, record_followups=True):
    """Evaluate orchestrator effort/model ladder and optional cross-provider switch without printing."""
    lines = []
    detail = lambda s: lines.append(s) if _FULL else None

    def _stop(rc, kind, action, resume_iso=None):
        return {
            "rc": rc,
            "kind": kind,
            "lines": lines,
            "action": action,
            "candidate": None,
            "provider": None,
            "reviewer_stage": None,
            "provisional": False,
            "resume_iso": resume_iso,
        }

    if _opt_str(a, "implementer"):
        lines.append("error: --implementer cannot be used with --role orchestrator")
        return _stop(1, "error", "fix select arguments (drop --implementer for --role orchestrator) and rerun select")
    coord = _opt_int(a, "coordination")
    if coord is None or coord not in (0, 1, 2):
        lines.append("error: --coordination 0|1|2 is required for --role orchestrator")
        return _stop(1, "error", "fix --coordination (0|1|2 required for --role orchestrator) and rerun select")
    phase, cur_raw = _opt_str(a, "phase"), _opt_str(a, "current")
    cur = _parse_pme(cur_raw, allow_slash=True) if cur_raw else None
    if bool(phase) != bool(cur_raw) or (cur_raw and not cur):
        lines.append("error: --phase plan|review|supervise and --current provider:model@effort go together for --role orchestrator")
        return _stop(1, "error", "fix --phase/--current (pass both; --current is the orchestrator's base rung) and rerun select")
    if cur and not _match_catalog_offer(avail, _catalog_model_resolver(catalog), cur[0], cur[1])[0]:
        return _stop(1, "error", "fix --current using the current harness discovery and rerun select")
    fail_on_low, ref_arg = bool(a.fail_on_low), _opt_str(a, "ref")
    ignored = [
        flag for flag, present in (
            ("--complexity", bool(_opt_str(a, "complexity"))),
            ("--risk", bool(_opt_str(a, "risk"))),
            ("--ui", _opt_bool(a, "ui")),
            ("--prefer-family", bool(_opt_str(a, "prefer_family"))),
            ("--fallback", bool(_opt_str(a, "fallback"))),
            ("--below-tier", bool(_opt_str(a, "below_tier"))),
        ) if present
    ]
    ignored_line = f"note: ignored for --role orchestrator: {', '.join(ignored)}" if ignored else None

    _, same_rungs, switch_rung, extra_notes, info = _compute_orchestrator_ladder(
        catalog, assets, avail, floors, coord, now, fail_on_low=fail_on_low
    )
    tier, floor, stop_rc = info["tier"], info["floor"], info["rc"]
    if stop_rc != 0:
        if ignored_line:
            lines.append(ignored_line)
        if _FULL:
            lines.append("NO CANDIDATE:" + "".join("\n  " + n for n in extra_notes))
        else:
            lines.extend(_note_lines(extra_notes))
        if stop_rc == 4:
            sched_iso, sched_line = _schedule_resume_line(f"orchestrator {tier} candidates", info["earliest_dt"])
            if sched_line:
                lines.append(sched_line)
            rec = False
            if record_followups:
                rec, rline = _record_resume_lines(
                    ap, _resume_ref(ref_arg, assets_exists), info["resume_needs"], sched_iso, now, fail_on_low=fail_on_low
                )
                lines.append(rline)
            return _stop(4, "hold", _stop_action_text(4, sched_iso, recorded=rec), resume_iso=sched_iso)
        if stop_rc == 3:
            cause = info["cause"]
            return _stop(3, "ask" if cause == "ask" else "stop", _stop_action_text(3, None, "", cause))
        return _stop(2, "stop", _stop_action_text(2, None, notes=extra_notes))

    lines.append(f"orchestrator tier {tier} (>= {floor}; coordination {coord})")
    lines.append("ladder: " + " -> ".join(_cand_ref(r) for r in same_rungs))
    if switch_rung:
        lines.append(f"provider switch (phase boundary, ask the user first): {_cand_ref(switch_rung)}")
    if _FULL:
        for r in same_rungs:
            detail(f"  rung: {_fmt_cand(r)}")
        if switch_rung:
            detail(f"  switch: {_fmt_cand(switch_rung)}")
    if ignored_line:
        lines.append(ignored_line)
    if not phase:
        lines.extend(_picked_pace_notes(same_rungs[0], len(same_rungs) + bool(switch_rung)))
    lines.extend(_note_lines(extra_notes))
    phase_act = None
    if phase:
        line, phase_act = _phase_effort(catalog, assets, _orchestrator_prefs(assets)[0], phase, cur, now)
        lines.append(line)
    act = phase_act or (
        f"launch the orchestrator on {_dispatch_ref(same_rungs[0])}; "
        "climb the ladder only on an escalation trigger (references/escalation.md)"
        + _orch_action_suffix(switch_rung)
    )
    return {
        "rc": 0,
        "kind": "dispatch_orchestrator",
        "lines": lines,
        "action": act,
        "candidate": same_rungs[0],
        "same_rungs": same_rungs,
        "switch_rung": switch_rung,
        "tier": tier,
        "provider": same_rungs[0]["provider"],
        "reviewer_stage": None,
        "provisional": False,
        "resume_iso": None,
    }


def _rung_model(catalog, mid):
    """Catalog model for a model id, name, or alias, or None."""
    return _catalog_model_resolver(catalog)(mid)[0]


def _phase_effort(catalog, assets, oprefs, phase, cur, now):
    """`(line, action)` for the orchestrator's effort at a phase boundary: plan keeps the base rung `cur`, review takes the
    next higher rated effort (<= max_effort), supervise the next lower one (never below low); same model and provider.
    `action` is None while `preferences.orchestrator.phase_effort` is off (the line is then a note)."""
    prov, mid, eff = cur
    m = _rung_model(catalog, mid)
    here = _offer_ref(prov, mid, eff)
    if oprefs["phase_effort"] != "on":
        return f"note: phase effort is off (preferences.orchestrator.phase_effort); stay on {here}", None
    allowed, emerg = _emergency_access(catalog, assets, m, prov, now)
    rated = _rated_efforts(m, emerg, max_effort=oprefs["max_effort"]) if allowed else []
    rank, cur_sc = EFFORT_ORDER.get(eff, 99), _rung_score(m, eff)
    new = eff
    if phase == "review":
        new = next((e for e, v in rated if EFFORT_ORDER.get(e, 99) > rank and (cur_sc is None or v > cur_sc)), eff)
    elif phase == "supervise":
        new = next((e for e, _ in reversed(rated) if EFFORT_ORDER["low"] <= EFFORT_ORDER.get(e, 99) < rank), eff)
    to = _offer_ref(prov, mid, new)
    return f"phase effort: {phase} -> {to}", (f"at this phase boundary switch the orchestrator in place to {to}" if new != eff else f"stay on {here}")


def select_orchestrator(a, catalog, assets, avail, floors, now, ap=None, assets_exists=False):
    """Select an orchestrator effort/model ladder and optional cross-provider switch."""
    res = _eval_select_orchestrator(a, catalog, assets, avail, floors, now, ap=ap, assets_exists=assets_exists)
    for line in res["lines"]:
        print(line)
    _action(res["action"])
    return res["rc"]


def select_reviewer_only(a, catalog, assets, avail, floors, tier, impl_id, now, ap=None, below_tier_mode="stage", assets_exists=False):
    """Reviewer step: the implementer already ran, so rank the reviewer against the model that did."""
    res = _eval_select_reviewer(
        a, catalog, assets, avail, floors, tier, impl_id, now, ap=ap, below_tier_mode=below_tier_mode, assets_exists=assets_exists
    )
    for line in res["lines"]:
        print(line)
    _action(res["action"])
    return res["rc"]


def _select_manual_reset(a, catalog, assets, avail, tier, floors, now, max_effort=None, exclude_coordinator=False):
    """Preview recovery with the normal selector and ask only if a restored offer wins."""
    providers = (assets or {}).get("providers") or []
    restored = {}
    floor = floors[tier]
    for p in providers:
        if p.get("manual_reset") is not True:
            continue
        pid = p["id"]
        offered = [pair for pair in avail if _pool_id(assets, pair.partition(":")[0]) == pid]
        saw, _, _, _ = exhausted_tier_candidates(
            catalog, assets, offered, tier, floor, now,
            max_effort=max_effort, exclude_coordinator=exclude_coordinator,
        )
        if not saw:
            continue
        usable, _, _ = candidates(
            catalog, assets, offered, floor, floors, now,
            max_effort=max_effort, exclude_coordinator=exclude_coordinator,
        )
        if usable:
            continue

        pool = {**p, "status": "ok"}
        if isinstance(p.get("groups"), list):
            pool["groups"] = [
                {**g, "status": "ok" if group_state(g, now)[0] == "exhausted" else g.get("status", "ok"),
                 "exhausted_models": {}}
                if isinstance(g, dict) else g for g in p["groups"]
            ]
        restored[pid] = pool

    if not restored:
        return None

    simulated = {**assets, "providers": [restored.get(p.get("id"), p) for p in providers]}
    preview = _eval_select(a, record_followups=False, assets_override=simulated)
    winner = preview["candidate"]
    if winner is None or _pool_id(assets, winner["provider"]) not in restored or winner["score"] < floor:
        return None

    pid = winner["provider"]
    p, _, _ = provider_state(assets, pid, now)
    mid = winner["pair"].partition(":")[2]
    model = winner["model"]
    group = model_group(p, mid, model)
    scoped = group is not None and (group_state(group, now)[0] == "exhausted" or bool(_locked(group, mid, model, now)))
    fallback = _eval_select(a, record_followups=False, assets_override=assets)
    return _manual_reset_selection(fallback, pid, scoped=scoped)


def _manual_reset_action(provider, fallback=None, scoped=False):
    confirm = f"orch.py status {provider} ok"
    if scoped:
        confirm += " and clear the reset group's or model's exhaustion in assets.yaml"
    if not fallback:
        fallback = "run select with the exhausted model removed to find a fallback"
    return (
        f"ask the user once to apply the manual reset for {provider}; "
        f"after confirmation run {confirm} and rerun select; if the user declines or does not respond, {fallback}"
    )


def _manual_reset_selection(res, provider, scoped=False):
    if res["kind"] == "error":
        return res
    return {**res, "rc": 3, "kind": "ask", "candidate": None, "provider": None, "resume_iso": None,
            "action": _manual_reset_action(provider, res["action"], scoped=scoped)}


def _eval_select(a, record_followups=True, manual_reset=False, assets_override=None, note_pending=False, gate=None):
    """Run select's exact filtering, ranking, fallback, and reviewer logic without printing."""
    now = get_now(_opt_str(a, "now"))
    ap = _opt_str(a, "assets") or def_assets()
    catalog = load_catalog_with_local(DEF_CATALOG if not _opt_str(a, "catalog") else _opt_str(a, "catalog"), ap)
    assets_exists = os.path.exists(ap)
    assets = _asset_view(assets_override) if assets_override is not None else _assets_at(ap, validate=True) if assets_exists else None
    if note_pending:
        assets = _observe_followups(ap, assets, now)

    def evaluate(snapshot, record):
        return _eval_selection(a, catalog, snapshot, now, ap, assets_exists, record, manual_reset)

    if gate is not None:
        gate.inputs = lambda: _selection_gate_inputs(a, assets, catalog)
        gate.assets, gate.now = assets, now
    result = evaluate(assets, record_followups)
    if note_pending and result["kind"] != "error":
        stale = sum(_expired_followup(fu, assets, now)
                    for fu in (assets or {}).get("followups") or [] if isinstance(fu, dict))
        if stale:
            result["lines"].append(f"note: {stale} stale follow-up(s); run orch.py followups --stale")
    if note_pending and result["kind"] != "error":
        result["lines"].extend(_pending_approval_notes(catalog, assets, evaluate, _review_discovery(a)))
    return result


def _selection_gate_inputs(a, assets, catalog):
    return {
        "request": {name: getattr(a, name, None) for name in (
            "role", "complexity", "risk", "coordination", "available", "review_discovery",
            "implementer", "ui", "prefer_family", "fallback", "below_tier", "current",
            "phase", "ladder", "max_escalations", "fail_on_low", "exclude_provider",
            "exclude_model", "no_queue", "pool_busy", "pool_cap")},
        "assets": {key: value for key, value in (assets or {}).items() if key in ("providers", "preferences")},
        "models": catalog.get("models"),
    }


def _gate_resume_entries(path, ref, retry_after, *, needs=None):
    if not retry_after and not needs:
        return []
    return [entry for entry in (_assets_at(path) or {}).get("followups") or []
            if isinstance(entry, dict) and entry.get("kind") == "resume"
            and entry.get("ref") == (ref or "current-task") and entry.get("after") == retry_after
            and (needs is None or entry.get("needs") == needs)]


def _pending_approval_notes(catalog, assets, evaluate, available=None):
    approvals = _approval_lists(assets)
    pending = dict.fromkeys(
        (key, target, until) for key, entries in approvals.items()
        for _, target, until, _ in _approval_entries(catalog, key, entries)
        if target is not None and isinstance(until, str)
    )
    if not pending:
        return []

    baseline = evaluate(assets, False)
    effects, notes = {}, []
    for key, target, until in pending:
        if (key, target) not in effects:
            snapshot = {
                name: ({**value, key: [*approvals[key], target]} if name == "preferences" else value)
                for name, value in assets.items()
            }
            alternative = evaluate(snapshot, False)
            effects[key, target] = (alternative["rc"], alternative["action"]) != (baseline["rc"], baseline["action"])
        if effects[key, target]:
            shown = target
            if available is not None:
                offered = {part.strip() for pair in available for part in (pair.partition(":")[0], pair.partition(":")[2])}
                base = target.removesuffix(":*").partition("@")[0]
                if base not in offered:
                    shown = "for a discovered offer"
            notes.append(f"note: {key} {shown} ({until}) is pending; run probe to pin its reset, then rerun select")
    return _capped(dict.fromkeys(notes))


def _handback_rung(resolve, value):
    parsed = _parse_pme(value, allow_slash=True)
    if parsed:
        provider, model, effort = parsed
        entry, _ = resolve(model)
        return provider, entry["id"] if entry else norm(model), effort
    return None


def _early_handbacks(path, resolve, now, hours, *, repo=None, ref=None):
    counts = {}
    for _, row in _ledger_entries(path):
        if row.get("event") != "complete" or row.get("outcome") != "incomplete" or _entry_role(row) != "implementer":
            continue
        if ref is not None and (row.get("repo"), _ledger_ref_key(row.get("ref"))) != (repo, ref):
            continue
        stamp = _ts(row)
        if stamp is None or not 0 <= (now - stamp).total_seconds() <= hours * 3600:
            continue
        if rung := _handback_rung(resolve, row.get("effective")):
            counts.setdefault(rung, set()).add((row.get("repo"), _ledger_ref_key(row.get("ref")), row.get("run_id")))
    return {rung: len(runs) for rung, runs in counts.items()}


def _rank_handbacks(a, catalog, assets, ap, now):
    limit = _process_option({}, "early_handback_limit", _preference(assets, "select.early_handback_limit"),
                            EARLY_HANDBACK_LIMIT, _NONNEGATIVE_INT)
    hours = _process_option({}, "early_handback_window_hours", _preference(assets, "select.early_handback_window_hours"),
                            EARLY_HANDBACK_WINDOW_HOURS)
    counts = (_early_handbacks(_opt_str(a, "ledger") or def_ledger(ap), _catalog_model_resolver(catalog), now, hours)
              if limit else {})

    def rank(rows, key):
        demoted = {}
        for row in rows:
            rung = (row["provider"], row["model"]["id"], row["effort"])
            if (count := counts.get(rung, 0)) and count >= limit:
                demoted[rung] = count
        rows.sort(key=lambda row: ((row["provider"], row["model"]["id"], row["effort"]) in demoted, key(row)))
        return _capped(f"note: demoted {provider}:{model}@{effort} ({count} early handbacks in {hours}h)"
                       for (provider, model, effort), count in sorted(demoted.items()))

    return rank


def _eval_selection(a, catalog, assets, now, ap, assets_exists, record_followups, manual_reset):
    lines = []
    detail = lambda s: lines.append(s) if _FULL else None
    if assets is None:
        detail(f"[note] no assets file at {ap}: defaults (all providers ok, policy normal)")
    floors = {**FLOORS, **(_preference(assets, "tier_floors") or {})}
    avail = [x.strip() for x in a.available.split(",") if x.strip()]
    bad = bad_available_entries(avail, catalog)
    if bad:
        lines.append("note: --available entries are not provider:model: " + ", ".join(_capped([_show_entry(x) for x in bad])))
        return {
            "rc": 1,
            "kind": "error",
            "lines": lines,
            "action": "fix --available (comma-separated <provider>:<model-id> pairs as discovery lists them) and rerun select; dispatch only the model its action line names",
            "candidate": None,
            "provider": None,
            "reviewer_stage": None,
            "provisional": False,
            "resume_iso": None,
        }
    excluded = set(_opt_list(a, "exclude_provider"))
    if avail and excluded and all(pair.partition(":")[0] in excluded for pair in avail):
        item = _opt_str(a, "ref") or "this item"
        return {"rc": 2, "kind": "stop", "lines": lines, "candidate": None, "provider": None, "reviewer_stage": None,
                "provisional": False, "resume_iso": None,
                "action": f"all candidates refused {item}; report to the owner with each refusal's provider and excerpt"}
    avail = [pair for pair in avail if pair.partition(":")[0] not in excluded]
    raw_role = _opt_str(a, "role")
    impl_id = _opt_str(a, "implementer")
    if raw_role == "orchestrator":
        coord = _opt_int(a, "coordination")
        if manual_reset and coord in (0, 1, 2) and not _opt_str(a, "phase"):
            oprefs, _ = _orchestrator_prefs(assets)
            reset = _select_manual_reset(a, catalog, assets, avail, oprefs["tiers"][coord], floors, now,
                                         max_effort=oprefs["max_effort"], exclude_coordinator=True)
            if reset:
                return reset
        res = _eval_select_orchestrator(
            a, catalog, assets, avail, floors, now, ap=ap, assets_exists=assets_exists, record_followups=record_followups
        )
        res["lines"] = lines + res["lines"]
        return res
    if raw_role == "implementer" and impl_id:
        lines.append("error: --implementer cannot be used with --role implementer")
        return {
            "rc": 1,
            "kind": "error",
            "lines": lines,
            "action": "fix select arguments (use --role reviewer with --implementer, or drop --implementer) and rerun select",
            "candidate": None,
            "provider": None,
            "reviewer_stage": None,
            "provisional": False,
            "resume_iso": None,
        }
    if raw_role == "reviewer" and not impl_id:
        lines.append("error: --implementer is required for --role reviewer")
        return {
            "rc": 1,
            "kind": "error",
            "lines": lines,
            "action": "fix --implementer (required for --role reviewer) and rerun select",
            "candidate": None,
            "provider": None,
            "reviewer_stage": None,
            "provisional": False,
            "resume_iso": None,
        }
    eff_role = raw_role or ("reviewer" if impl_id else DEFAULT_SELECT_ROLE)
    complexity = _opt_str(a, "complexity")
    risk = _opt_str(a, "risk")
    if not complexity or not risk:
        lines.append(f"error: --complexity and --risk are required for --role {eff_role}")
        return {
            "rc": 1,
            "kind": "error",
            "lines": lines,
            "action": f"fill --complexity and --risk from classify for --role {eff_role}, then rerun select",
            "candidate": None,
            "provider": None,
            "reviewer_stage": None,
            "provisional": False,
            "resume_iso": None,
        }
    tier = TIER[complexity][risk]
    if manual_reset:
        reset_tier = reviewer_tier(tier, risk) if impl_id else tier
        reset = _select_manual_reset(a, catalog, assets, avail, reset_tier, floors, now)
        if reset:
            return reset
    prefer_family = _opt_str(a, "prefer_family")
    fallback_mode = _opt_str(a, "fallback") or _preference(assets, "ui_fallback") or "proceed"
    below_tier_mode = _opt_str(a, "below_tier") or _preference(assets, "below_tier") or "stage"
    ref_arg = _opt_str(a, "ref")
    ignored = [f for f, on in (("--coordination", _opt_int(a, "coordination") is not None), ("--phase", bool(_opt_str(a, "phase"))),
                               ("--current", bool(_opt_str(a, "current")))) if on]
    if ignored:
        lines.append(f"note: ignored for --role {eff_role}: {', '.join(ignored)}")

    if impl_id:
        res = _eval_select_reviewer(
            a,
            catalog,
            assets,
            avail,
            floors,
            tier,
            impl_id,
            now,
            ap=ap,
            below_tier_mode=below_tier_mode,
            assets_exists=assets_exists,
            record_followups=record_followups,
        )
        res["lines"] = lines + res["lines"]
        return res

    rank_family = prefer_family or (None if a.ui else _catalog_family(catalog, _preference(assets, "implementer_family")))
    cands, notes, reasons = candidates(
        catalog,
        assets,
        avail,
        floors[tier],
        floors,
        now,
        ui_primary=bool(a.ui),
        prefer_family=rank_family,
        fail_on_low=bool(a.fail_on_low),
    )
    rank = _rank_handbacks(a, catalog, assets, ap, now)
    lines.extend(rank(cands, lambda c: c["key"]))
    detail(f"tier {tier} (>= {floors[tier]})")
    native_review = len(_review_families(_exposed_review_models(catalog, assets, _review_discovery(a)))) == 1
    if not cands:
        below_cands, _, _ = candidates(
            catalog,
            assets,
            avail,
            0,
            floors,
            now,
            ui_primary=bool(a.ui),
            prefer_family=prefer_family,
            fail_on_low=bool(a.fail_on_low),
            pick_top=True,
            task_floor=floors[tier],
        )
        lines.extend(rank(below_cands, lambda c: (-c["score"], c["key"])))
        saw_ex_tier, earliest_dt, resume_needs, ex_cands = exhausted_tier_candidates(
            catalog,
            assets,
            avail,
            tier,
            floors[tier],
            now,
            ui_primary=bool(a.ui),
            prefer_family=prefer_family,
        )
        fmt = _fmt_cand
        rt = reviewer_tier(tier, a.risk)

        # Staging/proceeding below tier only makes sense while a tier-meeting model waits on quota renewal.
        can_stage = bool(below_cands) and saw_ex_tier
        ref_val = _resume_ref(ref_arg, assets_exists)
        earliest_iso = earliest_dt.isoformat(timespec="seconds") if earliest_dt else None
        resume_iso = (earliest_dt + RESUME_MARGIN).isoformat(timespec="seconds") if earliest_dt else None
        if can_stage and below_tier_mode == "stage":
            impl = below_cands[0]
            target = ex_cands[0] if ex_cands else None
            reset_txt = earliest_iso or "unknown"
            resume_txt = resume_iso or "reset + 2m"
            resume_sched_txt = f"; schedule phase 2 resume at {resume_iso}" if resume_iso else ""
            target_txt = (
                f"{target['provider']} / {target['model']['id']} @ {target['effort']} "
                f"(score {target['score']}, policy {target['policy']})"
                if target
                else f"first usable {tier} (>= {floors[tier]}) model"
            )
            detail(
                f"STAGE (below_tier=stage): no usable candidate meets {tier} (>= {floors[tier]}); "
                f"starting phase 1 below tier (earliest {tier} reset: {reset_txt}{resume_sched_txt})."
            )
            detail(f"implementer (phase 1, low-risk only — read, plan, failing tests/red; below {tier}): {fmt(impl)}")
            detail(
                f"phase 2 (risky change, destructive steps, review; requires {tier} >= {floors[tier]}): "
                f"at the phase 1 boundary switch same child in place to {target_txt} immediately. "
                "Send one continue message only for a verified or observed (harness, provider) pair that resumes "
                f"own-provider quota stops (references/harnesses.md); otherwise wait for the scheduled resume at {resume_txt}, "
                "a double check that re-reads the child and acts only while it is idle. "
                f"A harness that cannot switch in place should defer the new Phase 2 child until {resume_txt}; "
                f"on a harness without a scheduler, report the reset time ({reset_txt}) to the user."
            )
            if record_followups:
                _, rline = _record_resume_lines(ap, ref_val, resume_needs, resume_iso, now, fail_on_low=bool(a.fail_on_low))
                lines.append(rline)
                if ref_val:
                    assets = _assets_at(ap)
            if a.risk == "high":
                detail(f"reviewer ({rt}): high-risk work under stage takes a reviewer meeting {rt} (>= {floors[rt]}); select it when the review step starts in phase 2")
            else:
                detail(f"reviewer ({rt}): select when the review step starts in phase 2 (fallback order)")
            lines.extend(_picked_pace_notes(impl, len(below_cands)))
            lines.extend(_note_lines(notes))
            lines.extend(_due_lines(due_followups(catalog, assets, now, available=avail), catalog, assets, avail))
            act = (
                f"stage: dispatch Phase 1 {_dispatch_ref(impl)} now; switch to "
                + (_cand_ref(target) if target else f"the first usable {tier} model")
                + f" at the Phase 1 boundary (earliest reset {reset_txt}), with a resume double check at {resume_iso or 'reset + 2m'}"
            )
            return {
                "rc": 0,
                "kind": "stage",
                "lines": lines,
                "action": act,
                "candidate": impl,
                "target": target,
                "tier": tier,
                "provider": impl["provider"],
                "reviewer_stage": None,
                "provisional": False,
                "resume_iso": resume_iso,
            }

        if can_stage and below_tier_mode == "proceed":
            impl = below_cands[0]
            reset_txt = earliest_iso or "unknown"
            detail(
                f"[provisional] (below_tier=proceed): no usable candidate meets {tier} (>= {floors[tier]}, "
                f"earliest reset: {reset_txt}); proceeding with best available below-tier model for all phases "
                f"— tier-meeting ({tier}) re-review follow-up required"
            )
            if record_followups:
                _, rline = _record_resume_lines(ap, ref_val, resume_needs, resume_iso, now, fail_on_low=bool(a.fail_on_low))
                lines.append(rline)
                if ref_val:
                    assets = _assets_at(ap)
            detail(f"implementer: {fmt(impl)}")
            pick, wait, *_ = choose_reviewer(
                catalog, assets, avail, floors, rt, now, impl["model"], bool(a.fail_on_low), a.risk, below_tier_mode,
                impl_below_tier=True, impl_effort=impl["effort"],
            )
            if pick:
                lines.extend(_reviewer_lines(rt, pick, impl["model"], floors[rt], native_review=native_review))
            elif wait:
                detail(
                    f"reviewer ({rt}): high-risk work under {below_tier_mode} takes a reviewer meeting {rt} (>= {floors[rt]}); "
                    f"wait for one to renew (needs {wait[1]})"
                )
            lines.extend(_picked_pace_notes(impl, len(below_cands)))
            lines.extend(_note_lines(notes))
            lines.extend(_due_lines(due_followups(catalog, assets, now, available=avail), catalog, assets, avail))
            act = (
                f"dispatch {_dispatch_ref(impl)} now (below {tier}); choose the reviewer when its step starts; "
                "mark it provisional (log --provisional)"
            )
            return {
                "rc": 0,
                "kind": "dispatch",
                "lines": lines,
                "action": act,
                "candidate": impl,
                "provider": impl["provider"],
                "reviewer_stage": None,
                "provisional": True,
                "resume_iso": resume_iso,
            }

        if _FULL:
            lines.append("NO CANDIDATE:" + ("".join("\n  " + n for n in notes)))
        else:
            lines.extend(_note_lines(notes))
        if saw_ex_tier and reasons["threshold"] == 0:
            sched_iso, sched_line = _schedule_resume_line(f"{tier} candidates", earliest_dt)
            if sched_line:
                lines.append(sched_line)
            rec = False
            if record_followups:
                rec, rline = _record_resume_lines(ap, ref_val, resume_needs, sched_iso, now, fail_on_low=bool(a.fail_on_low))
                lines.append(rline)
            return {
                "rc": 4,
                "kind": "hold",
                "lines": lines,
                "action": _stop_action_text(4, sched_iso, recorded=rec),
                "candidate": None,
                "provider": None,
                "reviewer_stage": None,
                "provisional": False,
                "resume_iso": sched_iso,
            }
        if reasons["threshold"] > 0 or (reasons["gated"] > 0 and reasons["tier"] == 0 and reasons["exhausted"] == 0):
            cause = _gate_cause(reasons)
            return {
                "rc": 3,
                "kind": "ask" if cause == "ask" else "stop",
                "lines": lines,
                "action": _stop_action_text(3, None, "", cause),
                "candidate": None,
                "provider": None,
                "reviewer_stage": None,
                "provisional": False,
                "resume_iso": None,
            }
        return {
            "rc": 2,
            "kind": "stop",
            "lines": lines,
            "action": _stop_action_text(2, None, notes=notes),
            "candidate": None,
            "provider": None,
            "reviewer_stage": None,
            "provisional": False,
            "resume_iso": None,
        }

    impl = cands[0]
    fmt = _fmt_cand
    target = None
    if not a.fail_on_low:
        target = _short_reset_target(catalog, assets, avail, cands, impl, tier, floors[tier], now, ui=a.ui,
                                     prefer_family=prefer_family, allow_unknown_pace=True)
        if target and (target.get("confirmed_short_reset") or all(c["over_pace"] for c in cands)):
            lines.extend(_note_lines(notes))
            return _queue_short_reset(target, lines, ap, _resume_ref(ref_arg, assets_exists), now, record_followups)

    pref_need = None
    pref_kind = None
    provisional = False
    skipped_followup = False
    if a.ui and "ui-ux-review" not in (impl["model"].get("strengths") or []):
        pref_need = "ui-ux-review"
        pref_kind = "ui-review"
    elif prefer_family and not _model_matches_need(impl["model"], prefer_family):
        pref_need = prefer_family.strip().lower()
        pref_kind = "preferred-review"

    if pref_need:
        pref_state, earliest = classify_unmet_preference(
            catalog, assets, avail, pref_need, floors[tier], now, fail_on_low=bool(a.fail_on_low)
        )
        if pref_state == "not-offered":
            lines.append(
                "[note] preferred option unavailable in this harness; "
                f"using best available model ({fmt(impl)})"
            )
        else:
            reset_txt = earliest or "unknown"
            if fallback_mode == "defer":
                detail(
                    f"DEFER: preferred {pref_need} exhausted (earliest reset: {reset_txt}). "
                    "Recommend waiting for reset (non-urgent work)."
                )
                detail(f"  fallback if urgent: {fmt(impl)}")
                lines.extend(_note_lines(notes))
                when = _plus_margin(earliest)
                return {
                    "rc": 3,
                    "kind": "hold",
                    "lines": lines,
                    "action": (
                        f"hold until {when or 'the preferred model renews (time unknown)'} "
                        f"(preferred {pref_need} exhausted); record a resume follow-up"
                    ),
                    "candidate": None,
                    "provider": None,
                    "reviewer_stage": None,
                    "provisional": False,
                    "resume_iso": when,
                    "pref_need": pref_need,
                }
            if fallback_mode == "ask":
                detail(
                    f"ASK: preferred {pref_need} exhausted (earliest reset: {reset_txt}). "
                    f"Ask the user once: proceed provisionally with {fmt(impl)} (and queue follow-up review) or wait for reset?"
                )
                lines.extend(_note_lines(notes))
                return {
                    "rc": 3,
                    "kind": "ask",
                    "lines": lines,
                    "action": (
                        f"ask the user once (preferred {pref_need} exhausted: proceed provisionally with "
                        f"{_dispatch_ref(impl)} and queue a follow-up review, or wait until {_plus_margin(earliest) or 'it renews'})"
                    ),
                    "candidate": None,
                    "provider": None,
                    "reviewer_stage": None,
                    "provisional": False,
                    "resume_iso": _plus_margin(earliest),
                }
            # proceed (default)
            provisional = True
            detail(
                f"[provisional] preferred {pref_need} exhausted (earliest reset: {reset_txt}); "
                "proceeding with fallback model — follow-up review required"
            )
            if assets_exists or ref_arg:
                if record_followups:
                    fu_entry = {
                        "kind": pref_kind,
                        "ref": ref_arg or "current-task",
                        "needs": pref_need,
                    }
                    if earliest:
                        fu_entry["after"] = earliest
                    record_followup(ap, fu_entry, now=now)
                    lines.append(f"followup recorded: [{fu_entry['kind']}] {fu_entry['ref']} (needs {pref_need}, after {reset_txt})")
                    assets = _assets_at(ap)
            else:
                skipped_followup = True

    detail(f"implementer: {fmt(impl)}")

    rt = reviewer_tier(tier, a.risk)
    pick, wait, *_ = choose_reviewer(
        catalog, assets, avail, floors, rt, now, impl["model"], bool(a.fail_on_low), a.risk, below_tier_mode,
        impl_effort=impl["effort"],
    )
    if pick:
        lines.extend(_reviewer_lines(rt, pick, impl["model"], floors[rt], native_review=native_review))
    elif wait:
        detail(
            f"reviewer ({rt}): high-risk work under {below_tier_mode} takes a reviewer meeting {rt} (>= {floors[rt]}); "
            f"wait for one to renew (needs {wait[1]})"
        )
    lines.extend(_picked_pace_notes(impl, len(cands), short_reset=bool(target)))
    lines.extend(_note_lines(notes))
    lines.extend(_due_lines(due_followups(catalog, assets, now, available=avail), catalog, assets, avail))
    act = (
        f"dispatch {_dispatch_ref(impl)} now; choose the reviewer when its step starts"
        + ("; mark it provisional (log --provisional)" if provisional else "")
        + ("; no assets file, so no follow-up was recorded: queue the preferred-model review yourself" if skipped_followup else "")
    )
    return {
        "rc": 0,
        "kind": "dispatch",
        "lines": lines,
        "action": act,
        "candidate": impl,
        "provider": impl["provider"],
        "reviewer_stage": None,
        "provisional": provisional,
        "resume_iso": None,
        "pref_need": pref_need,
    }


def _rule_surface(rule):
    return "conversation" if rule in CONVERSATION_RULES else "subagent"


def _surface_preferences(assets):
    return {
        "delegate_high_risk": _preference(assets, "surface.delegate_high_risk"),
        "orchestrator_min_phases": _preference(assets, "surface.orchestrator_min_phases"),
        "orchestrator_min_children": _preference(assets, "surface.orchestrator_min_children"),
        "orchestrator_min_hours": _preference(assets, "surface.orchestrator_min_hours"),
        "orchestrator_on_stacked": _preference(assets, "surface.orchestrator_on_stacked"),
        "orchestrator_on_other_repo": _preference(assets, "surface.orchestrator_on_other_repo"),
        "orchestrator_on_owner_steers": _preference(assets, "surface.orchestrator_on_owner_steers"),
    }


def surface_cmd(a):
    _begin(a)
    if a.phases < 0 or a.children < 0 or not 0 <= a.expected_hours < float("inf"):
        _action("pass non-negative counts and finite expected hours")
        return 1
    if a.repo is not None and not _typed_process_field("Repo-name", a.repo):
        _action("pass a canonical repository name or alias with --repo")
        return 1
    root = _default_repo_dir()
    assets = _assets_at(a.assets or def_assets())
    loaded = _load_repo_policy(root, check_fs=False, decode_errors="strict")
    policy = loaded["parsed"]
    if loaded.get("read_error") or "Surface" in loaded["invalid_fields"]:
        _action("repair the repository's surface policy and rerun surface")
        return 1
    project = _map(policy.get("Surface"))
    options = {key: _process_option(project, key, value, SURFACE_DEFAULTS[key], _PROCESS_MAPS["Surface"][key])
               for key, value in _surface_preferences(assets).items()}
    aliases = {alias.casefold(): name.casefold() for alias, name in _repo_aliases(assets).items()}
    current = _log_repo(None, {}, root) if a.repo else None
    if a.repo and current is None:
        print("note: current repository name is unknown; set Repo-name to enable comparison")
    other_repo = bool(a.repo and current and _alias_repo(a.repo.casefold(), aliases)
                      != _alias_repo(current.casefold(), aliases))
    triggers = (
        a.owner_steers and options["orchestrator_on_owner_steers"],
        other_repo and options["orchestrator_on_other_repo"],
        a.stacked and options["orchestrator_on_stacked"],
        a.phases >= options["orchestrator_min_phases"],
        a.children >= options["orchestrator_min_children"],
        a.expected_hours >= options["orchestrator_min_hours"],
    )
    rule = ("harness" if a.no_conversations else
            next((rule for rule, fires in zip(CONVERSATION_RULES, triggers) if fires), "bounded-work"))
    surface = _rule_surface(rule)
    print(f"surface: {surface}")
    print("role: orchestrator" if surface == "conversation" else "role: worker")
    print(f"rule: {rule}")
    gate = _Gate(a, "surface", a.repo, assets=assets, root=root)
    gate.inputs = {"rules": triggers, "policy": policy.get("Conversations"),
                   "preference": _preference(assets, "new_conversations")}
    if surface == "subagent":
        gate.passed()
        _action("delegate as subagent")
        return 0
    if not a.approved and (_preference(assets, "new_conversations") != "allow"
                           or policy.get("Conversations", "allow") != "allow"
                           or "Conversations" in loaded["invalid_fields"]):
        return gate.hold("conversation-approval", "ask the owner to authorize a new orchestrator conversation; then rerun surface with --approved")
    gate.passed(manual="override" if a.approved else None)
    _action("launch orchestrator conversation via orch.py launch <spec>")
    return 0


def _selection_plan(a):
    if not (value := _opt_str(a, "plan")):
        return None
    ap = _opt_str(a, "assets") or def_assets()
    plan = _read_plan(_item_path(a, value, ap), strict=True)
    item = _opt_str(a, "ref")
    if plan["closed"]:
        raise ValueError("select an item in an open plan")
    if not item or not (row := _item_target(plan, item)) or row["id"] != item:
        raise ValueError("pass the current plan item's stable ID with --ref")
    return plan, _dispatch_receipts(plan["path"])


def _selection_action(a, plan, decision):
    if plan is not None:
        ap = _opt_str(a, "assets") or def_assets()
        options = _board_options(_assets_at(ap), _project_options(None))
        source, receipts = plan
        rows = _ready_items(source, options, receipts, [a.ref])
        for row in _capped(rows):
            print(f"independent: {_shown(row['id'], 60)} {_handoff_text(row['title'])}")
        if rows:
            suffix = "; evaluate the listed independent items before ending the turn"
            if len("action: " + decision + suffix) <= PLAN_LINE_MAX:
                decision += suffix
            else:
                print("batch: evaluate the listed independent items before ending the turn")
    _action(decision)


def select(a):
    _begin(a)
    try:
        plan = _selection_plan(a)
    except (OSError, ValueError) as exc:
        _action(str(exc) if type(exc) is ValueError else "restore the selection plan and its receipts")
        return 1
    if _selection_owner_answer(a, plan[0] if plan else None):
        return 0
    gate = _Gate(a, "select")
    res = _eval_select(a, record_followups=True, manual_reset=True, note_pending=True, gate=gate)
    if rule := _opt_str(a, "surface_rule"):
        print(f"surface: {_rule_surface(rule)} ({rule})")
    for line in res["lines"]:
        print(line)
    if (not _opt_str(a, "ref")
            and any(line.startswith(("followup recorded:", "followup updated:")) and "] current-task (" in line
                    for line in res["lines"])
            and next(_checkout_forge_remotes(_default_repo_dir(), None), None) is not None):
        print("note: pass --ref ITEM once the item exists")
    if res["kind"] in ("stage", "queue_step", "hold", "ask", "gate", "stop"):
        gate.retry_after = res.get("resume_iso")
        followups = _gate_resume_entries(gate.ap, a.ref, gate.retry_after)
        reason = res["kind"] if res["kind"] != "stop" else "stop-" + str(res["rc"])
        gate.hold(reason, followups=followups)
        _selection_action(a, plan, res["action"])
    else:
        if res["rc"] == 0:
            gate.passed()
        _action(res["action"])
    return res["rc"]


_DISPATCH_FIELDS = ("provider", "model", "effort", "service_tier")
_DISPATCH_VERIFY = ("check", "off")


def _dispatch_expected(value):
    if value.startswith("@"):
        try:
            receipt = _map(_read_json(os.path.expanduser(value[1:])))
        except (OSError, ValueError, RecursionError):
            raise ValueError("pass a readable JSON select receipt with --expected @FILE") from None
        if receipt.get("event") != "select":
            raise ValueError("pass a select ledger row with --expected @FILE")
        selection = receipt.get("requested")
        if selection is None:
            provider, model, effort = (_dispatch_value(receipt.get(key)) for key in _DISPATCH_FIELDS[:3])
            selection = f"{provider}:{model}@{effort}" if all((provider, model, effort)) else None
        tier = receipt.get("service_tier", "default")
    else:
        selection, _, tier = value.partition(",")
        tier = tier or "default"
    parsed = _parse_pme(selection, allow_slash=True)
    if not parsed or tier not in SERVICE_TIERS:
        raise ValueError("pass --expected P:M@E[,default|fast] or --expected @RECEIPT")
    return dict(zip(_DISPATCH_FIELDS, (*parsed, tier)))


def _dispatch_flags(a):
    return {key: getattr(a, key) for key in (*_DISPATCH_FIELDS, "executed_model") if getattr(a, key) is not None}


def _dispatch_observed(a, catalog, assets, harness):
    flags = _dispatch_flags(a)
    if a.observed is None:
        return flags
    if flags:
        raise ValueError("pass --observed FILE|- or the observed setting flags")
    try:
        data = json.load(sys.stdin) if a.observed == "-" else _read_json(os.path.expanduser(a.observed))
    except (OSError, ValueError, RecursionError):
        raise ValueError("pass a readable JSON object with --observed FILE or --observed -") from None
    if not isinstance(data, dict):
        raise ValueError("pass one JSON object with the worker's observed settings")
    adapter = getattr(assets, "adapters", {}).get("dispatch", harness)
    return _harness_config().dispatch_observation(
        adapter, data, lambda provider: _effort_option_key(assets, provider) if isinstance(provider, str) else None,
        lambda provider: _provider_quirk(catalog, assets, provider, "t3_tier_option") if isinstance(provider, str) else None,
    )


def _dispatch_value(raw):
    if isinstance(raw, str) and raw.strip() and raw.isprintable() and raw.strip().casefold() not in ("unknown", "unverified"):
        return raw.strip()
    return None


def _dispatch_model_resolver(catalog):
    resolve = _catalog_model_resolver(catalog)

    def resolve_snapshot(mid, *, allow_prefixes=True):
        model, ambiguous = resolve(mid, allow_prefixes=allow_prefixes)
        if model or ambiguous:
            return model, ambiguous
        base = re.sub(r"-(?:20[0-9]{6}|20[0-9]{2}-[0-9]{2}-[0-9]{2})$", "", mid)
        return resolve(base, allow_prefixes=allow_prefixes) if base != mid else (None, False)

    return resolve_snapshot


def _dispatch_spend(a, catalog, assets, now, selection, expected, resolve):
    provider, mid, effort, tier = (selection[key] for key in _DISPATCH_FIELDS)
    pool = _provider_config(assets, provider)
    if pool.get("policy") == "avoid":
        yield "provider_policy"
    if pool.get("pay_per_use") and not (selection == expected and a.pay_per_use_approved
                                       and _preference(assets, "pay_per_use", "never") == "ask"):
        yield "pay_per_use"
    model, _, _ = _resolve_offer_model(resolve, mid, pool)
    eligible, gated = _emergency_access(catalog, assets, model, provider, now)
    if (model is not None and not eligible) or effort in gated:
        yield "approved_emergency"
    if _is_fast_tier(catalog, assets, provider, tier) and not _fast_approved(catalog, assets, provider, now):
        yield "approved_fast"


def _dispatch_reconfigure(harness, catalog, assets, raw, target, denied):
    if denied:
        return "rerun select before reconfiguring the same thread; then rerun dispatch-check with fresh evidence"
    command = "reconfigure the same thread using the harness model controls"
    provider, model, effort, tier = (target[key] for key in _DISPATCH_FIELDS)
    thread = raw.get("worker")
    if harness == "t3" and isinstance(thread, str) and len(thread) <= 120 and RUN_ID.fullmatch(thread):
        effort_key = _effort_option_key(assets, provider)
        options = _t3_selection_options(catalog, assets, provider, effort_key, effort, tier) if effort_key else []
        if len(options) == 2:
            params = {"threadId": thread, "modelSelection": {"instanceId": provider, "model": model, "options": options}}
            payload = json.dumps(params, separators=(",", ":"))
            if len(payload) <= 240:
                command = "call t3_thread_configure " + payload
    return f"{command}; then rerun dispatch-check with fresh evidence"


def _check_dispatch(a, ap, assets, now, harness, *, worker=None, run=None):
    if harness and harness != _CURRENT_HARNESS:
        assets = _harness_config().effective_assets(_read_assets(ap), harness)
    mode = _preference(assets, "dispatch.verify", "check")
    if mode == "off":
        return mode, [], [], None, None
    if mode != "check":
        raise ValueError("set preferences.dispatch.verify to check or off")
    expected = _dispatch_expected(a.expected)
    try:
        catalog = load_catalog_with_local(a.catalog or DEF_CATALOG, ap)
    except (OSError, ValueError):
        raise ValueError("restore the selection catalog before checking dispatch") from None
    raw = _dispatch_observed(a, catalog, assets, harness)
    if any(bound and reported and bound != reported for bound, reported in
           ((worker, raw.get("worker")), (run, raw.get("run")))):
        raise ValueError("use an observation for the recorded worker and run")
    reported = {key: _dispatch_value(raw.get(key)) for key in _DISPATCH_FIELDS}
    executed = _dispatch_value(raw.get("executed_model"))
    reported["model"] = executed or reported["model"]
    if effort := reported["effort"]:
        reported["effort"] = "xhigh" if norm(effort) in ("extra-high", "x-high") else effort.casefold()
    if tier := reported["service_tier"]:
        provider = reported["provider"] or expected["provider"]
        reported["service_tier"] = ("default" if not _is_fast_tier(catalog, assets, provider, tier)
                                    else "fast" if tier.casefold() in ("priority", "fast") else tier.casefold())
    target = expected.copy()
    expected["provider"] = _pool_id(assets, expected["provider"])
    if reported["provider"]:
        observed_provider = reported["provider"]
        reported["provider"] = _pool_id(assets, observed_provider)
        if reported["provider"] == expected["provider"]:
            target["provider"] = observed_provider
    resolve = _dispatch_model_resolver(catalog)
    if reported["model"]:
        for selection in (expected, reported):
            model, _ = resolve(selection["model"], allow_prefixes=executed is not None)
            if model:
                selection["model"] = model["id"]
    missing = [key for key in _DISPATCH_FIELDS if reported[key] is None]
    effective = {**expected, **{key: value for key, value in reported.items() if value is not None}}
    mismatches = [key for key in _DISPATCH_FIELDS if effective[key] != expected[key]]
    denied = list(_dispatch_spend(a, catalog, assets, now, expected, expected, resolve))
    if expected["service_tier"] == "fast" and "approved_fast" not in denied:
        if _service_tier(catalog, assets, expected["provider"], now)[0] != "fast":
            denied.append("service_tier_policy")
    if mismatches:
        mismatches.extend(reason for reason in _dispatch_spend(a, catalog, assets, now, effective, expected, resolve)
                          if reason not in denied)
    mismatches.extend(denied)
    gate_inputs = {"expected": expected, "reported": reported, "harness": harness,
                   "spend": [_preference(assets, "approved_fast"), _preference(assets, "approved_emergency"),
                             _preference(assets, "pay_per_use")],
                   "metered_approved": _opt_bool(a, "pay_per_use_approved")}
    if _opt_bool(a, "resumed") and mismatches:
        recovery = _dispatch_reconfigure(harness, catalog, assets, raw, target, denied)
        return "mismatch", mismatches, missing, recovery, gate_inputs
    task = raw.get("task")
    cancel = None
    if harness == "t3" and isinstance(task, str) and len(task) <= 120 and RUN_ID.fullmatch(task):
        cancel = "call task_cancel " + json.dumps({"taskId": task}, separators=(",", ":"))
    elif (harness == "t3" and isinstance(thread := raw.get("launch_thread"), str)
          and len(thread) <= 120 and RUN_ID.fullmatch(thread)):
        params = {"threadId": thread, "stop": True}
        if isinstance(raw.get("run"), str) and len(raw["run"]) <= 120 and RUN_ID.fullmatch(raw["run"]):
            params["runId"] = raw["run"]
        cancel = "call t3_thread_interrupt " + json.dumps(params, separators=(",", ":"))
    return ("mismatch" if mismatches else "unverified" if missing else "ok"), mismatches, missing, cancel, gate_inputs


def _dispatch_result(a, ap, assets, now, check, ref, *, request=None, repo=None, success=None):
    result, mismatches, missing, recovery, gate_inputs = check
    aliases = _repo_aliases(assets)
    repo = _alias_repo(_repo_key(repo), aliases) if repo else _log_repo(a, aliases)
    gate = _Gate(a, "dispatch-check", ref, assets=assets, repo=repo, now=now)
    gate.inputs = gate_inputs
    fields = mismatches or missing
    print(f"dispatch-check: {result}" + (f" ({', '.join(fields)})" if fields else ""))
    if result == "off":
        gate.passed(manual="override")
        return 0, success or "none; dispatch verification is off"
    if result == "mismatch":
        gate.hold("spend-approval" if set(mismatches) & {"approved_fast", "approved_emergency", "pay_per_use"} else "settings-mismatch")
    elif result == "ok":
        gate.passed()
    row = {"event": "dispatch-check", "ts": now.isoformat(timespec="seconds"),
           "repo": repo,
           "ref": _clean_ref(ref), "result": result, "mismatches": mismatches, "missing": missing}
    if request:
        row["request"] = request
    retry = "restore ledger access and rerun the same check"
    recorded = True
    try:
        _append_ledger(a.ledger or def_ledger(ap), row, tuple(key for key in row if key != "ts") if request else ())
    except (OSError, UnicodeError):
        recorded = False
    if result == "mismatch":
        decision = recovery
        if not _opt_bool(a, "resumed"):
            stop = recovery or "stop the worker using the harness cancellation control"
            replace = ("remove the stopped assignment from the item (see supervision.md#confirm-stop-before-replacement), "
                       "then rerun select and reserve a new dispatch step" if request else "rerun select and redispatch")
            decision = f"{stop}; confirm it stopped, then {replace}"
        return 3, decision if recorded else f"{decision}; {retry}"
    if not recorded:
        return 1, retry
    if result == "unverified":
        return 0, "record the unverified settings in the report"
    return 0, success or "none; dispatch verified"


def dispatch_check_cmd(a):
    _begin(a)
    ap = a.assets or def_assets()
    assets, now = _assets_at(ap), get_now(a.now)
    try:
        if not a.ref.strip() or not a.ref.isprintable():
            raise ValueError("pass a single-line item label with --ref")
        check = _check_dispatch(a, ap, assets, now, _CURRENT_HARNESS)
    except _harness_config().ProviderConfigurationError:
        raise
    except ValueError as exc:
        _action(str(exc))
        return 1
    rc, decision = _dispatch_result(a, ap, assets, now, check, a.ref)
    _action(decision)
    return rc


def _parse_pool_busy(raw):
    """Parse `pool=N[,pool/group=N]` entries -> list of `(prov_raw, grp_raw_or_none, count)` or raise ValueError."""
    entries = []
    for tok in (raw or "").split(","):
        tok = tok.strip()
        if not tok:
            continue
        key, sep, cnt_s = tok.partition("=")
        key, cnt_s = key.strip(), cnt_s.strip()
        if not sep or not key or not re.fullmatch(r"\d+", cnt_s):
            raise ValueError(f"invalid --pool-busy entry {tok!r} (expected <provider>=<N> or <provider>/<group>=<N>)")
        if "/" in key:
            prov_r, _, grp_r = key.partition("/")
            prov_r, grp_r = prov_r.strip(), grp_r.strip()
            if not prov_r or not grp_r:
                raise ValueError(f"invalid --pool-busy entry {tok!r} (expected <provider>/<group>=<N>)")
            entries.append((prov_r, grp_r, int(cnt_s)))
        else:
            entries.append((key, None, int(cnt_s)))
    if not entries:
        raise ValueError("--pool-busy must list at least one <provider>=<N> entry")
    return entries


def _canon_needs_target(target, catalog):
    """Return canonical target string matching `_model_matches_need` (tier, family, strength, or canonical model id), or None."""
    s = target.strip()
    n = s.lower()
    if not n:
        return None
    t_key = n[len("tier:"):].upper() if n.startswith("tier:") else n.upper()
    if t_key in FLOORS:
        return f"tier:{t_key}" if n.startswith("tier:") else t_key
    models = (catalog or {}).get("models") or []
    families = {str(m.get("family") or "").lower() for m in models if m.get("family")}
    if n.startswith("family:"):
        fam = n[len("family:"):]
        return f"family:{fam}" if fam in families else None
    if n in families:
        return n
    strengths = {str(st).lower() for m in models for st in (m.get("strengths") or []) if st}
    if n in strengths:
        return n
    canon_id = _catalog_name_map(catalog).get(norm(n))
    return canon_id


def _match_group_by_name(p, grp_raw):
    """Match a provider group by exact normalized name or case-insensitive substring of its name (not model ids)."""
    groups = [g for g in ((p or {}).get("groups") or []) if isinstance(g, dict) and g.get("name")]
    if not groups:
        return None
    gn = norm(grp_raw)
    exact = next((g for g in groups if norm(g["name"]) == gn), None)
    if exact is not None:
        return exact
    low = grp_raw.strip().lower()
    return next((g for g in groups if low in str(g["name"]).lower()), None)


def _never_due_note(target, catalog):
    """A `--needs` target with no score never becomes due. Rated emergency targets need approval."""
    m = next((x for x in (catalog or {}).get("models") or [] if isinstance(x, dict) and norm(x.get("id") or "") == norm(target)), None)
    if m and m.get("cost") == "emergency" and m.get("rating") != "unrated":
        return f"note: --needs {target} requires an active emergency approval"
    why = None if not m else "an emergency model" if m.get("cost") == "emergency" else "unrated" if m.get("rating") == "unrated" else None
    if not why:
        return None
    return f"note: --needs {target} is {why}, so this follow-up never becomes due; name a tier or a rated model instead"


def _validate_defer_needs(needs, catalog, assets, has_after=False):
    """Validate and canonicalize `--needs` for `defer --user-hold` so it matches `_model_matches_need`.

    Returns `(canonical_needs, notes, error_msg)`. Unlisted providers emit a `note:` instead of an error.
    """
    s = needs.strip()
    low = s.lower()
    notes = []
    if low in ("any", "*"):
        if has_after:
            return s, notes, None
        return None, notes, "--needs 'any' requires --after <ISO> (otherwise the hold is immediately due)"
    if low.startswith("provider:"):
        parts = [p.strip() for p in s[len("provider:"):].split("/") if p.strip()]
        if len(parts) not in (2, 3):
            return None, notes, f"invalid --needs {s!r} (expected provider:<id>/<tier|model> or provider:<id>/<group>/<tier>)"
        pid_raw = parts[0]
        providers = [p for p in ((assets or {}).get("providers") or []) if isinstance(p, dict) and p.get("id")]
        by_norm = {norm(p["id"]): p for p in providers}
        p = by_norm.get(norm(pid_raw))
        if p is not None:
            canon_pid = p["id"]
        else:
            canon_pid = pid_raw
            notes.append(f"note: provider {pid_raw} is not in assets.yaml (unlisted providers default to ok)")
        if len(parts) == 3:
            grp_raw, raw_target = parts[1], parts[2]
            if p is not None:
                matched_g = _match_group_by_name(p, grp_raw)
                if matched_g is None:
                    return None, notes, f"unknown quota group {grp_raw!r} for provider {canon_pid!r} in --needs"
                canon_grp = matched_g["name"]
            else:
                canon_grp = grp_raw
        else:
            canon_grp, raw_target = None, parts[1]
        canon_target = _canon_needs_target(raw_target, catalog)
        if canon_target is None:
            return None, notes, f"unknown target {raw_target!r} in --needs (expected a tier T1-T4, model id, family, or strength)"
        canon = f"provider:{canon_pid}/{canon_grp}/{canon_target}" if canon_grp else f"provider:{canon_pid}/{canon_target}"
        notes.extend(n for n in [_never_due_note(canon_target, catalog)] if n)
        return canon, notes, None
    canon_target = _canon_needs_target(s, catalog)
    if canon_target is None:
        return None, notes, f"unknown --needs {s!r} (expected provider:<id>/<tier>, tier T1-T4, family, strength, or catalog model id)"
    notes.extend(n for n in [_never_due_note(canon_target, catalog)] if n)
    return canon_target, notes, None


def _pool_cap_filter(avail, busy_entries, pool_cap, catalog, assets):
    """Validate `--pool-busy` entries and return `(uncapped_avail, capped_lookup, capped_labels)`.

    Raises ValueError when a `--pool-busy` provider has no entry in `avail` or a `<provider>/<group>` does not resolve.
    """
    avail_providers = {norm(_pool_id(assets, pair.partition(":")[0])): pair.partition(":")[0].strip()
                       for pair in avail if ":" in pair}
    providers_by_norm = {
        norm(p["id"]): p for p in ((assets or {}).get("providers") or []) if isinstance(p, dict) and p.get("id")
    }
    resolve = _catalog_model_resolver(catalog)
    capped_lookup = {}
    capped_labels = {}
    for prov_r, grp_r, cnt in busy_entries:
        np = norm(_pool_id(assets, prov_r))
        if np not in avail_providers:
            raise ValueError(f"--pool-busy provider {prov_r!r} has no entry in --available")
        disp_prov = avail_providers[np]
        if grp_r is not None:
            p = providers_by_norm.get(np)
            matched_g = _find_provider_group(p, group_arg=grp_r, catalog=catalog) if p else None
            if matched_g is None or not matched_g.get("name"):
                raise ValueError(f"--pool-busy group '{prov_r}/{grp_r}' does not match any quota group for {prov_r} in assets.yaml")
            if cnt >= pool_cap:
                gn = norm(matched_g["name"])
                capped_lookup[(np, gn)] = max(capped_lookup.get((np, gn), 0), cnt)
                capped_labels[(np, gn)] = (f"{disp_prov}/{matched_g['name']}", capped_lookup[(np, gn)])
        elif cnt >= pool_cap:
            capped_lookup[(np, None)] = max(capped_lookup.get((np, None), 0), cnt)
            capped_labels[(np, None)] = (disp_prov, capped_lookup[(np, None)])

    if not capped_lookup:
        return list(avail), capped_lookup, []

    uncapped = []
    for pair in avail:
        prov, _, mid = pair.partition(":")
        np = norm(_pool_id(assets, prov))
        p = providers_by_norm.get(np)
        m, _ = resolve(mid)
        g = model_group(p, mid, m) if p else None
        gn = norm(g["name"]) if (isinstance(g, dict) and g.get("name")) else None
        if (np, None) in capped_lookup or (gn is not None and (np, gn) in capped_lookup):
            continue
        uncapped.append(pair)
    return uncapped, capped_lookup, list(capped_labels.values())


def _cand_cap_match(cand, capped_lookup):
    """Return `(pool_label, busy_n)` if `cand`'s pool is in `capped_lookup`, else None.

    A provider-level cap is labelled `<provider>` (never `<provider>/<group>`);
    a group-level cap is labelled `<provider>/<group>`.
    """
    prov = cand["provider"]
    grp = cand.get("group")
    np = norm(prov)
    gn = norm(grp) if grp else None
    if gn is not None and (np, gn) in capped_lookup:
        return f"{prov}/{grp}", capped_lookup[(np, gn)]
    if (np, None) in capped_lookup:
        return prov, capped_lookup[(np, None)]
    return None


def _free_result_is_no_worse(res_all, res_free):
    """True when `res_free` keeps the same action kind, adds no newly unmet preference or provisional degradation,
    and (for reviewers) stays at the same or better fallback stage."""
    if res_free["kind"] != res_all["kind"]:
        return False
    if res_free["provisional"] and not res_all["provisional"]:
        return False
    if res_free.get("pref_need") and not res_all.get("pref_need"):
        return False
    if res_all["kind"] == "dispatch_reviewer" and res_free["reviewer_stage"] > res_all["reviewer_stage"]:
        return False
    return True


def _defer_refuse(res, ref, emit=_action):
    """Print refusal lines and action for a `defer` call where `select` would dispatch or stage; return exit 5."""
    for line in res["lines"]:
        print(line)
    if res["kind"] == "dispatch":
        act = f"dispatch {_dispatch_ref(res['candidate'])} now; do not defer {ref}"
        if res["provisional"]:
            act += "; mark it provisional (log --provisional)"
    elif res["kind"] == "dispatch_reviewer":
        act = f"dispatch reviewer {_dispatch_ref(res['candidate'])} now; do not defer {ref}"
        act += res["reviewer_suffix"]
        act += res.get("followup_suffix") or ""
    elif res["kind"] == "dispatch_orchestrator":
        act = f"launch the orchestrator on {_dispatch_ref(res['candidate'])}; do not defer {ref}" + _orch_action_suffix(res.get("switch_rung"), name_rung=True)
    else:
        act = res["action"] + f"; do not defer {ref}"
    (emit if res["kind"] == "stage" else _action)(act)
    return 5


def _defer_hold_or_stop(res, ap, ref, now, gate, extra_lines=(), emit=_action):
    """Print hold/ask/stop output for `defer`, recording a `resume` follow-up for `ui_fallback: defer`; return 0."""
    gate.retry_after = res.get("resume_iso")
    if res["kind"] == "hold" and res.get("pref_need"):
        pref_need = res["pref_need"]
        when = res["resume_iso"]
        status, rline = _record_resume_lines(ap, ref, pref_need, when, now, on_recovery=True)
        for line in res["lines"]:
            print(line)
        for line in extra_lines:
            print(line)
        print(rline)
        fu_msg = "follow-up in place: schedule its wakeup" if status == "in_place" else "follow-up recorded: schedule its wakeup"
        gate.hold("preferred-model", followups=_gate_resume_entries(ap, ref, when, needs=pref_need))
        emit(f"hold until {when or 'the preferred model renews (time unknown)'} (preferred {pref_need} exhausted); {fu_msg}")
        return 0
    for line in res["lines"]:
        print(line)
    for line in extra_lines:
        print(line)
    gate.hold(res["kind"], followups=_gate_resume_entries(ap, ref, gate.retry_after))
    emit(res["action"])
    return 0


def defer_cmd(a):
    """Gate before deferring work over quota or reviewer family: refuses when select would dispatch or stage."""
    _begin(a)
    now = get_now(_opt_str(a, "now"))
    ap = _opt_str(a, "assets") or def_assets()
    ref = _opt_str(a, "ref")
    if not ref:
        print("error: defer requires --ref <item>")
        _action("rerun defer with --ref <item>")
        return 1

    try:
        plan = _selection_plan(a)
    except (OSError, ValueError) as exc:
        _action(str(exc) if type(exc) is ValueError else "restore the selection plan and its receipts")
        return 1

    def emit(decision):
        _selection_action(a, plan, decision)

    user_hold = _opt_bool(a, "user_hold")
    needs = _opt_str(a, "needs")
    after = _opt_str(a, "after")
    on_rec = _opt_bool(a, "on_recovery")
    comp = _opt_str(a, "complexity")
    risk = _opt_str(a, "risk")
    coord = _opt_int(a, "coordination")
    avail = _opt_str(a, "available")
    role = _opt_str(a, "role")
    impl = _opt_str(a, "implementer")
    pool_busy_raw = _opt_str(a, "pool_busy")
    raw_pb = getattr(a, "pool_busy", None)
    if pool_busy_raw is None and isinstance(raw_pb, (int, float)) and not isinstance(raw_pb, bool):
        pool_busy_raw = str(raw_pb)

    if user_hold:
        if any((comp, risk, coord is not None, avail, impl, _opt_bool(a, "ui"), _opt_str(a, "prefer_family"), _opt_str(a, "below_tier"), pool_busy_raw)):
            print("error: defer --user-hold does not accept selection or --pool-busy flags")
            _action("rerun defer --user-hold with --ref, --needs (and optional --after / --on-recovery)")
            return 1
        if not needs or not needs.strip():
            print("error: defer --user-hold requires --needs (e.g. provider:<id>/<tier>)")
            _action("rerun defer --user-hold with --needs provider:<id>/<tier> (and optional --after <ISO>)")
            return 1
        needs = needs.strip()
        if after is not None and parse_time(after, now) is None:
            print(f"error: invalid --after timestamp {after!r} (expected ISO date or datetime)")
            _action("rerun defer --user-hold with an ISO --after timestamp (e.g. 2026-11-23T08:02:00+00:00)")
            return 1
        catalog = load_catalog_with_local(DEF_CATALOG if not _opt_str(a, "catalog") else _opt_str(a, "catalog"), ap)
        assets = _assets_at(ap) if os.path.exists(ap) else None
        canon_needs, needs_notes, needs_err = _validate_defer_needs(needs, catalog, assets, has_after=bool(after))
        if needs_err:
            print(f"error: {needs_err}")
            _action("rerun defer --user-hold with a valid --needs (e.g. provider:<id>/<tier>, tier T1-T4, family, or model id)")
            return 1
        for note in needs_notes:
            print(note)
        status, line = _record_resume_lines(ap, ref, canon_needs, after, now, on_recovery=on_rec)
        print(line)
        fu_msg = "follow-up in place: schedule its wakeup" if status == "in_place" else "follow-up recorded: schedule its wakeup"
        _Gate(a, "defer", ref, assets=assets, now=now).passed(manual="override")
        work_gate = _Gate(a, "defer-work", ref, assets=assets, now=now)
        work_gate.hold("owner-hold", followups=_gate_resume_entries(ap, ref, after, needs=canon_needs))
        emit(f"hold {ref} as the user asked; {fu_msg}")
        return 0

    if needs or after or on_rec:
        print("error: --needs, --after, and --on-recovery require --user-hold")
        _action("rerun defer with --user-hold (or omit --needs/--after/--on-recovery)")
        return 1

    eff_role = role or ("reviewer" if impl else "implementer")
    if eff_role == "orchestrator":
        if any((comp, risk, impl, _opt_bool(a, "ui"), _opt_str(a, "prefer_family"), _opt_str(a, "below_tier"))):
            print("error: defer --role orchestrator does not accept worker flags (--complexity/--risk/--implementer/--ui/--prefer-family/--below-tier)")
            _action("rerun defer --role orchestrator with --coordination 0|1|2 and --available")
            return 1
        if coord is None or coord not in (0, 1, 2) or not avail:
            print("error: defer --role orchestrator requires --coordination 0|1|2 and --available")
            _action("rerun defer --role orchestrator with --coordination 0|1|2 and --available")
            return 1
    else:
        if coord is not None:
            print(f"error: --coordination only applies with --role orchestrator (got --role {eff_role})")
            _action("rerun defer with --role orchestrator --coordination 0|1|2 (or omit --coordination)")
            return 1
        if not (comp and risk and avail):
            print("error: defer requires --complexity, --risk, and --available (or --user-hold)")
            _action("rerun defer with --complexity, --risk, and --available (or pass --user-hold)")
            return 1
        if eff_role == "reviewer" and not impl:
            print("error: defer --role reviewer requires --implementer <model-id>")
            _action("rerun defer --role reviewer with --implementer <model-id>")
            return 1
        if role == "implementer" and impl:
            print("error: --implementer only applies with --role reviewer")
            _action("rerun defer with --role reviewer --implementer <model-id> (or omit --implementer)")
            return 1

    pool_cap = _opt_int(a, "pool_cap")
    if pool_cap is None:
        pool_cap = 2
    if pool_cap < 1:
        print(f"error: --pool-cap must be >= 1 (got {pool_cap})")
        _action("rerun defer with --pool-cap >= 1")
        return 1

    busy_entries = []
    if pool_busy_raw is not None:
        try:
            busy_entries = _parse_pool_busy(pool_busy_raw)
        except ValueError as exc:
            print(f"error: {exc}")
            _action("rerun defer with --pool-busy <provider>=<N>[,<provider>/<group>=<N>]")
            return 1

    sel_a = argparse.Namespace(
        role=eff_role,
        complexity=comp,
        risk=risk,
        coordination=coord if eff_role == "orchestrator" else None,
        available=avail,
        review_discovery=avail,
        ui=_opt_bool(a, "ui"),
        prefer_family=_opt_str(a, "prefer_family"),
        fallback=None,
        below_tier=_opt_str(a, "below_tier"),
        ref=ref,
        fail_on_low=False,
        implementer=impl if eff_role == "reviewer" else None,
        catalog=_opt_str(a, "catalog"),
        assets=ap,
        now=_opt_str(a, "now"),
        full=_FULL,
    )

    catalog = load_catalog_with_local(DEF_CATALOG if not _opt_str(a, "catalog") else _opt_str(a, "catalog"), ap)
    assets = _assets_at(ap, validate=True) if os.path.exists(ap) else None
    avail_pairs = [x.strip() for x in avail.split(",") if x.strip()]
    bad_avail = bad_available_entries(avail_pairs, catalog)
    if bad_avail:
        res_err = _eval_select(sel_a, record_followups=False)
        for line in res_err["lines"]:
            print(line)
        _action(res_err["action"])
        return 1

    try:
        uncapped_pairs, capped_lookup, capped_labels = _pool_cap_filter(avail_pairs, busy_entries, pool_cap, catalog, assets)
    except ValueError as exc:
        print(f"error: {exc}")
        _action("rerun defer with valid --pool-busy <provider>=<N>[,<provider>/<group>=<N>] matching --available and assets.yaml")
        return 1

    gate = _Gate(a, "defer", ref, assets=assets, now=now)
    work_gate = _Gate(a, "defer-work", ref, assets=assets, now=now)
    gate.inputs = work_gate.inputs = lambda: _selection_gate_inputs(a, assets, catalog)

    def refuse(result):
        work_gate.passed()
        gate.hold("usable-selection")
        return _defer_refuse(result, ref, emit)

    dispatch_kinds = ("dispatch", "dispatch_reviewer", "dispatch_orchestrator", "stage")
    if not capped_lookup:
        res = _eval_select(sel_a, record_followups=True)
        if res["kind"] == "error":
            for line in res["lines"]:
                print(line)
            _action(res["action"])
            return 1
        if res["kind"] in dispatch_kinds:
            return refuse(res)
        gate.passed()
        return _defer_hold_or_stop(res, ap, ref, now, work_gate, emit=emit)

    # One or more pools are at cap: evaluate the full set first (dry, no follow-up write yet).
    res_all = _eval_select(sel_a, record_followups=False)
    if res_all["kind"] == "error":
        for line in res_all["lines"]:
            print(line)
        _action(res_all["action"])
        return 1
    if res_all["kind"] not in dispatch_kinds:
        # Even with capped pools included, nothing dispatches: genuine quota/policy hold or ask.
        res_real = _eval_select(sel_a, record_followups=True)
        cap_notes = ()
        if res_real["kind"] == "ask" and capped_labels:
            cap_txt = ", ".join(f"{lbl} ({cnt}/{pool_cap})" for lbl, cnt in capped_labels)
            cap_notes = (f"note: pool(s) at cap: {cap_txt}",)
        gate.passed()
        return _defer_hold_or_stop(res_real, ap, ref, now, work_gate, extra_lines=cap_notes, emit=emit)

    # If the pool select picked (Phase 1 pool for stage) is NOT capped, refuse with that exact result.
    cap_hit = _cand_cap_match(res_all["candidate"], capped_lookup)
    if cap_hit is None:
        res_real = _eval_select(sel_a, record_followups=True)
        return refuse(res_real)

    # The picked pool IS capped: accept a free-pool candidate only when it is no worse.
    if uncapped_pairs:
        free_a = argparse.Namespace(**{**vars(sel_a), "available": ",".join(uncapped_pairs)})
        res_free_dry = _eval_select(free_a, record_followups=False)
        if _free_result_is_no_worse(res_all, res_free_dry):
            res_free = _eval_select(free_a, record_followups=True)
            return refuse(res_free)

    # No equivalent uncapped pool would dispatch -> queue for the next batch on the capped pool.
    pool_label, busy_n = cap_hit
    for line in res_all["lines"]:
        print(line)
    gate.passed()
    work_gate.hold("pool-cap")
    emit(f"queue {ref} for the next batch (pool {pool_label} at cap {busy_n}/{pool_cap}); treat as a batch cap, not a quota wait")
    return 0


# ---------- launch spec & T3 payload ----------
def _default_payload_path(spec_path):
    base = os.path.abspath(spec_path)
    for ext in (".launch.yaml", ".launch.yml", ".yaml", ".yml"):
        if base.endswith(ext):
            return base[: -len(ext)] + ".payload.json"
    return base + ".payload.json"


def _effort_option_key(assets, prov):
    p = _provider_config(assets, prov)
    ek = p.get("effort_key")
    return ek.strip() if isinstance(ek, str) and ek.strip() else next((key for pfx, key in EFFORT_KEY_PREFIXES if prov.startswith(pfx) or p.get("id", "").startswith(pfx)), None)


def _t3_selection_options(catalog, assets, provider, effort_key, effort, tier):
    options = [{"id": effort_key, "value": effort}]
    tier_key = _provider_quirk(catalog, assets, provider, "t3_tier_option")
    if not tier_key and (provider.startswith("codex") or tier == "fast"):
        tier_key = "serviceTier"
    if tier_key:
        options.append({"id": tier_key, "value": tier == "fast" if tier_key == "fastMode" else tier})
    return options


def _validate_launch_spec(spec_path, cli_available, catalog):
    if not os.path.isfile(spec_path):
        return [f"spec file not found: {spec_path}"], None
    try:
        spec = load_file(spec_path)
    except OSError as exc:
        return [f"cannot read {spec_path}: {exc}"], None
    if not isinstance(spec, dict) or not spec:
        return [f"{spec_path}: must be a non-empty YAML map"], None

    errs = [f"unknown top-level key {k!r}" for k in spec if k not in LAUNCH_KEYS]
    _is_str = lambda v: isinstance(v, str) and bool(v.strip())
    _nonneg = lambda v: isinstance(v, int) and not isinstance(v, bool) and v >= 0
    ver = spec.get("version", 1)
    if ver is not None and (isinstance(ver, bool) or ver != 1):
        errs.append(f"version: bad value {ver!r} (expected 1)")
    role = spec.get("role") if isinstance(spec.get("role"), str) and spec.get("role") in VALID_ROLES else None
    if role is None:
        errs.append(f"role: bad value {spec.get('role')!r} (expected {'|'.join(VALID_ROLES)})")
    for k in ("title", "repo"):
        if spec.get(k) is not None and not _is_str(spec.get(k)):
            errs.append(f"{k}: must be a non-empty string")
    title = spec["title"].strip() if _is_str(spec.get("title")) else os.path.basename(spec_path)

    raw_brief, brief_text = spec.get("brief"), None
    if not _is_str(raw_brief):
        errs.append("brief: required relative path to a non-empty brief file")
    else:
        bpath = raw_brief.strip() if os.path.isabs(raw_brief.strip()) else os.path.join(os.path.dirname(os.path.abspath(spec_path)), raw_brief.strip())
        if not os.path.isfile(bpath):
            errs.append(f"brief: file not found: {raw_brief.strip()}")
        else:
            try:
                with open(bpath, encoding="utf-8") as fh:
                    brief_text = fh.read()
            except OSError as exc:
                errs.append(f"brief: cannot read {raw_brief.strip()}: {exc}")
            if brief_text is not None and not brief_text.strip():
                errs.append(f"brief: file is empty: {raw_brief.strip()}")

    raw_rubric, rubric = spec.get("rubric"), None
    if not isinstance(raw_rubric, dict) or set(raw_rubric.keys()) != set(RUBRIC_KEYS) or any(
        isinstance(raw_rubric[k], bool) or not isinstance(raw_rubric[k], int) or raw_rubric[k] not in (0, 1, 2) for k in RUBRIC_KEYS
    ):
        errs.append(f"rubric: must be a map with all six keys ({', '.join(RUBRIC_KEYS)}) in 0..2")
    else:
        rubric = {k: raw_rubric[k] for k in RUBRIC_KEYS}

    raw_ladder, ladder = spec.get("ladder"), None
    if raw_ladder == "auto":
        ladder = "auto"
    elif raw_ladder is not None:
        if not isinstance(raw_ladder, list) or not raw_ladder:
            errs.append(f"ladder: bad value {raw_ladder!r} (expected auto or list of provider:model@effort)")
        else:
            bad_l = [idx for idx, item in enumerate(raw_ladder) if not _parse_pme(item)]
            errs.extend(f"ladder[{idx}]: bad entry {raw_ladder[idx]!r} (expected provider:model@effort)" for idx in bad_l)
            ladder = list(raw_ladder) if not bad_l else None

    raw_impl = spec.get("implementer")
    if role == "reviewer":
        if not _is_str(raw_impl):
            errs.append("implementer: required for role reviewer")
        elif resolve_implementer(catalog, raw_impl) is None:
            label = f"{raw_impl!r} is" if cli_available is None else "model is"
            errs.append(f"implementer: {label} not in catalog.yaml")
    elif raw_impl is not None and not _is_str(raw_impl):
        errs.append("implementer: must be a non-empty string")

    avail, ra = [], spec.get("available")
    if cli_available is not None:
        avail = [x.strip() for x in cli_available.split(",") if x.strip()]
    elif isinstance(ra, list):
        avail = [str(x).strip() for x in ra if str(x).strip()]
    elif isinstance(ra, str):
        avail = [x.strip() for x in ra.split(",") if x.strip()]
    elif ra is not None:
        errs.append("available: must be a list of provider:model pairs")
    if not avail:
        errs.append("available: provide available in the spec or --available on the CLI")
    else:
        bad_av = bad_available_entries(avail, catalog)
        if bad_av:
            errs.append("available: malformed provider:model entries: " + ", ".join(_show_entry(x) for x in bad_av))

    raw_ws, ws = spec.get("workspace"), {"strategy": "root", "present": False}
    if raw_ws is not None and not isinstance(raw_ws, dict):
        errs.append("workspace: must be a map")
    elif isinstance(raw_ws, dict):
        ws["present"] = True
        errs.extend(f"workspace: unknown key {wk!r}" for wk in raw_ws if wk not in ("strategy", "base", "children", "worktree_path", "branch"))
        strat = raw_ws.get("strategy")
        if strat not in ("worktree", "root", "existing_worktree"):
            errs.append(f"workspace.strategy: bad value {strat!r} (expected worktree|root|existing_worktree)")
        else:
            ws["strategy"] = strat
        for req_s, key in (("worktree", "base"), ("existing_worktree", "worktree_path")):
            val = raw_ws.get(key)
            if strat == req_s and not _is_str(val):
                errs.append(f"workspace.{key}: required when strategy is {req_s}")
            elif val is not None and not _is_str(val):
                errs.append(f"workspace.{key}: must be a non-empty string")
            elif _is_str(val):
                ws[key] = val.strip()
        ch = raw_ws.get("children")
        if ch is not None and ch not in ("shared", "worktree"):
            errs.append(f"workspace.children: bad value {ch!r} (expected shared|worktree)")
        elif ch:
            ws["children"] = ch
        if raw_ws.get("branch") is not None:
            if _is_str(raw_ws.get("branch")):
                ws["branch"] = raw_ws["branch"].strip()
            else:
                errs.append("workspace.branch: must be a non-empty string")

    raw_caps, caps = spec.get("caps"), {"max_escalations": None, "max_children_per_pool": None, "budget": None}
    if raw_caps is not None and not isinstance(raw_caps, dict):
        errs.append("caps: must be a map")
    elif isinstance(raw_caps, dict):
        errs.extend(f"caps: unknown key {ck!r}" for ck in raw_caps if ck not in ("max_escalations", "max_children_per_pool", "budget"))
        me, mc, bg = raw_caps.get("max_escalations"), raw_caps.get("max_children_per_pool"), raw_caps.get("budget")
        if me is not None and (not _nonneg(me) or me > 3):
            errs.append(f"caps.max_escalations: bad value {me!r} (expected int 0..3)")
        elif me is not None:
            caps["max_escalations"] = me
        if mc is not None and not _nonneg(mc):
            errs.append(f"caps.max_children_per_pool: bad value {mc!r} (expected non-negative int)")
        elif mc is not None:
            caps["max_children_per_pool"] = mc
        if bg is not None and (not isinstance(bg, dict) or not bg):
            errs.append("caps.budget: must be a non-empty map of provider: non-negative int")
        elif isinstance(bg, dict):
            errs.extend(f"caps.budget[{bk}]: bad value {bv!r} (expected non-negative int)" for bk, bv in bg.items() if not _is_str(bk) or not _nonneg(bv))
            if all(_is_str(bk) and _nonneg(bv) for bk, bv in bg.items()):
                caps["budget"] = {bk.strip(): bv for bk, bv in bg.items()}

    plan, multi_item = spec.get("plan"), spec.get("multi_item", False)
    if not isinstance(multi_item, bool):
        errs.append("multi_item: use true or false")
    if (plan is not None or multi_item) and (role != "orchestrator" or not _is_str(plan)):
        errs.append("plan: give a plan file for role orchestrator")
    if errs:
        return errs, None
    return [], {
        "plan": plan, "multi_item": multi_item,
        "role": role, "title": title, "repo": spec["repo"].strip() if _is_str(spec.get("repo")) else None,
        "brief_text": brief_text, "rubric": rubric, "ladder": ladder,
        "implementer": raw_impl.strip() if _is_str(raw_impl) else None,
        "available": avail, "workspace": ws, "caps": caps,
    }


def _is_launch_payload(path):
    """True only for a JSON payload an earlier `launch` wrote (so a mistyped --out never deletes a spec or brief)."""
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return False
    return isinstance(data, dict) and "modelSelection" in data and "clientRequestId" in data


def _cleanup_stale_payload(out_path):
    if out_path and os.path.isfile(out_path) and _is_launch_payload(out_path):
        try:
            os.remove(out_path)
            print(f"note: removed stale payload {out_path}")
        except OSError:
            pass


def _build_launch_header(role, cand, same_rungs, switch_rung, max_esc, caps, ws, rubric_str, complexity, risk, deg_line=None, thresholds=(3, 3)):
    lines = [f"{role.upper()} — repeat this block, updated, at every phase boundary"]
    if role == "orchestrator":
        lines.append("supervision: run orch.py board --mine <your-thread-id> at each phase boundary and follow its action")
        lines.append(f"model: {_cand_ref(cand)} (rung 1 of {len(same_rungs)})")
        lines.append("ladder: " + " -> ".join(_cand_ref(r) for r in same_rungs))
        if switch_rung:
            lines.append(f"provider switch (phase boundary, ask the user first): {_cand_ref(switch_rung)}")
        esc_noun = "escalation" if max_esc == 1 else "escalations"
        lines.append(
            f"escalate on (orch.py escalate): outcome rework | {thresholds[1]}+ findings exposing a gap in your brief or plan "
            f"(references/escalation.md) (workers: {thresholds[0]}+) | a child's STATUS: ESCALATE"
        )
        lines.append(f"escalation cap: at most {max_esc} {esc_noun}; never step down mid-phase")
    else:
        lines.append(f"model: {_cand_ref(cand)}")
        if deg_line:
            lines.append(deg_line)
    cap_parts = ([f"children per pool {caps['max_children_per_pool']}"] if caps.get("max_children_per_pool") is not None else []) + (
        ["budget " + ", ".join(f"{k} {v}" for k, v in caps["budget"].items())] if caps.get("budget") else []
    )
    if cap_parts:
        lines.append("caps: " + "; ".join(cap_parts))
    if ws.get("present"):
        strat = ws["strategy"]
        ws_txt = f"worktree from {ws['base']}" if strat == "worktree" else f"existing_worktree at {ws['worktree_path']}" if strat == "existing_worktree" else "root"
        lines.append(f"workspace: {ws_txt}" + (f"; children {ws['children']}" if ws.get("children") else ""))
    lines.append(f"SERVICE_TIER: {cand['service_tier']}; native subagents inherit this tier")
    lines.append(f"rubric: {rubric_str} ({complexity}/{risk})")
    lines.append("verify: use dispatch-check after dispatch (references/harnesses.md#verify-dispatch)")
    return lines


def _codex_launch(a, payload, cand, assets, now, repo_dir):
    ws = payload["workspaceStrategy"]
    provider, _, _ = provider_state(assets, cand["provider"], now)
    probe_config = _map(_infer_probe(provider or {"id": cand["provider"]}))
    profile = a.codex_profile
    if cand["model"].get("family") != "openai" and probe_config.get("kind") != "codex":
        raise ValueError("rerun launch with Codex discovery and dispatch through this harness")
    configured_home = probe_config.get("codex_home") if probe_config.get("kind") == "codex" else None
    if cand["provider"] != "codex" and not (profile or configured_home):
        raise ValueError("pass --codex-profile for the selected Codex instance, or rerun with the active instance's offers")
    if ws["type"] == "worktree":
        raise ValueError("create the requested Git worktree and set workspace.strategy to existing_worktree before launching Codex")
    workdir = repo_dir or os.getcwd()
    if ws["type"] == "existing_worktree":
        workdir = os.path.join(workdir, os.path.expanduser(ws["worktreePath"]))
    workdir = os.path.abspath(workdir)
    if not os.path.isdir(workdir):
        raise ValueError("pass an existing repository or worktree directory in the launch spec")
    argv = ["codex", "exec"]
    if profile:
        argv.extend(("--profile", profile))
    if a.resume:
        argv.append("resume")
    else:
        argv.extend(("-C", workdir))
    argv.extend(("--json", "--model", _harness_mid(cand),
                 "-c", "model_reasoning_effort=" + json.dumps(cand["effort"])))
    argv.extend(("-c", "service_tier=" + json.dumps(cand["service_tier"])))
    argv.append("--")
    if a.resume:
        argv.append(a.resume)
    argv.append(a.run_resume if a.run_resume is not None else payload["message"])
    launch_env = []
    if codex_home := configured_home or os.environ.get("CODEX_HOME"):
        home = os.path.abspath(os.path.expanduser(codex_home))
        payload["codexHome"] = home
        launch_env = ["env", f"CODEX_HOME={home}"]
    payload.update(harness="codex", cwd=workdir, argv=argv,
                   command="cd " + shlex.quote(workdir) + " && " + shlex.join([*launch_env, *argv]) + " < /dev/null")


def launch_cmd(a):
    _begin(a)
    now = get_now(_opt_str(a, "now"))
    ap = _opt_str(a, "assets") or def_assets()
    cat_path = _opt_str(a, "catalog") or DEF_CATALOG
    run_resume = _opt_str(a, "run_resume")
    resume = _opt_str(a, "resume")
    out_path = None if run_resume is not None else _opt_str(a, "out") or _default_payload_path(a.spec)
    conversation = _opt_str(a, "conversation_language")
    is_codex = _opt_str(a, "harness") == "codex"
    if run_resume is not None and (not is_codex or resume is None):
        _action("pass --harness codex and the original UUID to run a scheduled resume")
        return 1
    if not is_codex and (resume is not None or _opt_str(a, "codex_profile") is not None):
        _cleanup_stale_payload(out_path)
        _action("pass --harness codex with --resume or --codex-profile")
        return 1
    if resume is not None and not _codex_session_id(resume):
        _cleanup_stale_payload(out_path)
        _action("pass the original Codex session UUID with --resume")
        return 1
    if conversation is not None and not _LANGUAGE(conversation):
        _cleanup_stale_payload(out_path)
        _action("pass a language tag with --conversation-language")
        return 1
    if run_resume is not None and not _opt_bool(a, "no_probe"):
        try:
            _validate_scheduled_codex_assets(ap)
        except (ValueError, OSError) as exc:
            _action(str(exc))
            return 1
    catalog = load_catalog_with_local(cat_path, ap)
    errs, parsed = _validate_launch_spec(a.spec, _opt_str(a, "available"), catalog)
    if errs:
        for line in _capped(["error: " + e for e in errs]):
            print(line)
        _cleanup_stale_payload(out_path)
        print(f"error: {len(errs)} problem(s); action: fix {a.spec} and rerun launch")
        return 1

    role = parsed["role"]
    plan_path = None
    if parsed["plan"]:
        plan_path = os.path.realpath(os.path.join(os.path.dirname(os.path.abspath(a.spec)),
                                                os.path.expanduser(parsed["plan"])))
        if not _check_managed_plan(a, plan_path, ap, parsed["multi_item"], stale_payload=out_path):
            return 1
    if repo_dir := parsed["repo"]:
        spec_dir = os.path.dirname(os.path.abspath(a.spec))
        repo_dir = os.path.normpath(os.path.join(spec_dir, os.path.expanduser(repo_dir)))
    policy = _project_options(repo_dir)
    gate = _Gate(a, "launch", "spec-" + _gate_digest(os.path.realpath(a.spec))[:20], root=repo_dir, now=now)
    excluded = set(_opt_list(a, "exclude_provider"))
    assets = _assets_at(ap, validate=True) if os.path.exists(ap) else None
    avail = _harness_offers(assets, parsed["available"])
    if not avail:
        _cleanup_stale_payload(out_path)
        gate.inputs = {"offers": []}
        gate.hold("no-offers", "discover a model in a pool exposed by this harness and rerun launch")
        return 2
    avail = [pair for pair in avail if pair.partition(":")[0] not in excluded]
    if role == "reviewer":
        avail = _review_availability(a, avail, policy)
    pre_notes = []
    if not _opt_bool(a, "no_probe"):
        if not os.path.exists(ap):
            pre_notes.append("note: no assets file: probe skipped (run orch.py probe --init)")
        else:
            import contextlib, io
            probe_ns = argparse.Namespace(
                assets=ap, catalog=cat_path, now=_opt_str(a, "now"), provider=None,
                low_threshold=None, exhausted_threshold=None, available=",".join(avail), fresh=False, full=False,
            )
            try:
                with contextlib.redirect_stdout(io.StringIO()):
                    p_rc = _probe(probe_ns, ap)
                if p_rc:
                    pre_notes.append(f"note: probe failed (exit {p_rc}); resolving on the last known quota")
            except Exception as exc:
                reason = str(exc).splitlines()[0][:80] if str(exc) else exc.__class__.__name__
                pre_notes.append(f"note: probe failed ({reason}); resolving on the last known quota")

    assets = _assets_at(ap, validate=True) if os.path.exists(ap) else None
    floors = {**FLOORS, **(_preference(assets, "tier_floors") or {})}
    rubric = parsed["rubric"]
    if role != "orchestrator":
        ign = [k for k, v in (("ladder", parsed["ladder"] not in (None, "auto")), ("caps.max_escalations", parsed["caps"]["max_escalations"] is not None)) if v]
        if ign:
            pre_notes.append(f"note: ignored for role {role}: {', '.join(ign)}")
    complexity, risk, orch_tier, _, rubric_str = _classify_rubric(rubric, assets)
    avail_csv = ",".join(avail)
    avail_arg = avail_csv if len(avail_csv) <= 80 else "<available>"
    gate.assets = assets
    gate.inputs = lambda: {"offers": avail, "role": role, "rubric": rubric, "models": catalog.get("models"),
                           "providers": _map(assets).get("providers"), "policy": policy}

    def _fail_non_dispatch(notes_list, sel_cmd):
        for pn in pre_notes:
            print(pn)
        _print_notes(notes_list)
        _cleanup_stale_payload(out_path)
        return gate.hold("no-dispatchable-model",
                         f"run {sel_cmd} and follow its action line; launch only resolves a dispatchable model")

    same_rungs, switch_rung, max_esc, notes, rev_pick, rev_rt, rev_impl = [], None, 2, [], None, None, None
    native_review = False
    if role == "orchestrator":
        cand, same_rungs, switch_rung, notes, info = _compute_orchestrator_ladder(
            catalog, assets, avail, floors, rubric["coordination"], now,
            ladder_override=parsed["ladder"], max_escalations_override=parsed["caps"]["max_escalations"],
        )
        if info["rc"] != 0 or not cand:
            return _fail_non_dispatch(notes, f"select --role orchestrator --coordination {rubric['coordination']} --available {avail_arg}")
        max_esc = info["max_escalations"]
        role_head = f"role: orchestrator · {complexity}/{risk} · tier {orch_tier} (coordination {rubric['coordination']})"
    elif role == "implementer":
        tier = TIER[complexity][risk]
        family = _catalog_family(catalog, _preference(assets, "implementer_family"))
        cands, notes, _ = candidates(catalog, assets, avail, floors[tier], floors, now, prefer_family=family)
        cands.sort(key=lambda c: c["key"])
        if not cands or _short_reset_target(catalog, assets, avail, cands, cands[0], tier, floors[tier], now):
            return _fail_non_dispatch(notes, f"select --complexity {complexity} --risk {risk} --available {avail_arg}")
        cand, role_head = cands[0], f"role: implementer · {complexity}/{risk} · tier {tier}"
    else:
        tier, rev_rt = TIER[complexity][risk], reviewer_tier(TIER[complexity][risk], risk)
        rev_impl = resolve_implementer(catalog, parsed["implementer"])
        exposed = _exposed_review_models(catalog, assets, _review_discovery(a))
        native_review = len(_review_families(exposed)) == 1
        impl_provider = _implementer_provider(catalog, parsed["implementer"], avail, rev_impl)
        _, emerg = _emergency_access(catalog, assets, rev_impl, impl_provider, now)
        impl_baseline = best_effort(rev_impl, floors[tier], emerg)
        impl_effort = _review_implementer_effort(parsed["implementer"], impl_baseline)
        rev_pick, _, meet, notes, _ = choose_reviewer(
            catalog, assets, avail, floors, rev_rt, now, rev_impl, False, risk,
            _preference(assets, "below_tier") or "stage", impl_below_tier=impl_baseline is None, impl_effort=impl_effort,
        )
        known = exposed is None or rev_impl in exposed
        impl_arg = parsed["implementer"] if exposed is None else rev_impl["id"] if known else "<implementing-model>"
        if not rev_pick or (not rev_pick[2] and _short_reset_target(catalog, assets, avail, meet, rev_pick[1],
                                                                   rev_rt, floors[rev_rt], now, implementer=rev_impl)):
            return _fail_non_dispatch(notes, f"select --role reviewer --complexity {complexity} --risk {risk} --implementer {impl_arg} --available {avail_arg}")
        impl_label = rev_impl["id"] if known else "previous implementation"
        cand, role_head = rev_pick[1], f"role: reviewer · {complexity}/{risk} · tier {rev_rt} (implementer {impl_label})"

    prov = cand["provider"]
    effort_key = "model_reasoning_effort" if is_codex else _effort_option_key(assets, prov)
    if not effort_key:
        print(f"error: no effort option key for {prov}: set effort_key on it in assets.yaml")
        _cleanup_stale_payload(out_path)
        print(f"error: 1 problem(s); action: set effort_key on {prov} in assets.yaml and rerun launch")
        return 1

    deg_why = _reviewer_why(rev_rt, rev_pick, rev_impl, floors[rev_rt], native_review=native_review) if rev_pick else None
    deg_header = f"reviewer degraded: {deg_why} (step {rev_pick[0]}); state it in the report" if deg_why else None
    h_mid = _harness_mid(cand)
    options = _t3_selection_options(catalog, assets, prov, effort_key, cand["effort"], cand["service_tier"])
    ws = parsed["workspace"]
    if ws["strategy"] == "worktree":
        ws_strat = {"type": "worktree", "baseRef": ws["base"], "startFromOrigin": "/" in ws["base"], **({"branch": ws["branch"]} if ws.get("branch") else {})}
    elif ws["strategy"] == "existing_worktree":
        ws_strat = {"type": "existing_worktree", "worktreePath": ws["worktree_path"]}
    else:
        ws_strat = {"type": "root"}

    header_lines = _build_launch_header(role, cand, same_rungs, switch_rung, max_esc, parsed["caps"], ws, rubric_str, complexity, risk, deg_line=deg_header,
                                        thresholds=(_escalation_prefs(assets)["findings"], _orchestrator_prefs(assets)[0]["unflagged_findings"]))
    if role == "implementer":
        mode = _worker_self_review(_map(assets), policy)
        header_lines.append(f"worker self-review: {mode} (references/brief-template.md)")
    if plan_path:
        flags = ["--multi-item" if parsed["multi_item"] else "--check-plan"]
        if plans_dir := _opt_str(a, "plans_dir"):
            flags.extend(("--plans-dir", os.path.abspath(os.path.expanduser(plans_dir))))
        resume = _item_action(a, "handoff", plan_path, None, *flags, portable=True)
        header_lines.append(f"resume: run {resume} and follow its action")
    owner_language = _owner_language(_map(assets), policy, conversation)
    header_lines.append(f"OWNER_LANGUAGE: {owner_language}")
    slug = norm(parsed["title"])[:48].strip("-") or "task"
    ts_tag = now.astimezone(timezone.utc).strftime("%Y%m%d%H%M")
    request_id = f"launch-{slug}-{prov}-{h_mid}-{cand['effort']}-{ts_tag}"
    repo_base = os.path.basename((repo_dir or os.getcwd()).rstrip("/\\")) or "unknown"
    phase_ref = None
    if role == "orchestrator":
        phase_ref = "orch-" + hashlib.sha256(request_id.encode()).hexdigest()[:24]
        log_args = ["--role", role, "--ref", phase_ref, "--repo", repo_base]
        if os.path.realpath(ap) != os.path.realpath(def_assets()):
            log_args.extend(("--assets", os.path.abspath(os.path.expanduser(ap))))
        header_lines.append("phase close or handback: run orch.py log " + shlex.join(log_args) + " --outcome <outcome> [--handback]")
        header_lines.append("completion: handle native notices in the same turn; route non-notifying workers through the snapshot tick")
    if plan_path and parsed["multi_item"]:
        ready = _item_action(a, "ready", plan_path, None, portable=True)
        header_lines.append(f"stage or hold: give select/defer --plan {shlex.quote(plan_path)} and --ref <item-id>; apply the wakeup and advance independent items")
        header_lines.append(f"ready work: run {ready} and follow its action")
        header_lines.append("completion: commit the verified result with item --complete-event <run-id> --thread <child-id> --state <state>; follow its action")
        header_lines.append("fallback: use tick --managed with the plan's thread snapshot; see references/supervision.md")
    payload = {
        "title": parsed["title"],
        "message": "\n".join(header_lines) + "\n\n" + parsed["brief_text"],
        "modelSelection": {"instanceId": prov, "model": h_mid, "options": options},
        "workspaceStrategy": ws_strat,
        "clientRequestId": request_id,
    }
    if is_codex:
        try:
            _codex_launch(a, payload, cand, assets, now, repo_dir)
        except ValueError as exc:
            _cleanup_stale_payload(out_path)
            _action(str(exc))
            return 1
        if run_resume is not None:
            gate.passed()
            return _run_scheduled_codex_resume(resume, payload)
    try:
        if os.path.dirname(os.path.abspath(out_path)):
            os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
        with open(out_path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2)
            fh.write("\n")
    except OSError as exc:
        reason = exc.strerror or str(exc)
        print(f"error: cannot write payload to {out_path}: {reason}")
        _cleanup_stale_payload(out_path)
        print("error: 1 problem(s); action: pass a writable file path to --out and rerun launch")
        return 1

    req_str = f"{prov}:{h_mid}@{cand['effort']}"
    print(role_head)
    print(f"requested: {req_str} (service_tier={cand['service_tier']})")
    if role == "orchestrator":
        print("ladder: " + " -> ".join(_cand_ref(r) for r in same_rungs) + (f" ; provider switch: {_cand_ref(switch_rung)}" if switch_rung else ""))
        for r in (same_rungs if _FULL else ()):
            _detail(f"  rung: {_fmt_cand(r)}")
        if _FULL and switch_rung:
            _detail(f"  switch: {_fmt_cand(switch_rung)}")
    elif role == "reviewer":
        print_reviewer(rev_rt, rev_pick, rev_impl, floors[rev_rt], always=True, native_review=native_review)
    else:
        _detail(f"  candidate: {_fmt_cand(cand)}")
    for pn in pre_notes:
        print(pn)
    _print_notes(notes)
    print(f"payload: {out_path}")
    # Optional flags (log defaults: --event select, --repo = cwd
    # basename, --surface subagent) are dropped in this order only to keep the line within the output contract.
    optional = [("--event", "select"), ("--surface", "conversation"), ("--repo", shlex.quote(repo_base))]
    if phase_ref and os.path.realpath(ap) != os.path.realpath(def_assets()):
        optional.insert(0, ("--assets", shlex.quote(os.path.abspath(os.path.expanduser(ap)))))
    tier_flag = " --service-tier fast" if cand["service_tier"] == "fast" else ""
    required = (
        f"--role {role} --complexity {complexity} --risk {risk} --provider {prov} --model {h_mid} "
        f"--effort {cand['effort']}{tier_flag} --rubric {rubric_str} --requested {req_str} --ref {phase_ref or slug}"
    )
    dropped = []
    while True:
        log_line = "log: orch.py log " + "".join(f"{k} {v} " for k, v in optional) + required
        if len(log_line) <= 350 or not optional:
            break
        dropped.append(optional.pop(0))
    lost = [f"{k} {v}" for k, v in dropped if k != "--event"]
    if lost:
        print("note: the log: line omits " + ", ".join(lost) + " to fit; add them when you run it")
    print(log_line)
    review_tail = _reviewer_action_suffix(rev_pick, rev_impl, native_review) if rev_pick else ""
    verify = f"run dispatch-check with the launch observation and requested selection{review_tail}"
    act_full = f"call t3_thread_launch with the JSON in {out_path}; then {verify}"
    if len("action: " + act_full) > 350:
        act_full = f"call t3_thread_launch with the JSON in the payload: path above; then {verify}"
    if is_codex:
        act_full = f"run command from the payload, record thread.started.thread_id, then {verify}"
    gate.passed()
    _action(act_full)
    return 0


def _validate_scheduled_codex_assets(path):
    if os.path.isfile(path):
        with open(path, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
        if _providers_span(lines)[0] is None and _assets_at(path).get("providers"):
            raise ValueError("use the block-form providers list from assets.example.yaml for a writable quota probe")


def _run_scheduled_codex_resume(thread_id, payload):
    env = os.environ.copy()
    if home := payload.get("codexHome"):
        env["CODEX_HOME"] = home
    sessions = os.path.join(home or "~/.codex", "sessions")
    try:
        rows, _, _ = _adapt_listings("codex", [sessions], len(thread_id), {thread_id})
        row = rows.get(thread_id, {})
        if (row.get("status"), row.get("last_run_outcome")) != ("idle", "quota"):
            _action("check the session's current status before manually continuing it")
            return 0
        argv = payload["argv"]
        print("run: " + shlex.join(argv[:-1]) + " '<continuation>'", flush=True)
        result = subprocess.run(argv, cwd=payload["cwd"], env=env, stdin=subprocess.DEVNULL)
    except (OSError, ValueError):
        _action("check Codex availability and the session's local rollout before manually continuing it")
        return 1
    if result.returncode:
        _action("read the Codex result and run exhaust or failure for the reported error")
        return result.returncode
    _action("verify model, effort and service tier in the resumed session's rollout")
    return 0


def _codex_timer_argv(command, *, unit, workdir, at=None, calendar=None, interval_minutes=None,
                     codex_home=None):
    """Return the systemd-run argument vector. Creating the timer is a separate step."""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", unit) or unit.endswith((".service", ".timer")):
        raise ValueError("pass a timer unit name without the .service or .timer suffix")
    if sum(trigger is not None for trigger in (at, calendar, interval_minutes)) != 1:
        raise ValueError("pass exactly one of an absolute time, a calendar, or a tick interval")
    if at is not None:
        if at.utcoffset() is None:
            raise ValueError("pass a time with a UTC offset")
        instant = at.astimezone(timezone.utc)
        stamp = instant.isoformat(sep=" ").removesuffix("+00:00")
        trigger_args = [f"--on-calendar={stamp} UTC", "--timer-property=RemainAfterElapse=no"]
    elif calendar is not None:
        if not calendar.strip():
            raise ValueError("pass a systemd calendar expression, such as hourly")
        trigger_args = [f"--on-calendar={calendar}"]
    else:
        if type(interval_minutes) is not int or interval_minutes <= 0:
            raise ValueError("pass a positive tick interval in minutes")
        interval = f"{interval_minutes}m"
        trigger_args = [f"--on-active={interval}", f"--on-unit-inactive={interval}"]

    # Transient ExecStart takes literal argv via D-Bus. Disable its separate dollar expansion.
    args = [
        "systemd-run", "--user", "--expand-environment=no", "--service-type=exec",
        f"--unit={unit}", f"--working-directory={os.path.abspath(os.path.expanduser(workdir))}",
        *trigger_args,
    ]
    if codex_home is not None:
        args.append(f"--setenv=CODEX_HOME={os.path.abspath(os.path.expanduser(codex_home))}")
    if "PATH" in os.environ:
        args.append("--setenv=PATH")
    return [*args, "--", *command]


def schedule_codex_cmd(a):
    _begin(a)
    try:
        command, workdir, trigger, codex_home = _codex_schedule(a)
        timer = _codex_timer_argv(command, unit=a.unit, workdir=workdir, codex_home=codex_home, **trigger)
    except (ValueError, OSError) as exc:
        message = str(exc) if type(exc) is ValueError else "provide a readable launch payload and working directory"
        print("error: 1 problem(s); action: " + message)
        return 1
    lines = _conversation_command("runs: ", shlex.join(command)) + _conversation_command("timer: ", shlex.join(timer))
    if not _FULL and any(len(line) > PLAN_LINE_MAX for line in lines):
        _action("rerun with --full to render a timer command with long arguments")
        return 0
    for line in lines:
        print(line)
    if a.job == "resume":
        print("note: cancel the timer if the same session resumes before it fires")
    _action("review the timer command and run it only when installation is authorized")
    return 0


def _codex_schedule(a):
    codex_home = os.environ.get("CODEX_HOME")
    ap = os.path.abspath(os.path.expanduser(a.assets or def_assets()))
    workdir = os.path.abspath(os.path.expanduser(a.repo or os.getcwd()))
    if not os.path.isdir(workdir):
        raise ValueError("pass an existing working directory in --repo")
    if a.job == "resume":
        if not a.spec or not a.at or not _codex_session_id(a.session or "") or any((a.calendar, a.sessions, a.mine, a.plans_dir, a.publish)):
            raise ValueError("pass --at, --spec, and the original UUID in --session for a one-shot resume")
        at = _ts({"ts": a.at}, require_offset=True)
        if at is None or at <= get_now(a.now):
            raise ValueError("pass a future --at timestamp with a UTC offset")
        spec = os.path.abspath(os.path.expanduser(a.spec))
        if not os.path.isfile(spec):
            raise ValueError("pass a readable launch spec in --spec")
        _validate_scheduled_codex_assets(ap)
        prompt = a.prompt if a.prompt is not None else shlex.split(_CONTINUE_WORK)[0]
        if not prompt.strip() or any(ord(char) < 32 for char in prompt):
            raise ValueError("pass a non-empty single-line --prompt for the scheduled continuation")
        command = [sys.executable, os.path.join(HERE, "orch.py"), "launch", spec, "--harness", "codex",
                   "--resume", a.session, "--assets", ap, "--run-resume=" + prompt]
        if a.codex_profile is not None:
            command.extend(("--codex-profile", a.codex_profile))
        if a.catalog:
            command.extend(("--catalog", os.path.abspath(os.path.expanduser(a.catalog))))
        return command, workdir, {"at": at}, codex_home

    if a.catalog:
        raise ValueError("use --catalog with resume only")
    if (a.at or a.spec or a.session or a.codex_profile or a.prompt is not None
            or (a.job == "board" and a.sessions) or (a.job == "tick" and a.publish)):
        raise ValueError("use --at, --spec, and --session for resume, --sessions for tick, or --publish for board")
    if a.job == "board" and not a.calendar:
        raise ValueError("pass an explicit --calendar expression for board refresh, such as hourly")
    command = [sys.executable, os.path.join(HERE, "orch.py"), a.job, "--assets", ap, "--repo", workdir]
    if a.job == "board":
        command.append("--reconcile")
    else:
        sessions = a.sessions or os.path.join(codex_home or "~/.codex", "sessions")
        command.extend(("--from", "codex", os.path.abspath(os.path.expanduser(sessions))))
    if a.mine:
        command.extend(("--mine", a.mine))
    for option, path in (("--plans-dir", a.plans_dir), ("--publish", a.publish)):
        if path:
            command.extend((option, os.path.abspath(os.path.expanduser(path))))
    trigger = {"calendar": a.calendar} if a.calendar is not None else {
        "interval_minutes": _tick_options(_assets_at(ap), _project_options(workdir))["interval"],
    }
    return command, workdir, trigger, codex_home


# ---------- assets edits & reset parsing ----------
def _relative_reset(msg, now):
    rel = re.search(
        r"(?:resets?|try again)\s+in\s+((?:\d+\s*(?:days?|d|hours?|hrs?|hr|h|minutes?|mins?|min|m|seconds?|secs?|sec|s)(?![A-Za-z])(?:[\s,]+(?:and\s+)?)?)+)",
        msg,
        re.IGNORECASE,
    )
    if rel:
        unit_map = {"d": "days", "h": "hours", "m": "minutes", "s": "seconds"}
        kw = {"days": 0, "hours": 0, "minutes": 0, "seconds": 0}
        for num, unit in re.findall(
            r"(\d+)\s*(days?|d|hours?|hrs?|hr|h|minutes?|mins?|min|m|seconds?|secs?|sec|s)(?![A-Za-z])",
            rel.group(1),
            re.IGNORECASE,
        ):
            kw[unit_map[unit[0].lower()]] += int(num)
        if any(kw.values()):
            return now + timedelta(**kw)
    return None


def _valid_local_instants(wall, tz):
    instants = [wall.replace(tzinfo=tz, fold=fold).astimezone(timezone.utc) for fold in (0, 1)]
    return [instant for instant in instants if instant.astimezone(tz).replace(tzinfo=None) == wall]


def _quota_reset_zone(name):
    if isinstance(name, str):
        try:
            return ZoneInfo(name)
        except (ValueError, ZoneInfoNotFoundError):
            pass
    return None


def _absolute_reset(msg, now, *, time_zone=None):
    tzm = re.search(r"\((UTC|GMT|[A-Za-z_][A-Za-z0-9_+-]*(?:/[A-Za-z0-9_+-]+)+)\)", msg)
    explicit_zone = _quota_reset_zone(tzm.group(1)) if tzm else None
    tz = explicit_zone or now.tzinfo

    # 2. ISO date or datetime: "2026-12-01" or "2026-12-01 08:30" or "2026-12-01T08:30:00+00:00"
    m = re.search(r"(\d{4}-\d{2}-\d{2})(?:[T\s](\d{1,2}):(\d{2})(?::(\d{2}))?(Z|[+-]\d{2}:?\d{2})?)?", msg)
    if m:
        d = date.fromisoformat(m.group(1))
        if m.group(2) is not None:
            hh, mm, ss = int(m.group(2)), int(m.group(3)), int(m.group(4) or 0)
            if m.group(5):
                iso = f"{m.group(1)}T{hh:02d}:{mm:02d}:{ss:02d}{m.group(5)}"
                return parse_time(iso, now)
            return datetime(d.year, d.month, d.day, hh, mm, ss, tzinfo=tz)
        return datetime(d.year, d.month, d.day, 23, 59, 59, tzinfo=tz)

    # 3. Named month with time (12h AM/PM or 24h HH:MM)
    m = re.search(
        r"\b(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s*(\d{4})?,?\s*(?:at\s*)?(\d{1,2})(?::(\d{2}))?\s*([AaPp][Mm])\b",
        msg,
    )
    if m:
        mon, day, yr, hh, mm, ap = m.groups()
        h = int(hh) % 12 + (12 if ap.lower() == "pm" else 0)
        month = datetime.strptime(mon, "%b").month
        year = int(yr) if yr else now.year
        t = datetime(year, month, int(day), h, int(mm or 0), tzinfo=tz)
        if not yr and t <= now:
            t = t.replace(year=year + 1)
        return t

    m = re.search(
        r"\b(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s*(\d{4})?,?\s*(?:at\s*)?(\d{1,2}):(\d{2})\b",
        msg,
    )
    if m:
        mon, day, yr, hh, mm = m.groups()
        month = datetime.strptime(mon, "%b").month
        year = int(yr) if yr else now.year
        t = datetime(year, month, int(day), int(hh), int(mm), tzinfo=tz)
        if not yr and t <= now:
            t = t.replace(year=year + 1)
        return t

    # 4. Date-only named month -> end of that day (23:59:59)
    m = re.search(
        r"\b(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+(\d{1,2})(?:st|nd|rd|th)?(?:,?\s*(\d{4}))?\b",
        msg,
    )
    if m:
        mon, day, yr = m.groups()
        month = datetime.strptime(mon, "%b").month
        year = int(yr) if yr else now.year
        t = datetime(year, month, int(day), 23, 59, 59, tzinfo=tz)
        if not yr and t <= now:
            t = t.replace(year=year + 1)
        return t

    return _time_only_reset(msg, now, explicit_zone if tzm else _quota_reset_zone(time_zone),
                            explicit=tzm is not None)


def _time_only_reset(msg, now, tz, *, explicit=False):
    if tz is None:
        return None
    if explicit:
        prefix, suffix = r"\bresets?\s+(?:at\s+)?", r"\s*\("
    else:
        prefix = r"\b(?:resets?\s+(?:at\s+)?|try again at\s+)"
        suffix = r"(?=[^\S\r\n]*(?:$|[\r\n·•]|[.!;,](?:\s|$)))"
    m = re.search(prefix + r"(\d{1,2})(?::(\d{2}))?\s*([ap]m)?" + suffix, msg, re.IGNORECASE)
    if not m:
        return None
    hour, minute, meridiem = m.groups()
    if minute is None and meridiem is None:
        return None
    hour, minute = int(hour), int(minute or 0)
    if minute > 59 or (meridiem and not 1 <= hour <= 12) or (not meridiem and hour > 23):
        return None
    if meridiem:
        hour = hour % 12 + (12 if meridiem.lower() == "pm" else 0)
    local = now.astimezone(tz)
    # Round-trip each fold; nonexistent wall times advance to the first valid minute.
    for day_offset in range(3):
        day = local.date() + timedelta(days=day_offset)
        wall = datetime(day.year, day.month, day.day, hour, minute)
        for offset in range(1441):
            valid = _valid_local_instants(wall + timedelta(minutes=offset), tz)
            future = [instant for instant in valid if instant > now]
            if future:
                return min(future).astimezone(tz)
            if valid:
                break
    return None


def parse_reset(msg, now, *, time_zone=None):
    return _relative_reset(msg, now) or _absolute_reset(msg, now, time_zone=time_zone)


@contextmanager
def _assets_edit(path, now):
    """Serialize read-modify-write operations on the user assets file."""
    path = os.path.realpath(path)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with _file_lock(path + ".lock"):
        try:
            with open(path, encoding="utf-8") as fh:
                original = fh.read().splitlines()
        except FileNotFoundError:
            original = []
        lines = original.copy()
        if not lines:
            lines.extend(["version: 1", f"updated: {now.isoformat(timespec='seconds')}"])
        if not any(line.startswith("providers:") for line in lines):
            lines.append("providers:")
        yield lines
        if lines != original:
            _atomic_text(path, "\n".join(lines).rstrip("\n") + "\n")


def ensure_assets(path, now):
    with _assets_edit(path, now):
        pass


def _update_top_updated(lines, now_iso):
    for i, l in enumerate(lines):
        if re.match(r"^updated:\s*", l):
            suffix = l[len(_strip(l)):]
            lines[i] = f"updated: {now_iso}" + suffix
            return
    for i, l in enumerate(lines):
        if re.match(r"^version:\s*", l):
            lines.insert(i + 1, f"updated: {now_iso}")
            return
    lines.insert(0, f"updated: {now_iso}")


def _providers_span(lines):
    pstart = next((i for i, l in enumerate(lines) if re.match(r"^providers:\s*(?:#.*)?$", l)), None)
    if pstart is None:
        return None, None
    pend = pstart + 1
    while pend < len(lines):
        l = lines[pend]
        if l.strip() and not l.startswith(" ") and not l.startswith("#"):
            break
        pend += 1
    return pstart, pend


def _yaml_scalar(v):
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    s = str(v)
    if s == "" or s in ("true", "false", "null", "~") or not re.fullmatch(r"[A-Za-z0-9._:+/-]+", s):
        return '"' + s.replace('"', "'") + '"'
    return s


def _format_yaml_field(ind, k, v):
    pad = " " * ind
    if isinstance(v, list):
        if not v:
            return [f"{pad}{k}: []"]
        if all(isinstance(item, dict) for item in v):
            out = [f"{pad}{k}:"]
            for item in v:
                first = True
                for ik, iv in item.items():
                    if iv is None:
                        continue
                    prefix = f"{pad}  - " if first else f"{pad}    "
                    if isinstance(iv, list) and iv and all(isinstance(x, dict) for x in iv):
                        out.append(f"{prefix}{ik}:")
                        out.extend(_format_yaml_field(ind + 4, ik, iv)[1:])
                        first = False
                        continue
                    if isinstance(iv, list):
                        rendered = "[" + ", ".join(_yaml_scalar(x) for x in iv) + "]"
                    elif isinstance(iv, dict):
                        rendered = "{" + ", ".join(f'"{str(dk).replace(chr(34), chr(39))}": {_yaml_scalar(dv)}' for dk, dv in iv.items()) + "}"
                    else:
                        rendered = _yaml_scalar(iv)
                    out.append(f"{prefix}{ik}: {rendered}")
                    first = False
            return out
        return [f"{pad}{k}: [" + ", ".join(_yaml_scalar(x) for x in v) + "]"]
    return [f"{pad}{k}: {v}"]


def edit_provider(path, pid, fields, now=None, clear_keys=()):
    now = now or get_now()
    with _assets_edit(path, now) as lines:
        raw = load_yaml("\n".join(lines))
        pid = _pool_id(_asset_view(raw), pid)
        _update_top_updated(lines, now.isoformat(timespec="seconds"))

        pstart, pend = _providers_span(lines)
        if pstart is None:
            empty = next((i for i, line in enumerate(lines) if re.fullmatch(r"providers:\s*\[\s*\]\s*(?:#.*)?", line)), None)
            if empty is None:
                raise _AssetsProviderLayoutError
            lines[empty] = re.sub(r"\[\s*\]", "", lines[empty], count=1)
            pstart, pend = _providers_span(lines)
        start = next(
            (
                i
                for i in range(pstart + 1, pend)
                if re.match(rf"^\s*-\s+id:\s*{re.escape(pid)}\s*(?:#.*)?$", lines[i])
            ),
            None,
        )
        if start is None:
            if _provider_config(raw, pid):
                raise _AssetsProviderLayoutError
            insert_at = pend
            while insert_at > pstart + 1 and not lines[insert_at - 1].strip():
                insert_at -= 1
            lines.insert(insert_at, f"  - id: {pid}")
            start = insert_at
            pend += 1

        ind = len(lines[start]) - len(lines[start].lstrip()) + 2
        end = start + 1
        while end < pend:
            l = lines[end]
            if not l.strip():
                end += 1
                continue
            cur_ind = len(l) - len(l.lstrip())
            if cur_ind < ind or (cur_ind == ind - 2 and l.lstrip().startswith("- ")):
                break
            end += 1

        drop = set(fields.keys()) | set(clear_keys)
        drop_pat = re.compile(rf"^{' ' * ind}({'|'.join(re.escape(k) for k in drop)}):") if drop else None
        keep = []
        i = start + 1
        while i < end:
            l = lines[i]
            if drop_pat and drop_pat.match(l):
                i += 1
                while i < end and lines[i].strip() and (len(lines[i]) - len(lines[i].lstrip())) > ind:
                    i += 1
                continue
            keep.append(l)
            i += 1

        new = []
        for k, v in fields.items():
            if v is not None:
                new.extend(_format_yaml_field(ind, k, v))
        lines[start + 1 : end] = new + keep


def _top_section_span(lines, key):
    pat = re.compile(rf"^{re.escape(key)}:\s*(?:#.*)?$|^{re.escape(key)}:\s*\[\s*\]\s*(?:#.*)?$")
    start = next((i for i, l in enumerate(lines) if pat.match(l)), None)
    if start is None:
        return None, None
    end = start + 1
    while end < len(lines):
        l = lines[end]
        if l.strip() and not l.startswith(" ") and not l.startswith("#"):
            break
        end += 1
    while end > start + 1 and (not lines[end - 1].strip() or lines[end - 1].startswith("#")):
        end -= 1
    return start, end


def _write_approval_lists(lines, updates):
    """Replace the changed preference values and keep sibling fields in their original format."""
    start = next(i for i, line in enumerate(lines)
                 if line and not line[0].isspace() and _unquote_key(_split_kv(_strip(line))[0]) == "preferences")
    _, inline = _split_kv(_strip(lines[start]))
    if inline.strip():
        fields = []
        for part in _split(inline.strip()[1:-1]):
            key, _ = _split_kv(part)
            name = _unquote_key(key)
            fields.append(f"{key}: {json.dumps(updates[name], ensure_ascii=False)}" if name in updates else part)
        comment = lines[start][len(_strip(lines[start])):]
        lines[start] = "preferences: {" + ",".join(fields) + "}" + comment
        return
    child = next(i for i in range(start + 1, len(lines)) if _strip(lines[i]).strip())
    indent = len(lines[child]) - len(lines[child].lstrip())
    for key, values in updates.items():
        field = next(
            i for i in range(child, len(lines))
            if _unquote_key(_split_kv(_strip(lines[i]))[0]) == key
            and len(lines[i]) - len(lines[i].lstrip()) == indent
        )
        end = field + 1
        for i in range(field + 1, len(lines)):
            line = _strip(lines[i])
            if not line:
                continue
            if len(line) - len(line.lstrip()) <= indent and not line.startswith(" " * indent + "- "):
                break
            end = i + 1
        label = " " * indent + key
        comment = lines[field][len(_strip(lines[field])):]
        replacement = [f"{label}:{comment}", *(
            f"{' ' * (indent + 2)}- {json.dumps(value, ensure_ascii=False)}" for value in values
        )] if values else [f"{label}: []{comment}"]
        lines[field:end] = replacement


def _refresh_approvals(path, catalog, now, bind_resets=False, *, preserve_fast=()):
    """Prune expired deadlines and bind new reset grants after probe refreshes observations."""
    with _assets_edit(path, now) as lines:
        assets = load_yaml("\n".join(lines))
        view = _asset_view(assets) if preserve_fast else assets
        updates, expired = {}, []
        for key, before in _approval_lists(assets).items():
            if not isinstance(before, list):
                continue
            after = []
            for entry, target, until, model in _approval_entries(catalog, key, before):
                if isinstance(until, datetime) and until <= now:
                    if key == "approved_fast" and _pool_id(view, target) in preserve_fast:
                        after.append(entry)
                        continue
                    expired.append(f"expired approval: {key} {target} (until {until.isoformat()})")
                    continue
                if bind_resets and isinstance(until, str):
                    window = until.partition(":")[2]
                    deadline = _approval_reset(assets, target, model, window, now)
                    if deadline is not None:
                        entry = {**entry, "until": deadline.isoformat()}
                after.append(entry)
            if after != before:
                updates[key] = after
        if updates:
            _write_approval_lists(lines, updates)
            _update_top_updated(lines, now.isoformat(timespec="seconds"))
    return expired


class _FollowupEditError(ValueError):
    pass


def _followup_comments(lines, previous, followups, rendered):
    """Keep inline comments with surviving entries and standalone notes in the section."""
    indent = next((re.match(r"^ *", line)[0] for line in lines if _strip(line).lstrip().startswith("- ")), None)
    inline, notes, row = {}, [], -1
    for line in lines:
        data = _strip(line)
        if not data:
            if line.lstrip().startswith("#"):
                notes.append(line)
            continue
        if indent is not None and data.startswith(indent + "- "):
            row += 1
        suffix = line[len(data):].rstrip()
        if suffix.lstrip().startswith("#") and 0 <= row < len(previous):
            field = data.lstrip().removeprefix("- ")
            key = "" if field.startswith(("{", "[")) else _split_kv(field)[0]
            inline.setdefault(id(previous[row]), {})[key] = suffix
    if not rendered and notes:
        rendered = ["followups: []"]
    if rendered:
        rendered[1:1] = notes
    if not inline or not followups:
        return rendered
    original = {_followup_key(entry): entry for entry in previous if isinstance(entry, dict)}
    original_ids = {id(entry) for entry in previous}
    row, comments = -1, {}
    for i, line in enumerate(rendered):
        if line.startswith("  - "):
            row += 1
            entry = followups[row]
            old = original.get(_followup_key(entry)) if isinstance(entry, dict) else None
            if id(entry) in original_ids:
                old = entry
            elif old is None and len(previous) == len(followups) and isinstance(previous[row], dict):
                old = previous[row] if dict(previous[row], ref=entry.get("ref")) == entry else None
            comments = inline.get(id(old), {})
        if row >= 0:
            key = _split_kv(line.lstrip().removeprefix("- "))[0]
            rendered[i] += comments.get(key, comments.get("", "") if line.startswith("  - ") else "")
    return rendered


@contextmanager
def _edit_followups(path, now):
    with _assets_edit(path, now) as lines:
        assets = load_yaml("\n".join(lines))
        followups = assets.get("followups")
        if isinstance(followups, str) and followups.startswith("["):
            raise _FollowupEditError("use a YAML block or one-line flow list for followups; a multi-line flow list is unsupported")
        if followups is not None and not isinstance(followups, list):
            raise _FollowupEditError("repair the followups list in assets.yaml")
        followups = list(followups or [])
        previous = followups.copy()
        yield _asset_view(assets), followups
        if followups != previous:
            _update_top_updated(lines, now.isoformat(timespec="seconds"))
            fstart, fend = _top_section_span(lines, "followups")
            if fstart is None:
                fstart = next((i for i, line in enumerate(lines) if line.startswith("followups:")), None)
                fend = fstart + 1 if fstart is not None else None
            rendered = _format_yaml_field(0, "followups", followups) if followups else []
            if fstart is not None:
                heading = lines[fstart]
                suffix = heading[len(_strip(heading)):].rstrip()
                if suffix.lstrip().startswith("#"):
                    if not rendered:
                        rendered = ["followups: []"]
                    rendered[0] += suffix
                lines[fstart:fend] = _followup_comments(lines[fstart + 1:fend], previous, followups, rendered)
            elif rendered:
                lines.extend(rendered)


def _stamp_unseen_followups(followups, now):
    for index, entry in enumerate(followups):
        if isinstance(entry, dict) and _followup_date(entry) is None:
            followups[index] = {**entry, "seen_at": now.isoformat(timespec="seconds")}


def _observe_followups(path, assets, now):
    if any(isinstance(entry, dict) and _followup_date(entry) is None
           for entry in (assets or {}).get("followups") or []):
        try:
            with _edit_followups(path, now) as (_, followups):
                _stamp_unseen_followups(followups, now)
        except (OSError, ValueError):
            print("note: follow-up dates could not be saved; check assets access and format")
            return assets
        return _assets_at(path)
    return assets


def _followup_key(entry):
    return (entry.get("kind"), entry.get("ref"),
            None if entry.get("kind") == "resume" else entry.get("needs"))


def _followup_archive(path):
    directory, name = os.path.split(os.path.realpath(path))
    archive = "followups-archive.jsonl"
    return os.path.join(directory, archive if name == "assets.yaml" else f"{name}.{archive}")


def _read_followup_archive(path):
    try:
        with open(path, encoding="utf-8") as stream:
            rows = [json.loads(line) for line in stream if line.strip()]
    except FileNotFoundError:
        return []
    if any(not isinstance(row, dict) or not isinstance(row.get("followup"), dict) for row in rows):
        raise ValueError("repair the follow-up archive")
    return rows


def _archive_followups(path, stale, now):
    if not stale:
        return
    rows = _read_followup_archive(path)
    seen = {json.dumps(row["followup"], sort_keys=True) for row in rows}
    for followup in stale:
        key = json.dumps(followup, sort_keys=True)
        if key not in seen:
            rows.append({"archived_at": now.isoformat(timespec="seconds"), "followup": followup})
            seen.add(key)
    _atomic_text(path, "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows))


def _restore_followups(path, active, ref, now):
    latest = {_followup_key(entry): entry for row in _read_followup_archive(path)
              if (entry := row["followup"]).get("ref") == ref}
    existing = {_followup_key(entry) for entry in active if isinstance(entry, dict)}
    restored = [{**entry, "recorded_at": now.isoformat(timespec="seconds")}
                for key, entry in latest.items() if key not in existing]
    for entry in restored:
        entry.pop("seen_at", None)
    active.extend(restored)
    return restored, bool(latest)


def _print_followup_entries(label, entries):
    def display(value, limit):
        value = "".join(char if char.isprintable() else " " for char in str(value))
        return value if _FULL else _shown(value, limit)

    for line in _capped(f"{label}: [{display(entry.get('kind', '?'), 30)}] "
                        f"{display(entry.get('ref', '?'), 120)}" for entry in entries):
        print(line)


def find_existing_followup(path, kind, ref, needs=None):
    if not os.path.exists(path):
        return None
    assets = _read_assets(path) or {}
    for fu in (assets.get("followups") or []):
        if not isinstance(fu, dict):
            continue
        if kind == "resume":
            if fu.get("kind") == "resume" and str(fu.get("ref") or "") == str(ref or ""):
                return fu
        elif (fu.get("kind"), fu.get("ref"), fu.get("needs")) == (kind, ref, needs):
            return fu
    return None


def record_followup(path, item, now=None):
    now = now or get_now()
    with _edit_followups(path, now) as (assets, followups):
        _stamp_unseen_followups(followups, now)
        if item.get("needs"):
            item = {**item, "needs": _pool_need(assets, item["needs"])}
        stamped = {**item, "recorded_at": now.isoformat(timespec="seconds")}

        for i, existing in enumerate(followups):
            if isinstance(existing, dict) and _followup_key(existing) == _followup_key(item):
                if {k: v for k, v in existing.items() if k not in ("recorded_at", "seen_at")} != item or not existing.get("recorded_at"):
                    followups[i] = stamped
                break
        else:
            followups.append(stamped)
    return followups


def _find_provider_group(p, group_arg=None, model_arg=None, catalog=None):
    groups = [g for g in ((p or {}).get("groups") or []) if isinstance(g, dict)]
    if not groups:
        return None
    resolve = _catalog_model_resolver(catalog)
    if group_arg:
        gn = norm(group_arg)
        exact = next((g for g in groups if norm(g.get("name")) == gn), None)
        if exact is not None:
            return exact
        low = group_arg.strip().lower()
        sub = next((g for g in groups if low in str(g.get("name") or "").lower()), None)
        if sub is not None:
            return sub
        model, _ = resolve(group_arg)
        return model_group(p, group_arg, model)
    if model_arg:
        pid = (p or {}).get("id") or ""
        raw_mid = model_arg.partition(":")[2] if ":" in model_arg and norm(model_arg.partition(":")[0]) == norm(pid) else model_arg
        model, _ = resolve(raw_mid)
        return model_group(p, raw_mid, model)
    return None


def _exhaust_next_action(a, ap, scoped=False):
    """Print the follow-on action line for `exhaust` (selection args, `--self`, or default guidance)."""
    is_self = _opt_bool(a, "is_self") or _opt_bool(a, "self")
    comp = _opt_str(a, "complexity")
    risk = _opt_str(a, "risk")
    coord = _opt_int(a, "coordination")
    avail = _opt_str(a, "available")
    role = _opt_str(a, "role")
    impl = _opt_str(a, "implementer")
    has_sel = any((comp, risk, coord is not None, avail, role, impl, _opt_bool(a, "ui"), _opt_str(a, "below_tier"), _opt_str(a, "ref")))

    assets = _assets_at(ap)
    p, _, _ = provider_state(assets, a.provider, get_now(_opt_str(a, "now")))
    reset = p.get("manual_reset") is True

    if is_self:
        self_ref = _opt_str(a, "ref") or "orchestrator-self"
        sel_a = argparse.Namespace(
            role="orchestrator",
            complexity=None,
            risk=None,
            coordination=coord,
            available=avail,
            ui=False,
            prefer_family=None,
            fallback=None,
            below_tier=None,
            ref=self_ref,
            fail_on_low=False,
            implementer=None,
            catalog=_opt_str(a, "catalog"),
            assets=ap,
            now=_opt_str(a, "now"),
            full=_FULL,
        )
        res = _eval_select(sel_a, record_followups=not reset)
        if reset:
            res = _manual_reset_selection(res, a.provider, scoped=scoped)
        for line in res["lines"]:
            print(line)
        if res["kind"] == "error":
            _action(res["action"])
            return 1
        if res["kind"] == "dispatch_orchestrator":
            _action(
                f'switch this conversation to {_cand_ref(res["candidate"])} in place, or hand off with orch.py launch <spec> '
                '(references/orchestrator.md "Orchestrator\'s own quota")' + _orch_action_suffix(res.get("switch_rung"), name_rung=True)
            )
            return 0
        if res["kind"] == "hold":
            when = res["resume_iso"] or "the earliest reset (time unknown)"
            sched = _opt_str(a, "schedule")
            _action(
                f"hold until {when}; schedule this conversation's resume, then pause supervision schedule {sched} (enabled: false) "
                f"once it is scheduled, and re-enable {sched} on resume"
                if sched
                else f"hold until {when}; schedule this conversation's resume and pause any supervision schedule until then"
            )
            return res["rc"]
        _action(res["action"])
        return res["rc"]

    if has_sel:
        eff_role = role or ("reviewer" if impl else "implementer")
        sel_a = argparse.Namespace(
            role=eff_role,
            complexity=comp,
            risk=risk,
            coordination=coord if eff_role == "orchestrator" else None,
            available=avail,
            ui=_opt_bool(a, "ui"),
            prefer_family=None,
            fallback=None,
            below_tier=_opt_str(a, "below_tier"),
            ref=_opt_str(a, "ref"),
            fail_on_low=False,
            implementer=impl if eff_role == "reviewer" else None,
            catalog=_opt_str(a, "catalog"),
            assets=ap,
            now=_opt_str(a, "now"),
            full=_FULL,
        )
        res = _eval_select(sel_a, record_followups=not reset)
        if reset:
            res = _manual_reset_selection(res, a.provider, scoped=scoped)
        for line in res["lines"]:
            print(line)
        _action(res["action"])
        return res["rc"]

    if reset:
        _action(_manual_reset_action(a.provider, scoped=scoped))
        return 3
    _action("run select (or defer) with the exhausted model removed and follow its action: line")
    return 0


def exhaust(a):
    _begin(a)
    is_self = _opt_bool(a, "is_self") or _opt_bool(a, "self")
    comp = _opt_str(a, "complexity")
    risk = _opt_str(a, "risk")
    coord = _opt_int(a, "coordination")
    avail = _opt_str(a, "available")
    role = _opt_str(a, "role")
    impl = _opt_str(a, "implementer")
    extra_sel = any((_opt_bool(a, "ui"), _opt_str(a, "below_tier"), _opt_str(a, "ref")))
    has_sel = any((comp, risk, coord is not None, avail, role, impl)) or extra_sel
    if _opt_str(a, "schedule") and not is_self:
        print("error: --schedule only applies with --self (the orchestrator's own supervision schedule)")
        _action("rerun exhaust with --self --coordination 0|1|2 --available ... --schedule <id>, or omit --schedule")
        return 1
    if is_self:
        if any((comp, risk, role, impl, _opt_bool(a, "ui"), _opt_str(a, "below_tier"))):
            print("error: exhaust --self uses the orchestrator ladder (--coordination 0|1|2); omit worker flags")
            _action("rerun exhaust --self with --coordination 0|1|2 and --available")
            return 1
        if coord is None or coord not in (0, 1, 2) or not avail:
            print("error: exhaust --self requires --coordination 0|1|2 and --available")
            _action("rerun exhaust --self with --coordination 0|1|2 and --available")
            return 1
    elif has_sel:
        if role == "orchestrator":
            if any((comp, risk, impl, _opt_bool(a, "ui"), _opt_str(a, "below_tier"))):
                print("error: exhaust --role orchestrator does not accept worker flags")
                _action("rerun exhaust --role orchestrator with --coordination 0|1|2 and --available")
                return 1
            if coord is None or coord not in (0, 1, 2) or not avail:
                print("error: exhaust --role orchestrator requires --coordination 0|1|2 and --available")
                _action("rerun exhaust --role orchestrator with --coordination 0|1|2 and --available")
                return 1
        else:
            if coord is not None:
                print("error: --coordination only applies with --self or --role orchestrator")
                _action("rerun exhaust with --self --coordination 0|1|2 (or omit --coordination)")
                return 1
            if not (comp and risk and avail):
                print("error: exhaust selection arguments require --complexity, --risk, and --available")
                _action("rerun exhaust with --complexity, --risk, and --available (or omit all selection flags to only record the lockout)")
                return 1
            if role == "reviewer" and not impl:
                print("error: exhaust --role reviewer requires --implementer <model-id>")
                _action("rerun exhaust --role reviewer with --implementer <model-id>")
                return 1
            if role == "implementer" and impl:
                print("error: --implementer only applies with --role reviewer")
                _action("rerun exhaust with --role reviewer --implementer <model-id> (or omit --implementer)")
                return 1
    if avail:
        bad_ap = _opt_str(a, "assets") or def_assets()
        bad_cat_path = _opt_str(a, "catalog") or DEF_CATALOG
        bad_cat = load_catalog_with_local(bad_cat_path, bad_ap) if os.path.exists(bad_cat_path) else {"models": []}
        bad = bad_available_entries([x.strip() for x in avail.split(",") if x.strip()], bad_cat)
        if bad:
            print("error: --available entries are not provider:model: " + ", ".join(_capped([_show_entry(x) for x in bad])))
            _action("fix --available (comma-separated <provider>:<model-id> pairs as discovery lists them) and rerun exhaust; nothing was recorded")
            return 1

    now = get_now(_opt_str(a, "now"))
    ap = _opt_str(a, "assets") or def_assets()
    assets = _assets_at(ap)
    relative = _relative_reset(a.message, now)
    t = relative or _absolute_reset(a.message, now, time_zone=_preference(assets, "quota_reset_timezone"))
    raw_note = " ".join(a.message.splitlines()).replace('"', "'")[:200]
    quoted_note = '"' + raw_note + '"'
    until = (t or now + timedelta(hours=1)).isoformat(timespec="seconds")
    group_arg = _opt_str(a, "group")
    model_arg = _opt_str(a, "model")
    # A per-model quota inside a shared pool (Antigravity "Individual quota reached"): lock only that model.
    individual = bool(model_arg and not group_arg and re.search(r"individual quota", a.message, re.IGNORECASE))
    unparsed_txt = "" if t else " (unparsed, +1h default)"

    lag = _preference(assets, "relative_reset_lag_minutes")
    relative_lag = (lag if _NONNEGATIVE_INT(lag) else DEFAULT_RELATIVE_RESET_LAG_MINUTES) if relative else None
    p = None
    if not group_arg and not model_arg:
        p = _provider_config(assets, a.provider)
        cur_groups = [g for g in ((p or {}).get("groups") or []) if isinstance(g, dict)]
        if cur_groups and partitions_quota(p):
            names = ", ".join(str(g.get("name")) for g in cur_groups)
            print(
                f"error: {a.provider}: quota is split into groups ({names}); pass --model <id> for the model that hit "
                "the limit (or --group <name>) so the other groups stay usable"
            )
            _action("rerun exhaust with --model <id> (or --group <name>)")
            return 1

    if group_arg or model_arg:
        catalog_path = _opt_str(a, "catalog") or DEF_CATALOG
        catalog = load_catalog_with_local(catalog_path, ap) if os.path.exists(catalog_path) else {"models": []}
        raw_mid = (model_arg.partition(":")[2] if ":" in model_arg and norm(model_arg.partition(":")[0]) == norm(a.provider) else model_arg) if model_arg else None
        model, ambiguous = _catalog_model_resolver(catalog)(raw_mid or "")
        if ambiguous and not group_arg:
            _action("fix --model (ambiguous catalog model); pass an unambiguous model id or --group and rerun exhaust")
            return 1
        cid = model["id"] if model else raw_mid
        ensure_assets(ap, now)
        assets = _assets_at(ap)
        p = _provider_config(assets, a.provider)
        groups = [g for g in ((p or {}).get("groups") or []) if isinstance(g, dict)]
        if groups:
            target_g = _find_provider_group(p, group_arg=group_arg, model_arg=model_arg, catalog=catalog)
            if target_g is None and model_arg and not group_arg and (individual or not partitions_quota(p)):
                # Another per-model cap on an ungrouped account, or an individual-quota carrier for a model not in any group yet.
                target_g = {"name": cid, "models": [cid]}
                groups.append(target_g)
            if target_g is None:
                print(f"error: {a.provider}: no matching quota group for {group_arg or model_arg}")
                _action("rerun exhaust with a --group name or --model id listed in the provider's groups in assets.yaml")
                return 1
            if individual:
                same = _model_keys(raw_mid, model)
                old = {k: v for k, v in (target_g.get("exhausted_models") or {}).items() if norm(k) not in same}
                target_g["exhausted_models"] = {**old, cid: until}
                edit_provider(ap, a.provider, {"groups": groups}, now=now)
                print(f"{a.provider} ({cid} in {target_g.get('name')}): individually exhausted until {until}{unparsed_txt}")
                return _exhaust_next_action(a, ap, scoped=True)
            _, confirmed = _confirm_exhausted_window(target_g, t, now, relative_lag)
            if confirmed:
                until = confirmed.isoformat(timespec="seconds")
            target_g["status"] = "exhausted"
            target_g["exhausted_until"] = until
            target_g["status_note"] = raw_note
            if not t:
                target_g["unparsed"] = True
            else:
                target_g.pop("unparsed", None)
            if partitions_quota(p):
                best = _summarize_groups(groups, now)
                st = best.get("status", "ok")
                fields = {"status": st, "groups": groups}
                clear = []
                if st == "exhausted":
                    reset = best.get("exhausted_until") or best.get("resets_at") or until
                    fields.update(exhausted_until=reset, resets_at=reset)
                    clear.extend(["status_note", "unparsed"])
                else:
                    clear.extend(["exhausted_until", "status_note", "unparsed"])
                edit_provider(ap, a.provider, fields, now=now, clear_keys=clear)
            else:
                edit_provider(ap, a.provider, {"groups": groups}, now=now)
            print(
                f"{a.provider} ({target_g.get('name')}): exhausted until {until}"
                + ("" if t else " (unparsed, +1h default)")
            )
            return _exhaust_next_action(a, ap, scoped=True)

        # Provider has no groups block yet; seed the targeted group entry so subsequent probe merges it.
        gname = group_arg or cid or "default"
        if individual:  # the first probe moves this lock into the pool that lists the model
            seeded = {"name": gname, "models": [cid], "exhausted_models": {cid: until}}
        else:
            seeded = {
                "name": gname,
                "models": [cid] if cid else [],
                "status": "exhausted",
                "exhausted_until": until,
                "status_note": raw_note,
            }
            if not t:
                seeded["unparsed"] = True
        prov_st = (p or {}).get("status", "ok")
        edit_provider(ap, a.provider, {"status": prov_st, "groups": [seeded]}, now=now)
        print(f"{a.provider} ({gname}): {'individually ' if individual else ''}exhausted until {until}{unparsed_txt}")
        return _exhaust_next_action(a, ap, scoped=True)

    windows, confirmed = _confirm_exhausted_window(p or {}, t, now, relative_lag)
    if confirmed:
        until = confirmed.isoformat(timespec="seconds")
    f = {"status": "exhausted", "exhausted_until": until, "status_note": quoted_note}
    if windows:
        f["windows"] = windows
    clear = [] if not t else ["unparsed"]
    if not t:
        f["unparsed"] = "true"
    edit_provider(ap, a.provider, f, now=now, clear_keys=clear)
    print(f"{a.provider}: exhausted until {until}" + ("" if t else " (unparsed, +1h default)"))
    return _exhaust_next_action(a, ap)


# ---------- automatic quota probes ----------
def _fmt_pct(val):
    r = round(float(val), 1)
    return int(r) if r == int(r) else r


def _fmt_window_minutes(mins):
    if mins is None:
        return "unknown"
    m = int(mins)
    if m == 10080:
        return "7d"
    if m % 1440 == 0 and m >= 1440:
        return f"{m // 1440}d"
    if m % 60 == 0 and m >= 60:
        return f"{m // 60}h"
    return f"{m}m"


def probe_codex(cfg, now):
    codex_home = _harness_config().probe_account_home(cfg, "codex")
    sessions_dir = os.path.join(codex_home, "sessions")
    if not os.path.isdir(sessions_dir):
        return None, f"unverified (no sessions dir at {sessions_dir})"

    # Scan today + yesterday across both UTC and local dates so midnight boundaries are covered.
    days = set()
    for ref in (now.astimezone(timezone.utc), now):
        for delta in (0, 1):
            d = (ref - timedelta(days=delta)).date()
            days.add(os.path.join(sessions_dir, f"{d.year:04d}", f"{d.month:02d}", f"{d.day:02d}"))

    files = []
    for day_dir in sorted(days):
        if os.path.isdir(day_dir):
            files.extend(glob.glob(os.path.join(day_dir, "rollout-*.jsonl")))
    if not files:
        return None, "unverified (no rollout logs for today/yesterday)"

    now_ts = now.timestamp()
    best_ev_ts = None
    best_windows = None
    saw_expired = False

    for path in files:
        try:
            with open(path, encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if "token_count" not in line or "rate_limits" not in line:
                        continue
                    try:
                        ev = json.loads(line)
                    except ValueError:
                        continue
                    payload = ev.get("payload")
                    if not isinstance(payload, dict) or payload.get("type") != "token_count":
                        continue
                    rl = payload.get("rate_limits")
                    if not isinstance(rl, dict):
                        continue
                    ev_dt = parse_time(ev.get("timestamp"), now)
                    if not ev_dt:
                        continue
                    ev_ts = ev_dt.timestamp()
                    active = []
                    for label in ("primary", "secondary"):
                        w = rl.get(label)
                        if not isinstance(w, dict) or w.get("used_percent") is None:
                            continue
                        r_at = w.get("resets_at")
                        if isinstance(r_at, (int, float)):
                            if r_at <= now_ts:
                                saw_expired = True
                                continue
                            r_dt = datetime.fromtimestamp(r_at, timezone.utc)
                        else:
                            r_dt = parse_time(r_at, now)
                            if r_dt and r_dt.timestamp() <= now_ts:
                                saw_expired = True
                                continue
                        active.append(
                            {
                                "used_percent": float(w["used_percent"]),
                                "window": _fmt_window_minutes(w.get("window_minutes")),
                                "resets_at": r_dt.astimezone(timezone.utc).isoformat(timespec="seconds") if r_dt else None,
                            }
                        )
                    if active and (best_ev_ts is None or ev_ts > best_ev_ts):
                        best_ev_ts = ev_ts
                        best_windows = active
        except OSError:
            continue

    if not best_windows:
        if saw_expired:
            return {"used_percent": 0, "window": "reset", "resets_at": None}, None
        return None, "unverified (no active rate-limit window in today/yesterday logs)"

    observed_at = datetime.fromtimestamp(best_ev_ts, timezone.utc).isoformat(timespec="seconds")
    return _usage_sample(best_windows, observed_at), None


def _read_claude_token(config_dir):
    cred_path = os.path.join(config_dir, ".credentials.json")
    if not os.path.isfile(cred_path):
        return None
    try:
        with open(cred_path, encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    oauth = data.get("claudeAiOauth") or data.get("oauth") or {}
    if isinstance(oauth, dict) and isinstance(oauth.get("accessToken"), str):
        return oauth["accessToken"]
    if isinstance(data.get("accessToken"), str):
        return data["accessToken"]
    return None


USAGE_CACHE_TTL = 300
USAGE_BACKOFF = 600
USAGE_BACKOFF_MAX = 86400


def _usage_cache_read(path):
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _usage_cache_write(path, entry):
    """Atomically replace one config dir's file (no read-merge, so concurrent sessions never drop another's entry).

    Holds only parsed results and timestamps, never the token.
    """
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".tmp-")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(entry, fh)
        os.replace(tmp, path)
    except OSError:
        pass


def _retry_after_seconds(value, now):
    """Seconds or HTTP-date form; unparseable falls back to USAGE_BACKOFF, capped at one day."""
    text = str(value or "").strip()
    try:
        if text.isascii() and text.isdigit():
            secs = int(text)
        else:
            from email.utils import parsedate_to_datetime

            dt = parsedate_to_datetime(text)
            dt = dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)  # "-0000" parses naive but means UTC
            secs = max(0, int(dt.timestamp() - now.timestamp()))
    except Exception:
        secs = USAGE_BACKOFF
    return min(secs, USAGE_BACKOFF_MAX)


def _hhmmz(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%H:%MZ")


def _usage_sample(active, observed_at):
    windows = [
        {"used_percent": _fmt_pct(w["used_percent"]), "window": w["window"], "resets_at": w["resets_at"], "observed_at": observed_at}
        for w in active
    ]
    summary = max(windows, key=lambda w: (w["used_percent"], w["resets_at"] or ""))
    return {**summary, "windows": windows}


def probe_claude(cfg, now):
    """Return (result, note). Reuses a shared cache so concurrent sessions do not hammer the usage endpoint.

    Stale data never becomes a result: it only appears in the note, so callers treat the provider as unverified.
    """
    config_dir = _harness_config().probe_account_home(cfg, "claude")
    token = _read_claude_token(config_dir)
    if not token:
        return None, f"unverified (no OAuth credentials in {config_dir})"

    cache_dir = cfg.get("_cache_dir")
    key = hashlib.sha256(os.path.abspath(config_dir).encode("utf-8")).hexdigest()[:16]
    cpath = os.path.join(cache_dir, f"claude-{key}.json") if cache_dir else None
    entry = _usage_cache_read(cpath) if cpath else {}
    ts = now.timestamp()
    res, fetched = entry.get("result"), entry.get("fetched_at")
    if not (isinstance(res, dict) and isinstance(fetched, (int, float))):
        res = fetched = None
    windows = _sampled_windows(res) if res else []
    backoff = entry.get("backoff_until")
    backoff = backoff if isinstance(backoff, (int, float)) else 0

    def stale(reason):
        if res is None:
            return None, f"unverified ({reason})"
        return None, (
            f"unverified ({reason}); last known {res.get('used_percent')}% of {res.get('window')} "
            f"at {_hhmmz(fetched)}"
        )

    ttl = cfg.get("_cache_ttl", USAGE_CACHE_TTL)
    if windows and not cfg.get("_fresh") and 0 <= ts - fetched < ttl and all(_window_active(w, now) for w in windows):
        return dict(res), None
    if ts < backoff:
        return stale(f"HTTP 429, backing off until {_hhmmz(backoff)}")

    from urllib.error import HTTPError
    from urllib.request import Request, urlopen

    req = Request(
        ANTHROPIC_USAGE_URL,
        headers={
            "Authorization": f"Bearer {token}",
            "anthropic-beta": "oauth-2025-04-20",
            "Accept": "application/json",
        },
    )
    try:
        with urlopen(req, timeout=15) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except HTTPError as e:
        if e.code == 429:
            until = ts + _retry_after_seconds((e.headers or {}).get("Retry-After"), now)
            if cpath:
                _usage_cache_write(cpath, {**entry, "backoff_until": until})
            return stale(f"HTTP 429, backing off until {_hhmmz(until)}")
        return stale(f"HTTP {e.code}")
    except Exception:
        return stale("usage request failed")

    now_ts = now.timestamp()
    active = []
    for win_name, wkey in (("5h", "five_hour"), ("7d", "seven_day")):
        w = body.get(wkey)
        if not isinstance(w, dict) or w.get("utilization") is None:
            continue
        r_dt = parse_time(w.get("resets_at"), now)
        if r_dt and r_dt.timestamp() <= now_ts:
            continue
        active.append(
            {
                "used_percent": float(w["utilization"]),
                "window": win_name,
                "resets_at": r_dt.astimezone(timezone.utc).isoformat(timespec="seconds") if r_dt else None,
            }
        )

    if not active:
        return None, "unverified (no active usage windows returned)"

    result = _usage_sample(active, now.astimezone(timezone.utc).isoformat(timespec="seconds"))
    if cpath:
        _usage_cache_write(cpath, {"result": result, "fetched_at": ts, "backoff_until": 0})
    return result, None


def _catalog_name_map(catalog):
    by_norm = {}
    for m in (catalog or {}).get("models") or []:
        mid = m.get("id")
        if not mid:
            continue
        by_norm[norm(mid)] = mid
        if m.get("name"):
            by_norm[norm(m["name"])] = mid
        for alias in (m.get("aliases") or []):
            if alias:
                by_norm[norm(alias)] = mid
    return by_norm


def _extract_group_models(group, name_map):
    raw_names = []
    if isinstance(group.get("models"), list) and group["models"]:
        raw_names = [str(x).strip() for x in group["models"] if str(x).strip()]
    else:
        desc = str(group.get("description") or "")
        m = re.search(r"Models within this group:\s*([^\n]+)", desc, re.IGNORECASE)
        if m:
            tail = m.group(1).strip().rstrip(".")
            raw_names = [part.strip() for part in tail.split(",") if part.strip()]
        else:
            gname = str(group.get("name") or "").strip()
            if gname:
                raw_names = [gname]

    mapped, unmatched = [], []
    seen = set()
    for raw in raw_names:
        cid = name_map.get(norm(raw))
        val = cid if cid else raw
        if not cid:
            unmatched.append(raw)
        if val not in seen:
            seen.add(val)
            mapped.append(val)
    return mapped, unmatched


def _quota_status(used_percent, threshold, exhausted_threshold=DEFAULT_EXHAUSTED_THRESHOLD):
    if used_percent >= exhausted_threshold:
        return "exhausted"
    if used_percent >= threshold:
        return "low"
    return "ok"


def _probe_window_statuses(sample, low, exhausted, manual_reset):
    windows = [{**w, "status": _quota_status(w["used_percent"], low, exhausted)} for w in _sampled_windows(sample)]
    blocking = [w for w in windows if w["status"] == "exhausted"]
    # The last binding reset determines when the pool can resume. An unknown reset takes precedence.
    summary = max(blocking, key=lambda w: (not w.get("resets_at"), w.get("resets_at") or ""), default=sample)
    if manual_reset:
        for w in blocking:
            w["status"] = "low"
    return summary, windows


def _summarize_groups(groups, now):
    def _sort_key(g):
        st_rank = STATUS_RANK.get(g.get("status", "ok"), 0)
        r_dt = parse_time(g.get("exhausted_until") or g.get("resets_at"), now)
        r_ts = r_dt.timestamp() if r_dt else float("inf")
        pct = float(g.get("used_percent") or 0)
        if st_rank == STATUS_RANK["exhausted"]:
            return (st_rank, r_ts, pct)
        return (st_rank, pct, r_ts)

    return min([g for g in groups if not _is_lock_carrier(g)] or groups, key=_sort_key)


def _is_error_exhaustion(entry):
    if not isinstance(entry, dict) or entry.get("status") != "exhausted":
        return False
    if not entry.get("exhausted_until"):
        return False
    return bool(
        entry.get("status_note")
        or entry.get("unparsed")
        or entry.get("exhausted_until") != entry.get("resets_at")
    )


def _scope_recovered_in_probe(prev, probed_status, probed_pct, probed_window, probed_resets_at, now):
    if probed_status == "exhausted":
        return False
    if probed_window == "reset" or float(probed_pct) == 0.0:
        return True
    prev_pct = prev.get("used_percent")
    if isinstance(prev_pct, (int, float)) and not isinstance(prev_pct, bool):
        if float(probed_pct) < float(prev_pct):
            return True
    prev_win = prev.get("window")
    prev_reset = parse_time(prev.get("resets_at"), now)
    new_reset = parse_time(probed_resets_at, now)
    if prev_win and prev_win == probed_window and prev_reset and new_reset and new_reset > prev_reset:
        return True
    return False


def _keep_error_exhaustion(prev, probed_status, probed_pct, probed_window, probed_resets_at, now):
    if not _is_error_exhaustion(prev):
        return False
    until = parse_time(prev.get("exhausted_until"), now)
    if not until or until <= now:
        return False
    return not _scope_recovered_in_probe(prev, probed_status, probed_pct, probed_window, probed_resets_at, now)


def parse_antigravity_usage(data, now, catalog=None, group_filter=""):
    raw_groups = None
    if isinstance(data, dict):
        cmd = data.get("command")
        if isinstance(cmd, dict) and isinstance(cmd.get("data"), dict):
            raw_groups = cmd["data"].get("groups")
        if raw_groups is None:
            raw_groups = data.get("groups") or data.get("quotas")
    elif isinstance(data, list):
        raw_groups = data

    if not isinstance(raw_groups, list):
        return None, "unverified (agy /usage JSON format unparsed)"

    name_map = _catalog_name_map(catalog)
    now_ts = now.timestamp()
    flt = (group_filter or "").lower()
    groups = []
    unmatched_all = []
    seen_unmatched = set()

    for item in raw_groups:
        if not isinstance(item, dict):
            continue
        gname = str(item.get("name") or item.get("group") or "").strip()
        if flt and flt not in gname.lower():
            continue
        buckets = item.get("buckets")
        if not isinstance(buckets, list):
            continue

        active = []
        saw_expired = False
        for b in buckets:
            if not isinstance(b, dict) or b.get("disabled"):
                continue
            rem = b.get("remaining_fraction")
            if isinstance(rem, bool) or not isinstance(rem, (int, float)):
                continue
            r_dt = parse_time(b.get("reset_time") or b.get("resets_at"), now)
            if r_dt and r_dt.timestamp() <= now_ts:
                saw_expired = True
                continue
            raw_win = str(b.get("window") or "unknown").strip().lower()
            win = _WINDOW_ALIAS.get(raw_win, raw_win)
            used_pct = max(0.0, min(100.0, 100.0 - float(rem) * 100.0))
            active.append(
                {
                    "used_percent": used_pct,
                    "window": win,
                    "resets_at": r_dt.astimezone(timezone.utc).isoformat(timespec="seconds") if r_dt else None,
                }
            )

        if active:
            sample = _usage_sample(active, now.astimezone(timezone.utc).isoformat(timespec="seconds"))
        elif saw_expired:
            sample = {"used_percent": 0, "window": "reset", "resets_at": None}
        else:
            continue

        models, unmatched = _extract_group_models(item, name_map)
        for u in unmatched:
            if u not in seen_unmatched:
                seen_unmatched.add(u)
                unmatched_all.append(u)
        groups.append(
            {
                "name": gname or "default",
                "models": models,
                **sample,
            }
        )

    if not groups:
        return None, "unverified (agy /usage JSON format unparsed)"
    return {"groups": groups, "unmatched": unmatched_all}, None


def probe_antigravity(cfg, now, catalog=None):
    if not shutil.which("agy"):
        return None, "unverified (agy CLI not installed)"
    try:
        res = subprocess.run(
            ["agy", "-p", "/usage", "--output-format", "json"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=20,
        )
    except subprocess.TimeoutExpired:
        return None, "unverified (agy timed out; complete first sign-in in the interactive agy TUI)"
    except Exception:
        return None, "unverified (agy invocation failed)"
    if res.returncode != 0 or not res.stdout.strip():
        return None, f"unverified (agy exited {res.returncode})"
    try:
        data = json.loads(res.stdout)
    except ValueError:
        return None, "unverified (agy output is not JSON)"

    return parse_antigravity_usage(data, now, catalog=catalog, group_filter=cfg.get("group") or "")


def _infer_probe(p):
    return _harness_config().infer_probe(p)


def probe(a):
    _begin(a)
    ap = a.assets or def_assets()
    if os.path.exists(ap) or _opt_bool(a, "init"):
        return _probe(a, ap)
    print(f"[note] no assets file at {ap}: probing with defaults without saving (pass --init to create it)")
    tmp_dir = tempfile.mkdtemp(prefix="orch-probe-")
    try:
        return _probe(a, os.path.join(tmp_dir, "assets.yaml"), cache_home=ap, unsaved=True)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _probe(a, ap, cache_home=None, unsaved=False):
    now = get_now(a.now)
    catalog_path = a.catalog or DEF_CATALOG
    catalog = load_catalog_with_local(catalog_path, ap) if os.path.exists(catalog_path) else {"models": []}
    existed = os.path.exists(ap)
    ensure_assets(ap, now)
    assets = _assets_at(ap)
    providers = list(assets.get("providers") or [])

    # Seed defaults when probing against a brand-new empty assets file.
    if not existed and not providers:
        if os.path.isdir(os.path.expanduser(os.environ.get("CODEX_HOME") or "~/.codex")):
            providers.append({"id": "codex", "probe": {"kind": "codex"}})
        cdir = os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude"
        if os.path.isfile(os.path.expanduser(os.path.join(cdir, ".credentials.json"))):
            providers.append({"id": "claude", "probe": {"kind": "claude", "config_dir": cdir}})
        if shutil.which("agy"):
            providers.append({"id": "antigravity", "probe": {"kind": "antigravity"}})

    exposed = getattr(assets, "provider_ids", None)
    avail_text = _opt_str(a, "available")
    if avail_text is not None:
        discovered = {_pool_id(assets, pair.partition(":")[0]) for pair in avail_text.split(",") if ":" in pair}
        exposed = discovered if exposed is None else exposed & discovered
    if exposed is not None:
        providers = [p for p in providers if _map(p).get("id") in exposed]
    elif _CURRENT_HARNESS == "codex":
        providers = [p for p in providers if _map(_infer_probe(p)).get("kind") == "codex"]

    low_arg = _opt_num(a, "low_threshold")
    threshold = low_arg if low_arg is not None else _preference(assets, "low_threshold", DEFAULT_LOW_THRESHOLD)
    ex_arg = _opt_num(a, "exhausted_threshold")
    exhausted_threshold = (
        ex_arg if ex_arg is not None else _preference(assets, "exhausted_threshold", DEFAULT_EXHAUSTED_THRESHOLD)
    )

    lines = []  # (text, shown in compact mode); compact keeps recoveries, errors and non-ok providers
    tally = {}

    def emit(text, compact=True, short=None):
        """`compact` False hides the line unless --full; `short` replaces its text in compact mode."""
        lines.append((text, compact, short))

    fast_defaults = list(_fast_provider_defaults(catalog, assets))
    # Keep the expiry available to check and tick while the fast default is still configured.
    preserve_fast = {_pool_id(assets, provider) for provider, *_ in fast_defaults}
    for line in _refresh_approvals(ap, catalog, now, preserve_fast=preserve_fast):
        emit(line)

    # 1. Auto-clear expired exhausted entries (provider and group level) and persist them once per scope.
    for p in providers:
        pid = p.get("id")
        if not pid:
            continue
        groups = p.get("groups")
        has_groups = isinstance(groups, list) and bool(groups)
        cleared_names = []
        for g in (groups if has_groups else []):
            if not isinstance(g, dict) or g.get("status") != "exhausted":
                continue
            g_status, g_expired = group_state(g, now)
            if g_expired:
                g["status"] = g_status
                g.pop("exhausted_until", None)
                g.pop("status_note", None)
                g.pop("unparsed", None)
                g_reset = parse_time(g.get("resets_at"), now)
                if g_reset and g_reset <= now:
                    g.pop("resets_at", None)
                cleared_names.append(g.get("name") or "group")
        cleared_locks = []
        for g in list(groups if has_groups else []):
            locks = g.get("exhausted_models") if isinstance(g, dict) else None
            if isinstance(locks, dict) and locks:
                carrier = _is_lock_carrier(g)
                live = {k: v for k, v in locks.items() if (parse_time(v, now) or now) > now}
                cleared_locks.extend(k for k in locks if k not in live)
                if live:
                    g["exhausted_models"] = live
                else:
                    g.pop("exhausted_models", None)
                    if carrier:
                        groups.remove(g)
        if cleared_locks:
            has_groups = bool(groups)
            edit_provider(ap, pid, {"groups": groups} if groups else {}, now=now, clear_keys=() if groups else ("groups",))
            for mid in cleared_locks:
                emit(f"{pid} ({mid}): expired individual lockout cleared -> ok")

        p_status, p_expired = _scope_state(p, now)
        # A provider lock that only mirrored an expiring group needs no separate recovery line.
        report_p = p_expired and (bool(p.get("status_note") or p.get("unparsed")) or not cleared_names)
        if has_groups and partitions_quota(p):
            # Provider status summarizes its groups; a live provider-level error lockout is kept until it expires.
            if cleared_names or p_expired:
                best = _summarize_groups([g for g in groups if isinstance(g, dict)], now)
                keep_p_err = _is_error_exhaustion(p) and not p_expired
                fields = {"groups": groups}
                clear = []
                if keep_p_err:
                    st_after = "exhausted"
                else:
                    st_after = best.get("status", "ok")
                    clear.extend(["status_note", "unparsed"])
                    best_until = best.get("exhausted_until") or best.get("resets_at")
                    if st_after == "exhausted" and best_until:
                        fields["exhausted_until"] = best_until
                    else:
                        clear.append("exhausted_until")
                fields["status"] = st_after
                p_reset = parse_time(p.get("resets_at"), now)
                if p_reset and p_reset <= now:
                    clear.append("resets_at")
                edit_provider(ap, pid, fields, now=now, clear_keys=clear)
                p.update(fields)
                for ck in clear:
                    if ck not in fields:
                        p.pop(ck, None)
                if report_p:
                    emit(f"{pid}: expired lockout cleared -> {st_after}")
                for gname in cleared_names:
                    emit(f"{pid} ({gname}): expired lockout cleared -> ok")
            continue

        # Ungrouped account, or per-model cap groups layered on the account-level status.
        if cleared_names:
            edit_provider(ap, pid, {"groups": groups}, now=now)
            for gname in cleared_names:
                emit(f"{pid} ({gname}): expired lockout cleared -> ok")
        if p_expired:
            clear = ["exhausted_until", "status_note", "unparsed"]
            p_reset = parse_time(p.get("resets_at"), now)
            if p_reset and p_reset <= now:
                clear.append("resets_at")
            edit_provider(ap, pid, {"status": p_status}, now=now, clear_keys=clear)
            p["status"] = p_status
            for ck in clear:
                p.pop(ck, None)
            if report_p:
                emit(f"{pid}: expired lockout cleared -> {p_status}")

    # 2. Run probes.
    target = _pool_id(assets, a.provider) if a.provider else None
    targets = [p for p in providers if not target or p.get("id") == target]
    if target and not targets and (exposed is None or target in exposed):
        fallback = {"id": target}
        if _CURRENT_HARNESS != "codex" or _map(_infer_probe(fallback)).get("kind") == "codex":
            targets = [fallback]

    worst = 0
    probers = {"codex": probe_codex, "claude": probe_claude, "antigravity": probe_antigravity}
    for p in targets:
        pid = p.get("id")
        cfg = _infer_probe(p)
        if not cfg:
            continue
        kind = cfg.get("kind")
        fn = probers.get(kind)
        if not fn:
            emit(f"{pid}: unverified (unknown probe kind {kind})")
            tally["unverified"] = tally.get("unverified", 0) + 1
            continue
        if kind == "claude":
            ttl = _preference(assets, "usage_cache_ttl_seconds")
            ttl = ttl if isinstance(ttl, (int, float)) and not isinstance(ttl, bool) and ttl >= 0 else USAGE_CACHE_TTL
            cache_dir = os.path.join(os.path.dirname(os.path.abspath(cache_home or ap)), "usage-cache")
            cfg = {**cfg, "_cache_dir": cache_dir, "_fresh": _opt_bool(a, "fresh"), "_cache_ttl": ttl}
        result, err = fn(cfg, now, catalog) if kind == "antigravity" else fn(cfg, now)
        if err:
            emit(f"{pid}: {err}")
            tally["unverified"] = tally.get("unverified", 0) + 1
            continue

        # Keep the sampled threshold for recovery checks, but cap threshold-only exhaustion on resettable pools.
        manual_reset = p.get("manual_reset") is True
        if "groups" in result:
            all_groups = [eg for eg in (p.get("groups") or []) if isinstance(eg, dict)]
            existing_groups = [eg for eg in all_groups if not _is_lock_carrier(eg)]
            g_model_map = {}
            for eg in existing_groups:
                for em in eg.get("models") or []:
                    g_model_map[norm(em)] = eg
            matched_ids = set()
            persisted_groups = []
            for g in result["groups"]:
                prev_g = next(
                    (eg for eg in existing_groups if norm(eg.get("name")) == norm(g["name"])),
                    None,
                )
                if prev_g is None:
                    for gm in g.get("models") or []:
                        cand_eg = g_model_map.get(norm(gm))
                        if cand_eg is not None and id(cand_eg) not in matched_ids:
                            prev_g = cand_eg
                            break
                if prev_g is not None:
                    matched_ids.add(id(prev_g))

                sample, windows = _probe_window_statuses(g, threshold, exhausted_threshold, manual_reset)
                pct, win, reset = sample["used_percent"], sample["window"], sample.get("resets_at")
                gst = _quota_status(pct, threshold, exhausted_threshold)
                keep_g_err = prev_g is not None and _keep_error_exhaustion(
                    prev_g, gst, pct, win, reset, now
                )
                if keep_g_err:
                    gst = "exhausted"
                elif manual_reset and gst == "exhausted":
                    gst = "low"
                entry = {
                    "name": g["name"],
                    "models": g["models"],
                    "status": gst,
                    "used_percent": pct,
                    "window": win,
                }
                if windows:
                    entry["windows"] = windows
                if reset:
                    entry["resets_at"] = reset
                if keep_g_err:
                    entry["exhausted_until"] = prev_g["exhausted_until"]
                    if prev_g.get("status_note"):
                        entry["status_note"] = prev_g["status_note"]
                    if prev_g.get("unparsed"):
                        entry["unparsed"] = True
                persisted_groups.append(entry)

            if cfg.get("group"):
                for eg in existing_groups:
                    if id(eg) not in matched_ids:
                        persisted_groups.append(eg)
            # Individual-quota model locks outlive the probe until they expire: each moves to the pool that lists its model,
            # else to a one-model carrier entry that the provider summary ignores.
            carriers = []
            for eg in all_groups:
                for mid, until in (eg.get("exhausted_models") or {}).items():
                    if not _locked(eg, mid, None, now):
                        continue
                    tgt = next((g for g in persisted_groups if norm(mid) in {norm(x) for x in g.get("models") or []}), None)
                    if tgt is None:
                        tgt = {"name": mid, "models": [mid]}
                        carriers.append(tgt)
                    tgt["exhausted_models"] = {**(tgt.get("exhausted_models") or {}), mid: until}

            best = _summarize_groups(persisted_groups, now)
            st = best["status"]
            r_at = best.get("exhausted_until") or best.get("resets_at")

            keep_prov_err = False
            if _is_error_exhaustion(p):
                p_until = parse_time(p.get("exhausted_until"), now)
                if p_until and p_until > now:
                    prev_by_name = {norm(eg.get("name")): eg for eg in existing_groups if eg.get("name")}
                    all_zero = all(
                        g["status"] != "exhausted" and (g["window"] == "reset" or float(g["used_percent"]) == 0.0)
                        for g in persisted_groups
                    )
                    def _group_recovered(g):
                        prev_g = prev_by_name.get(norm(g["name"]))
                        if (prev_g is None or g["status"] == "exhausted"
                                or (manual_reset and float(g.get("used_percent") or 0) >= exhausted_threshold)):
                            return False
                        if prev_g.get("used_percent") is None:
                            # A group locked without usage data that the probe now shows usable has recovered.
                            return prev_g.get("status") == "exhausted"
                        return float(prev_g.get("used_percent") or 0) > 0 and _scope_recovered_in_probe(
                            prev_g, g["status"], g["used_percent"], g["window"], g.get("resets_at"), now
                        )

                    any_group_recovered = any(_group_recovered(g) for g in persisted_groups)
                    if not (all_zero or any_group_recovered):
                        keep_prov_err = True
                        st = "exhausted"

            if st == "exhausted":
                worst = max(worst, 4)
            elif st == "low":
                worst = max(worst, 3)

            fields = {
                "status": st,
                "used_percent": best["used_percent"],
                "window": best["window"],
                "groups": persisted_groups + carriers,
            }
            clear = []
            if best.get("resets_at"):
                fields["resets_at"] = best["resets_at"]
            else:
                clear.append("resets_at")
            if keep_prov_err:
                fields["exhausted_until"] = p["exhausted_until"]
            elif st == "exhausted" and r_at:
                fields["exhausted_until"] = r_at
                clear.extend(["status_note", "unparsed"])
            else:
                clear.extend(["exhausted_until", "status_note", "unparsed"])

            edit_provider(ap, pid, fields, now=now, clear_keys=clear)
            usable = sum(1 for g in persisted_groups if g["status"] != "exhausted")
            eff_reset = p["exhausted_until"] if keep_prov_err else r_at
            reset_msg = f", resets {eff_reset}" if (st == "exhausted" and eff_reset) else ""
            bad = [g["name"] for g in persisted_groups if g["status"] != "ok"]
            head = f"{pid}: {st} ({usable}/{len(persisted_groups)} groups usable{reset_msg})"
            emit(head, st != "ok" or bool(bad), head + (f" [not ok: {', '.join(bad)}]" if bad else ""))
            tally[st] = tally.get(st, 0) + 1
            for g in persisted_groups:
                g_eff_reset = g.get("exhausted_until") or g.get("resets_at")
                gr = f", resets {g_eff_reset}" if g_eff_reset else ""
                ms = ", ".join(g.get("models") or [])
                emit(f"  group {g['name']}: {g['status']} ({g['used_percent']}% of {g['window']}{gr}) [{ms}]", False)
            unmatched = result.get("unmatched") or []
            if unmatched:
                emit(f"  note: unmatched model names kept as-is: {', '.join(unmatched)}", False)
            continue

        sample, windows = _probe_window_statuses(result, threshold, exhausted_threshold, manual_reset)
        pct, win, r_at = sample["used_percent"], sample["window"], sample.get("resets_at")
        st = _quota_status(pct, threshold, exhausted_threshold)
        keep_err = _keep_error_exhaustion(p, st, pct, win, r_at, now)
        if keep_err:
            st = "exhausted"
        elif manual_reset and st == "exhausted":
            st = "low"
        if st == "exhausted":
            worst = max(worst, 4)
        elif st == "low":
            worst = max(worst, 3)

        fields = {"status": st, "used_percent": pct, "window": win}
        clear = []
        if windows:
            fields["windows"] = windows
        else:
            clear.extend(("windows", "observed_at"))
        if r_at:
            fields["resets_at"] = r_at
        else:
            clear.append("resets_at")
        if keep_err:
            fields["exhausted_until"] = p["exhausted_until"]
        elif st == "exhausted" and r_at:
            fields["exhausted_until"] = r_at
            clear.extend(["status_note", "unparsed"])
        else:
            clear.extend(["exhausted_until", "status_note", "unparsed"])

        edit_provider(ap, pid, fields, now=now, clear_keys=clear)
        eff_reset = p["exhausted_until"] if keep_err else r_at
        reset_msg = f", resets {eff_reset}" if eff_reset else ""
        emit(f"{pid}: {st} ({pct}% of {win}{reset_msg})", st != "ok")
        if len(windows) > 1:
            for w in windows:
                reset = f", resets {w['resets_at']}" if w.get("resets_at") else ""
                emit(f"  window {w['window']}: {w['status']} ({w['used_percent']}% used{reset})", False)
        tally[st] = tally.get(st, 0) + 1

    for line in _refresh_approvals(ap, catalog, now, bind_resets=True, preserve_fast=preserve_fast):
        emit(line)
    for text in _capped([t if _FULL or not short else short for t, compact, short in lines if _FULL or compact]):
        print(text)
    updated_assets = _observe_followups(ap, _assets_at(ap), now)
    avail_str = _opt_str(a, "available")
    avail = [x.strip() for x in avail_str.split(",") if x.strip()] if avail_str else None
    n_due = (print_followups_status(catalog, updated_assets, now, available=avail, due_only=True)
             if avail or (_CURRENT_HARNESS is None and avail_str is None) else 0)
    total = sum(tally.values())
    summary = ", ".join(f"{tally[k]} {k}" for k in ("ok", "low", "exhausted", "unverified") if tally.get(k))
    decision = (
        (f"probed {total} provider(s) ({summary}); " if total else "no provider was probed; ")
        + ("results not saved (no assets file): offer probe --init to the user, then run select" if unsaved else "run select to apply them")
        + (f"; {n_due} follow-up(s) due above" if n_due else "")
    )

    if restore_actions := _fast_default_actions(catalog, updated_assets, now, fast_defaults):
        _print_tier_actions(restore_actions, then=decision)
    else:
        _action(decision)
    return worst


def _followups_with_ref(followups, ref):
    return [entry for entry in followups if isinstance(entry, dict) and entry.get("ref") == ref]


def _followup_selectors(entries):
    hashes = [_landing_fingerprint(entry)[:16] for entry in entries]
    totals = Counter(hashes)
    seen = Counter()
    for key, entry in zip(hashes, entries):
        seen[key] += 1
        token = key if totals[key] == 1 else f"{key}-{seen[key]}-of-{totals[key]}"
        yield token, entry


def _pick_followup(entries, selector):
    if selector is None and len(entries) < 2:
        return next(iter(entries), None)
    if selector is not None:
        return dict(_followup_selectors(entries)).get(selector)
    return None


def _followup_edit_command(a, option, ref, selector=None, *, target=None):
    args = [option, ref] if not ref.startswith("-") else [f"{option}={ref}"]
    if target is not None:
        args.extend(("--ref", target))
    command = _orch_command(a, "followups", *args, preserve=("assets", "ledger"))
    return f"{command} --entry {selector}" if selector else command


def _followup_choices(a, entries, option, ref, *, target=None):
    for token, entry in _followup_selectors(entries):
        command = _followup_edit_command(a, option, ref, token, target=target)
        print(f"followup: {_followup_origin(entry)}; {command}")


def followups_cmd(a):
    _begin(a)
    now = get_now(_opt_str(a, "now"))
    ap = _opt_str(a, "assets") or def_assets()
    catalog_path = _opt_str(a, "catalog") or DEF_CATALOG
    catalog = load_catalog_with_local(catalog_path, ap) if os.path.exists(catalog_path) else {"models": []}
    avail = _review_discovery(a)

    done_ref, restore_ref = _opt_str(a, "done"), _opt_str(a, "restore")
    rekey, target = _opt_str(a, "rekey"), _opt_str(a, "ref")
    selector = _opt_str(a, "entry")
    if selector is not None and not (done_ref or rekey):
        _action("use --entry with --done or --rekey")
        return 1
    if rekey is not None and (not rekey.strip() or not target or not _valid_policy_ref(target) or rekey == target):
        _action("pass --rekey OLD_REF --ref NEW_REF with a distinct valid policy or forge ref")
        return 1
    expire, stale_only = _opt_bool(a, "expire"), _opt_bool(a, "stale")
    if done_ref or restore_ref or rekey or expire or stale_only:
        affected, found = [], False
        try:
            if os.path.exists(ap) or (restore_ref and os.path.isfile(_followup_archive(ap))):
                with _edit_followups(ap, now) as (assets, followups):
                    if not (done_ref or rekey):
                        _stamp_unseen_followups(followups, now)
                    if restore_ref:
                        affected, found = _restore_followups(_followup_archive(ap), followups, restore_ref, now)
                    elif done_ref or rekey:
                        source = done_ref or rekey
                        entries = _followups_with_ref(followups, source)
                        entry = _pick_followup(entries, selector)
                        if entry is None and (selector is not None or len(entries) > 1):
                            _followup_choices(a, entries, "--rekey" if rekey else "--done", source,
                                              target=target if rekey else None)
                            raise _FollowupEditError("choose one follow-up using a listed --entry command" if entries else
                                                     "no follow-up matches this --entry; inspect orch.py followups")
                        affected = [entry] if entry is not None else []
                        if rekey and affected:
                            moved = dict(entry, ref=target)
                            if any(_followup_key(other) == _followup_key(moved)
                                   for other in _followups_with_ref(followups, target)):
                                raise _FollowupEditError("clear the conflicting destination follow-up before re-keying")
                            followups[:] = [moved if other is entry else other for other in followups]
                    else:
                        affected = [entry for entry in followups if isinstance(entry, dict) and _expired_followup(entry, assets, now)]
                        if expire:
                            _archive_followups(_followup_archive(ap), affected, now)
                    if (done_ref or expire) and affected:
                        removed = {id(entry) for entry in affected}
                        followups[:] = [entry for entry in followups if id(entry) not in removed]
        except _FollowupEditError as exc:
            _action(str(exc))
            return 1
        except (OSError, TypeError, ValueError):
            _action("check access and fix invalid YAML in the assets file or follow-up archive, then retry")
            return 1
        if rekey:
            _gate_followups_cleared(a, affected, now, reason="resolved-association")
            _action(f"re-keyed {len(affected)} follow-up(s) from {rekey} to {target}" if affected else
                    "no follow-up matches --rekey")
            return 0 if affected else 1
        if restore_ref:
            _print_followup_entries("restored", affected)
            _action(f"restored {len(affected)} follow-up(s)" if affected else
                    "matching follow-ups are already active" if found else "no archived follow-up matches this ref")
            return 0
        if stale_only:
            _print_followup_entries("stale", affected)
            _action("review the listed follow-ups; run orch.py followups --expire to archive stale entries"
                    if affected else "no stale follow-ups")
        elif expire:
            _print_followup_entries("archived", affected)
            _action(f"archived {len(affected)} follow-up(s); use orch.py followups --restore <ref> to recover an entry"
                    if affected else "no stale follow-ups to archive")
        else:
            _gate_followups_cleared(a, affected, now)
            _action(f"cleared {len(affected)} followup(s) for {done_ref}")
        return 0

    if _opt_bool(a, "add"):
        kind = _opt_str(a, "kind") or "ui-review"
        if kind not in VALID_FOLLOWUP_KINDS:
            print(f"error: invalid followup kind: {kind} (expected {'|'.join(VALID_FOLLOWUP_KINDS)})")
            _action("rerun followups --add with a valid --kind")
            return 1
        ref_val = _opt_str(a, "ref")
        needs = _opt_str(a, "needs") or ("any" if kind == "resume" else "ui-ux-review")
        if not ref_val:
            print("error: followups --add requires --ref")
            _action("rerun followups --add with --ref <item>")
            return 1
        after = _opt_str(a, "after")
        if kind == "resume":
            _record_resume(ap, ref_val, needs, after, now, on_recovery=_opt_bool(a, "on_recovery"))
            return 0
        entry = {"kind": kind, "ref": ref_val, "needs": needs}
        if after:
            entry["after"] = after
        if kind == "resume" and _opt_bool(a, "on_recovery"):
            entry["on_recovery"] = True
        record_followup(ap, entry, now=now)
        print(f"followup recorded: [{kind}] {ref_val} (needs {needs})" + (f", after {after}" if after else ""))
        return 0

    assets = _observe_followups(ap, _assets_at(ap), now)
    n_due = print_followups_status(catalog, assets, now, available=avail, due_only=_opt_bool(a, "due"))
    _action(
        f"run the {n_due} due follow-up(s) above, then clear each with followups --done <ref>"
        if n_due else "no follow-up is due" + ("; pass --available to check this harness" if avail is None else "")
    )
    return 0


def _concrete_reset(now, *vals):
    """Earliest future concrete timestamp/date among `vals` (ignores rolling cadences like `5h` or `weekly`)."""
    dts = [dt for v in vals if (dt := parse_time(v, now)) and dt > now]
    return min(dts) if dts else None


def _cand_reset_dt(p, prov_st, g, mid, m, now, fail_on_low=False, allow_cadence=False):
    """When every binding limit on a candidate clears, or None when a reset is unknown."""
    gst = group_state(g, now)[0] if g is not None else "ok"
    dts = [u] if (u := _locked(g, mid, m, now)) else []
    p_vals = (p.get("exhausted_until"), p.get("resets_at"), p.get("resets"), p.get("renews"))
    if g is not None and gst == "exhausted":
        dt = _scope_exhausted_until(g, now)
        if not dt and not _sampled_windows(g):
            dt = candidate_next_reset(p, g, now) if allow_cadence else _concrete_reset(now, g.get("resets_at"), p.get("resets"), p.get("renews"))
        if dt and dt > now:
            dts.append(dt)
        elif not allow_cadence or _sampled_windows(g):
            return None
    if prov_st == "exhausted":
        dt = _scope_exhausted_until(p, now)
        if not dt and not _sampled_windows(p):
            dt = provider_next_reset(p, now) if allow_cadence else _concrete_reset(now, *p_vals)
        if dt and dt > now:
            dts.append(dt)
        elif _sampled_windows(p) or (not allow_cadence and not (g is not None and gst == "exhausted" and partitions_quota(p))):
            return None
    if not dts and fail_on_low and (prov_st == "low" or gst == "low"):
        dt = _concrete_reset(now, *([g.get("resets_at")] if g is not None else []), *p_vals)
        if dt and dt > now:
            dts.append(dt)
    return max(dts) if dts else None


def _earliest_need_reset(catalog, assets, now, need, available=None, fail_on_low=False):
    """Return `(matched, earliest_dt)` for blocked models matching `need`."""
    models = (catalog or {}).get("models") or []
    cat = {norm(m["id"]): m for m in models}
    floors = {**FLOORS, **(_preference(assets, "tier_floors") or {})}
    matched, dts = False, []

    def _check(p, prov_st, g, pid, mid, m):
        nonlocal matched
        gname = g.get("name") if isinstance(g, dict) and not _is_lock_carrier(g) else None
        allowed, emerg = _emergency_access(catalog, assets, m, pid, now)
        if not allowed or m.get("rating") == "unrated":
            return
        if not _model_matches_need(m, _pool_need(assets, need), floors=floors, emerg=emerg,
                                   provider_id=_pool_id(assets, pid), group_name=gname):
            return
        matched = True
        dt = _cand_reset_dt(p, prov_st, g, mid, m, now, fail_on_low=fail_on_low)
        if dt and dt > now:
            dts.append(dt)

    if available is not None:
        resolve = _catalog_model_resolver(catalog)
        for pair in available:
            prov, _, mid = pair.partition(":")
            p, prov_st, _ = provider_state(assets, prov, now)
            m, _, _ = _resolve_offer_model(resolve, mid, p)
            if not p.get("pay_per_use") and p.get("policy") != "avoid":
                _check(p, prov_st, model_group(p, mid, m), prov, mid, m)
    else:
        for p in (assets or {}).get("providers") or []:
            if not isinstance(p, dict) or not p.get("id") or p.get("pay_per_use") or p.get("policy") == "avoid":
                continue
            pid, (_, prov_st, _) = p["id"], provider_state(assets, p["id"], now)
            real_g = [g for g in (p.get("groups") or []) if isinstance(g, dict) and not _is_lock_carrier(g)]
            if real_g and partitions_quota(p):
                for g in real_g:
                    for mid in g.get("models") or []:
                        _check(p, prov_st, g, pid, mid, cat.get(norm(mid)))
            elif (fam := _provider_inferred_family(p)):
                for m in models:
                    if str(m.get("family") or "").lower() == fam:
                        _check(p, prov_st, model_group(p, m["id"], m), pid, m["id"], m)
    return matched, (min(dts) if dts else None)


def _is_land_followup(fu):
    need = str(fu.get("needs") or "").strip()
    return bool(need) and (fu.get("kind") == "preferred-review" or (fu.get("kind") == "resume" and need.startswith("!")))


def _land_ref_key(ref):
    s = str(ref or "").strip()
    return re.sub(r"[^a-z0-9]+", "-", _clean_ref(s).lower()).strip("-") if s else ""


def _done_hint(a, all_fus, done_refs, lead="then clear it with"):
    """Name the review follow-ups that can be cleared after completion."""
    refs = list(dict.fromkeys(done_refs if isinstance(done_refs, (list, tuple)) else [done_refs]))
    clear, choose, manual = [], [], []
    for ref in refs:
        others = [x for x in all_fus if str(x.get("ref") or "") == ref and not _is_land_followup(x)]
        short = ref if len(ref) <= 40 else ref[:37] + "..."
        if others:
            kinds = ", ".join(dict.fromkeys(str(x.get("kind") or "other") for x in others))
            manual.append(f"{shlex.quote(short)} (also has {kinds})")
        elif len(_followups_with_ref(all_fus, ref)) > 1:
            choose.append(_followup_edit_command(a, "--done", ref))
        else:
            clear.append(_followup_edit_command(a, "--done", ref))
    parts = ([f"{lead} " + "; ".join(clear)] if clear else [])
    if choose:
        parts.append("list the choices with " + "; ".join(choose))
    if manual:
        parts.append("remove only the review entry of " + ", ".join(manual) + " in assets.yaml")
    return "; ".join(parts) if parts else lead.replace(" with", "")


_LANDING_PATH_PART = r"[A-Za-z0-9_.~-]+"
_LANDING_PATH = rf"{_LANDING_PATH_PART}(?:/{_LANDING_PATH_PART})*"
_LANDING_REPO = rf"[a-z0-9][a-z0-9.-]*(?::[0-9]+)?/{_LANDING_PATH}"
_LANDING_ID = r"[A-Za-z0-9][A-Za-z0-9_.:-]*"
_LANDING_ITEM = re.compile(rf"(?P<repo>{_LANDING_REPO})#(?P<item>{_LANDING_ID})")
_LEGACY_QUALIFIED_REF = re.compile(rf"(?P<path>{_LANDING_PATH_PART}/{_LANDING_PATH})#(?P<item>{_LANDING_ID})")
_LEGACY_PR_URL = re.compile(
    rf"(?P<scheme>https?)://(?P<repo>{_LANDING_REPO})/pull/(?P<item>[1-9][0-9]*)"
    r"(?:/(?:files|commits|checks|conversation|changes))?/?(?:[?#]\S*)?", re.I)
_LEGACY_REFS_BASE_ONLY = "put preferences.review.legacy_item_refs in base assets.yaml"


def _forge_repo_identity(repo):
    return repo.lower() if repo.startswith("github.com/") else repo


def _policy_forge_repo(repo, default_port=None):
    host, _, path = repo.partition("/")
    name, separator, port = host.lower().partition(":")
    if default_port and port.lstrip("0") == default_port:
        separator, port = "", ""
    return _forge_repo_identity(f"{name}{separator}{port}/{path.removesuffix('.git')}")


def _legacy_pr_url_key(ref):
    if url := _LEGACY_PR_URL.fullmatch(ref):
        default_port = "443" if url["scheme"].lower() == "https" else "80"
        return _policy_forge_repo(url["repo"], default_port), url["item"]
    return None


class ForgeItem(NamedTuple):
    repo: str
    item_id: str

    @classmethod
    def parse(cls, ref: str) -> Optional["ForgeItem"]:
        match = _LANDING_ITEM.fullmatch(ref)
        return cls(match["repo"], match["item"]) if match else None

    @property
    def ref(self) -> str:
        return f"{self.repo}#{self.item_id}"

    @property
    def policy_key(self) -> tuple[str, str]:
        return _policy_forge_repo(self.repo, "443"), self.item_id

    def policy_scope(self, ref: str) -> Literal["canonical", "possible", "unrelated", "unscoped"]:
        def possible(key):
            return "possible" if tuple(part.casefold() for part in key) == folded else "unrelated"

        folded = tuple(part.casefold() for part in self.policy_key)
        if ref == self.ref:
            return "canonical"
        if url_key := _legacy_pr_url_key(ref):
            return possible(url_key)
        first, _, rest = ref.partition("/")
        host = self.repo.partition("/")[0]
        if first.casefold() == host.casefold() and (hosted := self.parse(f"{host}/{rest}")):
            return possible(hosted.policy_key)
        if qualified := _LEGACY_QUALIFIED_REF.fullmatch(ref):
            # A path without a host can still refer to this forge, but needs an owner association.
            repo = _policy_forge_repo(f"{host}/{qualified['path']}", "443")
            return possible((repo, qualified["item"]))
        if canonical := self.parse(ref):
            return possible(canonical.policy_key)
        short = re.fullmatch(r"(?:#|pr[-_ #]+)([1-9][0-9]*)", ref, re.I)
        if short:
            return "unrelated" if self.item_id.isdecimal() and short[1] != self.item_id else "possible"
        if ref and _ledger_ref_key(ref) == _ledger_ref_key(self.ref):
            return "possible"
        return "unscoped"


def _landing_remote_repo(url):
    from urllib.parse import urlsplit

    try:
        if "://" in url:
            parsed = urlsplit(url)
            ports = {"http": 80, "https": 443, "git": 9418, "ssh": 22, "git+ssh": 22, "ssh+git": 22}
            if parsed.scheme not in ports or parsed.query or parsed.fragment:
                return None
            host = parsed.hostname or ""
            if host == "ssh.github.com" and parsed.scheme in ("ssh", "git+ssh", "ssh+git") and parsed.port == 443:
                host = "github.com"
            elif parsed.port and parsed.port != ports[parsed.scheme]:
                host += f":{parsed.port}"
            path = parsed.path.strip("/")
        else:
            match = re.fullmatch(r"(?:[^@/]+@)?([^:/]+):/?(.+)", url)
            if not match:
                return None
            host, path = match.groups()
        return f"{host.lower()}/{path.rstrip('/').removesuffix('.git')}"
    except ValueError:
        return None


def _checkout_forge_remotes(root, repo):
    # Git resolves insteadOf and selects the first fetch URL. A matching upstream is enough for a fork.
    rc, names = _git(root, "remote")
    if rc == 0:
        for name in names.splitlines():
            status, url = _git(root, "remote", "get-url", "--", name)
            if status:
                continue
            actual = _landing_remote_repo(url.strip())
            if actual and (repo is None or _forge_repo_identity(actual) == _forge_repo_identity(repo)):
                yield name


def _checkout_has_forge_repo(root, repo):
    return next(_checkout_forge_remotes(root, repo), None) is not None


def _landing_checkout(root, repo):
    if not _checkout_has_forge_repo(root, repo):
        raise ValueError("choose a checkout remote whose effective fetch URL matches the canonical forge repository")


def _review_checkout_ref(root, ref):
    label = ref.strip()
    if (item := ForgeItem.parse(label)) and _checkout_has_forge_repo(root, item.repo):
        return label
    # A dotted first segment can be a historical namespace. Only retain forge refs verified by Git.
    return _clean_ref(label)


class ForgeRange(TypedDict):
    repo: str
    target: str
    base: str
    base_ref: str
    head: str


class LandingDecision(TypedDict):
    version: Literal[1]
    decision: Literal["land"]
    repo: str
    target: str
    base_tip: str
    base_ref: str
    base: str
    head: str
    ledger_repo: str
    ref: str
    risk: Literal["low", "medium", "high"]
    policy: str
    evidence: str


class LandingPreflight(NamedTuple):
    item: ForgeItem
    state: ForgeRange
    coordinates: dict[str, str]
    saved: Optional[LandingDecision]


def _is_qualified_policy_ref(ref):
    return bool(_LEGACY_QUALIFIED_REF.fullmatch(ref) or _LEGACY_PR_URL.fullmatch(ref))


def _legacy_policy_key(ref):
    if url_key := _legacy_pr_url_key(ref):
        return url_key
    return ref if _LEGACY_QUALIFIED_REF.fullmatch(ref) else _land_ref_key(ref)


def _valid_policy_ref(ref):
    return ref == _clean_ref(ref) or _is_qualified_policy_ref(ref) or ForgeItem.parse(ref) is not None


def _has_scoped_legacy_item_refs(assets):
    missing = object()
    return any(_preference(scope, "review.legacy_item_refs", missing) is not missing
               for scope in _map(_map(assets).get("harnesses")).values())


def _legacy_item_refs(value):
    if not isinstance(value, dict):
        return None
    by_label, targets = {}, set()
    for target, row in value.items():
        item = ForgeItem.parse(target) if isinstance(target, str) else None
        if (item is None or item.policy_key in targets
                or not isinstance(row, dict) or set(row) != {"repo", "ref"}
                or not all(isinstance(field, str) for field in row.values())
                or not _typed_process_field("Repo-name", row["repo"])
                or not _valid_policy_ref(row["ref"]) or item.policy_scope(row["ref"]) not in ("possible", "unscoped")):
            return None
        label = _legacy_policy_key(row["ref"])
        if not label or label == "current-task" or label in by_label:
            return None
        by_label[label] = item
        targets.add(item.policy_key)
    return by_label


def _followup_origin(followup):
    thread = _shown(str(followup.get("thread") or "unknown"), 100)
    recorded = _shown(str(followup.get("recorded_at") or "unknown"), 50)
    return f"thread {thread}, recorded at {recorded}"


class _UnscopedLandingFollowup:
    def __init__(self, a, followups, followup, *, association=None):
        self.ref = str(followup.get("ref") or "")
        self.entries = _followups_with_ref(followups, self.ref)
        self.target = a.ref if ForgeItem.parse(a.ref) else "ITEM"
        self.association = association if len(self.entries) == 1 else None
        self.blockers = []


def _landing_hold_hints(a, replay, hold, gate, blockers):
    gate.hold("followup-association", followups=blockers)
    choices = list(_followup_selectors(hold.entries))
    target = hold.target
    for selector, entry in choices:
        rekey = _followup_edit_command(a, "--rekey", hold.ref, selector, target=target)
        done = _followup_edit_command(a, "--done", hold.ref, selector)
        origin = _followup_origin(entry)
        if len(choices) > 1:
            print(f"followup: {origin}; if this is its item, re-key with {rekey}; if complete, clear it with {done}")
        else:
            if _is_land_followup(entry) and not _opt_str(a, "operation"):
                command = _orch_command(replay, "land-check", f"--clear-followup={hold.ref}", "--entry", selector, preserve=(
                    "ref", "risk", "repo", "repo_name", "base", "head", "available", "ledger", "assets", "catalog",
                    "now", "adapter", "forge_state", "target", "write_receipt", "merge_method", "attestation"))
                print(f"if stale, clear and retry: {command}")
            scope = f"re-record the follow-up under its verified item. If this is its item, run {rekey}"
            if hold.association:
                scope += f"; {hold.association}"
            _action(f"hold landing; associate pending review {_shown(hold.ref)!r} ({origin}): {scope}; "
                    f"if complete, clear it with {done}")
            return 3
    _action(f"hold landing; associate pending review {_shown(hold.ref)!r}; choose one entry using the commands above")
    return 3


def _resolve_landing_hold(a, replay, path, now, hold, gate, blockers):
    clear, selector = _opt_str(a, "clear_followup"), _opt_str(a, "entry")
    target = _pick_followup(hold.entries, selector)
    if clear != hold.ref or target is None or not _is_land_followup(target):
        return _landing_hold_hints(a, replay, hold, gate, blockers)
    try:
        with _edit_followups(path, now) as (_, followups):
            entries = _followups_with_ref(followups, clear)
            if entries != hold.entries:
                raise _FollowupEditError("the follow-up changed; rerun land-check to inspect it")
            selected = _pick_followup(entries, selector)
            followups[:] = [entry for entry in followups if entry is not selected]
    except _FollowupEditError as exc:
        return gate.hold("followup-clear-conflict", f"hold landing; {exc}", followups=blockers)
    except (OSError, TypeError, ValueError):
        return gate.hold("followup-clear-assets", "hold landing; check access and fix invalid YAML in the assets file",
                         followups=blockers)
    _gate_followups_cleared(a, [selected], now)
    replay.clear_followup = replay.entry = None
    return land_check_cmd(replay)


def _forge_landing_followups(a, followups, item: ForgeItem, by_label, repo):
    matching, hold = [], None
    for followup in followups:
        if not _is_land_followup(followup):
            continue
        ref = str(followup.get("ref") or "")
        scope = item.policy_scope(ref.strip())
        associated = by_label.get(_legacy_policy_key(ref.strip()))
        associated_here = associated is not None and associated.policy_key == item.policy_key
        if scope == "canonical" or (scope != "unrelated" and associated_here):
            matching.append((followup, ref))
        elif scope in ("possible", "unscoped") and associated is None:
            if hold is None:
                association = None
                if (repo and _valid_policy_ref(ref) and _legacy_policy_key(ref) != "current-task"
                        and all(target.policy_key != item.policy_key for target in by_label.values())):
                    entry = json.dumps({item.ref: {"repo": repo, "ref": ref}})
                    association = f"if this is its item, add {entry} to preferences.review.legacy_item_refs"
                hold = _UnscopedLandingFollowup(a, followups, followup, association=association)
            hold.blockers.append(followup)
    return matching, hold


def _landing_merge_base(root, tip, head):
    rc, out = _git(root, "--no-replace-objects", "merge-base", "--all", tip, head)
    base = out.strip()
    return base if rc == 0 and COMMIT_SHA.fullmatch(base) else None


def _local_default_branch_hint(root, remote="origin"):
    if _git(root, "remote", "get-url", "--", remote)[0] == 0:
        remote = shlex.quote(remote)
        return f"run git fetch {remote} and git remote set-head {remote} --auto, or pass --base"
    return None


def _local_landing_range(a, root):
    """Infer only from a fetched remote default; the adapter owns live and non-default targets."""
    item = ForgeItem.parse(a.ref)
    remotes = tuple(_checkout_forge_remotes(root, item.repo)) if item else ("origin",)
    tips = {}
    for remote in remotes:
        prefix = f"refs/remotes/{remote}/"
        rc, ref = _git(root, "symbolic-ref", "--quiet", prefix + "HEAD")
        if rc or not ref.strip().startswith(prefix):
            continue
        rc, tip = _git(root, "--no-replace-objects", "rev-parse", "--verify", ref.strip() + "^{commit}")
        if rc == 0 and COMMIT_SHA.fullmatch(tip.strip()):
            tips.setdefault(tip.strip(), remote)
    if len(tips) != 1:
        if not tips and remotes and item:
            hint = _local_default_branch_hint(root, remotes[0])
            if hint:
                raise ValueError(hint)
        if item or tips:
            raise ValueError("use a matching remote with a unique fetched default branch or pass --base")
        return None, None
    tip, remote = next(iter(tips.items()))
    head = _review_commit(root, _opt_str(a, "head") or "HEAD")
    base = _landing_merge_base(root, tip, head) if head else None
    if not base:
        raise ValueError("pass --base and a checkout containing the head and a unique merge base")
    a.base, a.head = base, head
    return tip, remote


def _landing_forge_call(a, operation, current=None, *, attestation=None):
    request = {"operation": operation, "target": a.target}
    if attestation is not None:
        request["attestation"] = attestation
    if current is not None:
        request.update(repo=current["repo"], expected_base=current["base"], expected_base_ref=current["base_ref"],
                       expected_head=current["head"])
    if a.forge_state:
        try:
            current = _read_json(os.path.expanduser(a.forge_state))
        except (OSError, ValueError):
            raise ValueError("supply a readable --forge-state JSON file") from None
    elif a.adapter == "github":
        spec = spec_from_file_location("orch_landing", os.path.join(HERE, "orch_landing.py"))
        module = module_from_spec(spec)
        spec.loader.exec_module(module)
        current = module.github_landing(request, a.merge_method or DEFAULT_GITHUB_MERGE_METHOD)
    else:
        try:
            result = subprocess.run(
                [os.path.abspath(os.path.expanduser(a.adapter))], input=json.dumps(request),
                capture_output=True, encoding="utf-8", check=True,
            )
            current = json.loads(result.stdout) if operation == "read" else None
        except (OSError, ValueError, subprocess.CalledProcessError):
            raise ValueError(f"check the forge adapter's {operation} operation before retrying") from None
    if operation != "read":
        return None
    if attestation is not None:
        if not isinstance(current, dict) or current.pop("attestation", None) != attestation:
            raise ValueError("verify the live review attestation for this forge item with the trusted executable adapter")
    if (not isinstance(current, dict) or set(current) != {"repo", "target", "base", "base_ref", "head"}
            or not all(isinstance(value, str) and value for value in current.values())
            or current["target"] != a.target
            or not all(re.fullmatch(r"[^\s]+", current[key]) for key in ("repo", "base_ref"))
            or not all(COMMIT_SHA.fullmatch(current[key]) for key in ("base", "head"))):
        raise ValueError("make the forge adapter return a canonical repo, matching target, base ref, and full base and head SHAs")
    return current


def _landing_fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _prepare_landing(a, repo_dir):
    if a.adapter == "github" and a.operation == "queue":
        raise ValueError("the built-in GitHub adapter supports direct merge only; use a trusted executable adapter "
                         "or --forge-state process that checks the receipt at queue and merge")
    if not (a.adapter or a.forge_state) or not a.target or not (a.write_receipt or a.receipt) or bool(a.receipt) != bool(a.operation):
        raise ValueError("pass --target and --adapter or --forge-state with --write-receipt, or use --adapter with --receipt and --operation")
    if a.forge_state and a.receipt:
        raise ValueError("use a live --adapter for --receipt and --operation")
    if a.adapter and a.adapter != "github":
        adapter = os.path.realpath(os.path.expanduser(a.adapter))
        root = os.path.realpath(repo_dir)
        if os.path.commonpath((root, adapter)) == root:
            raise ValueError("run a trusted executable adapter outside the candidate checkout")
        a.adapter = adapter
    if a.merge_method and a.adapter != "github":
        raise ValueError("use --merge-method with the github adapter")
    if any(_opt_str(a, name) is not None for name in ("base", "head", "now")):
        raise ValueError("use the adapter's live range and current time for landing")
    saved = None
    if a.receipt:
        try:
            saved = _read_json(os.path.expanduser(a.receipt))
        except (OSError, ValueError):
            raise ValueError("restore a readable landing receipt or rerun land-check --write-receipt") from None
        if (not isinstance(saved, dict) or type(saved.get("version")) is not int
                or saved["version"] != 1 or saved.get("decision") != "land"):
            raise ValueError("supply an approved receipt from land-check --write-receipt")
    current: ForgeRange = _landing_forge_call(a, "read")
    item = ForgeItem.parse(current["target"])
    if not item or item.repo != current["repo"]:
        raise ValueError("use a canonical target HOST/REPO-PATH#ITEM in the forge repository")
    _landing_checkout(repo_dir, item.repo)
    if a.ref != item.ref:
        raise ValueError("use the same canonical forge item for --ref and --target")
    coordinates = dict(repo=item.repo, target=item.ref, base_tip=current["base"],
                       base_ref=current["base_ref"], head=current["head"], ref=item.ref, risk=a.risk)
    if saved is not None and any(saved.get(key) != value for key, value in coordinates.items()):
        raise ValueError("receipt does not match the forge range or item; rerun land-check --write-receipt")
    base = _landing_merge_base(repo_dir, current["base"], current["head"])
    if not base:
        raise ValueError("fetch both forge commits and ensure they have a unique merge base")
    a.base, a.head = base, current["head"]
    return LandingPreflight(item, current, coordinates, saved)


def _finish_landing(a, prepared: LandingPreflight, repo, inputs, evidence, action, adapter_attestation, gate):
    _, current, coordinates, saved = prepared
    decision: LandingDecision = dict(version=1, decision="land", **coordinates, base=a.base, ledger_repo=repo,
                                     policy=_landing_fingerprint(inputs), evidence=_landing_fingerprint(evidence))
    suffix = action.removeprefix("land now")
    try:
        if saved is None:
            _atomic_text(os.path.expanduser(a.write_receipt), json.dumps(decision, sort_keys=True) + "\n", mode=0o600)
            if a.forge_state:
                next_step = "pass the receipt to the repository's landing process"
            else:
                operation = "merge" if a.adapter == "github" else "queue or merge"
                next_step = f"pass the receipt to land-check --receipt FILE --operation {operation}"
            final_action = next_step + suffix
        else:
            if saved != decision:
                raise ValueError("receipt does not match current policy or evidence; rerun land-check --write-receipt")
            if _landing_forge_call(a, "read", attestation=adapter_attestation) != current:
                raise ValueError("forge range changed before execution; rerun land-check --write-receipt")
            _landing_forge_call(a, a.operation, current, attestation=adapter_attestation)
            final_action = ("queued" if a.operation == "queue" else "merged") + suffix
    except OSError:
        gate.inputs = None
        return gate.hold("receipt-unwritable", "hold landing; make the landing receipt path writable")
    except ValueError as exc:
        gate.inputs = None
        return gate.hold("receipt-or-forge", f"hold landing; {exc}")
    gate.passed()
    _action(final_action)
    return 0


def land_check_cmd(a):
    _begin(a)
    replay = argparse.Namespace(**vars(a))
    clearing = _opt_str(a, "clear_followup") is not None
    ap = _opt_str(a, "assets") or def_assets()
    cpath = _opt_str(a, "catalog") or DEF_CATALOG
    repo_dir = os.path.expanduser(_opt_str(a, "repo") or _default_repo_dir())
    gate_id = f"land-check-{a.operation}" if _opt_str(a, "operation") else "land-check"
    gate = _Gate(a, gate_id, _opt_str(a, "target") or a.ref, root=repo_dir)
    if _opt_str(a, "entry") is not None and not clearing:
        return gate.hold("followup-arguments", "hold landing; use --entry with --clear-followup")
    if clearing and _opt_str(a, "operation"):
        return gate.hold("followup-arguments", "hold landing; clear a stale follow-up during preflight before consuming a receipt")
    blocking_followups = []
    if not os.path.isdir(repo_dir):
        return gate.hold("checkout-unreadable", "hold landing; pass a readable checkout with --repo")
    repo_dir = _default_repo_dir(repo_dir)
    prepared = None
    receipt_mode = any(_opt_str(a, option) for option in (
        "adapter", "forge_state", "target", "operation", "receipt", "write_receipt", "merge_method"))
    local_tip = local_remote = None
    try:
        if receipt_mode:
            prepared = _prepare_landing(a, repo_dir)
        elif _opt_str(a, "base") is None:
            local_tip, local_remote = _local_landing_range(a, repo_dir)
        base_tip = prepared.state["base"] if prepared is not None else local_tip
        loaded = _load_repo_policy(repo_dir, check_fs=False, decode_errors="strict", base_tip=base_tip)
    except ValueError as exc:
        return gate.hold("preflight", f"hold landing; {exc}")
    item = prepared.item if prepared is not None else None
    if base_tip is not None and loaded["errors"]:
        gate.hold("base-policy")
        _action("hold landing; repair live base policy: " + _shown(loaded["errors"][0], 180))
        return 3
    if loaded.get("read_error"):
        return gate.hold("policy-unreadable", "hold landing; make repo policy readable")
    invalid = [key for key in REVIEW_GATE_FIELDS if key in loaded["invalid_fields"]]
    if invalid:
        return gate.hold("review-policy", f"hold landing; repair {', '.join(invalid)} in repo policy")
    policy = loaded["parsed"]
    raw_assets = _read_assets(ap)
    assets = _asset_view(raw_assets)
    gate.assets, gate.root = assets, repo_dir
    if receipt_mode and _has_scoped_legacy_item_refs(raw_assets):
        return gate.hold("association-scope", f"hold landing; {_LEGACY_REFS_BASE_ONLY}")
    preference_signal = _review_signal(_preference(assets, "review.signal", "none"))
    if preference_signal is None:
        return gate.hold("signal-policy", "hold landing; repair preferences.review.signal in assets.yaml")
    signal = policy.get("Review-signal", preference_signal)
    adapter = _opt_str(a, "adapter")
    if adapter == "github" and signal != "none":
        return gate.hold("adapter-signal", "hold landing; use a trusted executable adapter or --forge-state process to verify the live review signal")
    attestation = _read_review_attestation(a) if signal != "none" else {}
    adapter_attestation = attestation if adapter and signal != "none" else None
    if adapter_attestation is not None:
        if adapter_attestation.get("signal") != signal:
            return gate.hold("adapter-attestation", "hold landing; supply a current review attestation for the configured signal to the trusted executable adapter")
        try:
            if _landing_forge_call(a, "read", attestation=adapter_attestation) != prepared.state:
                raise ValueError("forge range changed while verifying the live review attestation; rerun land-check")
        except ValueError as exc:
            return gate.hold("forge-attestation", f"hold landing; {exc}")
    ref = item.ref if item is not None else _clean_ref(a.ref)
    now = get_now(_opt_str(a, "now"))
    aliases = _repo_aliases(assets)
    explicit = _opt_str(a, "repo_name")
    if explicit is not None and not _typed_process_field("Repo-name", explicit.strip()):
        return gate.hold("repo-name", "hold landing; pass a canonical repository name or alias with --repo-name")
    requested_repo = _alias_repo(_repo_key(explicit), aliases) if explicit else None
    if item is not None:
        repo = _alias_repo(policy.get("Repo-name") or item.repo.rsplit("/", 1)[-1], aliases)
        if requested_repo and requested_repo != repo:
            return gate.hold("repo-identity", "hold landing; use the trusted base repository identity for the review ledger")
    else:
        repo = requested_repo or _alias_repo(policy.get("Repo-name"), aliases) or _log_repo(None, aliases, repo_dir)
    legacy_item = None
    approval_assets = assets
    gate.repo, gate.now = repo, now
    if item is not None:
        approval_assets = raw_assets
        associations = _preference(raw_assets, "review.legacy_item_refs", {})
        by_label = _legacy_item_refs(associations)
        if by_label is None:
            return gate.hold("association-policy", "hold landing; repair preferences.review.legacy_item_refs in assets.yaml")
        legacy_item = next((associations[owner_item.ref] for owner_item in by_label.values()
                            if owner_item.policy_key == item.policy_key), None)
        if legacy_item and legacy_item["repo"] != repo:
            return gate.hold("association-repo", "hold landing; use the ledger repository in the owner's legacy item association")
        if legacy_item:
            gate.grants["association"] = _landing_fingerprint(legacy_item)
    path = _opt_str(a, "ledger") or def_ledger(ap)
    options = _review_options(assets, policy)
    cross_family_pref = _preference(assets, "review.cross_family_high_risk", False)
    if (not isinstance(cross_family_pref, bool) and options["scoped_cross_family_requirement"] is None
            and "cross_family_high_risk" not in _map(policy.get("Review-options"))):
        return gate.hold("family-policy", "hold landing; repair preferences.review.cross_family_high_risk in assets.yaml")
    if options["cross_family_high_risk"] and "High risk" in loaded["invalid_fields"]:
        return gate.hold("risk-policy", "hold landing; repair High risk in repo policy")
    try:
        required = options["cross_family_high_risk"] and _landing_high_risk(a, repo_dir, policy)
    except ValueError as exc:
        return gate.hold("risk-evidence", f"hold landing; {exc}")
    available = _review_discovery(a)
    gate.inputs = {
        "operation": _opt_str(a, "operation"), "risk": a.risk, "required": required,
        "base": _opt_str(a, "base"), "head": _opt_str(a, "head"),
        "forge": prepared.state if prepared is not None else None,
        "receipt": prepared.saved if prepared is not None else None,
        "signal": signal, "options": options, "attestation": attestation,
        "available": available, "association": legacy_item,
    }
    if required and (not repo or not _opt_str(a, "base")):
        hint = _local_default_branch_hint(repo_dir) if not _opt_str(a, "base") else None
        gate.hold("missing-range")
        _action("hold landing; " + (hint or "pass --base and a canonical repo name"))
        return 3
    strict = signal != "none" or _opt_str(a, "base") is not None
    catalog = None

    def author_for(base, head):
        return _implementation_receipt(path, repo, ref, aliases, base, head, legacy=item is None)

    def model_catalog():
        nonlocal catalog
        if catalog is None:
            catalog = _range_diff_catalog(cpath, ap)
        return catalog

    def rebase_author(old, current, earlier):
        models = model_catalog()
        author, family = _range_diff_prerequisites(old, current, earlier, repo_dir, models, author_for, options)
        exposed = _exposed_review_models(models, assets, available)
        if exposed is not None and not (_review_families(exposed) - {family}):
            raise ValueError("range-diff review needs an available reviewer outside the rebase author's family")
        return author

    rebase_errors = {}
    try:
        rows = _review_rows(path, repo, ref, aliases=aliases, strict=strict,
                            validate=required, legacy=item is None, defer_range_diff_validation=True) if repo else []
        if any(_has_range_diff(row) for row in rows):
            _, rebase_errors = _checked_range_diffs(rows, repo_dir, model_catalog, author_for, options)
        reviews, head, inherited_findings = _landing_review(
            a, repo_dir, rows, options, allow_empty=(required or local_tip is not None) and signal == "none",
            local_tip=local_tip, local_remote=local_remote, rebase_errors=rebase_errors,
            repo=repo, ref=ref, rebase_author=rebase_author,
        )
    except (OSError, UnicodeError):
        return gate.hold("review-ledger", "hold landing; restore access to the review ledger")
    except ValueError as exc:
        return gate.hold("review-evidence", f"hold landing; {exc}")
    gate.inputs.update(rows=rows, reviewed_head=head)
    if inherited_findings:
        for line in _capped([f"review findings: {_shown(row.get('run_id') or 'unrecorded', 100)} "
                             f"on {row['base']}..{row['head']}" for row in inherited_findings]):
            print(line)
        return gate.hold("review-findings", "hold landing; verify the fixes with a review on each affected range "
                         "or its equivalent patch and record --resolves for the listed findings")
    ready, blocked = [], []
    for n, row in reviews:
        if _review_outcome(row, n, options) in ("clean", "nonblocking"):
            ready.append(row)
        elif row.get("base"):
            blocked.append(row)
    if blocked:
        for line in _capped([f"review findings: {_shown(row.get('run_id') or 'unrecorded', 100)}" for row in blocked]):
            print(line)
        return gate.hold("review-findings", "hold landing; follow review-round for the findings on this range")
    attested, qualifying = {}, None
    if signal != "none":
        catalog = catalog if catalog is not None else (
            load_catalog_with_local(cpath, ap) if os.path.exists(cpath) else {"models": []})
        families = _review_families(_exposed_review_models(catalog, assets, available))
        single_family = next(iter(families)) if len(families) == 1 else None
        same_family = None if required and options["scoped_cross_family_requirement"] is True else single_family
        attested = {id(row): accepted for row in ready
                    if (accepted := _valid_attestation(a, attestation, signal, policy, assets, catalog, ap, repo, row, head,
                                                      item=item, same_family=same_family))}
        if not attested:
            if single_family and same_family is None and any(row.get("author_family") == single_family for row in ready):
                return gate.hold("attestation-family", "hold landing; defer until discovery exposes another family and verify the review attestation")
            else:
                description = "cross-family review" if available is None else "independent review"
                scope = "this forge item and exact head" if item is not None else "this exact head"
                return gate.hold("review-attestation", f"hold landing; verify the {description} attestation for {scope}")
        ready = [row for row in ready if id(row) in attested]
    if required or any(row.get("family") for row in ready):
        try:
            catalog = catalog if catalog is not None else load_catalog_with_local(cpath, ap)
            approvals = _preference(approval_assets, "review.authorized_exceptions")
            verified_rows = [row for n, row in enumerate(rows, 1) if n not in rebase_errors]
            qualifying = _landing_receipt(a, repo, ref, path, aliases, catalog, assets, options, verified_rows, ready, head,
                                          required, signal, available, approvals=approvals, legacy_item=legacy_item,
                                          legacy=item is None, emit=(lambda *args: None) if clearing else print)
        except (OSError, UnicodeError):
            return gate.hold("implementation-ledger", "hold landing; restore access to the implementation ledger and catalog")
        except ValueError as exc:
            gate.hold("review-required")
            _action(f"hold landing; {exc}")
            return 3
    check_followups = a.risk == "high" or (prepared is not None and required)

    if qualifying and "exception" in qualifying:
        gate.grants["exception"] = _landing_fingerprint(qualifying["exception"])

    def approve(action="land now"):
        if clearing:
            return gate.hold("followup-clear-missing", "hold landing; no unscoped follow-up blocks this decision; "
                             "rerun without --clear-followup")
        if prepared is None:
            gate.passed()
            _action(action)
            return 0
        selected = qualifying or {"reviews": ready}
        inputs = {
            "signal": signal, "options": options, "independent_review_required": required,
            "legacy_item": legacy_item, "policy_source": loaded.get("source_rel"),
            "attest": _process_choice(policy, "Review-attest", _preference(assets, "review.attest"), "reviewer"),
            "high_risk": policy.get("High risk", []), "land": policy.get("Land"),
            "adapter": (os.path.realpath(os.path.expanduser(a.adapter))
                        if a.adapter and a.adapter != "github" else a.adapter),
            "merge_method": (a.merge_method or DEFAULT_GITHUB_MERGE_METHOD) if a.adapter == "github" else None,
            "harness": getattr(assets, "harness", None), "available": available, "catalog": catalog,
            "families": sorted(_review_families(_exposed_review_models(catalog, assets, available))) if catalog else [],
        }
        if check_followups:
            inputs.update(hold_hours=hold_hours, followups=[fu for fu, _ in fus], landing_action=action)
        evidence = {"selected": selected, "rounds": rows,
                    "attestations": [attested[id(row)] for row in ready if id(row) in attested]}
        return _finish_landing(a, prepared, repo, inputs, evidence, action, adapter_attestation, gate)

    if not check_followups:
        return approve()
    if catalog is None:
        catalog = load_catalog_with_local(cpath, ap) if os.path.exists(cpath) else {"models": []}
    exposed = _exposed_review_models(catalog, assets, available)
    raw_hh = _preference(assets, "land_hold_hours")
    hold_hours = float(raw_hh) if (isinstance(raw_hh, (int, float)) and not isinstance(raw_hh, bool) and raw_hh >= 0) else DEFAULT_LAND_HOLD_HOURS
    all_fus = [fu for fu in (assets.get("followups") or []) if isinstance(fu, dict)]
    followup_item = item or ForgeItem.parse(a.ref)
    if followup_item is not None:
        associations = by_label if item else _legacy_item_refs(_preference(raw_assets, "review.legacy_item_refs", {}))
        fus, hold = _forge_landing_followups(a, all_fus, followup_item, associations or {}, repo)
    else:
        target_key = _land_ref_key(a.ref)
        fus, hold = [], None
        for fu in all_fus:
            if not _is_land_followup(fu):
                continue
            key = _land_ref_key(fu.get("ref"))
            if key == target_key:
                fus.append((fu, str(fu.get("ref") or "")))
            elif key == "current-task":
                if hold is None:
                    hold = _UnscopedLandingFollowup(a, all_fus, fu)
                hold.blockers.append(fu)
    if not fus and hold is None:
        return approve()
    lines, usable_pick, soon_dts, later_picks, all_needs, usable_refs = [], None, [], [], [], []
    cutoff = now + timedelta(hours=hold_hours)
    for fu, stored_ref in fus:
        need, fol = str(fu.get("needs") or "").strip(), fu.get("fail_on_low") is True
        usable = (find_usable_in_available(catalog, assets, now, need, available, fail_on_low=fol) if available is not None
                  else find_usable_in_assets(catalog, assets, now, need, fail_on_low=fol))
        matched, dt = (True, None) if usable else _earliest_need_reset(
            catalog, assets, now, need, available=available, fail_on_low=fol)
        if available is not None and not matched:
            continue
        need = _review_need_label(need, exposed, available)
        all_needs.append(need)
        if usable:
            status = "usable now"
            usable_pick = usable_pick or need
            usable_refs.append(stored_ref)
            blocking_followups.append((fu, None))
        elif dt is not None:
            status = f"renews {dt.isoformat(timespec='seconds')}"
            if dt <= cutoff:
                soon_dts.append(dt)
                blocking_followups.append((fu, dt.isoformat()))
            else:
                later_picks.append((dt, need, stored_ref))
        else:
            status = "renews unknown" if matched else "no matching model offered"
        origin = _followup_origin(fu)
        done = _done_hint(a, all_fus, stored_ref, lead="if complete, clear it with")
        lines.append(f"followup: {fu.get('kind')} {stored_ref.strip()} needs {need} — {status} ({origin}); {done}")
    if hold is not None:
        blocking_followups.extend((entry, None) for entry in hold.blockers)
    if blocking_followups:
        gate.inputs["blocking_followups"] = [(_gate_followup(fu), reset) for fu, reset in blocking_followups]
    if hold is not None:
        return _resolve_landing_hold(a, replay, ap, now, hold, gate, [fu for fu, _ in blocking_followups])
    if not lines:
        return approve()
    counts = {}
    for line in lines:
        counts[line] = counts.get(line, 0) + 1
    details = [f"{line} (×{n})" if n > 1 else line for line, n in counts.items()]
    if usable_pick is not None and not _FULL and len(details) > 1:
        first = next(line for line in details if " — usable now (" in line)
        details = [f"{first}; {_more(len(details) - 1)}"]
    if blocking_followups:
        reason = "review-followup-ready" if usable_refs else "review-followup-reset"
        gate.hold(reason, followups=[fu for fu, _ in blocking_followups])
    for line in _capped(details):
        print(line)
    if usable_pick is not None:
        discovery = _opt_str(a, "available")
        command = _orch_command(
            a, "select", "--role", "reviewer", "--ref", a.ref, "--complexity", "<complexity>", "--risk", a.risk,
            "--implementer", "<implementer-model>", "--available", discovery or "<available>",
            preserve=("assets", "catalog"))
        print("run: " + command + ("" if discovery else " # fill <available> with discovered provider:model pairs"))
        _action(f"hold landing; run the cross-family review, {_done_hint(a, all_fus, usable_refs)}")
        return 3
    if soon_dts:
        _action(f"hold landing until {_plus_margin(min(soon_dts))}; schedule a wakeup, run the cross-family review, then land; at the wakeup, rerun land-check")
        return 3
    if later_picks:
        dt, need, done_ref = min(later_picks, key=lambda x: x[0])
        return approve(f"land now; schedule a wakeup at {_plus_margin(dt)} to run the cross-family review (needs {need}), fix forward on its findings, {_done_hint(a, all_fus, done_ref, lead='then')}")
    uniq = list(dict.fromkeys(all_needs))
    needs_str = ", ".join(uniq[:3]) + (f" (+{len(uniq) - 3} more)" if len(uniq) > 3 else "")
    return approve(f"land now; the cross-family review stays queued as a post-merge follow-up (needs {needs_str}); the next probe/followups --due shows it as due; run it then and fix forward")


def _clean_ref(ref):
    """Return the historical key for ledger joins, including stored canonical forge refs."""
    label = ref.strip()
    if re.match(r"(?:[/~\\]|\.\.?/|[A-Za-z]:)", label):  # a filesystem path: keep only its last segment
        label = os.path.basename(label.rstrip("/\\"))
    return re.sub(r"[^A-Za-z0-9._#:-]+", "-", label).strip("-")[:64] or "item"


def _ledger_ref_key(ref):
    return _clean_ref(ref) if isinstance(ref, str) and ref.strip() else None


def _append_ledger(ledger_path, entry, dedup_keys=()):
    os.makedirs(os.path.dirname(os.path.abspath(ledger_path)), exist_ok=True)
    with _file_lock(os.path.realpath(ledger_path) + ".lock"):
        if dedup_keys and any(all(row.get(k) == entry[k] for k in dedup_keys)
                              for _, row in _ledger_entries(ledger_path, strict=True)):
            return False
        with open(ledger_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, separators=(",", ":")) + "\n")
    return True


_GATE_RESOLUTIONS = {
    "resolved-changed": "auto",
    "resolved-followups-done": "manual",
    "resolved-exception": "manual",
    "resolved-association": "manual",
    "resolved-override": "manual",
    "resolved-unchanged": "manual",
    "resolved-unclassified": "unclassified",
}


def _gate_label(value):
    """Retain structured issue/PR refs and hash other labels."""
    value = (value or "").strip()
    qualified = _LANDING_ITEM.fullmatch(value) or _LEGACY_QUALIFIED_REF.fullmatch(value)
    safe = (re.fullmatch(r"[1-9][0-9]*", qualified["item"]) if qualified
            else re.fullmatch(r"(?:PR-|#)[1-9][0-9]*", value, re.I))
    if len(value) <= 160 and safe and not _SECRETISH.search(value):
        return value
    return "item-" + _landing_fingerprint(value)[:24] if value else "unreferenced"


def _gate_repo_label(value):
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", value) and not _SECRETISH.search(value):
        return value
    return _gate_label(value)


def _gate_digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()


def _gate_followup(entry):
    # Observation/archive timestamps are bookkeeping and may be added by --done.
    return _gate_digest({k: entry.get(k) for k in ("ref", "kind", "needs", "after", "on_recovery", "fail_on_low")})


_GATE_RECORD_WARNING = "note: gate telemetry could not be recorded; restore the local ledger and gate index"


def _valid_gate_entry(key, entry):
    if not isinstance(entry, dict):
        return False
    gate, ref, reason, inputs, grants, followups = (entry.get(k) for k in
        ("gate", "ref", "reason", "inputs", "grants", "followups"))
    if not all(isinstance(value, str) for value in (gate, ref, reason)):
        return False
    repo, _, item = ref.partition("/")
    return (key == f"{gate}:{ref}" and bool(re.fullmatch(r"[a-z][a-z0-9_-]*", gate))
            and _gate_repo_label(repo) == repo
            and (item == "unreferenced" or bool(re.fullmatch(r"item-[0-9a-f]{24}", item)) or _gate_label(item) == item)
            and bool(re.fullmatch(r"[a-z][a-z0-9_-]*", reason))
            and (inputs is None or isinstance(inputs, str)) and isinstance(grants, dict)
            and isinstance(followups, list)
            and all(isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) for value in followups))


@contextmanager
def _gate_state(path, *, create=False):
    index = os.path.realpath(path) + ".gates.json"
    if create:
        os.makedirs(os.path.dirname(index), exist_ok=True)
    elif not os.path.exists(index):
        yield None
        return
    with _file_lock(index + ".lock"):
        try:
            with open(index, encoding="utf-8") as fh:
                loaded = json.load(fh)
        except FileNotFoundError:
            loaded = {}
        except (ValueError, RecursionError):
            loaded = None
        state = ({key: entry for key, entry in loaded.items() if _valid_gate_entry(key, entry)}
                 if isinstance(loaded, dict) else {})
        if state != loaded:
            print("note: invalid gate index entries ignored")
        yield state
        if not state:
            with suppress(FileNotFoundError):
                os.unlink(index)
        elif state != loaded:
            _atomic_text(index, json.dumps(state, separators=(",", ":")) + "\n", mode=0o600)


def _append_gate(path, gate, ref, reason, now):
    _append_ledger(path, {"event": "gate", "gate": gate, "ref": ref, "reason": reason,
                          "ts": now.isoformat(timespec="seconds")})


class _Gate:
    """Record decisions outside the gate itself. Only the pending index holds input digests."""

    def __init__(self, a, gate, ref=None, *, assets=None, repo=None, root=None, now=None):
        ap = _opt_str(a, "assets") or def_assets()
        self.path = os.path.expanduser(_opt_str(a, "ledger") or def_ledger(ap))
        self.ap, self.a, self.gate = ap, a, gate
        self.label = _opt_str(a, "ref") if ref is None else ref
        self.assets, self.repo, self.root, self.now = assets, repo, root, now
        self.inputs = None
        self.retry_after = None
        self.grants = {}

    def _key(self):
        assets = self.assets
        if self.repo is None and assets is None:
            with suppress(_AssetsReadError, OSError, ValueError):
                assets = _assets_at(self.ap)
        aliases = _repo_aliases(assets)
        repo = _alias_repo(_repo_key(self.repo), aliases) if self.repo else _log_repo(None, aliases, self.root)
        if not repo:
            checkout = _repo_key(os.path.abspath(self.root or os.getcwd()))
            repo = _alias_repo(checkout, aliases)
        return self.gate, f"{_gate_repo_label(repo)}/{_gate_label(self.label)}"

    def _record(self, reason, followups=(), manual=None):
        try:
            with _gate_state(self.path, create=reason is not None) as state:
                if reason is None and not state:
                    return
                gate, ref = self._key()
                key = f"{gate}:{ref}"
                previous = state.get(key)
                if reason is None and previous is None:
                    return
                now = self.now or get_now(_opt_str(self.a, "now"))
                inputs = self.inputs() if callable(self.inputs) else self.inputs
                fingerprint = _gate_digest(inputs) if inputs is not None else None
                if reason is not None:
                    state[key] = {
                        "gate": gate, "ref": ref, "reason": reason, "inputs": fingerprint, "grants": self.grants,
                        "retry_after": self.retry_after,
                        "followups": sorted(_gate_followup(entry) for entry in followups),
                    }
                    if previous is None or (previous["reason"], previous["inputs"]) != (reason, fingerprint):
                        _append_gate(self.path, gate, ref, reason, now)
                    return
                _append_gate(self.path, gate, ref, self._resolution(previous, fingerprint, now, manual), now)
                del state[key]
        except Exception:
            print(_GATE_RECORD_WARNING)

    def _resolution(self, previous, fingerprint, now, manual):
        if manual:
            return f"resolved-{manual}"
        for kind in ("exception", "association", "override"):
            value = self.grants.get(kind)
            if value == "metered-approval" and previous.get("reason") != "spend-approval":
                continue
            if value is not None and previous["grants"].get(kind) != value:
                return f"resolved-{kind}"
        if (deadline := _ts({"ts": previous.get("retry_after")})) and now >= deadline:
            return "resolved-changed"
        if fingerprint is None or previous["inputs"] is None:
            return "resolved-unclassified"
        return "resolved-unchanged" if fingerprint == previous["inputs"] else "resolved-changed"

    def hold(self, reason, action=None, *, followups=()):
        self._record(reason, followups)
        if action is not None:
            _action(action)
        return 3

    def passed(self, *, manual=None):
        self._record(None, manual=manual)


def _gate_followups_cleared(a, entries, now, *, reason="resolved-followups-done"):
    """Record removals after commit. Use resolved-association when rekeying a blocker."""
    if not entries:
        return
    try:
        if reason not in ("resolved-followups-done", "resolved-association"):
            raise ValueError("invalid follow-up resolution reason")
        path = os.path.expanduser(_opt_str(a, "ledger") or def_ledger(_opt_str(a, "assets")))
        cleared = Counter(_gate_followup(entry) for entry in entries)
        with _gate_state(path) as state:
            for key, previous in list((state or {}).items()):
                held = Counter(previous["followups"])
                remaining = held - cleared
                if remaining == held:
                    continue
                if remaining:
                    state[key] = {**previous, "followups": sorted(remaining.elements())}
                else:
                    _append_gate(path, previous["gate"], previous["ref"], reason, now)
                    del state[key]
    except Exception:
        print(_GATE_RECORD_WARNING)


def _gate_stats(path, *, since=None, repo=None, ref=None):
    stats, pending = {}, {}
    prefix = _gate_repo_label(repo) + "/" if repo else None
    item_filter = _gate_label(ref) if ref else None
    for _, row in _ledger_entries(path, strict=True):
        if row.get("event") != "gate":
            continue
        gate, item, reason = (row.get(key) for key in ("gate", "ref", "reason"))
        stamp = _ts(row, require_offset=True)
        if not stamp or not all(isinstance(value, str) for value in (gate, item, reason)):
            continue
        if (prefix and not item.startswith(prefix)) or (item_filter and item.partition("/")[2] != item_filter):
            continue
        key = gate, item
        if outcome := _GATE_RESOLUTIONS.get(reason):
            held = pending.pop(key, None)
            if held is not None and (since is None or held >= since):
                metrics = stats[gate]
                metrics[outcome] += 1
                if reason == "resolved-unchanged":
                    metrics["unchanged"] += 1
                metrics["waits"].append(max(0, (stamp - held).total_seconds()))
        elif key not in pending:
            pending[key] = stamp
            if since is None or stamp >= since:
                metrics = stats.setdefault(gate, {"holds": 0, "auto": 0, "manual": 0, "unchanged": 0,
                                                  "unclassified": 0, "waits": []})
                metrics["holds"] += 1
    return stats


def _gate_history(a, ledger_path, assets_path):
    since = _ts({"ts": _opt_str(a, "since")}, require_offset=True)
    if _opt_str(a, "since") is not None and since is None:
        _action("pass an ISO timestamp with a UTC offset to --since")
        return 1
    repo = _opt_str(a, "repo")
    if repo is not None:
        if not _typed_process_field("Repo-name", repo):
            _action("pass a canonical repository name or alias to --repo")
            return 1
        repo = _alias_repo(_repo_key(repo), _repo_aliases(_assets_at(assets_path)))
    try:
        stats = _gate_stats(ledger_path, since=since, repo=repo, ref=_opt_str(a, "ref"))
    except (OSError, UnicodeError):
        _action("restore access to the ledger and rerun history --gates")
        return 1
    for gate, metrics in sorted(stats.items()):
        holds, auto, manual, unclassified, waits = (metrics[k] for k in ("holds", "auto", "manual", "unclassified", "waits"))
        wait = f"{median(waits):g}s" if waits else "n/a"
        unchanged = f" ({metrics['unchanged']} unchanged-input)" if metrics["unchanged"] else ""
        unknown = f", unclassified {unclassified}" if unclassified else ""
        print(f"{gate}: holds {holds}, auto-resolved {auto}, manually cleared {manual}{unchanged}{unknown}, "
              f"open {holds - auto - manual - unclassified}, median wait {wait}")
    print("ok: gate history" if stats else "ok: no gate holds in this window")
    return 0


_QUALITY_CLAIM_WARNING = "quality claim telemetry could not be written; restore usage ledger access for future claims"


def _quality_claim_rows(state_path, event, claims, now, day):
    module = _usage_module()
    namespace = os.path.realpath(state_path)
    rows = {}
    for key, thread, fields in claims:
        if identity := module.thread_key(thread):
            claim = hashlib.sha256(json.dumps([namespace, event, identity, key, day]).encode()).hexdigest()
            rows[claim] = {"event": event, "ts": now.isoformat(timespec="seconds"),
                           "thread_key": identity, "claim": claim, **fields}
    return rows


def _append_quality_claims(path, rows):
    if not rows:
        return None
    try:
        path = os.path.realpath(path)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with _file_lock(path + ".lock"):
            with open(path, "a", encoding="utf-8") as handle:
                handle.writelines(json.dumps(row, separators=(",", ":")) + "\n" for row in rows)
    except (OSError, UnicodeError):
        return _QUALITY_CLAIM_WARNING
    return None


def _append_usage(ledger, entries, limit, timestamp):
    os.makedirs(os.path.dirname(os.path.abspath(ledger)), exist_ok=True)
    with _file_lock(os.path.realpath(ledger) + ".lock"):
        count, recorded = 0, set()
        for _, row in _ledger_entries(ledger, strict=True):
            if row.get("event") == "usage":
                count += 1
                if isinstance(key := row.get("run_key"), str):
                    recorded.add(key)
        pending, new_keys = [], set()
        already_recorded, input_duplicates, matched, unknown, over_limit = 0, 0, 0, 0, False
        for entry, used_mapping in entries:
            key = entry["run_key"]
            if key in recorded:
                already_recorded += 1
                continue
            if key in new_keys:
                input_duplicates += 1
                continue
            if count + len(pending) >= limit:
                over_limit = True
                break
            new_keys.add(key)
            pending.append(json.dumps({**entry, "ts": timestamp}, separators=(",", ":")) + "\n")
            matched += used_mapping
            unknown += entry["role"] == "unknown" and "ref" not in entry
        if pending:
            with open(ledger, "a", encoding="utf-8") as fh:
                fh.writelines(pending)
    return len(pending), already_recorded, input_duplicates, matched, unknown, over_limit


def _ledger_archives(path):
    prefix = path + ".archive-"
    return sorted(p for p in glob.glob(glob.escape(prefix) + "*")
                  if re.fullmatch(r"[0-9]{16}", p[len(prefix):]))


def _rotate_ledger(path, limit):
    path = os.path.realpath(path)
    if not os.path.isfile(path):
        return False
    with _file_lock(path + ".lock"):
        try:
            if os.path.getsize(path) < limit:
                return False
        except FileNotFoundError:
            return False
        archives = _ledger_archives(path)
        number = int(archives[-1].rsplit("-", 1)[1]) + 1 if archives else 1
        os.replace(path, f"{path}.archive-{number:016d}")
        return True


def _active_ledger(path):
    try:
        return open(path, encoding="utf-8")
    except FileNotFoundError:
        return None


def _ledger_lines(path):
    path = os.path.realpath(path)
    # Capture a coherent segment order without locking the append path during a scan.
    # If rotation moved the open tail into the archive list, retry with the new tail.
    while True:
        active = _active_ledger(path)
        try:
            archives = _ledger_archives(path)
            try:
                current = os.stat(path)
            except FileNotFoundError:
                current = None
            if active is None and current is not None:
                continue
            if active is not None and (current is None or not os.path.samestat(os.fstat(active.fileno()), current)):
                continue
            for archive in archives:
                with open(archive, encoding="utf-8") as fh:
                    for number, line in enumerate(fh, 1):
                        yield archive, number, line
            if active is not None:
                for number, line in enumerate(active, 1):
                    yield path, number, line
            return
        finally:
            if active is not None:
                active.close()


def _ledger_entries(ledger_path, strict=False, validate=False):
    """Yield object rows and their physical positions across archived and active segments."""
    try:
        for pos, (segment, number, line) in enumerate(_ledger_lines(ledger_path)):
            try:
                e = json.loads(line)
            except ValueError:
                e = None
            if isinstance(e, dict):
                yield pos, e
            elif validate and line.strip():
                name = _shown(os.path.basename(segment), 100)
                raise ValueError(f"repair malformed review ledger row in {name} line {number} and rerun land-check")
    except (OSError, UnicodeError):
        if strict:
            raise


_entry_role = lambda e: e.get("role") if e.get("role") in (*VALID_ROLES, "unknown") else "implementer"  # noqa: E731


def log_cmd(a):
    _begin(a)
    now = get_now(_opt_str(a, "now"))
    ap = _opt_str(a, "assets") or def_assets()
    ledger_path = _opt_str(a, "ledger") or def_ledger(ap)

    outcome = _opt_str(a, "outcome")
    event = _opt_str(a, "event") or ("complete" if outcome else "select")
    if event not in ("select", "complete", "friction", "retro"):
        print(f"error: invalid event: {event}")
        _action("rerun log with a valid --event select|complete|friction|retro")
        return 1
    retro_start = _opt_str(a, "phase") == "start"
    claim = _opt_str(a, "claim")
    deferred = _opt_str(a, "defer_rows")
    if (((retro_start or claim or deferred) and event != "retro") or (retro_start and claim)
            or (_opt_bool(a, "if_due") and not retro_start) or (deferred and not claim)):
        _action("use --phase start [--if-due] or --claim ID with log --event retro")
        return 1
    if _opt_list(a, "closed_issue") and not (retro_start and _opt_bool(a, "if_due")):
        _action("use --closed-issue with log --event retro --phase start --if-due")
        return 1
    repo_dir = _opt_str(a, "repo_dir")
    missing_checkout = repo_dir is not None and not os.path.isdir(os.path.expanduser(repo_dir))
    if missing_checkout and event != "friction":
        _action("pass an existing checkout with --repo-dir")
        return 1
    root = None if missing_checkout else _default_repo_dir(repo_dir)
    if event in ("friction", "retro"):
        return _log_retro_row(a, event, now, ledger_path, root)
    raw_tier = _opt_str(a, "service_tier")
    if raw_tier is not None and raw_tier not in SERVICE_TIERS:
        _action("rerun log with --service-tier default|fast")
        return 1
    if outcome is not None and outcome not in VALID_OUTCOMES:
        print(f"error: invalid outcome: {outcome}")
        _action("rerun log with --outcome " + "|".join(VALID_OUTCOMES))
        return 1
    raw_surface = _opt_str(a, "surface")
    surface_rule = _opt_str(a, "surface_rule")
    if surface_rule:
        decided_surface = _rule_surface(surface_rule)
        if event != "select" or (raw_surface and raw_surface != decided_surface):
            _action("use --surface-rule with a matching --surface on log --event select")
            return 1
        raw_surface = decided_surface
    if raw_surface is not None and raw_surface not in VALID_SURFACES:
        print(f"error: invalid surface: {raw_surface}")
        _action("rerun log with a valid --surface subagent|conversation")
        return 1

    fclass = _opt_str(a, "failure_class")
    if fclass and fclass not in VALID_FAILURE_CLASSES:
        print(f"error: invalid failure class: {fclass}")
        _action("rerun log with --failure-class " + "|".join(VALID_FAILURE_CLASSES))
        return 1
    specified_role = _opt_str(a, "role")
    role = specified_role or "implementer"
    if role not in VALID_ROLES:
        print(f"error: invalid role: {role}")
        _action("rerun log with --role " + "|".join(VALID_ROLES))
        return 1
    handback = _opt_bool(a, "handback")
    if handback and (event != "complete" or role != "orchestrator" or not outcome or not _opt_str(a, "ref")):
        _action("use --handback with --role orchestrator, --ref and --outcome")
        return 1
    rubric_raw = _opt_str(a, "rubric")
    rubric = None
    if rubric_raw is not None:
        rubric = _parse_rubric(rubric_raw)
        if rubric is None:
            print(f"error: invalid rubric: {rubric_raw}")
            _action("rerun log with --rubric size=N,uncertainty=N,deps=N,consequences=N,verification=N,coordination=N (N in 0..2)")
            return 1

    ref = _opt_str(a, "ref")
    try:
        clean_ref = _review_checkout_ref(root, ref) if ref else None
    except ValueError as exc:
        _action(str(exc))
        return 1
    assets = _assets_at(ap)
    aliases = _repo_aliases(assets)
    repo = _log_repo(a, aliases, root)
    if repo is None:
        print("error: cannot derive a repository name from this worktree")
        _action("set Repo-name in repo policy or pass --repo <canonical name>, then rerun log")
        return 1
    attempt = _ledger_attempt(ledger_path, repo, clean_ref, role, aliases) if clean_ref else {}
    if event == "complete" and clean_ref and not attempt.get("select"):
        legacy = _clean_ref(clean_ref)
        if legacy != clean_ref:
            prior = _ledger_attempt(ledger_path, repo, legacy, role, aliases)
            if prior.get("select") and _map(prior.get("complete")).get("outcome", "incomplete") == "incomplete":
                # Keep the key of the original attempt. This completion cannot confer forge identity.
                clean_ref, attempt = legacy, prior
    prior_select, prior_complete = attempt.get("select"), attempt.get("complete")

    managed_phase = role == "orchestrator" and re.fullmatch(r"orch-[0-9a-f]{24}", clean_ref or "")
    core_fields = ("complexity", "risk", "provider", "model", "effort")
    inherited = []
    if event == "select":
        missing = [f"--{k}" for k in core_fields if _opt_str(a, k) is None]
        if missing:
            print(f"error: select requires {', '.join(missing)}")
            _action(f"rerun log with {', '.join(missing)}")
            return 1
        vals = {k: _opt_str(a, k) for k in core_fields}
        surface = raw_surface or ("conversation" if managed_phase else "subagent")
    else:
        vals = {}
        for k in core_fields:
            v = _opt_str(a, k)
            if v is not None:
                vals[k] = v
            elif prior_select and prior_select.get(k):
                vals[k] = prior_select[k]
                inherited.append(k)
        if not clean_ref and len(vals) < len(core_fields):
            _action("pass --ref <item> or all selection flags for an unreferenced complete")
            return 1
        if raw_surface is not None:
            surface = raw_surface
        elif prior_select and prior_select.get("surface") in VALID_SURFACES:
            surface = prior_select["surface"]
            inherited.append("surface")
        else:
            surface = "subagent"
        if rubric is None and prior_select and isinstance(prior_select.get("rubric"), dict):
            rubric = prior_select["rubric"]
            inherited.append("rubric")

    entry = {
        "ts": now.isoformat(timespec="seconds"),
        "event": event,
        "repo": repo,
        "surface": surface,
        **vals,
        "ui": bool(a.ui),
        "reviewer": _opt_str(a, "reviewer"),
        "outcome": outcome,
        "findings": _opt_int(a, "findings"),
    }
    if handback:
        entry["handback"] = True
    if surface_rule:
        entry["surface_rule"] = surface_rule
    if _opt_bool(a, "provisional"):
        entry["provisional"] = True
    if _opt_int(a, "unflagged") is not None:  # orchestrator: findings exposing a gap in its brief or plan (references/escalation.md)
        entry["unflagged"] = _opt_int(a, "unflagged")
    if clean_ref:
        entry["ref"] = clean_ref
    if fclass:
        entry["failure_class"] = fclass
    if event == "complete" and not prior_select:
        entry["select_missing"] = True
        role = specified_role or "unknown"
    entry["role"] = role
    if rubric is not None:
        entry["rubric"] = rubric
    requested = _opt_str(a, "requested")
    effective = _opt_str(a, "effective")
    cat = None
    prior_tier = _map(prior_select).get("service_tier", "default") if event == "complete" else "default"
    service_tier = raw_tier or prior_tier
    if requested is not None or effective is not None or service_tier == "fast":
        cat_path = _opt_str(a, "catalog") or DEF_CATALOG
        cat = load_catalog_with_local(cat_path, ap) if os.path.exists(cat_path) else {"models": []}
    if requested is not None:
        canon_req = _canon_pme(requested, cat)
        if not canon_req:
            print(f"error: invalid --requested: {requested} (expected provider:model@effort or provider/model @ effort)")
            _action("rerun log with --requested provider:model@effort")
            return 1
        entry["requested"] = canon_req
    if effective is not None:
        canon_eff = _canon_pme(effective, cat, allow_unknown=role == "orchestrator")
        if not canon_eff:
            print(f"error: invalid --effective: {effective} (expected provider:model@effort or provider/model @ effort)")
            _action("rerun log with --effective provider:model@effort")
            return 1
        entry["effective"] = canon_eff
    elif event == "complete" and (role == "orchestrator" or outcome == "incomplete") and _map(prior_select).get("effective"):
        entry["effective"] = prior_select["effective"]
    run_id = _opt_str(a, "run_id")
    if outcome == "incomplete":
        if event != "complete" or role != "implementer" or fclass or not clean_ref or not RUN_ID.fullmatch(run_id or ""):
            _action("log incomplete implementer handbacks with --event complete --role implementer --ref ITEM --run-id ID")
            return 1
        if "effective" not in entry:
            _action("pass the observed implementer rung with --effective provider:model@effort")
            return 1
        entry["run_id"] = run_id
    elif run_id:
        _action("use log --run-id with --outcome incomplete")
        return 1
    if raw_tier is None and event == "complete" and "quota_multiplier" in _map(prior_select):
        multiplier = prior_select["quota_multiplier"]
    elif service_tier == "fast":
        actual_provider = entry.get("effective", "").partition(":")[0] or vals.get("provider")
        multiplier = _fast_multiplier(cat, assets, actual_provider, now)
    else:
        multiplier = 1
    entry.update(service_tier=service_tier, quota_multiplier=multiplier)
    warnings, notes = [], []
    if outcome in ("quota", "failed", "stall") and not fclass:
        if outcome == "quota":
            entry["failure_class"] = "quota"
            notes.append("note: inferred --failure-class quota from --outcome quota")
        else:
            warnings.append(f'warning: --outcome {outcome} logged without --failure-class; rerun orch.py failure "<error>" --ref {clean_ref or "<ref>"} for the flags')
    if entry.get("select_missing") and clean_ref:
        warnings.append(f"warning: complete for {clean_ref} ({role}) has no earlier select; run ledger-check")
    if event == "complete" and clean_ref and prior_complete and prior_complete.get("outcome") != "incomplete":
        warnings.append(f"warning: {clean_ref} ({role}) already has a complete for this attempt (outcome {prior_complete.get('outcome')}); "
                        "history keeps the latest — log one complete per attempt, after the review gate")
    if ("requested" in entry and "effective" in entry and entry["effective"] != entry["requested"]
            and (not entry["effective"].endswith("@unknown")
                 or entry["effective"].rpartition("@")[0] != entry["requested"].rpartition("@")[0])):
        entry["mismatch"] = True
        warnings.append(f"warning: effective {entry['effective']} differs from requested {entry['requested']}; check the thread settings")
    if inherited and _FULL:
        notes.append(f"note: inherited {', '.join(inherited)} from the select of {clean_ref} ({role})")

    # Generated phase refs identify one selection and closure, including replay after a handback.
    keys = ("event", "repo", "ref", "role")
    dedup_keys = (*keys, "outcome", "run_id") if outcome == "incomplete" else keys if managed_phase else ()
    if not _append_ledger(ledger_path, entry, dedup_keys):
        if outcome == "incomplete":
            _action("this handback is already logged; use a new --run-id for a different turn before rerunning escalate")
        else:
            print(f"ok: {event} already logged for {clean_ref} ({role})")
        return 0
    for line in (*warnings, *notes):
        print(line)
    print(f"logged {event} ({repo}) -> {ledger_path}")
    return 0


# Backstop for friction notes (references/improvement.md): the orchestrator writes a one-line summary at capture time.
_PROMPTISH = re.compile(r"(?i)\b(?:system |user |assistant )?prompt\s*[:=].*$|\b(?:system|user|assistant)\s*:\s.*$")
_SECRET_KV = re.compile(r"(?i)\b([\w.-]*(?:pass(?:word|wd)?|pwd|secret|token|api[_-]?key|credential|auth|cookie|session)[\w.-]*)\s*[:=]\s*(?:\"[^\"]*\"?|'[^']*'?|\S+)")  # a quoted value goes whole
_SECRETISH = re.compile(r"\b(?:gh[pousr]_|github_pat_|sk-|xox[abpr]-|AKIA)[A-Za-z0-9_-]{8,}|\b[A-Za-z0-9+/_=-]{40,}")
_PATHISH = re.compile(r"(?<![\w.-])(?:[A-Za-z]:[\\/]|\\\\|~[\\/]|\.\.?[\\/]|/)[^\s,;'\"()<>]*|[^\s,;'\"()<>]*\\[^\s,;'\"()<>]*")


def _clean_note(text):
    """A friction note as one short line: prompt text, secret values, and token-like strings redacted; paths of either
    separator cut to their last segment. Returns (note, changed)."""
    one = " ".join(text.split())
    out = _PROMPTISH.sub("<prompt redacted>", one)
    out = _SECRET_KV.sub(lambda m: m.group(1) + "=<redacted>", out)
    out = _SECRETISH.sub("<redacted>", out)
    out = _PATHISH.sub(lambda m: re.split(r"[\\/]", m.group(0).rstrip("/\\"))[-1] or "<path>", out)
    if len(out) > NOTE_MAX:
        out = out[: NOTE_MAX - 1] + "…"
    return out, out != one


def _repo_key(raw):
    """A repo's ledger identity: its full basename (paths stripped), compared and stored untruncated."""
    return re.split(r"[\\/]", os.path.normpath(raw.strip().rstrip("/\\")))[-1] or "unknown"  # either separator, on any OS


def _suspicious_repo(repo):
    return (not isinstance(repo, str) or repo in {"", "unknown"}
            or bool(re.search(r"[/\\]|^\.|^t3-[a-f0-9]{6,}$|^wt(?:-|$)|-[a-f0-9]{8,}$", repo, re.I)))


def _repo_aliases(assets):
    mapping = _map(_preference(assets, "ledger.repo_aliases"))
    return {_repo_key(old): _repo_key(new) for old, new in mapping.items()
            if _valid_repo_alias(old, new)}


def _valid_repo_alias(old, new):
    return isinstance(old, str) and bool(old.strip()) and isinstance(new, str) and _repo_key(new) not in (".", "..", "unknown")


def _repo_alias_map(value):
    return isinstance(value, dict) and all(_valid_repo_alias(old, new) for old, new in value.items())


def _log_repo(a, aliases, root=None):
    if explicit := _opt_str(a, "repo"):
        return _alias_repo(_repo_key(explicit), aliases)
    root = os.path.abspath(root) if root else _default_repo_dir()
    if named := _project_options(root).get("Repo-name"):
        return _alias_repo(named, aliases)
    rc, remote = _git(root, "config", "--get", "remote.origin.url")
    if rc == 0:
        from urllib.parse import unquote, urlsplit

        raw = remote.strip()
        try:
            path = urlsplit(raw).path if "://" in raw else re.sub(r"^[^/\\]+?:(?![/\\])", "", raw)
        except ValueError:
            path = ""
        name = _repo_key(unquote(path)).removesuffix(".git")
        if name in aliases or not _suspicious_repo(name):
            return aliases.get(name, name)
    rc, common = _git(root, "rev-parse", "--git-common-dir")
    path = os.path.realpath(os.path.join(root, common.strip())) if rc == 0 else root
    name = _repo_key(os.path.dirname(path) if rc == 0 and os.path.basename(path).startswith(".") else path).removesuffix(".git")
    if name in aliases or not _suspicious_repo(name):
        return aliases.get(name, name)
    return None


def _ledger_attempt(path, repo, ref, role, aliases, *, strict=False):
    current = {}
    for _, row in _ledger_entries(path, strict=strict):
        if (row.get("ref") != ref or _entry_role(row) != role or row.get("event") not in ("select", "complete")
                or _alias_repo(row.get("repo"), aliases) != repo):
            continue
        if row["event"] == "select":
            current.clear()
        current[row["event"]] = row
    return current


def _review_rows(path, repo, ref=None, *, event="review-round", aliases=None, strict=False,
                 validate=False, legacy=False, defer_range_diff_validation=False):
    rounds = {}
    for pos, row in _ledger_entries(path, strict=strict, validate=validate):
        row_ref = _ledger_ref_key(row.get("ref")) if legacy else row.get("ref")
        if row.get("event") == event and _alias_repo(row.get("repo"), aliases or {}) == repo and (ref is None or row_ref == ref):
            validate_row = not defer_range_diff_validation if _has_range_diff(row) else validate
            if validate_row and not _review_row_shape(row):
                raise ValueError("repair the malformed review round in the review ledger")
            key = (str(row_ref), str(row.get("run_id")) if row.get("run_id") else pos)
            rounds[key] = row  # an evidence update preserves the round's original position
    return list(rounds.values())


def _review_identity(a, assets_path):
    if not any((a.reviewer, a.implementer, a.report, a.head if a.base is None else None)):
        return {}
    head = (a.head or "").lower()
    selection = _parse_pme(a.reviewer, allow_slash=True)
    load_catalog = _range_diff_catalog if a.rebase_from is not None else load_catalog_with_local
    catalog = load_catalog(_opt_str(a, "catalog") or DEF_CATALOG, assets_path)
    reviewed = resolve_implementer(catalog, selection[1]) if selection else None
    implemented = resolve_implementer(catalog, a.implementer) if a.implementer else None
    if not COMMIT_SHA.fullmatch(head) or not reviewed or not implemented:
        raise ValueError("pass --head SHA --reviewer P:M@E --implementer MODEL to record review evidence")
    if a.report and not _review_report(a.report):
        raise ValueError("pass the reviewer's report link with --report URL")
    return {"head": head, "provider": selection[0], "model": reviewed["id"], "effort": selection[2],
            "implementer": implemented["id"], "family": reviewed["family"], "author_family": implemented["family"],
            "relation": _review_relation(implemented["family"], reviewed["family"]),
            **({"report": a.report} if a.report else {})}


def _review_commit(root, revision):
    if not isinstance(revision, str):
        return None
    value = revision if revision == "HEAD" else revision.lower()
    if value != "HEAD" and not COMMIT_SHA.fullmatch(value):
        return None
    rc, out = _git(root, "--no-replace-objects", "rev-parse", "--verify", "--end-of-options", value + "^{commit}")
    commit = out.strip()
    return commit if rc == 0 and COMMIT_SHA.fullmatch(commit) and value in ("HEAD", commit) else None


def _review_pointer(value):
    return isinstance(value, str) and bool(re.fullmatch(
        r"(?:[A-Za-z0-9][A-Za-z0-9._:-]*|https?://[^\s/@?#]+(?:/[^\s?#]*)?)", value))


def _review_report(value):
    return isinstance(value, str) and bool(re.fullmatch(r"[a-z][a-z0-9+.-]*://\S+", value))


def _has_range_diff(row):
    return any(key in row for key in ("scope", "old_base", "old_head"))


def _review_row_shape(row):
    def sha(value):
        return isinstance(value, str) and COMMIT_SHA.fullmatch(value)

    resolves = row.get("resolves", [])
    if not isinstance(resolves, list) or not all(isinstance(run, str) and RUN_ID.fullmatch(run) for run in resolves):
        return False
    if _has_range_diff(row) and not (
        row.get("scope") == "range-diff" and sha(row.get("old_base")) and sha(row.get("old_head"))
        and row.get("base") and row["old_base"] not in (row["base"], row["old_head"])
        and row["old_head"] != row.get("head") and row.get("delta_from") is None
    ):
        return False
    if row.get("base") is None:
        return row.get("delta_from") is None
    return (sha(row["base"]) and sha(row.get("head")) and isinstance(row.get("dirty"), bool)
            and (row.get("delta_from") is None or sha(row["delta_from"])))


def _landing_high_risk(a, root, policy):
    if a.risk == "high":
        return True
    rules = policy.get("High risk", [])
    globs = [rule["value"] for rule in rules if rule["kind"] == "glob"]
    sources = {rule["value"] for rule in rules if rule["kind"] == "source"}
    if not (globs or sources):
        return False
    base = _review_commit(root, _opt_str(a, "base"))
    head = _review_commit(root, _opt_str(a, "head") or "HEAD")
    if not base or not head:
        raise ValueError("pass the current --base and --head to classify changed paths")
    try:
        rc, changed = _git(root, "--no-replace-objects", "diff", "--raw", "--no-renames",
                           "--no-ext-diff", "--no-textconv", "--ignore-submodules=none", "-z", base, head, "--")
    except UnicodeDecodeError:
        raise ValueError("review the committed diff with a path that is not valid UTF-8") from None
    if rc:
        raise ValueError("restore access to the committed diff and rerun land-check")
    patterns = [_glob_re(glob) for glob in globs]
    parts = changed.split("\0")[:-1]
    if len(parts) % 2:
        raise ValueError("restore access to the committed diff and rerun land-check")
    for metadata, path in zip(parts[::2], parts[1::2]):
        if path in sources or any(pattern.fullmatch(path) for pattern in patterns):
            return True
        if "160000" in metadata.removeprefix(":").split()[:2] and _gitlink_is_high_risk(path, globs, sources):
            return True
    return False


def _gitlink_is_high_risk(path, globs, sources):
    # A gitlink records a whole subtree. Match when the glob can reach the subtree or any ancestor of a match.
    if any(source.startswith(path + "/") for source in sources):
        return True
    for glob in globs:
        if _glob_re(glob).fullmatch(path + "/"):
            return True
        parts = glob.split("/")
        if any(_glob_re("/".join(parts[:index]), subtree=False).fullmatch(path)
               for index in range(1, len(parts))):
            return True
        prefix, cross_dirs, _ = glob.partition("**")
        if cross_dirs and _glob_re(prefix + "**").fullmatch(path + "/"):
            return True
    return False


def _implementation_receipt(path, repo, ref, aliases, base, head, *, legacy=False):
    rows = [row for _, row in _ledger_entries(path, strict=True)
            if row.get("event") == "implementation" and _alias_repo(row.get("repo"), aliases) == repo
            and (_ledger_ref_key(row.get("ref")) if legacy else row.get("ref")) == ref
            and row.get("base") == base and row.get("head") == head]
    if legacy:
        rows = [{**row, "ref": ref} for row in rows]
    if rows and any(row != rows[0] for row in rows):
        raise ValueError("reconcile conflicting scope author receipts for the current range")
    return rows[0] if rows else {}


def _receipt_family(catalog, row):
    name = row.get("model")
    model = resolve_implementer(catalog, name) if isinstance(name, str) else None
    if (model and model["family"] == row.get("family") and isinstance(row.get("provider"), str)
            and POOL_ID.fullmatch(row["provider"]) and isinstance(row.get("effort"), str)
            and _parse_pme(f"{row['provider']}:{name}@{row['effort']}")):
        return model["family"]
    return None


def _qualifying_review(rows, ready, catalog, author, author_family, *, same_family_range=None):
    # Findings can establish coverage. _landing_review checks their resolution before a delta is ready.
    reviewed, selected = set(), None
    ready_ids = {id(row) for row in ready}
    for row in rows:
        delta, pointers = row.get("delta_from"), row.get("evidence")
        examined = row.get("base"), row.get("head")
        family = _receipt_family(catalog, row)
        same_family = family == author_family
        if (not family or (same_family and (same_family_range is None or row.get("role") != "reviewer"))
                or row.get("relation") not in (None, _review_relation(author_family, family))
                or row.get("author_family") != author_family
                or row.get("implementer") != author["model"] or row.get("dirty") is not False
                or not isinstance(row.get("run_id"), str) or not RUN_ID.fullmatch(row["run_id"])
                or not isinstance(pointers, list) or not all(_review_pointer(p) for p in pointers)
                or (row.get("report") is not None and not _review_report(row["report"]))
                or not (pointers or row.get("report")) or not _review_row_shape(row) or not row.get("base")
                or (delta is not None and (delta == row["head"] or (row["base"], delta) not in reviewed))):
            continue
        if row.get("result") in REVIEW_RESULTS:
            reviewed.add(examined)
        if id(row) in ready_ids and (not same_family or (row["base"], row["head"]) == same_family_range):
            selected = row
    return selected


def _landing_receipt(a, repo, ref, path, aliases, catalog, assets, options, rows, ready, head, required, signal,
                     available, *, approvals, legacy_item, legacy, emit=print):
    base = _opt_str(a, "base")
    base = base.lower() if base else base
    author = _implementation_receipt(path, repo, ref, aliases, base, head, legacy=legacy)
    author_family = _receipt_family(catalog, author)
    if not author_family or author.get("role") not in ("implementer", "orchestrator"):
        if required:
            raise ValueError(f"record scope --base {base} --ref {ref} --author P:M@E --author-role ROLE at {head}")
        return
    exposed = _exposed_review_models(catalog, assets, available)
    families = _review_families(exposed)
    only_author_family = families == {author_family}
    allow_same_family = only_author_family and not (required and options["scoped_cross_family_requirement"] is True)
    qualifying = _qualifying_review(rows, ready, catalog, author, author_family,
                                   same_family_range=(base, head) if allow_same_family else None)
    if qualifying:
        relation = _review_relation(author_family, qualifying["family"])
        label = f"{relation} {author_family} -> {qualifying['family']}" if available is None else relation
        emit(f"review receipt: {label}; "
              f"run {_shown(qualifying['run_id'], 100)}; author role {author['role']}; head {head}")
        return {"author": author, "review": qualifying}
    if not required and signal == "none":
        if available is None:
            fallback = next((row for row in reversed(ready) if _receipt_family(catalog, row) == author_family
                             and row.get("implementer") == author["model"]), None)
            if fallback:
                emit(f"review receipt: same-family fallback ({author_family}); run {_shown(str(fallback.get('run_id')), 100)}; head {head}")
                return {"author": author, "review": fallback}
        return None
    allow_exception = signal == "none" and options["allow_authorized_exception"]
    if allow_exception and isinstance(approvals, list):
        approval_refs = {ref, legacy_item["ref"]} if legacy_item else {ref}
        for row in approvals:
            if (_authorized_review_exception(row) and
                    _alias_repo(row["repo"], aliases) == repo and
                    row["ref"] in approval_refs and (row["base"], row["head"]) == (base, head)):
                emit(f"review receipt: authorized exception {row['approval']}; head {head}")
                return {"author": author, "exception": row}
    if available is not None:
        exception = " or ask the owner to record an authorized exception for this range" if allow_exception else ""
        if allow_same_family:
            raise ValueError(f"request a fresh-context review of {base}..{head} in this harness{exception}")
        if only_author_family or not families:
            raise ValueError(f"defer this land until discovery exposes another family{exception}")
        raise ValueError(f"select --role reviewer with the current offers and record a cross-family review at {head}{exception}")
    raise ValueError(f"select --role reviewer --risk high --implementer {author['model']} --ref {ref} "
                     f"with the current offers; record a review from outside {author_family} at {head}, or rerun on quota recovery")


def _authorized_review_exception(row):
    return (isinstance(row, dict) and set(row) == {"repo", "ref", "base", "head", "approval"}
            and all(isinstance(value, str) for value in row.values())
            and _typed_process_field("Repo-name", row["repo"]) and _valid_policy_ref(row["ref"])
            and COMMIT_SHA.fullmatch(row["base"]) and COMMIT_SHA.fullmatch(row["head"])
            and _review_report(row["approval"]))


def _review_range(a, repo_dir):
    if a.rebase_from is not None and a.delta_from is not None:
        raise ValueError("choose --rebase-from for a changed base or --delta-from for the same base")
    if a.base is None:
        if a.rebase_from is not None or a.delta_from or a.evidence or a.dirty:
            raise ValueError("pass --base SHA and --head SHA for range evidence")
        return {}
    if not all(COMMIT_SHA.fullmatch((value or "").lower()) for value in (a.base, a.head)):
        raise ValueError("pass the full examined --base SHA and --head SHA")
    base, head = (_review_commit(repo_dir, revision) for revision in (a.base, a.head))
    if not base or not head:
        raise ValueError("pass --repo-dir with a checkout containing both reviewed commits")
    delta = _review_commit(repo_dir, a.delta_from) if a.delta_from else None
    if a.delta_from and (not delta or delta == head or not COMMIT_SHA.fullmatch(a.delta_from.lower())):
        raise ValueError("pass a distinct reviewed commit SHA with --delta-from")
    pointers = list(dict.fromkeys(a.evidence))
    if not pointers and not a.report:
        raise ValueError("pass --evidence with a result label or URL, or link the review report")
    if any(not _review_pointer(p) for p in pointers):
        raise ValueError("pass --evidence with a result label or HTTP(S) URL without credentials, query or fragment")
    dirty = a.dirty
    if not dirty and _review_commit(repo_dir, "HEAD") == head:
        rc, status = _git(repo_dir, "status", "--porcelain=v1", "--untracked-files=no")
        if rc != 0:
            raise ValueError("use a readable review checkout so its dirty-tree status can be recorded")
        dirty = bool(status.strip())
    return {"base": base, "head": head, "dirty": dirty,
            "evidence": pointers, **({"delta_from": delta} if delta else {})}


def _review_patch_id(root, base, head):
    if not _review_commit(root, base) or not _review_commit(root, head):
        return None
    try:
        diff = subprocess.run(
            ["git", "--no-replace-objects", "diff", "--no-ext-diff", "--no-textconv", "--no-color", "--no-renames",
             "--binary", "--full-index", "--src-prefix=a/", "--dst-prefix=b/", "--unified=3",
             "--submodule=short", "--ignore-submodules=none", base, head, "--"],
            cwd=root, capture_output=True, check=True,
        ).stdout
        # Stable patch IDs normally ignore whitespace. Verbatim mode retains it.
        out = subprocess.run(["git", "patch-id", "--verbatim"], input=diff, cwd=root,
                             capture_output=True, check=True).stdout.split()
    except (OSError, subprocess.CalledProcessError):
        return None
    if len(out) != 2:
        return None
    # Git omits some patch detail even in verbatim mode, such as EOF markers.
    # Compare it too, ignoring blob IDs and hunk positions that can change on rebase.
    normalized = re.sub(rb"(?m)^index [0-9a-f]+\.\.[0-9a-f]+(?: [0-7]+)?\n", b"", diff)
    normalized = re.sub(rb"(?m)^@@ -[0-9]+(,[0-9]+)? \+[0-9]+(,[0-9]+)? @@", rb"@@ -0\1 +0\2 @@", normalized)
    return out[0], hashlib.sha256(normalized).digest()


def _unresolved_reviews(reviews):
    resolved = {run for _, row in reviews if not _has_range_diff(row) for run in row.get("resolves", ())}
    return [(n, row) for n, row in reviews if row.get("run_id") not in resolved]


class _RangeDiffScopeNeeded(ValueError):
    pass


def _range_diff_author(author_for, catalog, base, head, description):
    author = author_for(base, head)
    family = _receipt_family(catalog, author)
    if not family or author.get("role") not in ("implementer", "orchestrator"):
        raise _RangeDiffScopeNeeded(
            f"record scope --base {base} --author P:M@E --author-role ROLE --ref ITEM "
            f"at {head} for the {description} range"
        )
    return author, family


def _range_diff_catalog(path, assets_path):
    try:
        return load_catalog_with_local(path, assets_path)
    except (OSError, UnicodeError) as exc:
        raise ValueError("pass a readable --catalog for range-diff evidence") from exc


def _range_diff_pair(repo_dir, old, current):
    for base, head in (old, current):
        rc, _ = _git(repo_dir, "--no-replace-objects", "merge-base", "--is-ancestor", base, head)
        if rc:
            raise ValueError("use ranges whose bases are ancestors of their heads for range-diff review")
    rc, _ = _git(repo_dir, "--no-replace-objects", "merge-base", old[0], current[0])
    if rc:
        raise ValueError("use ranges with shared base history for range-diff review")
    try:
        rc, summary = _git(repo_dir, "--no-replace-objects", "range-diff", "--no-color", "--no-notes",
                           "--no-ext-diff", "--no-textconv", "--no-patch", "--abbrev=12",
                           "..".join(old), "..".join(current))
    except UnicodeError as exc:
        raise ValueError("range-diff summary is unreadable") from exc
    if rc:
        raise ValueError("restore access to both Git ranges for range-diff review")
    if not re.search(r"(?m)^ *[0-9]+: +[0-9a-f]+ [=!] +[0-9]+: +[0-9a-f]+(?: |$)", summary):
        raise ValueError("git range-diff pairs no commits between the two ranges")


def _range_diff_prerequisites(old, current, earlier, repo_dir, catalog, author_for, options):
    if old[0] in (old[1], current[0]) or current[0] == current[1] or old[1] == current[1]:
        raise ValueError("use two distinct, nonempty committed ranges for range-diff review")
    if not all(_review_commit(repo_dir, sha) for sha in (*old, *current)):
        raise ValueError("pass --repo-dir with all four range-diff commits")
    old_reviews = [(n, prior) for n, prior in earlier
                   if (prior.get("base"), prior.get("head")) == old and prior.get("dirty") is False]
    if not old_reviews:
        raise ValueError(f"record a clean cross-family review of {old[0]}..{old[1]} before using --rebase-from")
    old_author, old_family = _range_diff_author(author_for, catalog, *old, "previously reviewed")
    old_patch = _review_patch_id(repo_dir, *old)
    for n, prior in earlier:
        examined = prior.get("base"), prior.get("head")
        if not examined[0] or prior.get("dirty") is not False or examined == old:
            continue
        # Findings and their resolutions on equivalent patches also affect the old range.
        if prior.get("result") == "clean" and not prior.get("resolves"):
            continue
        if old_patch and _review_patch_id(repo_dir, *examined) == old_patch:
            old_reviews.append((n, prior))
    if any(not _review_row_shape(prior) or not isinstance(prior.get("run_id"), str)
           for _, prior in old_reviews):
        raise ValueError("repair the malformed review evidence on the previously reviewed range")
    try:
        unresolved = _landing_delta_reviews(earlier, old_reviews, options, {})
    except ValueError as exc:
        raise ValueError(f"resolve all findings on {old[0]}..{old[1]} before using --rebase-from; {exc}") from exc
    if any(prior.get("result") != "clean" for _, prior in unresolved):
        raise ValueError(f"resolve all findings on {old[0]}..{old[1]} before using --rebase-from")
    clean = [prior for _, prior in unresolved if (prior["base"], prior["head"]) == old]
    if not _qualifying_review([prior for _, prior in earlier], clean, catalog, old_author, old_family):
        raise ValueError(f"record a clean cross-family review of {old[0]}..{old[1]} before using --rebase-from")
    author = _range_diff_author(author_for, catalog, *current, "rebased")
    _range_diff_pair(repo_dir, old, current)
    return author


def _check_range_diff(row, earlier, repo_dir, catalog, author_for, options):
    if row.get("resolves"):
        raise ValueError("use --resolves with a full review or same-base delta that verifies the fixes")
    if not _review_row_shape(row) or row.get("dirty") is not False:
        raise ValueError("record range-diff evidence on distinct committed ranges from a clean tree")
    if row.get("result") not in REVIEW_RESULTS or row.get("role") != "reviewer":
        raise ValueError("record the range-diff with the independent reviewer's result")
    old = row["old_base"], row["old_head"]
    current = row["base"], row["head"]
    models = catalog()
    author, family = _range_diff_prerequisites(old, current, earlier, repo_dir, models, author_for, options)
    if row.get("implementer") != author["model"] or row.get("author_family") != family:
        raise ValueError(f"pass --implementer {author['model']} from the rebased range's scope receipt")
    if not _qualifying_review([row], [row], models, author, family):
        raise ValueError("pass --reviewer P:M@E from outside the rebase author's family and valid range-diff evidence")


def _checked_range_diffs(rows, repo_dir, catalog, author_for, options):
    verified, errors = [], {}
    rejected_ranges, verified_ranges = set(), set()
    for n, row in enumerate(rows, 1):
        examined = row.get("base"), row.get("head")
        try:
            if _has_range_diff(row):
                _check_range_diff(row, verified, repo_dir, catalog, author_for, options)
            elif (delta := row.get("delta_from")):
                predecessor = examined[0], delta
                if predecessor in rejected_ranges and predecessor not in verified_ranges:
                    raise ValueError("repair the range-diff evidence used by this delta")
        except ValueError as exc:
            errors[n] = str(exc)
            if row.get("dirty") is False and all(isinstance(sha, str) for sha in examined):
                rejected_ranges.add(examined)
            continue
        verified.append((n, row))
        if row.get("dirty") is False:
            verified_ranges.add(examined)
    return verified, errors


def _rebase_review_command(a, repo_dir, repo, ref, old, base, head, author):
    args = ["--repo-dir", repo_dir, "--repo", repo, "--ref", ref,
            "--base", base, "--head", head, "--rebase-from", "..".join(old)]
    dynamic = ' --run-id "$REVIEW_RUN_ID" --reviewer "$REVIEWER" --result "$REVIEW_RESULT" --evidence "$REVIEW_EVIDENCE"'
    args.extend(("--implementer", author["model"]))
    return _orch_command(a, "review-round", *args, preserve=("assets", "catalog", "ledger")) + dynamic


def _invalid_range_diff_findings(n, row, errors):
    if n in errors and row.get("result") != "clean":
        run = _shown(row.get("run_id") or "unrecorded", 100)
        raise ValueError(f"repair the malformed review round {run} with findings; {errors[n]}")


def _inherited_range_diff_findings(bound, matching, rebase_errors, matches_range, options):
    if not any(_has_range_diff(row) for _, row in bound):
        return []
    pending = list(matching)
    seen = set()
    findings = {}
    while pending:
        n, row = pending.pop()
        if n in seen:
            continue
        seen.add(n)
        if row.get("scope") == "range-diff":
            source = row["old_base"], row["old_head"]
            source_reviews = []
            for m, prior in bound:
                if matches_range((prior["base"], prior.get("head")), source):
                    _invalid_range_diff_findings(m, prior, rebase_errors)
                    if m not in rebase_errors and prior.get("dirty") is False:
                        source_reviews.append((m, prior))
            unresolved = _landing_delta_reviews(bound, source_reviews, options, rebase_errors)
            findings.update((m, prior) for m, prior in unresolved if prior.get("result") != "clean")
            pending.extend((m, prior) for m, prior in source_reviews if m < n)
        elif delta := row.get("delta_from"):
            # Same-base deltas can also rely on coverage inherited through a rebase.
            pending.extend((m, prior) for m, prior in bound
                           if m < n and m not in rebase_errors and prior.get("dirty") is False
                           and (prior["base"], prior.get("head")) == (row["base"], delta))
    return [findings[n] for n in sorted(findings)]


def _review_delta_history(earlier_rows, base, predecessor):
    """Walk recorded edges backwards in order so a late row cannot supply earlier coverage."""
    heads = {predecessor}
    history = []
    for row in reversed(earlier_rows):
        if row.get("base") == base and row.get("head") in heads and row.get("dirty") is False:
            history.append(row)
            if delta := row.get("delta_from"):
                heads.add(delta)
    return heads, history


def _landing_delta_reviews(rows, matching, options, rebase_errors):
    eligible, pending = [], None
    for n, row in matching:
        delta = row.get("delta_from")
        if not delta or _review_outcome(row, n, options) not in ("clean", "nonblocking"):
            eligible.append((n, row))
            continue
        base = row["base"]
        earlier = [prior for i, prior in rows if i < n and i not in rebase_errors]
        heads, history = _review_delta_history(earlier, base, delta)
        for i, prior in rows:
            if prior.get("base") == base and prior.get("head") in heads:
                _invalid_range_diff_findings(i, prior, rebase_errors)
        resolved = {run for prior in history if prior.get("result") == "clean" for run in prior.get("resolves", ())}
        # Include findings from concurrent reviews recorded after this delta.
        required = {prior["run_id"] for i, prior in rows
                    if prior.get("base") == base and prior.get("head") in heads
                    and prior.get("dirty") is False and prior.get("run_id")
                    and _review_outcome(prior, i, options) not in ("clean", "nonblocking")
                    and prior["run_id"] not in resolved}
        if required.difference(row.get("resolves", ())):
            pending = delta, required
        else:
            eligible.append((n, row))
    if not eligible and pending:
        delta, runs = pending
        flags = " ".join(f"--resolves {shlex.quote(run)}" for run in sorted(runs))
        raise ValueError(f"re-review from --delta-from {delta} and record a clean round with {flags}")
    return _unresolved_reviews(eligible)


def _landing_review(a, repo_dir, rows, options, *, allow_empty=False, local_tip=None, local_remote=None,
                    rebase_errors, repo, ref, rebase_author):
    bound = [(i, row) for i, row in enumerate(rows, 1) if row.get("base")]
    base_arg = _opt_str(a, "base")
    head_arg = _opt_str(a, "head")
    if base_arg is None and not bound:
        if len(rows) in rebase_errors:
            raise ValueError(rebase_errors[len(rows)])
        return [(len(rows), rows[-1])] if rows else [], (head_arg or "").lower(), []
    base = _review_commit(repo_dir, base_arg) if base_arg != "HEAD" else None
    head = _review_commit(repo_dir, head_arg or "HEAD")
    if not base or not head:
        hint = _local_default_branch_hint(repo_dir) if base_arg is None and head else None
        raise ValueError(hint or "pass the current merge-base SHA with --base and a checkout containing the head")
    if allow_empty and not rows:
        return [], head, []
    patch_ids = {}

    def patch_id(examined):
        if examined not in patch_ids:
            patch_ids[examined] = _review_patch_id(repo_dir, *examined)
        return patch_ids[examined]

    def matches_range(examined, target):
        return (examined == target or
                (all(isinstance(sha, str) for sha in examined) and
                 (target_patch := patch_id(target)) and patch_id(examined) == target_patch))

    matching, exact, equivalent_ranges = [], [], set()
    last_range = invalid_match = None
    for n, row in bound:
        examined = row["base"], row.get("head")
        if n in rebase_errors:
            if matches_range(examined, (base, head)):
                _invalid_range_diff_findings(n, row, rebase_errors)
                invalid_match = rebase_errors[n]
            continue
        if examined == (base, head):
            exact.append(row)
        if row.get("dirty") is not False:
            continue
        last_range = examined
        if examined != (base, head):
            if not matches_range(examined, (base, head)):
                continue
            equivalent_ranges.add(examined)
        matching.append((n, row))
    if local_tip and not exact:
        newer_base = last_range[0] if last_range else None
        if newer_base and newer_base != local_tip and _review_commit(repo_dir, newer_base):
            rc, _ = _git(repo_dir, "--no-replace-objects", "merge-base", "--is-ancestor", local_tip, newer_base)
            if rc == 0:
                raise ValueError(f"run git fetch {shlex.quote(local_remote)}; the recorded review base is newer than the fetched tip")
    if exact and exact[-1].get("dirty") is not False:
        raise ValueError(f"review the committed range {base}..{head}; current evidence is from a dirty tree")
    if matching:
        if any(not row.get("base") and (n not in rebase_errors or row.get("result") != "clean")
               for n, row in enumerate(rows[matching[-1][0]:], matching[-1][0] + 1)):
            raise ValueError("record range evidence for the latest unbound review before landing")
        for line in _capped([f"review evidence: equivalent patch {old_base}..{old_head}"
                             for old_base, old_head in sorted(equivalent_ranges)]):
            print(line)
        inherited = _inherited_range_diff_findings(bound, matching, rebase_errors, matches_range, options)
        return _landing_delta_reviews(bound, matching, options, rebase_errors), head, inherited
    if invalid_match:
        raise ValueError(f"re-review the full range {base}..{head}; {invalid_match}")
    if not bound:
        raise ValueError(f"record a full review of {base}..{head}; if already recorded, pass --repo-name or set Repo-name")
    prior = next((row for n, row in reversed(bound) if n not in rebase_errors
                  and row["base"] == base and row.get("dirty") is False and _review_commit(repo_dir, row.get("head"))), None)
    if prior:
        print(f"review evidence: stale {base}..{prior['head']}")
        raise ValueError(f"re-review the delta {prior['head']}..{head}; record with --delta-from {prior['head']}")
    if last_range and last_range[0] != base:
        print(f"review evidence: stale {last_range[0]}..{last_range[1]}")
        earlier = [(n, row) for n, row in enumerate(rows, 1) if n not in rebase_errors]
        try:
            author = rebase_author(last_range, (base, head), earlier)
        except _RangeDiffScopeNeeded as exc:
            raise ValueError(f"re-review the full range {base}..{head}, or {exc} to enable a range-diff review") from exc
        except ValueError as exc:
            raise ValueError(f"re-review the full range {base}..{head}; {exc}") from exc
        command = _rebase_review_command(a, repo_dir, repo, ref, last_range, base, head, author)
        raise ValueError(f"re-review the changed patch with git range-diff {last_range[0]}..{last_range[1]} "
                         f"{base}..{head}; record with {command}")
    print("review evidence: stale for the current range")
    raise ValueError(f"re-review the full range {base}..{head}")


def _review_finding_counts(values):
    counts = {}
    message = "pass --finding-class CLASS or CLASS=COUNT (" + ", ".join(REVIEW_FINDING_CLASSES) + ")"
    for value in values:
        kind, sep, count = value.partition("=")
        try:
            n = int(count) if sep else 1
        except ValueError:
            raise ValueError(message) from None
        if kind not in REVIEW_FINDING_CLASSES or n < 1:
            raise ValueError(message)
        counts[kind] = counts.get(kind, 0) + n
    return counts


def _review_report_result(path):
    headers = {}
    try:
        with open(os.path.expanduser(path), encoding="utf-8") as stream:
            for line in stream:
                key, _, value = line.partition(":")
                if key not in ("VERDICT", "FINDINGS"):
                    continue
                if key in headers:
                    raise ValueError(f"use one {key}: line in --from-report")
                headers[key] = value.strip()
    except (OSError, UnicodeError):
        raise ValueError("pass a readable UTF-8 review file with --from-report") from None
    result = headers.get("VERDICT")
    if result not in REVIEW_RESULTS:
        raise ValueError("use VERDICT: " + "|".join(REVIEW_RESULTS) + " in --from-report")
    counts = _review_finding_counts(headers.get("FINDINGS", "").split())
    if result == "clean" and counts:
        raise ValueError("omit FINDINGS: for VERDICT: clean")
    if result == "findings" and not counts:
        raise ValueError("include FINDINGS: CLASS=COUNT ... for VERDICT: findings")
    return result, counts


def _rebase_review_range(value, row, earlier):
    old_base, sep, old_head = value.lower().partition("..")
    if not sep:
        old_head = old_base
    if not COMMIT_SHA.fullmatch(old_head) or old_head == row["head"]:
        raise ValueError("pass a distinct full old head SHA or OLD_BASE..OLD_HEAD with --rebase-from")
    bases = {prior["base"] for prior in earlier if prior.get("head") == old_head
             and prior.get("base") not in (None, row["base"])}
    if not sep:
        if len(bases) != 1:
            raise ValueError("pass the earlier reviewed OLD_BASE..OLD_HEAD with --rebase-from, or use --delta-from on the same base")
        old_base = next(iter(bases))
    return {"scope": "range-diff", "old_base": old_base, "old_head": old_head}


def _record_review(path, record, now, self_limit, aliases, repo_dir, *, rebase_from, catalog, options):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with _file_lock(os.path.realpath(path) + ".reviews.lock"):
        event, run_id = record["event"], record["run_id"]
        rows = _review_rows(path, record["repo"], record["ref"], event=event, aliases=aliases, strict=True)
        n = next((i for i, row in enumerate(rows, 1) if row.get("run_id") == run_id), len(rows) + 1)
        if event == "self-review" and (n <= len(rows) or len(rows) >= self_limit):
            return len(rows), record
        previous = rows[n - 1] if n <= len(rows) else {}
        if rebase_from is not None:
            if previous and previous.get("scope") != "range-diff":
                raise ValueError("pass a new reviewer turn ID for the range-diff")
            record.update(_rebase_review_range(rebase_from, record, rows[:n - 1]))
        if any(previous.get(k) not in (None, val) for k, val in record.items() if k != "repo"):
            raise ValueError("use the original result and evidence or pass a new reviewer turn ID")
        effective = {**previous, **record}
        if event == "review-round":
            delta = effective.get("delta_from")
            if delta and not any(
                row.get("base") == effective["base"] and row.get("head") == delta and row.get("dirty") is False
                for row in rows[:n - 1]
            ):
                raise ValueError(f"record the review of {delta} first with clean-tree evidence on this base, "
                                 "or record a full review without --delta-from")
            result = effective.get("result") or DEFAULT_REVIEW_RESULT
            if result == "clean" and "finding_classes" in record:
                raise ValueError("pass --finding-class for a review with findings")
            effective["result"] = result
            if _has_range_diff(effective):
                def author_for(base, head):
                    return _implementation_receipt(path, record["repo"], record["ref"], aliases, base, head)

                verified, _ = _checked_range_diffs(rows[:n - 1], repo_dir, catalog, author_for, options)
                _check_range_diff(effective, verified, repo_dir, catalog, author_for, options)
            if resolves := effective.get("resolves"):
                ancestors, _ = _review_delta_history(rows[:n - 1], effective.get("base"), delta) if delta else (set(), [])
                examined = effective.get("base"), effective.get("head")
                if result != "clean" or not examined[0] or effective.get("dirty"):
                    raise ValueError("record --resolves with a clean result on a committed range")
                candidates = {row.get("run_id"): row for row in rows[:n - 1]
                              if row.get("base") and row.get("dirty") is False and row.get("result") != "clean"}
                current_patch = None
                for run in resolves:
                    prior = candidates.get(run, {})
                    previous_range = prior.get("base"), prior.get("head")
                    if previous_range == examined or (previous_range[0] == examined[0] and previous_range[1] in ancestors):
                        continue
                    if prior:
                        current_patch = current_patch or _review_patch_id(repo_dir, *examined)
                        if current_patch and _review_patch_id(repo_dir, *previous_range) == current_patch:
                            continue
                    raise ValueError("pass an earlier findings run ID on the same or an equivalent range "
                                     "or in the --delta-from chain on this base")
            if result != "clean":
                # A null map lets a later call classify this round with the same ID.
                effective.setdefault("finding_classes", None)
        if effective != previous:
            effective["ts"] = previous.get("ts") or now.isoformat(timespec="seconds")
            _append_ledger(path, effective)
        return n, effective


def review_round_cmd(a):
    _begin(a)
    review_fields = (a.result, a.head, a.reviewer, a.implementer, a.report, a.finding_class, a.base,
                     a.delta_from, a.rebase_from is not None, a.evidence, a.dirty, a.resolves, a.from_report)
    if a.text_only:
        if a.run_id or a.self_review or any(review_fields):
            _action("use --text-only by itself or record a review run with its result and evidence")
            return 1
        _action("diff-check the text and record the result in the PR")
        return 0
    if a.self_review and a.from_report:
        _action("use --from-report for an independent review round; record --self with a pass ID")
        return 1
    if a.self_review and any(review_fields):
        _action("record --self with a pass ID or record the independent review with its result and evidence")
        return 1
    if not a.run_id or not RUN_ID.fullmatch(a.run_id):
        source = "the self-review pass" if a.self_review else "the independent reviewer run"
        _action(f"pass --run-id from {source}")
        return 1
    ap = _opt_str(a, "assets") or def_assets()
    assets = _assets_at(ap)
    aliases = _repo_aliases(assets)
    if a.repo is not None and not _typed_process_field("Repo-name", a.repo.strip()):
        _action("pass a canonical name with --repo and a checkout with --repo-dir")
        return 1
    repo_dir = os.path.expanduser(a.repo_dir) if a.repo_dir is not None else _default_repo_dir()
    if a.repo_dir is not None and not os.path.isdir(repo_dir):
        _action("pass a readable repository directory with --repo-dir")
        return 1
    if a.repo_dir is not None:
        repo_dir = _default_repo_dir(repo_dir)
    repo = _log_repo(a, aliases, repo_dir)
    if not repo:
        _action("pass --repo with the canonical repository name")
        return 1
    path = _opt_str(a, "ledger") or def_ledger(ap)
    use_local_policy = a.repo_dir is not None or a.repo is None or repo == _log_repo(None, aliases, repo_dir)
    policy = _project_options(repo_dir) if use_local_policy else {}
    options = _review_options(assets, policy)
    self_limit = options["max_self_passes"]
    now = get_now(_opt_str(a, "now"))
    gate = _Gate(a, "review-round", a.ref, assets=assets, repo=repo, now=now)
    try:
        ref = _review_checkout_ref(repo_dir, a.ref)
        row = {"repo": repo, "ref": ref, "run_id": a.run_id}
        if a.self_review:
            row.update(event="self-review", role="implementer")
        else:
            if a.from_report and (a.result is not None or a.finding_class):
                raise ValueError("use --from-report or --result and --finding-class")
            result, counts = (_review_report_result(a.from_report) if a.from_report
                              else (a.result, _review_finding_counts(a.finding_class)))
            row.update(event="review-round", role="reviewer", **_review_identity(a, ap))
            row.update(_review_range(a, repo_dir))
            if result is not None:
                row["result"] = result
            if counts:
                row["finding_classes"] = counts
            if a.resolves:
                row["resolves"] = list(dict.fromkeys(a.resolves))
        n, recorded = _record_review(
            path, row, now, self_limit, aliases, repo_dir,
            rebase_from=a.rebase_from, options=options,
            catalog=lambda: _range_diff_catalog(_opt_str(a, "catalog") or DEF_CATALOG, ap),
        )
    except (OSError, UnicodeError):
        _action("restore ledger access before recording the review round")
        return 1
    except ValueError as exc:
        _action(str(exc))
        return 1
    if a.self_review:
        print(f"self-review: {n}/{self_limit} for {ref}")
        description = "cross-family review" if _review_discovery(a) is None else "independent review"
        _action(f"stop self-review; request the {description}" if n >= self_limit
                else f"continue self-review if needed or request the {description}")
        return 0
    print(f"round: {n}/{options['max_rounds']} for {ref}")
    if recorded.get("family") and recorded.get("base"):
        if _review_discovery(a) is None:
            print(f"review families: {recorded['author_family']} -> {recorded['family']}; run {a.run_id}")
        else:
            relation = _review_relation(recorded["author_family"], recorded["family"])
            print(f"review relation: {relation}; run {a.run_id}")
    if recorded.get("base"):
        delta = recorded.get("delta_from")
        scope = "delta" if delta else "full"
        dirty = ", dirty tree" if recorded.get("dirty") else ""
        if recorded.get("scope") == "range-diff":
            print(f"evidence: {recorded['old_base']}..{recorded['old_head']} -> "
                  f"{recorded['base']}..{recorded['head']} (range-diff)")
        else:
            print(f"evidence: {delta or recorded['base']}..{recorded['head']} ({scope}{dirty})")
    outcome = _review_outcome(recorded, n, options)
    gate.inputs = {"review": row, "options": options, "round": n}
    if recorded.get("dirty") and outcome in ("clean", "nonblocking"):
        gate.hold("dirty-range", "review the committed range from a clean tree before landing")
        return 0
    if outcome == "nonblocking":
        gate.passed(manual="override" if recorded["finding_classes"].get("accepted-risk")
                    and "accepted-risk" in options["after_cap_nonblocking"] else None)
        counts = recorded["finding_classes"]
        accepted = counts.get("accepted-risk", 0) if "accepted-risk" in options["after_cap_nonblocking"] else 0
        issues = sum(counts.values()) - accepted
        next_step = "run land-check" if options["cross_family_high_risk"] else "land"
        _action(f"file {issues} follow-up issue(s) and add {accepted} line(s) to Accepted risk in the PR body, then {next_step}")
        return 0
    actions = {
        "clean": "review complete",
        "classify": "classify remaining findings and rerun review-round with --finding-class and the same --run-id",
        "redesign": "stop-and-redesign; report the finding and round evidence to the orchestrator",
        "continue": "fix the findings and re-review the delta",
    }
    if outcome == "clean":
        gate.passed()
    else:
        gate.hold(outcome)
    _action(actions[outcome])
    return 0


def _read_review_attestation(a):
    path = _opt_str(a, "attestation")
    if path:
        try:
            return _map(_read_json(os.path.expanduser(path)))
        except (ValueError, OSError):
            pass
    return {}


def _valid_attestation(a, evidence, signal, policy, assets, catalog, ap, repo, review, head, *,
                       item: Optional[ForgeItem] = None, same_family=None):
    if not evidence or not COMMIT_SHA.fullmatch(head):
        return None
    aliases = _repo_aliases(assets)
    ledger_path = _opt_str(a, "ledger") or def_ledger(ap)
    ref = item.ref if item is not None else review["ref"]
    if (item is not None or "target" in evidence) and evidence.get("target") != ref:
        return None
    # Ranged candidates passed exact-range or patch-equivalence validation in _landing_review.
    if ((not review.get("base") and review.get("head") != head) or evidence.get("signal") != signal
            or str(evidence.get("head")).lower() != head
            or not all(review.get(k) and review[k] == evidence.get(k) for k in ("run_id", "provider"))):
        return None
    try:
        reviewer_attempt = _ledger_attempt(ledger_path, repo, ref, "reviewer", aliases, strict=True)
        implementer_attempt = _ledger_attempt(ledger_path, repo, ref, "implementer", aliases, strict=True)
        reviewer = _review_effective(reviewer_attempt, catalog)
        implementer = _review_effective(implementer_attempt, catalog)
    except (ValueError, OSError):
        return None
    model = resolve_implementer(catalog, evidence["model"]) if isinstance(evidence.get("model"), str) else None
    if (not reviewer or not implementer or not model or model["id"] != review.get("model")
            or reviewer[0] != review["provider"] or reviewer[1]["id"] != model["id"]
            or implementer[1]["id"] != review.get("implementer")
            or reviewer[1]["family"] == implementer[1]["family"] != same_family):
        return None
    if evidence.get("posted_by") == "reviewer":
        valid = evidence.get("author_run_id") == review["run_id"]
    else:
        author = _process_choice(policy, "Review-attest", _preference(assets, "review.attest"), "reviewer")
        valid = (evidence.get("posted_by") == "orchestrator" and author == "orchestrator-with-run-id"
                 and bool(review.get("report")) and evidence.get("report") == review["report"])
    if valid:
        return {"signal": evidence, "reviewer": reviewer_attempt, "implementer": implementer_attempt}
    return None


def _review_effective(attempt, catalog):
    select, complete = attempt.get("select"), attempt.get("complete") or {}
    if not select:
        return None
    value = _parse_pme(complete.get("effective") or select.get("effective"), allow_slash=True)
    if value and (model := resolve_implementer(catalog, value[1])):
        return value[0], model
    return None


def _shown(name, n=80):
    """A name in a message; in a command an over-long name becomes a placeholder rather than a wrong, cut value."""
    return name if len(name) <= n else name[: n - 1] + "…"


def _cmd_repo(name):
    return name if len(name) <= 80 else "<the same --repo>"


def _log_retro_row(a, event, now, ledger_path, root):
    """`log --event friction|retro`: one friction row, or a retro start/finish marker."""
    need = ("ref", "note") if event == "friction" else ("repo",)
    missing = [f"--{k}" for k in need if not (_opt_str(a, k) or "").strip()]
    if missing:
        print(f"error: {event} requires {', '.join(missing)}")
        _action(f"rerun log --event {event} with {', '.join(missing)}")
        return 1
    assets = _assets_at(_opt_str(a, "assets") or def_assets())
    aliases = _repo_aliases(assets)
    local_repo = _log_repo(None, aliases, root) if root else None
    repo = _log_repo(a, aliases, root) if _opt_str(a, "repo") else local_repo
    if not repo:
        repo = "unknown"
        print("note: set Repo-name or pass --repo with the canonical repo name for future rows")
    entry = {"ts": now.isoformat(timespec="seconds"), "event": event, "repo": repo}
    if event == "retro":
        cfg = _retro_config(a, assets, repo, aliases)
        if cfg is None:
            return 1
        rows = _friction_line_ids(_opt_str(a, "defer_rows"))
        if _opt_str(a, "defer_rows") and not rows:
            _action("pass --defer-rows as comma-separated friction line numbers")
            return 1
        return _log_retro_marker(ledger_path, entry, now, _opt_str(a, "phase") == "start", _opt_str(a, "claim"),
                                 _opt_bool(a, "if_due"), cfg, rows, _closed_issues(a))
    project = _map(_project_options(root).get("Ledger")) if repo == local_repo else {}
    default_cat, default_sev = _friction_defaults(assets, project)
    cat, sev = _opt_str(a, "category"), _opt_str(a, "severity")
    defaults = []
    if cat is not None:
        cat = cat.casefold()
        cat = FRICTION_ALIASES.get(cat, cat)
    if cat is not None and cat not in RETRO_CATEGORIES:
        print("category: " + ", ".join(RETRO_CATEGORIES))
        match = get_close_matches(cat, (*RETRO_CATEGORIES, *FRICTION_ALIASES), n=1)
        if match:
            _action(f"rerun log with --category {FRICTION_ALIASES.get(match[0], match[0])}")
        else:
            _action("rerun log with one of the listed --category values")
        return 1
    if cat is None:
        cat = default_cat
        defaults.append(f"--category {cat}")
    if sev not in SEVERITIES:
        sev = default_sev
        defaults.append(f"--severity {sev}")
    if defaults:
        print("note: used friction defaults for missing or invalid flags: " + ", ".join(defaults))
    note, changed = _clean_note(_opt_str(a, "note"))
    entry.update(ref=_clean_ref(_opt_str(a, "ref")), category=cat, severity=sev, note=note)
    if changed:
        print("note: --note redacted to one line without paths, secrets, or prompt text; write a one-line summary")
    _append_ledger(ledger_path, entry)
    print(f"ok: logged friction for {_shown(repo)}")
    return 0


def _ts(e, *, require_offset=False):
    try:
        t = datetime.fromisoformat(str(e.get("ts")).replace("Z", "+00:00"))
    except ValueError:
        return None
    if t.tzinfo:
        return t
    return None if require_offset else t.replace(tzinfo=timezone.utc)


def _retro_state(ledger_path, repo):
    marker, since, friction = None, None, []
    rows_at_start = 0
    cutoff = (-1, None)
    for pos, e in _ledger_entries(ledger_path):
        if e.get("repo") != repo:
            continue
        if e.get("event") == "retro":
            if e.get("phase") == "start":
                marker = {**e, "line": pos + 1}
                rows_at_start = len(friction)
            elif (marker or {}).get("claim") == e.get("claim"):
                since = (marker or {}).get("ts") or e.get("ts") or "?"
                cutoff = (pos, _ts(e))
                retained = set(e.get("deferred") or [])
                friction = ([r for r in friction[:rows_at_start] if r["line"] in retained] + friction[rows_at_start:]) if marker else []
                marker = None
        elif e.get("event") == "friction":
            friction.append({**e, "line": pos + 1})
    return marker, since, friction, cutoff


def _live_retro_start(marker, now):
    started = _ts(marker) if marker else None
    return started if started and now - started < RETRO_START_TIMEOUT else None


def _migrate_ledger_segment(path, aliases):
    if not os.path.exists(path):
        return 0
    changed = 0
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".orch-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as out:
            with open(path, encoding="utf-8", newline="") as source:
                for line in source:
                    try:
                        row = _map(json.loads(line))
                    except ValueError:
                        out.write(line)
                        continue
                    raw = row.get("repo")
                    name = aliases.get(_repo_key(raw)) if isinstance(raw, str) else None
                    if name and name != raw:
                        row["repo"] = name
                        ending = line[len(line.rstrip("\r\n")):]
                        line = json.dumps(row, separators=(",", ":")) + ending
                        changed += 1
                    out.write(line)
        if changed:
            os.replace(tmp, path)
    finally:
        with suppress(FileNotFoundError):
            os.unlink(tmp)
    return changed


def _migrate_ledger(path, aliases):
    path = os.path.realpath(path)
    if not aliases or not os.path.isdir(os.path.dirname(path)):
        return 0
    with _file_lock(path + ".lock"):
        return sum(_migrate_ledger_segment(segment, aliases) for segment in [*_ledger_archives(path), path])


def _alias_repo(raw, aliases):
    return aliases.get(_repo_key(raw), raw) if isinstance(raw, str) else None


def _ledger_gaps(path, pdir, repo, aliases, cutoff=(-1, None)):
    opens, selections, findings = {}, set(), {}
    last_row, finished_at = cutoff

    def note(reason, detail):
        findings.setdefault(reason, []).append(detail)

    for pos, row in _ledger_entries(path, strict=True):
        if row.get("event") in ("gate", "usage", *QUALITY_CLAIM_EVENTS):
            continue
        name = row.get("repo")
        mapped = _alias_repo(name, aliases)
        if pos > last_row and _suspicious_repo(name):
            label = _shown(name, 50) if isinstance(name, str) and not _PATHISH.search(name) else "<missing or path>"
            if not repo or mapped == repo:
                note("row(s) with suspicious repo", f"row {pos + 1}: {label}")
            elif _suspicious_repo(mapped):
                note("row(s) with unaliased suspicious repo", f"row {pos + 1}: {label}")
        if repo and mapped != repo or row.get("event") not in ("select", "complete"):
            continue
        ref = row.get("ref")
        if pos > last_row and row.get("select_missing") is True and row["event"] == "complete":
            note("complete(s) without a select", f"row {pos + 1}: {_clean_ref(ref) if isinstance(ref, str) else 'unreferenced item'} ({_entry_role(row)})")
        if not isinstance(ref, str) or not ref.strip():
            if pos > last_row and row["event"] == "select":
                note("select(s) without item ref", f"row {pos + 1}")
            continue
        key = (mapped, _clean_ref(ref), _entry_role(row))
        if row["event"] == "select":
            selections.add(key)
            if pos > last_row:
                opens.setdefault(key, []).append(pos)
        elif opens.get(key) and row.get("select_missing") is not True:
            opens[key].pop()
    active = {}
    for plan, snap in _snapshots(pdir, repo, aliases):
        if snap is None:
            note("unreadable thread snapshot(s)", _shown(plan, 50))
            continue
        name = _alias_repo(snap["repo"], aliases)
        for thread in snap["threads"]:
            key = (name, _clean_ref(thread["ref"]), thread["role"])
            if thread["state"] in _OPEN_STATES:
                active[key] = active.get(key, 0) + 1
            if thread["state"] == "queued":
                continue
            observed = _ts({"ts": thread.get("progress_at") or snap.get("updated_at")})
            current = thread["state"] in _OPEN_STATES or last_row < 0 or (observed and finished_at and observed > finished_at)
            if key not in selections and current:
                note("delegation(s) without a select", f"{_shown(plan, 50)}: {key[1]} ({key[2]})")
    for (name, ref, role), rows in opens.items():
        orphaned = rows[:max(0, len(rows) - active.get((name, ref, role), 0))]
        label = _shown(_repo_key(name), 50) if isinstance(name, str) else "?"
        for pos in orphaned:
            note("select(s) without complete", f"row {pos + 1}: {label}/{ref} ({role})")
    return findings


def _report_ledger_gaps(path, pdir, repo, aliases, cutoff=(-1, None)):
    try:
        gaps = _ledger_gaps(path, pdir, repo, aliases, cutoff)
    except (OSError, UnicodeError):
        print("ledger: audit unavailable for the ledger or plans folder")
        return None
    for reason, subjects in gaps.items():
        print(f"ledger: {len(subjects)} {reason}")
        for subject in _capped(subjects, limit=1):
            print(f"  {subject}")
    return sum(len(items) for items in gaps.values())


def _ledger_daily(path, repo, aliases, now, assets, project):
    ratio = _process_option(project, "daily_min_ratio", _preference(assets, "ledger.daily_min_ratio"), 0.5, _RATIO)
    if not ratio:
        return []
    baseline = _process_option(project, "daily_min_baseline_rows", _preference(assets, "ledger.daily_min_baseline_rows"), 20)
    zone_name = _process_option(project, "daily_timezone", _preference(assets, "ledger.daily_timezone"), "local", _timezone_valid)
    zone = _ledger_zone(zone_name)
    today = now.astimezone(zone)
    previous = today.date() - timedelta(days=1)
    counts = {}
    for _, row in _ledger_entries(path, strict=True):
        if row.get("event") in ("gate", "usage", *QUALITY_CLAIM_EVENTS):
            continue
        stamp = _ts(row)
        name = _alias_repo(row.get("repo"), aliases)
        if not stamp or stamp > now or (repo and name != repo):
            continue
        local = stamp.astimezone(zone)
        if local.date() not in (previous, today.date()) or local.time() > today.time():
            continue
        day = int(local.date() == today.date())
        for key in ((repo,) if repo else (None, name) if not _suspicious_repo(name) else (None,)):
            total, friction = counts.setdefault(key, ([0, 0], [0, 0]))
            total[day] += 1
            if row.get("event") == "friction":
                friction[day] += 1
    return [
        f"daily {kind} drop for {_shown(name or 'all repos', 80)}: {old} -> {new} at the same cutoff"
        for name, totals in sorted(counts.items(), key=lambda item: item[0] or "")
        for kind, (old, new) in zip(("total", "friction"), totals)
        if old >= baseline and new < old * ratio
    ]


def _report_ledger_drops(path, repo, aliases, now, assets, policy):
    try:
        drops = _ledger_daily(path, repo, aliases, now, assets, _map(policy.get("Ledger")))
    except (OSError, UnicodeError):
        print("ledger: daily counts unavailable")
        return None
    for notice in _capped(drops):
        print(f"ledger: {notice}")
    return len(drops)


def _ledger_audit_action(gaps, drops):
    if gaps is None or drops is None:
        return "restore access to the ledger and plans folder"
    actions = ([f"backfill {gaps} ledger gap(s) and map suspicious names via preferences.ledger.repo_aliases"] if gaps else [])
    if drops:
        actions.append(f"investigate {drops} daily ledger drop(s)")
    return "; ".join(actions)


def ledger_check_cmd(a):
    _begin(a)
    ap = _opt_str(a, "assets") or def_assets()
    path = _opt_str(a, "ledger") or def_ledger(ap)
    assets = _assets_at(ap)
    aliases = _repo_aliases(assets)
    repo = _alias_repo(_repo_key(a.repo), aliases) if a.repo else None
    if a.migrate:
        try:
            print(f"migrated: {_migrate_ledger(path, aliases)} row(s)")
        except (OSError, UnicodeError):
            print("error: 1 problem(s); action: restore ledger access before rerunning ledger-check --migrate")
            return 1
    rotate_bytes = _preference(assets, "ledger.rotate_bytes", 0)
    if _is_int(rotate_bytes) and rotate_bytes > 0:
        try:
            if _rotate_ledger(path, rotate_bytes):
                print("rotated: archived the active ledger")
        except OSError:
            print("error: 1 problem(s); action: restore ledger access before retrying rotation")
            return 1
    gaps = _report_ledger_gaps(path, _plans_dir(a, ap), repo, aliases)
    root = _default_repo_dir(a.repo_dir)
    policy = _project_options(root) if a.repo_dir or (repo and _log_repo(None, aliases, root) == repo) else {}
    drops = _report_ledger_drops(path, repo, aliases, get_now(_opt_str(a, "now")), assets, policy)
    action = _ledger_audit_action(gaps, drops)
    if gaps is None or drops is None:
        print("error: 1 problem(s); action: " + action)
        return 1
    if action:
        _action(action)
    else:
        print("ok: no ledger gaps found")
    return 0


def _retro_options(assets, policy):
    project = _map(policy.get("Retro"))
    valid = _PROCESS_MAPS["Retro"]
    return {
        "gate_min_resolved": _process_option(project, "gate_min_resolved", _preference(assets, "retro.gate_min_resolved"), 3),
        "gate_manual_clear_ratio": _process_option(project, "gate_manual_clear_ratio",
                                                    _preference(assets, "retro.gate_manual_clear_ratio"), 0.3, _RATIO),
        "cap": _process_option(project, "max_groups_per_day", _preference(assets, "retro.max_groups_per_day"), RETRO_DAILY_CAP),
        "gap": _process_option(project, "min_gap_hours", _preference(assets, "retro.min_gap_hours"), 6, valid["min_gap_hours"]),
        "urgent": _process_option(project, "bypass_severity", _preference(assets, "retro.bypass_severity"), "high", valid["bypass_severity"]),
    }


def _retro_policy(a, repo, aliases):
    explicit = _opt_str(a, "repo_dir")
    if explicit is not None and not os.path.isdir(os.path.expanduser(explicit)):
        _action("pass an existing checkout with --repo-dir")
        return None
    root = _default_repo_dir(explicit)
    return _project_options(root) if explicit is not None or _log_repo(None, aliases, root) == repo else {}


def _retro_config(a, assets, repo, aliases):
    policy = _retro_policy(a, repo, aliases)
    return _retro_options(assets, policy) if policy is not None else None


def _urgent_rows(rows, cfg):
    severities = SEVERITIES[:RETRO_BYPASS[cfg["urgent"]]]
    return sum(r.get("severity") in severities for r in rows)


def _retro_due(rows, cfg):
    return len(rows) >= RETRO_MIN_ROWS or _urgent_rows(rows, cfg) > 0


def _retro_gap(marker, since, rows, now, cfg, tail=""):
    started = _ts({"ts": (marker or {}).get("ts") or since})
    if cfg["gap"] > 0 and started and now - started < timedelta(hours=cfg["gap"]) and not _urgent_rows(rows, cfg):
        try:
            until = (started + timedelta(hours=cfg["gap"])).isoformat(timespec="minutes")
        except OverflowError:
            until = "the configured minimum gap elapses"
        _action(f"hold retro until {until} (minimum gap){tail}")
        return True
    return False


def _retro_running(started):
    _action(f"retro already running (started {started.isoformat(timespec='seconds')})")


def _retro_lock(path):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    return _file_lock(os.path.realpath(path) + ".retro.lock")


def _friction_line_ids(raw):
    return sorted({int(value) for value in raw.split(",")}) if raw and re.fullmatch(r"[0-9]{1,12}(?:,[0-9]{1,12})*", raw) else []


def _closed_issues(a):
    return {_clean_ref(ref) for ref in _opt_list(a, "closed_issue")}


def _log_retro_marker(ledger_path, entry, now, starting, claim, if_due, cfg, deferred, closed):
    repo = entry["repo"]
    try:
        with _retro_lock(ledger_path):
            marker, since, rows, _ = _retro_state(ledger_path, repo)
            if starting:
                if started := _live_retro_start(marker, now):
                    _retro_running(started)
                    return 0
                if if_due:
                    events, _ = _retro_filing_events(ledger_path, repo, now)
                    occupied = _retro_linked_rows(events, closed, now)
                    rows = [r for r in rows if r["line"] not in occupied]
                    if not _retro_due(rows, cfg):
                        print(f"ok: no retro remains due for {_shown(repo)}")
                        return 0
                    if _retro_gap(marker, since, rows, now, cfg):
                        return 0
                entry.update(phase="start", claim=uuid.uuid4().hex)
            elif (marker or {}).get("claim") != claim:
                if claim:
                    print("ok: retro claim already closed or replaced")
                    return 0
                _action("rerun log --event retro with the --claim from this run's start action")
                return 1
            elif claim:
                entry["claim"] = claim
                if deferred:
                    scope = {r["line"] for r in rows if r["line"] < marker["line"]}
                    if not set(deferred) <= scope:
                        _action("defer only friction rows in the claim's cutoff")
                        return 1
                    entry["deferred"] = deferred
            _append_ledger(ledger_path, entry)
    except OSError as exc:
        print(f"error: cannot lock retro ledger ({exc.strerror or exc})")
        print("error: 1 problem(s); action: check ledger access, then retry log --event retro")
        return 1
    if starting:
        _action(f"run retro for {_shown(repo)}; finish with --claim {entry['claim']}")
    else:
        print(f"ok: logged retro for {_shown(repo)}")
    return 0


def _retro_filing_events(path, repo, now):
    events = [r for _, r in _ledger_entries(path, strict=True) if r.get("repo") == repo and r.get("event") in ("dispatch", "filing")
              and isinstance(r.get("ref"), str)]
    filings = {r["ref"]: r for r in events if r["event"] == "filing"}
    recent = {}
    for row in events:
        if row["event"] == "filing" and (row is not filings[row["ref"]] or row.get("released")):
            continue
        stamp = _ts(row)
        if stamp and now - timedelta(days=1) < stamp <= now:
            key = (row.get("issue") or row["ref"]) if row["event"] == "filing" else row["ref"]
            recent[key] = max(stamp, recent.get(key, stamp))
    return events, recent


def _retro_linked_rows(events, closed, now):
    filings = {r["ref"]: r for r in events if r["event"] == "filing"}
    lines = set()
    for r in filings.values():
        if r.get("released"):
            continue
        when = _ts(r)
        if (r.get("issue") and r["issue"] not in closed) or (not r.get("issue") and when and now - timedelta(days=1) < when <= now):
            lines.update(r.get("rows") or [])
    return lines


def _retro_cap_until(recent, cap):
    return (sorted(recent.values())[-cap] + timedelta(days=1)).isoformat(timespec="minutes")


def _retro_dispatch(a, repo, ledger_path, now, cfg, events, recent):
    ref, cap = _clean_ref(a.dispatch), cfg["cap"]
    name = _shown(repo)
    prior = next((e for e in reversed(events) if e["event"] == "dispatch" and e["ref"] == ref
                  and (stamp := _ts(e)) and now - timedelta(days=1) < stamp <= now), None)
    print(f"groups: {len(recent)} retro group(s) filed or dispatched for {name} in the last 24 h (cap {cap})")
    if prior:
        _action(f"continue {ref}: already counted on {prior.get('ts')}; take it through Steps 2-5 with its lane (references/improvement.md)")
        return 0
    if ref not in recent and len(recent) >= cap:
        until = _retro_cap_until(recent, cap)
        _action(f"hold {ref} for the next batch; rerun retro-check --repo {_cmd_repo(repo)} --dispatch {ref} after {until}")
        return 0
    _append_ledger(ledger_path, {"ts": now.isoformat(timespec="seconds"), "event": "dispatch", "repo": repo, "ref": ref})
    _action(f"dispatch {ref} ({len(recent) + (ref not in recent)}/{cap} for {name} in 24 h) through Steps 2-5 with its lane (references/improvement.md)")
    return 0


def _retro_file(a, repo, path, now, cfg, events, recent):
    marker, _, candidates, _ = _retro_state(path, repo)
    if not a.claim or not _live_retro_start(marker, now) or marker.get("claim") != a.claim:
        _action("start a fresh retro and pass its active --claim before filing")
        return 1
    ref = _clean_ref(a.file)
    prior = next((r for r in reversed(events) if r["event"] == "filing" and r["ref"] == ref), None)
    ts = now.isoformat(timespec="seconds")
    if a.release:
        if not prior or prior.get("issue"):
            _action("release a reservation only after confirming it has no filed issue")
            return 1
        if not prior.get("released"):
            _append_ledger(path, {**prior, "ts": ts, "released": True})
        print(f"ok: released reservation for {ref}")
        return 0
    rows = _friction_line_ids(a.rows)
    if prior and (prior.get("released") or (not a.issue and prior.get("claim") != a.claim)
                  or (a.rows is not None and rows != prior.get("rows"))):
        _action("use a new --file group ID for these friction rows")
        return 1
    if a.issue:
        issue = _clean_ref(a.issue)
        if not prior or (prior.get("issue") and prior["issue"] != issue):
            _action("reserve this group first and link its actual issue")
            return 1
        if not prior.get("issue"):
            _append_ledger(path, {**prior, "issue": issue})
        print(f"ok: linked {ref} to {issue}")
        return 0
    if prior:
        if prior.get("issue"):
            print(f"ok: {ref} is already linked to {prior['issue']}")
        else:
            _action(f"reconcile the reservation for {ref}; locate any existing issue before filing")
        return 0
    if not rows:
        _action("pass --rows with the comma-separated ledger line numbers for this group")
        return 1
    occupied = _retro_linked_rows(events, _closed_issues(a), now)
    if occupied.intersection(rows):
        _action("choose unclaimed friction rows (one or more requested rows are already linked or reserved)")
        return 1
    if not set(rows) <= {r["line"] for r in candidates if r["line"] < marker["line"]}:
        _action("use only friction rows from this claim's cutoff")
        return 1
    if len(recent) >= cfg["cap"]:
        _action(f"hold {ref} for the next filing window after {_retro_cap_until(recent, cfg['cap'])}")
        return 0
    _append_ledger(path, {"event": "filing", "repo": repo, "ref": ref, "ts": ts, "rows": rows, "claim": a.claim})
    _action(f"file {ref}, then record the issue with --file {ref} --claim <claim> --issue <ref>")
    return 0


def _report_gate_friction(path, repo, since, cfg):
    flagged = False
    threshold = cfg["gate_manual_clear_ratio"]
    for gate, metrics in sorted(_gate_stats(path, repo=repo, since=since).items()):
        manual = metrics["manual"]
        resolved = manual + metrics["auto"]
        if resolved >= cfg["gate_min_resolved"] and manual / resolved > threshold:
            print(f"gate friction: {gate} manual clears {manual}/{resolved} ({100 * manual / resolved:g}% > {100 * threshold:g}%)")
            flagged = True
    return flagged


def retro_check_cmd(a):
    """Check eligibility, or atomically count and link a filing or dispatch for the repo."""
    _begin(a)
    issue = _opt_str(a, "issue")
    if issue is not None and not issue.strip():
        _action("pass an issue reference with --issue")
        return 1
    ap = _opt_str(a, "assets") or def_assets()
    ledger_path = _opt_str(a, "ledger") or def_ledger(ap)
    assets = _assets_at(ap)
    aliases = _repo_aliases(assets)
    repo = _repo_key(a.repo)
    repo = aliases.get(repo, repo)
    now = get_now(_opt_str(a, "now"))
    policy = _retro_policy(a, repo, aliases)
    if policy is None:
        return 1
    cfg = _retro_options(assets, policy)
    dispatch, filing, claim = _opt_str(a, "dispatch"), _opt_str(a, "file"), _opt_str(a, "claim")
    if (issue or _opt_str(a, "rows") or a.release) and not filing:
        _action("use --file GROUP for --rows, --issue, or --release")
        return 1
    try:
        if dispatch or filing:
            with _retro_lock(ledger_path):
                events, recent = _retro_filing_events(ledger_path, repo, now)
                if dispatch:
                    return _retro_dispatch(a, repo, ledger_path, now, cfg, events, recent)
                return _retro_file(a, repo, ledger_path, now, cfg, events, recent)
        events, _ = _retro_filing_events(ledger_path, repo, now)
    except (OSError, UnicodeError):
        _action("restore access to the retro ledger and rerun retro-check")
        return 1
    name = _shown(repo)
    marker, since, rows, cutoff = _retro_state(ledger_path, repo)
    try:
        gate_friction = _report_gate_friction(ledger_path, repo, _ts({"ts": since}), cfg)
    except (OSError, UnicodeError):
        _action("restore access to the gate ledger and rerun retro-check")
        return 1
    started = _live_retro_start(marker, now)
    if claim and (not started or marker.get("claim") != claim):
        _action("pass the active retro's --claim or start a fresh retro")
        return 1
    if started and not claim:
        _retro_running(started)
        return 0
    gaps = _report_ledger_gaps(ledger_path, _plans_dir(a, ap), repo, aliases, cutoff)
    drops = _report_ledger_drops(ledger_path, repo, aliases, now, assets, policy)
    audit = _ledger_audit_action(gaps, drops)
    tail = "; follow ledger-check for the reported audit findings" if audit else ""
    occupied = _retro_linked_rows(events, _closed_issues(a), now)
    rows = [r for r in rows if r["line"] not in occupied and (not claim or r["line"] < marker["line"])]
    print(f"friction: {len(rows)} new row(s) for {name} since " + (f"the retro of {since}" if since else "the first row (no retro logged)"))
    sev = {s: sum(1 for r in rows if r.get("severity") == s) for s in SEVERITIES}
    cats = {}
    for r in rows:
        cats[str(r.get("category"))] = cats.get(str(r.get("category")), 0) + 1
    if rows:
        print("severity: " + ", ".join(f"{s} {n}" for s, n in sev.items() if n))
        print("category: " + ", ".join(_capped(f"{c} {n}" for c, n in sorted(cats.items(), key=lambda kv: (-kv[1], kv[0])))))
    if unknown := cats.get("unknown", 0):
        print(f"unknown: {unknown}/{len(rows)} ({unknown / len(rows):.0%})")
        tail += "; classify unknown friction when grouping evidence for filing"
    if _FULL:
        for r in rows:
            excerpt = f" — {r['error_excerpt']}" if r.get("error_excerpt") else ""
            print(f"  row {r['line']}: {r.get('ts')} {r.get('severity')} {r.get('category')} {r.get('ref')}: {r.get('note')}{excerpt}")
    if gate_friction:
        tail += "; review gate clears in the next retro (history --gates)"
    if claim:
        _action("inspect this claim's unlinked friction and reserve each verified group before filing" + tail)
        return 0
    urgent = _urgent_rows(rows, cfg)
    bands = "/".join(SEVERITIES[:RETRO_BYPASS[cfg["urgent"]]])
    if _retro_due(rows, cfg):
        if _retro_gap(marker, since, rows, now, cfg, tail):
            return 0
        why = f"{len(rows)} new friction row(s)" + (f", {urgent} {bands}" if urgent else "")
        _action(f"run retro for {name} ({why}) in a fresh session on a clean worktree at origin/main (T3 Code: run_scheduled_task_now "
                f"on the repo's retro task), scoped to threads and ledger rows since {since or 'the first row'} (references/improvement.md){tail}")
        return 0
    levels = f", no {bands}; a retro starts at {RETRO_MIN_ROWS} or any {bands}" if bands else f"; a retro starts at {RETRO_MIN_ROWS} rows"
    status = f"no retro for {name} yet ({len(rows)} new friction row(s){levels})"
    if audit or gate_friction:
        _action((f"{audit}; " if audit else "") + status + (
            "; review gate clears in the next retro (history --gates)" if gate_friction else ""))
    else:
        print(f"ok: {status}")
    return 0


def read_ledger_refs(ledger_path, *, want=None):
    """`(runs, unreferenced)` from the ledger: per `(ref, role)` the latest attempt and its file position.

    A `select` starts a new attempt only for its own role (dropping that role's earlier completion and reviewer), so a
    reviewer or orchestrator logged under the item's ref never hides the implementer's outcome. Entries without `role`
    count as `implementer`.
    """
    runs, unreferenced = {}, 0
    for pos, e in _ledger_entries(ledger_path):
        if e.get("event") in NON_ATTEMPT_EVENTS:  # escalations, friction, and retros are not attempts
            continue
        ref = e.get("ref")
        if not isinstance(ref, str) or not ref.strip():
            unreferenced += 1
            continue
        ref = _clean_ref(ref)
        if want and ref != want:
            continue
        r = runs.setdefault((ref, _entry_role(e)), {})
        r["pos"] = pos
        if e.get("event") == "select":  # a new attempt (retry, other model) of this role starts clean
            r.pop("complete", None)
            r.pop("reviewer", None)
        if e.get("event") in ("select", "complete"):
            r[e["event"]] = e
        if e.get("reviewer"):
            r["reviewer"] = e["reviewer"]
    return runs, unreferenced


def history_line(ref, run, followups, role="implementer", has_reviewer=False):
    """One line per ref and role: model, reviewer, outcome, findings, provisional flag, pending follow-up kinds."""
    sel, done = run.get("select") or {}, run.get("complete") or {}
    who = sel or done
    observed = _parse_pme(who.get("effective"), allow_unknown=True) if role == "orchestrator" else None
    model_label = (f"{observed[0]}:{observed[1]} @ {observed[2]}" if observed else
                   f"{who.get('provider', '?')}:{who.get('model', '?')} @ {who.get('effort', '?')}" if who.get("model") else
                   "no select logged")
    parts = [model_label]
    rev = run.get("reviewer")
    if not rev:
        rev = "unlogged" if role == "implementer" and not has_reviewer and _is_int(done.get("findings")) and done["findings"] > 0 else "none"
    parts.append(f"reviewer {rev}")
    outcome = done.get("outcome") or "open"
    if done.get("failure_class"):
        outcome += f" ({done['failure_class']})"
    if done.get("handback") is True:
        outcome += ", handback"
    if done.get("findings") is not None:
        outcome += f", {done['findings']} finding(s)"
    parts.append(outcome)
    if sel.get("provisional"):
        parts.append("provisional")
    if sel.get("surface_rule") in SURFACE_RULES:
        parts.append(f"surface {_rule_surface(sel['surface_rule'])} ({sel['surface_rule']})")
    if followups:
        parts.append("pending " + ", ".join(str(fu.get("kind", "review")) for fu in followups))
    if role != "implementer":
        parts.append(f"role {role}")
    if sel.get("mismatch") or done.get("mismatch"):
        parts.append("effective differs")
    return f"{ref}: " + "; ".join(parts)


def _usage_item_label(row):
    matches = list(_forge_matches(row["ref"]))
    label = row["ref"].strip()
    if len(matches) == 1 and not matches[0]["last"]:
        return "#" + matches[0]["first"]
    if matches or not RUN_ID.fullmatch(label) or "/" in label:
        return row["id"]
    return label


def _usage_attribution(pdir, source, board, aliases):
    # Preserve the snapshot's explicit role and ref, with Items as the fallback.
    refs, item_refs, roles, repos = {}, {}, {}, {}
    try:
        names = os.listdir(pdir)
    except FileNotFoundError:
        names = []
    for _, path, snapshot_path in _board_paths(pdir, names):
        if path:
            with suppress(OSError, ValueError):
                plan = _read_plan(path)
                owner = _owning_thread(plan, {}, board["thread_id_max_chars"])
                repo = _plan_repo(plan, board) if plan["span"] else None
                repo = _alias_repo(_repo_key(repo), aliases) if repo else None
                if owner:
                    roles.setdefault(owner, set()).add("orchestrator")
                    if repo:
                        repos.setdefault(owner, set()).add(repo)
                for row in _item_rows(plan):
                    label = _usage_item_label(row)
                    for thread in row["threads"]:
                        if label and row["thread_harnesses"].get(thread, source) == source:
                            item_refs.setdefault(thread, set()).add(_clean_ref(label))
                            if repo:
                                repos.setdefault(thread, set()).add(repo)
        if snapshot_path:
            with suppress(OSError, ValueError):
                snapshot = _read_snapshot(snapshot_path)
                repo = _alias_repo(snapshot["repo"], aliases)
                for thread in snapshot["threads"]:
                    tid = thread["id"]
                    if thread.get("harness", source) != source:
                        continue
                    refs.setdefault(tid, set()).add(_clean_ref(thread["ref"]))
                    roles.setdefault(tid, set()).add(thread["role"])
                    repos.setdefault(tid, set()).add(repo)

    def attribute(thread):
        if not isinstance(thread, str):
            return "unknown", None, None
        role, ref = roles.get(thread, ()), refs.get(thread, item_refs.get(thread, ()))
        repo = repos.get(thread, ())
        return (next(iter(role)) if len(role) == 1 else "unknown",
                next(iter(ref)) if len(ref) == 1 else None,
                next(iter(repo)) if len(repo) == 1 else None)

    return attribute


def _quality_item_owners(pdir, board, canonical_repo, ref_repos):
    module = _usage_module()
    owners = {}
    try:
        names = os.listdir(pdir)
    except FileNotFoundError:
        return {}
    for _, path, snapshot_path in _board_paths(pdir, names):
        if not path:
            continue
        with suppress(OSError, ValueError):
            plan = _read_plan(path)
            if not plan["span"]:
                continue
            snapshot = {}
            if snapshot_path:
                with suppress(OSError, ValueError):
                    snapshot = _read_snapshot(snapshot_path)
            owner = module.thread_key(_owning_thread(plan, snapshot, board["thread_id_max_chars"]))
            if not owner:
                continue
            forge_repo = _plan_repo(plan, board)
            repo = canonical_repo(_repo_key(forge_repo)) if forge_repo else canonical_repo(snapshot.get("repo"))
            for item in _item_rows(plan):
                scopes = [(repo, _clean_ref(item["id"]))]
                matches = list(_forge_matches(item["ref"]))
                if not matches:
                    scopes.append((repo, _clean_ref(_usage_item_label(item))))
                for match in matches:
                    if match["last"]:
                        continue
                    explicit = match["url"] or match["repo"]
                    item_repo = canonical_repo(_repo_key(explicit)) if explicit else repo
                    number = match["first"]
                    scopes.extend(((item_repo, f"#{number}"), (item_repo, f"PR-{number}")))
                for item_repo, label in scopes:
                    if not item_repo:
                        candidates = ref_repos.get(label, ())
                        if len(candidates) != 1:
                            continue
                        item_repo = next(iter(candidates))
                    owners.setdefault((item_repo, label), set()).add(owner)
    return {scope: next(iter(keys)) for scope, keys in owners.items() if len(keys) == 1}


def _usage_replay(a, skip_incomplete):
    command = _orch_command(
        a, "usage", "--from", a.source, "--map-from", *a.map_from,
        *(("--skip-incomplete",) if skip_incomplete else ()),
        preserve=("sessions", "since", "repo", "assets", "plans_dir", "catalog", "now"),
        executable=("python3", os.path.join(HERE, "orch.py")),
    )
    return f'usage_ledger=$(mktemp) && {command} --ledger "$usage_ledger"'


def _usage_project_policy(repo):
    root = _default_repo_dir(repo)
    if not os.path.isdir(root):
        return root, None
    policy = _load_repo_policy(root, check_fs=False, decode_errors="strict")
    if "Ledger" in policy["invalid_fields"] or policy.get("read_error"):
        return root, None
    return root, policy["parsed"]


def t3_sessions_cmd(a):
    from pathlib import Path

    module = _usage_module()
    help_command = _orch_command(a, "export-sessions", "--help", executable=("python3", os.path.join(HERE, "orch.py")))
    usage_help = _orch_command(a, "usage", "--help", executable=("python3", os.path.join(HERE, "orch.py")))

    def fail(message, recovery):
        print("error: " + message)
        print("error: 1 problem(s); action: " + recovery)
        return 1

    try:
        database = Path(a.state_db).expanduser().resolve()
        if not database.is_file():
            raise OSError
    except (OSError, RuntimeError, ValueError):
        return fail("T3 state database is missing or unreadable", help_command + "  # select a readable --state-db")
    try:
        target = Path(a.out).expanduser()
        resolved = target.resolve()
        if resolved in {database.with_name(database.name + suffix) for suffix in ("", "-shm", "-wal", "-journal")}:
            raise OSError
    except (OSError, RuntimeError, ValueError):
        return fail("output path is invalid or overlaps the T3 state database", help_command + "  # choose another --out file")
    try:
        threads, skipped, total = module.t3_session_export(database)
    except module.UsageError as exc:
        return fail(str(exc), usage_help + "  # use saved T3 thread reads with --map-from t3")
    try:
        assets = _assets_at(a.assets or def_assets())
    except _AssetsReadError:
        return fail("could not read assets", help_command + "  # select readable --assets")
    limit = _process_option({}, "session_export_skip_ratio", _preference(assets, "ledger.session_export_skip_ratio"),
                            module.SESSION_EXPORT_SKIP_RATIO, _RATIO)
    try:
        _atomic_text(target, json.dumps({"threads": threads}) + "\n")
    except (OSError, ValueError):
        return fail("could not write the session export", help_command + "  # select a writable --out file")
    summary = f"exported {len(threads)} session reference(s) across {len({row['threadId'] for row in threads})} T3 thread(s)"
    if skipped:
        summary += f"; {skipped} invalid row(s) skipped"
    if skipped / total > limit:
        print("export-sessions: " + summary)
        _action("supplement the partial export with saved T3 thread reads using --map-from t3")
    else:
        print("ok: " + summary)
    return 0


def usage_cmd(a):
    ap = a.assets or def_assets()
    assets = _assets_at(ap)
    if _preference(assets, "ledger.usage_enabled") is not True:
        print("ok: usage telemetry disabled (preferences.ledger.usage_enabled)")
        return 0
    root, policy = _usage_project_policy(a.repo)
    if policy is None:
        print("error: 1 problem(s); action: pass a readable checkout with a valid UTF-8 Ledger policy")
        return 1
    project = _map(policy.get("Ledger"))
    if project.get("usage_enabled") is False:
        print("ok: usage telemetry disabled (repo Ledger policy)")
        return 0

    def bound(key, user, default):
        local = user if _POSITIVE_INT(user) else default
        return min(local, project.get(key, local))

    source_bytes = bound("usage_source_bytes", _preference(assets, "ledger.usage_source_bytes"), USAGE_SOURCE_BYTES)
    max_rows = bound("usage_max_rows", _preference(assets, "ledger.usage_max_rows"), USAGE_MAX_ROWS)
    module = _usage_module()
    bulk = (a.source == "claude" or a.sessions is not None or a.since is not None or a.map_from is not None
            or a.source == "t3" and a.run_id is None and a.input is not None)

    resolve_model = _usage_model_resolver(a, ap)
    live_seconds = _process_option({}, "usage_live_seconds", _preference(assets, "ledger.usage_live_seconds"),
                                   USAGE_LIVE_SECONDS, _NONNEGATIVE_INT)
    now = get_now(a.now)
    clock = (lambda: now.timestamp()) if a.now else (lambda: get_now().timestamp())
    counts = dict(files=0, oversized=0, invalid=0, undated=0, live=0)
    if a.skip_incomplete and not (a.map_from and a.source in module.DIRECTORY_SOURCES):
        _action("use --skip-incomplete with bulk Claude or Codex --map-from")
        return 1
    try:
        if a.ref:
            a.ref = _clean_ref(a.ref)
        board = _board_options(assets, policy)
        aliases = _repo_aliases(assets)
        attribution = _usage_attribution(_plans_dir(a, ap), a.source, board, aliases)
        mapped_attribution = (_usage_attribution(_plans_dir(a, ap), "t3", board, aliases)
                              if a.map_from and a.source in module.DIRECTORY_SOURCES else None)
        entries = (module.bulk_entries(a, source_bytes, resolve_model, attribution, counts, mapped_attribution,
                                       clock=clock, live_seconds=live_seconds) if bulk
                   else ((module.prepare(a, source_bytes, resolve_model, attribution,
                                         _log_repo(None, aliases, root) if a.repo else None), False),))
        provider = _native_usage_provider(assets, a.source, a.input or a.sessions)
        if provider:
            entries = (({**entry, "provider": entry.get("provider", provider)}
                        if "service_tier" in entry else entry, mapped) for entry, mapped in entries)
        added, already_recorded, input_duplicates, matched, unknown, over_limit = _append_usage(
            a.ledger or def_ledger(ap), entries, max_rows, now.isoformat(timespec="seconds"))
    except module.UsageError as exc:
        _action(str(exc))
        return 1
    except (OSError, ValueError):
        _action("restore catalog, plans and ledger access, then retry usage")
        return 1
    if bulk:
        duplicates = already_recorded if a.map_from else already_recorded + input_duplicates
        summary = [f"{added} recorded", f"{duplicates} already recorded"]
        if a.map_from:
            summary.extend((f"{matched} matched to plan threads", f"{unknown} unknown"))
            if input_duplicates:
                summary.append(f"{input_duplicates} duplicate input row(s) skipped")
        incomplete = counts["files"] and not a.skip_incomplete
        file_label = "incomplete file(s) skipped" if a.skip_incomplete else "incomplete file(s)"
        for key, label in (("live", "live file(s)"), ("files", file_label), ("oversized", "oversized file(s) skipped"),
                           ("invalid", "invalid ID(s)"),
                           ("undated", "without a response timestamp" if a.source == "claude" else "without a terminal timestamp")):
            if counts[key]:
                summary.append(f"{counts[key]} {label}")
        if a.skip_incomplete and counts["files"]:
            summary.append("skipped files may hide ambiguous matches")
        print("usage: " + ", ".join(summary))
    if over_limit and not a.map_from:
        _action("usage row limit reached; review preferences.ledger.usage_max_rows and repo Ledger policy")
        return 1
    if bulk:
        fixes = []
        if incomplete:
            label = "Claude session" if a.source == "claude" else "Codex rollout"
            fixes.append("incomplete files suppress inferred matches" if a.map_from else f"restore readable {label} JSONL")
        if counts["oversized"]:
            fixes.append("raise preferences.ledger.usage_source_bytes and any lower repo Ledger limit")
        if over_limit:
            fixes.append("review preferences.ledger.usage_max_rows and repo Ledger policy (usage row limit reached)")
        if a.map_from and (fixes or already_recorded):
            reasons = ", ".join(fixes)
            if already_recorded:
                reasons += ("; " if reasons else "") + "already-recorded rows keep their first attribution"
            _action(f"{reasons}; re-import into a fresh ledger with {_usage_replay(a, a.skip_incomplete or incomplete)}")
        else:
            _action(" and ".join(fixes) + ", then retry usage" if fixes else "none")
        return int(bool(incomplete or over_limit))
    else:
        print("ok: usage recorded" if added else "ok: usage already recorded")
    return 0


def _usage_model_resolver(a, assets_path):
    @lru_cache(maxsize=1)
    def catalog_resolver():
        return _catalog_model_resolver(load_catalog_with_local(a.catalog or DEF_CATALOG, assets_path))

    @lru_cache(maxsize=None)
    def resolve_model(model):
        resolved, _ = catalog_resolver()(model)
        return resolved or {}

    return resolve_model


def _quality_recapture(a, rows, lines):
    sources = {row.get("source") for row in rows if isinstance(row.get("source"), str)}
    defaults = {
        "claude": "--from claude",
        "codex": '--from codex --sessions "${CODEX_HOME:-$HOME/.codex}/sessions"',
        "t3": '--from t3 --input "${AO_USAGE_T3_INPUT:?set AO_USAGE_T3_INPUT to your T3 export}"',
    }
    source = next(iter(sources)) if len(sources) == 1 else None
    command = _orch_command(a, "usage", preserve=("assets", "catalog", "plans_dir"),
                            executable=("python3", os.path.join(HERE, "orch.py")))
    lines.append("note: set -- to reuse the original capture flags, including --map-from when needed")
    if source in defaults:
        lines.append(f'run: if [ "$#" -eq 0 ]; then set -- {defaults[source]}; fi')
    lines.append(f'run: usage_ledger=$(mktemp) && {command} "$@" --ledger "$usage_ledger"')
    return 'recapture in a fresh ledger with the command above, then report on "$usage_ledger"'


def _flag_unapproved_fast(assets, policy):
    return _process_option(_map(policy.get("Usage")), "flag_unapproved_fast",
                           _preference(assets, "usage.flag_unapproved_fast"), True, _BOOL)


def _print_tier_actions(actions, *, then=None):
    actions = list(dict.fromkeys(actions))
    if len(actions) == 1:
        decision = actions[0]
        if then and len(f"action: {decision}; then {then}") > PLAN_LINE_MAX:
            print("next: " + then)
            then = None
        _action(decision + (f"; then {then}" if then else ""))
    else:
        for line in _capped(["note: " + action for action in actions]):
            print(line)
        if then:
            print("next: " + then)
        _action("apply the service-tier changes listed above" + ("; then follow the next step" if then else ""))


def _usage_rows(ledger, role=None, ref=None):
    return (row for _, row in _ledger_entries(ledger) if row.get("event") == "usage"
            and (role is None or row.get("role") == role) and (ref is None or _ledger_ref_key(row.get("ref")) == ref))


def _tier_run_actions(rows, ledger, catalog, assets, now, *, active, history=False, repo=None):
    module = _usage_module()
    observations, latest = {}, {}
    for row in rows:
        thread, tier = row.get("tier_thread"), row.get("service_tier")
        if not (isinstance(thread, str) and module.RUN_ID.fullmatch(thread)
                and isinstance(tier, str) and tier.strip()):
            continue
        if not history and thread not in active:
            continue
        observed = (module._stamp(row.get("observed_at")) or module._stamp(row.get("tier_observed_at"))
                    or _ts(row) or now)
        if thread not in latest or observed >= latest[thread][0]:
            latest[thread] = (observed, row)
        if history:
            observations[len(observations)] = (observed, row)

    resolve_model = _catalog_model_resolver(catalog)

    def context(row):
        source = row.get("source")
        backend = source if source in ("codex", "claude") else None
        provider = row.get("provider")
        family = None
        if isinstance(provider, str) and POOL_ID.fullmatch(provider):
            providers = [provider]
            if source == "t3" and not _provider_config(assets, provider):
                driver = row.get("provider_driver")
                if isinstance(driver, str):
                    backend = driver
                model = row.get("model") or row.get("requested_model")
                if isinstance(model, str):
                    family = _map(resolve_model(model)[0]).get("family")
        elif backend:
            providers = [pool["id"] for pool in _native_tier_pools(assets, backend)]
        else:
            providers = []
        return providers, backend, family

    def is_fast(row, providers, backend, family):
        return bool(providers) and all(_is_fast_tier(catalog, assets, p, row["service_tier"],
                                                    backend=backend, family=family) for p in providers)

    actions, friction, affected = {}, {}, {}
    ambiguous = 0
    for observed, row in reversed(list((observations if history else latest).values())):
        thread = row["tier_thread"]
        tiers = context(row)
        if not is_fast(row, *tiers):
            continue
        providers = tiers[0]
        start = module._stamp(row.get("tier_observed_at"))
        # A grant that expires at the terminal event still covered the entire run.
        approval_time = observed - timedelta(microseconds=1) if start and start < observed else observed
        approved = [_fast_approved(catalog, assets, p, approval_time if history else now) for p in providers]
        if any(approved):
            ambiguous += not all(approved)
            continue
        key = module.thread_key(thread)
        affected[key] = affected.get(key, 0) + 1
        if key in friction:
            continue
        if thread in active:
            current = latest[thread][1]
            current_tiers = context(current)
            if (is_fast(current, *current_tiers)
                    and not any(_fast_approved(catalog, assets, p, now) for p in current_tiers[0])):
                actions[key] = f"switch {shlex.quote(thread)} to default; check the provider's default config"
        entry = {"event": "friction", "ts": now.isoformat(timespec="seconds"),
                 "category": "tool-economy", "severity": "P2", "failure_class": "unapproved-fast-tier",
                 "thread_key": key, "note": "Observed fast service tier without a matching active approval."}
        if label := (row.get("repo") or repo):
            entry["repo"] = label
        if isinstance(ref := row.get("ref"), str):
            entry["ref"] = _clean_ref(ref)
        friction[key] = entry
    if ambiguous:
        print(f"note: {ambiguous} fast run(s) have ambiguous provider approval")
    new = set()
    if friction:
        try:
            new = _append_tier_friction(ledger, friction)
        except (OSError, UnicodeError):
            print("note: restore ledger write access to record service-tier friction")
    if history:
        actions = {key: action for key, action in actions.items() if key in new}
        past = affected.keys() - actions.keys()
        if past:
            print(f"note: {sum(affected[key] for key in past)} past unapproved fast run(s) "
                  f"on {len(past)} thread(s)")
    return list(actions.values())


def _append_tier_friction(ledger, pending):
    ledger = os.path.realpath(ledger)
    os.makedirs(os.path.dirname(ledger), exist_ok=True)
    with _file_lock(ledger + ".lock"):
        seen = {row.get("thread_key") for _, row in _ledger_entries(ledger, strict=True)
                if row.get("event") == "friction" and row.get("failure_class") == "unapproved-fast-tier"
                and isinstance(row.get("thread_key"), str)}
        new = pending.keys() - seen
        if new:
            with open(ledger, "a", encoding="utf-8") as fh:
                fh.writelines(json.dumps(row, separators=(",", ":")) + "\n"
                              for key, row in pending.items() if key in new)
        return new


def _history_active_threads(pdir, options):
    active, closed = set(), set()
    with suppress(OSError, ValueError):
        active.update(_active_worker_ids(pdir, options))
    for _, snapshot in _snapshots(pdir, None, {}):
        for thread in (snapshot or {}).get("threads", ()):
            (closed if thread["state"] in _CLOSED_STATES else active).add(thread["id"])
    return active - closed


def _history_tier_actions(a, assets_path, ledger, rows):
    with suppress(OSError, ValueError, _AssetsReadError):
        assets = _assets_at(assets_path)
        policy = _project_options()
        if _flag_unapproved_fast(assets, policy):
            # Avoid loading a catalog for legacy ledgers with no tier observations.
            tiered = [row for row in rows if "service_tier" in row]
            if tiered:
                catalog = load_catalog_with_local(_opt_str(a, "catalog") or DEF_CATALOG, assets_path)
                pdir = _plans_dir(a, assets_path)
                active = _history_active_threads(pdir, _board_options(assets, policy))
                return _tier_run_actions(tiered, ledger, catalog, assets, get_now(_opt_str(a, "now")),
                                         active=active, history=True)
    return []


def _tick_tier_actions(a, assets_path, options, now, active, repo=None):
    assets, policy = options["tier_assets"], options["tier_policy"]
    catalog = load_catalog_with_local(_opt_str(a, "catalog") or DEF_CATALOG, assets_path)
    actions = _fast_default_actions(catalog, assets, now)
    if active and _flag_unapproved_fast(assets, policy):
        ledger = options["ledger"]
        actions.extend(_tier_run_actions(_usage_rows(ledger), ledger, catalog, assets, now, active=active, repo=repo))
    return actions


def _usage_history(a, ledger, role, last, assets_path):
    if a.context and role != "orchestrator":
        _action("use history --role orchestrator --context")
        return 1
    if a.by not in (None, "model") or a.context and a.by is not None or last is not None and last < 1:
        _action("use a positive --last and use --by model only with history --usage")
        return 1
    ref = _clean_ref(a.ref) if a.ref is not None else None
    event_override = getattr(a, "quality_events", None)
    event_override = event_override if isinstance(event_override, bool) else None
    module = _usage_module()
    rows, ref_repos, aliases = [], {}, {}

    def canonical_repo(repo):
        canonical = _alias_repo(repo, aliases)
        return canonical if canonical != "unknown" else None

    def ledger_rows():
        for _, row in _ledger_entries(ledger, strict=True):
            label = _ledger_ref_key(row.get("ref"))
            if label is not None and label != row["ref"]:
                row = {**row, "ref": label}
            if a.context and label and (repo := canonical_repo(row.get("repo"))):
                ref_repos.setdefault(label, set()).add(repo)
            if row.get("event") == "usage":
                if (role is None or row.get("role") == role) and (ref is None or label == ref):
                    rows.append(row)
            else:
                yield row

    try:
        if a.context:
            assets = _assets_at(assets_path)
            aliases = _repo_aliases(assets)
            mapping = _process_option({}, "quality_signals", _preference(assets, "history.quality_signals"),
                                      module.QUALITY_SIGNALS, module.valid_quality_signals)
            events = list(module.quality_events(ledger_rows(), mapping))
        else:
            for _ in ledger_rows():
                pass
    except (OSError, UnicodeError, _AssetsReadError):
        _action("restore read access to the ledger and assets and retry history")
        return 1
    rows = rows[-last:] if last else rows
    if a.context and rows:
        try:
            ratio = _process_option({}, "context_unknown_window_ratio",
                                    _preference(assets, "ledger.context_unknown_window_ratio"),
                                    CONTEXT_UNKNOWN_WINDOW_RATIO, _RATIO)
            window = _process_option({}, "quality_window_minutes", _preference(assets, "history.quality_window_minutes"),
                                     module.QUALITY_WINDOW_MINUTES, _POSITIVE_INT)
            minimum = _process_option({}, "quality_min_turns", _preference(assets, "history.quality_min_turns"),
                                      module.QUALITY_MIN_TURNS, _POSITIVE_INT)
            owners = _quality_item_owners(_plans_dir(a, assets_path), _board_options(assets, {}),
                                           canonical_repo, ref_repos) if events else {}
            event_view = _process_option({}, "quality_events", _preference(assets, "history.quality_events"), False, _BOOL)
            if event_override is not None:
                event_view = event_override
            lines, warn, model, missing, unlinked = module.context_report(
                rows, a.hide_amounts, _capped, _usage_model_resolver(a, assets_path), ratio,
                events=events, now=get_now(a.now), window_minutes=window, minimum=minimum,
                canonical_repo=canonical_repo, ref_repos=ref_repos, owners=owners, enabled=set(mapping.values()),
                event_view=event_view)
        except (OSError, ValueError, _AssetsReadError):
            _action("restore access to the catalog, plans and assets, then retry history --context")
            return 1
        closing = lines.pop()
        if warn and model:
            local = os.path.join(os.path.dirname(os.path.abspath(assets_path)), "catalog.local.yaml")
            lines.append(f"note: add context_window for {model} in {shlex.quote(local)}")
        if warn and not model:
            lines.append("note: cannot bucket rows without a model or stored window; recapture with the effective model")
        if missing and unlinked == len(rows):
            closing = "action: " + _quality_recapture(a, rows, lines)
        elif missing:
            names = ", ".join(missing)
            lines.append(f"note: no eligible events for {names}; see preferences.history.quality_signals")
            closing = (f"action: log configured events with review-round, escalate or log, or enable "
                       f"preferences.ledger.usage_enabled for claims; capture {minimum} new eligible turns per bucket")
        elif warn and model:
            event_flags = () if event_override is None else ("--quality-events" if event_override else "--no-quality-events",)
            command = _orch_command(a, "history", "--role", role, "--context",
                                    *(("--hide-amounts",) if a.hide_amounts else ()),
                                    *event_flags,
                                    *(("--last", last) if last else ()),
                                    preserve=("ledger", "assets", "catalog", "ref", "plans_dir"),
                                    executable=("python3", os.path.join(HERE, "orch.py")))
            lines.append("run: " + command)
            closing = "action: update the local catalog as above, then run the report command"
        elif warn:
            closing = "action: recapture model-less turns with usage --model when the source omits the effective model"
        lines.append(closing)
    else:
        lines = module.report(rows, a.hide_amounts, _capped, by=a.by)
    actions = _history_tier_actions(a, assets_path, ledger, rows)
    if actions:
        closing = lines.pop()
        for line in lines:
            print(line)
        _print_tier_actions(actions, then=closing.removeprefix("action: ") if closing.startswith("action: ") else None)
    else:
        for line in lines:
            print(line)
    return 0


def history_cmd(a):
    _begin(a)
    ap = _opt_str(a, "assets") or def_assets()
    with suppress(_AssetsReadError, ValueError):
        errors = list(_provider_choice_errors(ap, _read_assets(ap)))
        for error in errors:
            print(f"warning: {error}")
        if errors:
            print(f"note: fix {ap} and rerun")
    return _history_report(a, ap)


def _history_report(a, ap):
    ledger_path = _opt_str(a, "ledger") or def_ledger(ap)
    want = _clean_ref(_opt_str(a, "ref")) if _opt_str(a, "ref") else None
    last = _opt_int(a, "last")
    want_role = _opt_str(a, "role")
    if isinstance(getattr(a, "quality_events", None), bool) and not _opt_bool(a, "context"):
        _action("use --quality-events or --no-quality-events with history --context")
        return 1
    if _opt_bool(a, "gates"):
        if last is not None or want_role or _opt_bool(a, "hide_amounts") or _opt_str(a, "by") is not None:
            _action("use history --gates with optional --since, --repo, or --ref")
            return 1
        return _gate_history(a, ledger_path, ap)
    if _opt_str(a, "since") is not None or _opt_str(a, "repo") is not None:
        _action("use --since and --repo with history --gates")
        return 1
    if _opt_bool(a, "usage") or _opt_bool(a, "context"):
        return _usage_history(a, ledger_path, want_role, last, ap)
    if _opt_bool(a, "hide_amounts"):
        _action("use --hide-amounts with history --usage or --context")
        return 1
    if _opt_str(a, "by") is not None:
        return history_by(a, ledger_path, ap, want_role)
    runs, unreferenced = read_ledger_refs(ledger_path, want=want)
    try:
        assets = _read_assets(ap)
    except (_AssetsReadError, OSError, ValueError):
        assets = {}
    pending = {}  # cleaned ref -> that ref's follow-ups still in assets
    for fu in (assets or {}).get("followups") or []:
        if isinstance(fu, dict) and fu.get("ref") is not None:
            pending.setdefault(_clean_ref(str(fu["ref"])), []).append(fu)
    keys = sorted(runs, key=lambda k: runs[k]["pos"], reverse=True)  # (ref, role), most recent first
    if want_role:
        keys = [k for k in keys if k[1] == want_role]
    if last is not None:  # the N most recent refs, with every role line of each
        keep = set(list(dict.fromkeys(ref for ref, _ in keys))[: max(last, 0)])
        keys = [k for k in keys if k[0] in keep]
    shown = set()  # refs whose pending follow-ups are listed (once, on the ref's most recent line)
    reviewer_refs = {r for r, ro in runs if ro == "reviewer"}
    lines = []
    for ref, role in keys:
        fus = pending.get(ref) if ref not in shown else None
        shown.add(ref)
        lines.append(history_line(ref, runs[(ref, role)], fus, role, has_reviewer=ref in reviewer_refs))
    logged = {k[0] for k in runs}
    for ref in sorted(pending):  # follow-ups whose item has no ledger entry
        if ref not in logged and (not want or ref == want) and last is None and not want_role:
            shown.add(ref)
            lines.append(f"{ref}: no ledger entry; pending " + ", ".join(str(fu.get("kind", "review")) for fu in pending[ref]))
    usage_rows = _usage_rows(ledger_path, want_role, want)
    if want or last is not None:
        usage_rows = list(usage_rows)
    if last is not None:
        usage_rows = usage_rows[-last:] if last > 0 else ()
    actions = _history_tier_actions(a, ap, ledger_path, usage_rows)
    if want and not (lines or usage_rows):
        print(f"error: no ledger entry or follow-up for ref {want}")
        print("error: 1 problem(s); action: rerun history without --ref to list the refs")
        return 1
    for line in _capped(lines):
        print(line)
    n_pending = sum(len(v) for k, v in pending.items() if k in shown)
    tail = f"ok: {len(shown)} ref(s); {n_pending} pending follow-up(s)"  # one line per ref and role
    if unreferenced and not want:
        tail += f"; {unreferenced} ledger entr{'y has' if unreferenced == 1 else 'ies have'} no ref (log with --ref to track them)"
    if actions:
        _print_tier_actions(actions)
    else:
        print(tail)
    return 0


def history_by(a, ledger_path, ap, role):
    """`history --role R --by model,effort`: per provider:model@effort of that role's attempts (a `select` starts one, as in
    read_ledger_refs), the items, rework rate, findings (and unflagged) averages, escalations away from it, and cost class."""
    if _opt_str(a, "by") != "model,effort" or not role:
        print("error: --by takes model,effort and needs --role" if role else "error: --by needs --role")
        print("error: 1 problem(s); action: rerun history with --role implementer|reviewer|orchestrator --by model,effort")
        return 1
    ignored = [f for f, on in (("--ref", bool(_opt_str(a, "ref"))), ("--last", _opt_int(a, "last") is not None)) if on]
    if ignored:
        print(f"note: ignored with --by: {', '.join(ignored)}")
    catalog = load_catalog_with_local(_opt_str(a, "catalog") or DEF_CATALOG, ap)

    shown = {}  # group key -> the most recent verbatim spelling
    names = _catalog_name_map(catalog)

    def combo(e, raw=None):
        if raw is None and role == "orchestrator" and _parse_pme(e.get("effective"), allow_unknown=True):
            raw = e["effective"]
        raw = raw or f"{e.get('provider') or '?'}:{e.get('model') or '?'}@{e.get('effort') or '?'}"
        k, disp = _canon_pme(raw, catalog, key=True), _canon_pme(raw, catalog)
        if not k:
            pair, sep, eff = raw.strip().rpartition("@")
            prov, psep, mid = (pair if sep else raw).partition(":")
            prov, mid = prov.strip() or "?", (mid.strip() if psep else "") or "?"
            eff = (eff.strip().lower() if sep else "") or "?"
            canon_mid = norm(names.get(norm(mid), mid)) if mid != "?" else "?"
            k = f"{norm(prov) if prov != '?' else '?'}:{canon_mid}@{eff}"
            disp = f"{prov}:{canon_mid}@{eff}"
        shown[k] = disp
        return k

    open_by_ref, attempts, escalations = {}, [], {}
    for _, e in _ledger_entries(ledger_path):
        ref, ev = e.get("ref"), e.get("event")
        if not isinstance(ref, str) or not ref.strip() or _entry_role(e) != role:
            continue
        if ev == "escalate" and isinstance(e.get("from"), str):
            k = combo(e, e["from"])
            escalations[k] = escalations.get(k, 0) + 1
        elif ev in ("select", "complete"):
            ref = _clean_ref(ref)
            if ev == "select" or ref not in open_by_ref:
                open_by_ref[ref] = {"ref": ref}
                attempts.append(open_by_ref[ref])
                open_by_ref[ref]["key"] = combo(e)
            open_by_ref[ref][ev] = e
    stats = {}
    new = lambda: {"refs": set(), "done": 0, "rework": 0, "findings": [], "unflagged": []}  # noqa: E731
    for at in attempts:
        st = stats.setdefault(at["key"], new())
        st["refs"].add(at["ref"])
        done = at.get("complete") or {}
        if done.get("outcome") in ("ok", "rework"):  # the rework rate compares finished work only
            st["done"] += 1
            st["rework"] += done["outcome"] == "rework"
        for k in ("findings", "unflagged"):
            if _is_int(done.get(k)):
                st[k].append(done[k])
    for k in escalations:
        stats.setdefault(k, new())
    avg = lambda xs: f"{sum(xs) / len(xs):.1f}" if xs else "n/a"  # noqa: E731
    lines = []
    for k in sorted(stats, key=lambda k: (-len(stats[k]["refs"]), k)):
        st, m = stats[k], _rung_model(catalog, k.partition(":")[2].rpartition("@")[0])
        parts = [f"{len(st['refs'])} item(s)", "rework " + (f"{round(100 * st['rework'] / st['done'])}%" if st["done"] else "n/a"),
                 f"findings avg {avg(st['findings'])}"]
        if role == "orchestrator":
            parts.append(f"unflagged avg {avg(st['unflagged'])}")
        parts += [f"escalations {escalations.get(k, 0)}", f"cost {(m or {}).get('cost') or '?'}"]
        lines.append(f"{shown.get(k, k)}: " + "; ".join(parts))
    for line in _capped(lines):
        print(line)
    if actions := _history_tier_actions(a, ap, ledger_path, _usage_rows(ledger_path, role)):
        _print_tier_actions(actions)
    else:
        print(f"ok: {len(lines)} combination(s) for role {role}")
    return 0


# ---------- quality escalation (references/escalation.md) ----------
def _rung_score(m, eff):
    """Catalog score of model `m` at effort `eff`, or None: an unrated rung's score is unknown, never 0."""
    v = ((m or {}).get("scores") or {}).get(eff)
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _effort_step(usable, current, m_cur, cur_sc, max_effort=None, floor=0):
    """The next higher rated non-emergency effort (<= max_effort) of the current pair, when that pair is in `usable`, scoring
    above `cur_sc` (any rated score when `cur_sc` is unknown) and meeting `floor`; None otherwise."""
    prov, mid, eff = current
    offers = [c for c in usable if c["provider"].casefold() == prov.casefold() and c["model"]["id"] == m_cur["id"]]
    matching = [c for c in offers if _harness_mid(c) == mid]
    cur_c = next((c for c in matching if c["provider"] == prov), matching[0] if matching else None)
    if cur_c is None and len(offers) == 1 and "/" not in mid and ":" not in mid:
        cur_c = offers[0]
    hit = next(((e, v) for e, v in _rated_efforts(m_cur, cur_c["blocked_efforts"], max_effort=max_effort)
                if EFFORT_ORDER.get(e, 99) > EFFORT_ORDER.get(eff, 99) and v >= floor and (cur_sc is None or v > cur_sc)), None) if cur_c else None
    return {**cur_c, "effort": hit[0], "score": hit[1], "from_score": cur_sc} if hit else None


def escalation_target(catalog, assets, avail, floors, tier, now, current, exclude_model=None):
    """Next worker rung above `current` `(provider, model, effort)`, or None. (1) The same model's next higher rated effort
    meeting `floors[tier]` and scoring higher, while usable (skipped for a reviewer on `exclude_model`).
    (2) Only when the current score is known: a tier-meeting model scoring strictly higher in `candidates()` order (same
    provider first), or for a reviewer in the reviewer fallback order (tier-meeting different/same family, then below-tier
    effort step or different/same family only when no tier-meeting candidate exists), never the implementer's."""
    m_cur = _rung_model(catalog, current[1])
    if not m_cur:
        return None
    cur_sc, floor = _rung_score(m_cur, current[2]), floors[tier]
    usable, _, _ = candidates(catalog, assets, avail, 0, floors, now, pick_top=True, task_floor=floor)
    can_step = not (exclude_model and m_cur["id"] == exclude_model["id"])
    if can_step:
        step = _effort_step(usable, current, m_cur, cur_sc, floor=floor)
        if step:
            return step
    keep = lambda c: not (norm(c["provider"]) == norm(current[0]) and c["model"]["id"] == m_cur["id"]) and not (  # noqa: E731
        exclude_model and c["model"]["id"] == exclude_model["id"])
    meet = [c for c in sorted(candidates(catalog, assets, avail, floor, floors, now)[0], key=lambda c: c["key"]) if keep(c)]
    if cur_sc is None:
        if exclude_model and can_step and not meet:
            return _effort_step(usable, current, m_cur, None, floor=0)
        return None

    def up(c, start):
        emerg = c["blocked_efforts"]
        hit = next(((e, v) for e, v in _rated_efforts(c["model"], emerg) if EFFORT_ORDER.get(e, 99) >= start and v > cur_sc), None)
        return {**c, "effort": hit[0], "score": hit[1], "from_score": cur_sc} if hit else None

    if exclude_model:
        diff = lambda c: c["model"]["family"] != exclude_model["family"]  # noqa: E731
        hit = next((t for pred in (diff, lambda c: not diff(c)) for c in meet if pred(c)
                    for t in [up(c, EFFORT_ORDER.get(c["effort"], 99))] if t), None)
        if hit or meet:
            return hit
        if can_step:
            step = _effort_step(usable, current, m_cur, cur_sc, floor=0)
            if step:
                return step
        below = [c for c in sorted(usable, key=lambda c: (-c["score"], c["key"])) if keep(c)]
        return next((t for pred in (diff, lambda c: not diff(c)) for c in below if pred(c)
                     for t in [up(c, 0)] if t), None)
    ups = [t for c in meet for t in [up(c, EFFORT_ORDER.get(c["effort"], 99))] if t]
    return next((c for c in ups if norm(c["provider"]) == norm(current[0])), ups[0] if ups else None)


def _emergency_higher(catalog, assets, avail, now, cur_sc, exclude_model=None):
    """`provider:model@effort` of an offered model in a usable pool that beats `cur_sc` only at an emergency effort, or of an
    emergency model (`@<effort>` when unrated); None when there is none."""
    resolve = _catalog_model_resolver(catalog)
    for pair in avail:
        prov, _, mid = pair.partition(":")
        p, st, _ = provider_state(assets, prov, now)
        m, _, _ = _resolve_offer_model(resolve, mid, p)
        if not m or st == "exhausted" or p.get("pay_per_use") or p.get("policy") == "avoid" or (exclude_model and m["id"] == exclude_model["id"]):
            continue
        g = model_group(p, mid, m)
        if g is not None and (group_state(g, now)[0] == "exhausted" or _locked(g, mid, m, now)):
            continue
        allowed, emerg = _emergency_access(catalog, assets, m, prov, now)
        em_model = not allowed
        nums = [(e, v) for e, v in (m.get("scores") or {}).items() if (em_model or e in emerg) and isinstance(v, (int, float)) and not isinstance(v, bool)]
        hit = next((e for e, v in nums if v > cur_sc), "<effort>" if em_model and not nums else None)
        if hit:
            return f"{prov}:{mid.strip()}@{hit}"
    return None


def _orchestrator_escalation(catalog, assets, avail, floors, coord, now, current, m_cur, cur_sc):
    """`(rung, cross_provider, notes)`: with an unknown current score only the same model's next higher rated effort (<=
    max_effort, meeting the tier floor); for explicit ladders search all surviving entries (same provider first); for auto
    ladders take the effort step first, then every usable tier-meeting same-provider candidate in rank order (no slice),
    then other-provider tier-meeting candidates in rank order."""
    oprefs, _ = _orchestrator_prefs(assets)
    tier, max_effort = oprefs["tiers"][coord], oprefs["max_effort"]
    floor, prov = floors[tier], current[0]
    if cur_sc is None:
        usable, notes, _ = candidates(catalog, assets, avail, 0, floors, now, pick_top=True, max_effort=max_effort, exclude_coordinator=True)
        return _effort_step(usable, current, m_cur, None, max_effort=max_effort, floor=floor), False, notes
    if oprefs["ladder"] != "auto":
        surviving, exp_notes = _eval_explicit_ladder(oprefs["ladder"], catalog, assets, avail, tier, floor, floors, max_effort, now)
        if surviving:
            same_ok = lambda r: not (r["model"]["id"] == m_cur["id"] and EFFORT_ORDER.get(r["effort"], 99) <= EFFORT_ORDER.get(current[2], 99))  # noqa: E731
            hit = next((r for r in surviving if norm(r["provider"]) == norm(prov) and r["score"] > cur_sc and same_ok(r)), None)
            if hit:
                return hit, False, []
            hit = next((r for r in surviving if norm(r["provider"]) != norm(prov) and r["score"] > cur_sc), None)
            return hit, True, exp_notes
    usable, _, _ = candidates(catalog, assets, avail, 0, floors, now, pick_top=True, max_effort=max_effort, exclude_coordinator=True)
    step = _effort_step(usable, current, m_cur, cur_sc, max_effort=max_effort, floor=floor)
    if step:
        return step, False, []
    cands, notes, _ = candidates(catalog, assets, avail, floor, floors, now, max_effort=max_effort, exclude_coordinator=True)
    cands.sort(key=lambda c: c["key"])

    def up(c):
        emerg = c["blocked_efforts"]
        hit = next(((e, v) for e, v in _rated_efforts(c["model"], emerg, max_effort=max_effort) if v >= floor and v > cur_sc), None)
        return {**c, "effort": hit[0], "score": hit[1], "from_score": cur_sc} if hit else None

    own = next((t for c in cands if norm(c["provider"]) == norm(prov) and c["model"]["id"] != m_cur["id"] for t in [up(c)] if t), None)
    if own:
        return own, False, []
    other = next((t for c in cands if norm(c["provider"]) != norm(prov) for t in [up(c)] if t), None)
    return other, True, notes


def escalate_cmd(a):
    """Quality escalation for any role: on rework, too many findings, or a child's `STATUS: ESCALATE`, the next rung strictly
    above --current (effort, then model; never down), capped per item and role, logged with its cause. An ask (unknown
    score, emergency-only, orchestrator provider switch) logs only on the rerun with --approved --to."""
    _begin(a)
    now = get_now(_opt_str(a, "now"))
    ap = _opt_str(a, "assets") or def_assets()
    catalog = load_catalog_with_local(_opt_str(a, "catalog") or DEF_CATALOG, ap)
    assets = _assets_at(ap, validate=True) if os.path.exists(ap) else None
    floors = {**FLOORS, **(_preference(assets, "tier_floors") or {})}
    role, cause, findings = _opt_str(a, "role") or "implementer", _opt_str(a, "cause"), _opt_int(a, "findings")
    approved, to_raw = _opt_bool(a, "approved"), _opt_str(a, "to")

    def fix(problem, what):
        print("error: " + problem)
        _action(f"fix {what} and rerun escalate")
        return 1

    avail = [x.strip() for x in (_opt_str(a, "available") or "").split(",") if x.strip()]
    bad = bad_available_entries(avail, catalog)
    if bad:
        return fix("--available entries are not provider:model: " + ", ".join(_capped([_show_entry(x) for x in bad])),
                   "--available (comma-separated <provider>:<model-id> pairs as discovery lists them)")
    cur_raw = _opt_str(a, "current") or ""
    cur = _parse_pme(cur_raw, allow_slash=True)
    resolve = _catalog_model_resolver(catalog)
    m_cur = resolve(cur[1])[0] if cur else None
    if not m_cur:
        return fix("--current is not a catalog provider:model@effort", "--current (provider:model@effort, as log --requested takes it)")
    ref = _opt_str(a, "ref")
    if role not in VALID_ROLES or cause not in VALID_CAUSES or not ref:
        return fix("--role, --cause and --ref are required", "--role implementer|reviewer|orchestrator, --cause rework|findings|status and --ref ITEM")
    if cause == "findings" and findings is None:
        return fix("--findings N is required for --cause findings", "--findings (required for --cause findings)")
    to = _parse_pme(to_raw, allow_slash=True) if to_raw else None
    m_to = resolve(to[1])[0] if to else None
    if approved != bool(to_raw) or (to_raw and not m_to):
        return fix("--approved and --to (a catalog provider:model@effort) go together", "--approved --to <provider:model@effort> (the rung the user approved)")
    impl = None
    if role == "orchestrator":
        coord = _opt_int(a, "coordination")
        if coord not in (0, 1, 2):
            return fix("--coordination 0|1|2 is required for --role orchestrator", "--coordination (0|1|2 required for --role orchestrator)")
    else:
        complexity, risk = _opt_str(a, "complexity"), _opt_str(a, "risk")
        if complexity not in TIER or risk not in ("low", "medium", "high"):
            return fix(f"--complexity and --risk are required for --role {role}", f"--complexity/--risk (required for --role {role})")
        tier = TIER[complexity][risk]
        if role == "reviewer":
            tier = reviewer_tier(tier, risk)
            impl = resolve_implementer(catalog, _opt_str(a, "implementer") or "")
            if not impl:
                return fix("--implementer (the implementing model) is required for --role reviewer and must be in the catalog",
                           "--implementer (required for --role reviewer; the implementing <model-id>)")
    cur_offer, ambiguous = _match_catalog_offer(avail, resolve, cur[0], cur[1])
    if ambiguous:
        return fix("--current pair is ambiguous", "--current (an exact provider:model@effort from --available)")
    if cur_offer is None:
        return fix("--current does not match current discovery", "--current or run select with current discovery")
    provider, _, raw_mid = cur_offer.partition(":")
    cur = (provider, raw_mid.strip(), cur[2])
    here = _offer_ref(*cur)
    cur_sc = _rung_score(m_cur, cur[2])
    to_offer = None
    if m_to:
        to_offer, ambiguous = _match_catalog_offer(avail, resolve, to[0], to[1])
        if not to_offer:
            reason = "is ambiguous" if ambiguous else "does not match current discovery"
            return fix(f"--to pair {reason}", "--to (an exact provider:model@effort from --available)")
        to_sc = _rung_score(m_to, to[2])
        if cur_sc is not None and to_sc is not None and to_sc <= cur_sc:
            return fix(f"--to scores {to_sc}, not above the current {cur_sc}", "--to (a rung scoring above --current)")
        if m_to["id"] == m_cur["id"] and EFFORT_ORDER[to[2]] <= EFFORT_ORDER[cur[2]]:
            return fix("--to is the current model at the same or a lower effort", "--to (a higher effort or another model)")
        target_provider, _, target_mid = to_offer.partition(":")
        pool, _, _ = provider_state(assets, target_provider, now)
        if _resolve_offer_model(resolve, target_mid, pool)[0] is None:
            return fix(f"--to pair {to_offer} needs a provider entry in assets.yaml", "assets.yaml and --to")
        if impl and m_to["id"] == impl["id"]:
            return fix("--to is the implementer's model", "--to (a model other than the implementer's)")
    cross_role = {"implementer": ("coordination", "implementer"), "reviewer": ("coordination",), "orchestrator": ("complexity", "risk", "implementer")}
    ignored = [f"--{k}" for k in cross_role[role] if (_opt_int(a, k) is not None if k == "coordination" else _opt_str(a, k))]
    if ignored:
        print(f"note: ignored for --role {role}: {', '.join(ignored)}")

    oprefs, eprefs = _orchestrator_prefs(assets)[0], _escalation_prefs(assets)
    threshold = oprefs["unflagged_findings"] if role == "orchestrator" else eprefs["findings"]
    if cause == "findings" and findings < threshold:
        _action(f"no escalation (findings below threshold: {findings} < {threshold}); continue on {here}")
        return 0
    cap = oprefs["max_escalations"] if role == "orchestrator" else eprefs["max"]
    ref = _clean_ref(ref)
    ledger_path = _opt_str(a, "ledger") or def_ledger(ap)
    if role == "implementer" and cause == "status" and not approved:
        repo = _log_repo(None, _repo_aliases(assets), _default_repo_dir(_opt_str(a, "repo")))
        hours = _process_option({}, "early_handback_window_hours", _preference(assets, "select.early_handback_window_hours"),
                                EARLY_HANDBACK_WINDOW_HOURS)
        counts = _early_handbacks(ledger_path, resolve, now, hours, repo=repo, ref=ref)
        handbacks = counts.get(_handback_rung(resolve, here), 0)
        if handbacks == 1:
            _action(f"continue once on {here}; if it hands back early again, log the continued turn with a new --run-id and rerun escalate")
            return 0
        if handbacks > 1 and any(pair != cur_offer for pair in avail):
            _action(f"remove {cur_offer} from --available and rerun select --role implementer for the next candidate")
            return 0
    done = sum(1 for _, e in _ledger_entries(ledger_path)
               if e.get("event") == "escalate" and isinstance(e.get("ref"), str) and _clean_ref(e["ref"]) == ref and _entry_role(e) == role)
    if done >= cap:
        _action(f"escalation cap reached ({cap} of {cap}) for {ref}: report it to the user with the evidence")
        return 3

    rerun = "; once approved, rerun this escalate with --approved --to "
    if to_offer:
        target_ref = _offer_ref(target_provider, target_mid.strip(), to[2])
        target_canon = _canon_pme(f"{to_offer}@{to[2]}", catalog)
        cross = role == "orchestrator" and target_provider.casefold() != cur[0].casefold()
    else:
        if role == "orchestrator":
            target, cross, notes = _orchestrator_escalation(catalog, assets, avail, floors, coord, now, cur, m_cur, cur_sc)
            if cause == "findings" and cur_sc is not None and (target is None or cross):
                _action(f"no same-provider rung above {here}: continue on it "
                        "(the findings trigger asks for a provider switch only when the user requests one)")
                return 0
            ask = None
        else:
            target, cross = escalation_target(catalog, assets, avail, floors, tier, now, cur, exclude_model=impl), False
            notes = [] if target else candidates(catalog, assets, avail, floors[tier], floors, now)[1]
            ask = None if target or cur_sc is None else _emergency_higher(catalog, assets, avail, now, cur_sc, exclude_model=impl)
        if target:
            target_ref = _cand_ref(target)
            target_canon = _canon_pme(f"{target['pair']}@{target['effort']}", catalog)
            to_sc = _rung_score(target["model"], target["effort"])
            assert to_sc is not None and (to_sc > cur_sc if cur_sc is not None else target["model"]["id"] == m_cur["id"]
                                          and EFFORT_ORDER.get(target["effort"], 99) > EFFORT_ORDER.get(cur[2], 99)), "escalate never steps down"
            if cross:
                _action(f"ask the user once before switching the orchestrator's provider to {target_ref} (phase boundary only){rerun}{target_canon}")
                return 3
        else:
            _print_notes(notes)
            if cur_sc is None:
                _action(f"ask the user once (current rung {here} has no rated score, so no higher rung can be proven){rerun}<P:M@E>")
            elif ask:
                _action(f"ask the user once (only emergency models or efforts are higher: {ask}){rerun}{ask}")
            else:
                _action("no higher rung: report it to the user with the evidence")
                return 2
            return 3
    dry_run = _opt_bool(a, "dry_run")
    repo = None if dry_run else _log_repo(None, _repo_aliases(assets), _default_repo_dir(_opt_str(a, "repo")))
    if not dry_run and not repo:
        _action("set Repo-name in repo policy or rerun escalate from the target checkout")
        return 1
    print(f"escalate: {role} {here} -> {target_ref} (cause {cause}; escalation {done + 1} of {cap}{'; approved' if approved else ''})")
    if dry_run:
        print("note: dry run: nothing logged")
    else:
        entry = {"ts": now.isoformat(timespec="seconds"), "event": "escalate", "repo": repo, "role": role, "ref": ref,
                 "from": _canon_pme(f"{cur_offer}@{cur[2]}", catalog), "to": target_canon, "cause": cause}
        if findings is not None:
            entry["findings"] = findings
        if approved:
            entry["approved"] = True
        _append_ledger(ledger_path, entry)
        _detail(f"logged escalate ({repo}) -> {ledger_path}")
    _action(("at this phase boundary " if cross else "") + f"switch the {role} in place to {target_ref} "
            "(references/harnesses.md, Switch model in place) and continue; re-review after the change")
    return 0


_I = re.IGNORECASE
QUOTA_RE = re.compile(
    r"hit your (?:weekly|usage|daily|monthly|session)\b|(?:weekly|usage|daily|monthly|session) limit"
    r"|quota (?:reached|exceeded|limit)|rate[ _-]?limit|too many requests|try again (?:at|in)|resource[_ ]exhausted",
    _I,
)
INFRA_RE = re.compile(
    r"ETIMEDOUT|ECONNRESET|ECONNREFUSED|ENOTFOUND|EAI_AGAIN|socket hang up|TLS handshake timeout"
    r"|connection (?:reset|refused|timed out)|network is unreachable|(?:HTTP\S*|status(?: code)?|code)[ /:=]*50[234]\b|bad gateway|service unavailable"
    r"|gateway time-?out|runner (?:lost|preempted|shut ?down)|lost (?:communication|connection) with (?:the )?(?:server|runner)",
    _I,
)
CONTEXT_RE = re.compile(
    r"context[ _-]?(?:length|window|limit)|prompt is too long|maximum context|exceeds? the (?:maximum )?context"
    r"|max(?:imum)?[ _-]?turns|turn limit|too many tokens|token limit",
    _I,
)
TOOL_RE = re.compile(
    r"InputValidationError|tool[ _-]?use[ _-]?error|tool (?:error|call failed|execution failed)|invalid tool|unknown tool"
    r"|spawn\b.{0,80}\bENOENT|harness error",
    _I,
)


RERUN_ACTION_TEXT = (
    "rerun the failed job or command once (references/verification.md); "
    "if it fails again, diagnose it as a real failure"
)


def _parse_known(items):
    """`REGEX=>ACTION` strings -> [(compiled, regex_text, action)]; raises ValueError on a bad entry."""
    out = []
    for item in items or []:
        rx, sep, act = item.partition("=>")
        if not sep or not rx.strip() or not act.strip():
            raise ValueError(f"--known needs REGEX=>ACTION, got: {item}")
        act_text = " ".join(act.split())
        if act_text == "rerun":
            act_text = RERUN_ACTION_TEXT
        try:
            out.append((re.compile(rx.strip(), _I), rx.strip(), act_text))
        except re.error as exc:
            raise ValueError(f"--known regex {rx.strip()!r}: {exc}")
    return out


_REFUSAL_FIELD = re.compile(
    r'''(?<!\w)["']?(?:finish_?reason|stop_?reason|block_?reason|(?:error_?)?code|(?:error_?)?type)["']?\s*[:=]\s*'''
    r'''(?P<quote>["'])?(?P<value>[\w-]+)(?(quote)(?P=quote))(?=$|[\s,;)}\]])''',
    re.I,
)


def classify_failure(message, now, known=(), refusals=(), *, refusal_text=(), time_zone=None):
    """Return `(cls, known_hit, reset)`: class in VALID_FAILURE_CLASSES, the matching `--known` entry or None, reset datetime or None."""
    text = " ".join(message.split())
    values = [match["value"] for match in _REFUSAL_FIELD.finditer(text)]
    if any(rx.search(text) for rx in refusal_text) or (values and any(rx.fullmatch(value) for rx in refusals for value in values)):
        return "refusal", None, None
    for entry in known:
        if entry[0].search(text):
            return "infra", entry, None
    quota = QUOTA_RE.search(text)
    if quota or re.search(r"\bresets?\b", text, _I):
        reset = parse_reset(text, now, time_zone=time_zone)
        if reset is None and time_zone and message != text:
            reset = parse_reset(message, now, time_zone=time_zone)
        if quota or reset:
            return "quota", None, reset
    for cls, rx in (("context-cap", CONTEXT_RE), ("infra", INFRA_RE), ("tool", TOOL_RE)):
        if rx.search(text):
            return cls, None, None
    return "unknown", None, None


def prior_failures(ledger_path, ref):
    """Retry-counting failure classes logged for `ref`, oldest first (references/supervision.md).

    A completion with `outcome: ok` and no `failure_class` ends the item's cycle and restarts the count.
    """
    seen = []
    for _, e in _ledger_entries(ledger_path):
        if _ledger_ref_key(e.get("ref")) != ref or e.get("event") == "friction":
            continue
        if e.get("failure_class") in RETRY_CLASSES:
            seen.append(e["failure_class"])
        elif e.get("outcome") == "ok" and not e.get("failure_class"):
            seen = []
    return seen


def _refusal_selectors(catalog, assets, provider, model, now):
    """Return `(backend, harness family, model family)` for a refused provider instance; any may be None."""
    pool, _, _ = provider_state(assets, provider, now)
    backend = _map(_infer_probe(pool)).get("kind")
    entry = resolve_implementer(catalog, model) if model else None
    families = {"antigravity": "google", "claude": "anthropic", "claudeAgent": "anthropic", "codex": "openai"}
    family = families.get(backend) or next((f for prefix, f in families.items() if (provider or "").startswith(prefix)), None)
    return backend, family, _map(entry).get("family")


def _refusal_patterns(catalog, assets, provider, model, now, *, free_text=False):
    local = _preference(assets, "refusal.text_patterns") if free_text else _preference(assets, "refusal.patterns")
    sources = (_map(catalog.get("refusal_text_patterns" if free_text else "refusal_patterns")), _map(local))
    backend, family, model_family = _refusal_selectors(catalog, assets, provider, model, now)
    selectors = dict.fromkeys(("*", backend, family, model_family, provider))
    for source in sources:
        for key in selectors:
            values = source.get(key)
            for pattern in values if isinstance(values, list) else ():
                try:
                    yield re.compile(pattern, re.I if free_text else 0)
                except (re.error, TypeError):
                    continue


def _failure_evidence(message, text):
    line = next((line.strip() for line in message.splitlines() if line.strip()), "")
    excerpt = _handoff_text(_PROMPTISH.sub("<prompt redacted>", line), limit=None)
    excerpt = _PATHISH.sub("<path>", excerpt)
    excerpt = re.sub(r"(?<![\w.-])[\w.-]+(?:/[\w.-]+)+", "<path>", excerpt)
    return {"error_excerpt": _shown(excerpt, NOTE_MAX),
            "error_hash": hashlib.sha256(text.encode("utf-8", errors="surrogateescape")).hexdigest()}


def _refusal_options(assets, repo_dir):
    """Refusal policy: retries per instance, reword-first, and the family limit (repo `Refusal` overrides assets)."""
    project = _map(_project_options(repo_dir).get("Refusal"))
    return (_process_option(project, "retries", _preference(assets, "refusal.retries"), 1, _RETRY_COUNT),
            _process_option(project, "reword_first", _preference(assets, "refusal.reword_first"), True, _BOOL),
            _process_option(project, "max_families", _preference(assets, "refusal.max_families"), 2))


REFUSAL_COMMAND_CHARS = 200  # compact limit for the printed select command; --full prints it whole


def _refusal_select(a, role):
    """Tokens of the original `select` call from `failure --select`, or None when absent; ValueError when select rejects them."""
    raw = _opt_str(a, "select")
    if raw is None:
        return None
    try:
        tokens = shlex.split(raw)
    except ValueError as exc:
        raise ValueError(f"--select: {exc}")
    head = next((i for i, t in enumerate(tokens) if t.startswith("-")), len(tokens))
    if "select" in tokens[:head]:  # drop a leading `[python3 ]orch.py select` prefix; keep every argument as given
        tokens = tokens[tokens.index("select") + 1:]
    with redirect_stderr(io.StringIO()):
        try:
            build_parser().parse_args(["select", *tokens, "--role", role])
        except SystemExit:
            raise ValueError("--select must hold the original select arguments, including --available")
    return tokens


def _refusal_row_provider(row):
    """Provider instance a refusal row names, or None when the call gave none.

    Rows without `provider_given` predate it and stored the placeholder `unknown` for an omitted --provider.
    """
    value = row.get("provider")
    if not isinstance(value, str) or not value:
        return None
    given = row.get("provider_given")
    return value if given is True or (given is None and value != "unknown") else None


def _refusal_failure(a, path, repo_dir, assets, now, ref, evidence, family=None):
    repo = _log_repo(None, _repo_aliases(assets), root=repo_dir)
    role = _opt_str(a, "role") or DEFAULT_REFUSAL_ROLE
    provider, run = _opt_str(a, "provider"), _opt_str(a, "run_id")
    if not repo or (provider is not None and not RUN_ID.fullmatch(provider)) or (run and not RUN_ID.fullmatch(run)):
        _action("rerun failure with the target --repo, provider instance, and valid --run-id")
        return 1
    try:
        original = _refusal_select(a, role)
    except ValueError as exc:
        print(f"error: {exc}")
        _action("rerun failure with --select set to the arguments of the original select call")
        return 1
    limit, reword, max_families = _refusal_options(assets, repo_dir)
    model = _opt_str(a, "model")
    try:
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        with _file_lock(os.path.realpath(path) + ".refusals.lock"):
            # Retries count per provider instance; the family limit counts only families recorded on each row.
            # A run ID with a refusal row is idempotent: its decision is replayed from the ledger, never rewritten.
            attempts_by, refused, families, unattributed, replay = {}, set(), set(), 0, None
            for _, row in _ledger_entries(path, strict=True):
                if (row.get("repo"), _ledger_ref_key(row.get("ref")), _entry_role(row)) != (repo, ref, role):
                    continue
                if row.get("event") == "friction" and row.get("category") == "refusal":
                    other = _refusal_row_provider(row)
                    prior = attempts_by.get(other, 0)
                    attempts_by[other] = prior + 1
                    if other is not None:
                        refused.add(other)
                    legacy_blank = other is None and "provider_given" not in row  # never a family
                    if not legacy_blank and isinstance(row.get("family"), str) and row["family"]:
                        families.add(row["family"])
                    else:
                        unattributed += 1
                    if run and replay is None and run == row.get("run_id"):
                        replay = (other, prior, set(refused), set(families), unattributed)
                elif row.get("event") == "complete" and row.get("outcome") == "ok":
                    attempts_by, refused, families, unattributed = {}, set(), set(), 0
            if replay is not None:
                recorded_provider, attempts, refused, families, unattributed = replay
                if recorded_provider is not None and provider != recorded_provider:
                    print(f"error: run {run} already recorded for {recorded_provider}")
                    _action("rerun failure with a new --run-id")
                    return 1
            else:
                attempts = attempts_by.get(provider, 0)
                if provider is not None:
                    refused.add(provider)
                if family:
                    families.add(family)
                else:
                    unattributed += 1
            count = len(families)
            final = count >= max_families and (count > 1 or attempts >= limit)
            step = "stop" if final else "retry" if attempts < limit else "switch"
            if replay is None:
                row = {"event": "friction", "ts": now.isoformat(timespec="seconds"), "repo": repo, "ref": ref,
                       "category": "refusal", "severity": "P2", "role": role, "provider": provider,
                       "provider_given": provider is not None, "run_id": run,
                       "note": f"provider refused the task; next: {step}", "failure_class": "refusal", **evidence}
                _append_ledger(path, {**row, **({"model": model} if model else {}), **({"family": family} if family else {})})
    except (OSError, UnicodeError):
        _action("restore ledger access and rerun failure to determine whether a retry remains")
        return 1
    _failure_log_hint("failed", "refusal", f" --ref {ref} --role {role}")
    _detail(f"class: refusal; earlier refusals on this instance: {attempts}/{limit}; families refused: {count}/{max_families}"
            + (f"; unattributed refusals: {unattributed}" if unattributed else ""))
    if step == "stop":
        _action(f"stop this task and report the refusals from {count} families to the owner with each provider and excerpt; "
                "do not switch providers again")
    elif step == "retry":
        where = ("in a fresh child with a short brief, not in the blocked thread" if getattr(a, "long_running", False)
                 else "in the same thread")
        brief = ("reword the brief to state the task's real, legitimate purpose plainly, describing the same work "
                 "accurately without hiding or changing it" if reword else "repeat the same brief")
        _action(f"retry on the same provider instance {where}: {brief}; use the new attempt's --run-id if it refuses")
    else:
        excludes = "".join(" " + shlex.join(["--exclude-provider", p]) for p in sorted(refused))
        rerun = (f"run orch.py {shlex.join(['select', *original, '--role', role])}{excludes}" if original is not None
                 else f"rerun the original orch.py select for this item with the same inputs plus --role {role}{excludes}")
        if not _FULL and len(rerun) > REFUSAL_COMMAND_CHARS:
            names = sorted(refused)
            rerun = ("rerun this failure call with the same --run-id and --full to print the select command excluding "
                     + ", ".join(names[:3]) + (f" {_more(len(names) - 3)}" if len(names) > 3 else ""))
        fresh = " in a fresh child with a short brief" if getattr(a, "long_running", False) else ""
        _action(f"{rerun}, then follow its action line to dispatch the candidate{fresh} with the same accurate brief; "
                "use the new attempt's --provider and --run-id if it refuses")
    return 0


def _owner_language(assets, policy, conversation):
    pref = _preference(assets, "owner_language")
    observed = conversation if _LANGUAGE(conversation) else "the owner's message language"
    return pref if _LANGUAGE(pref) else policy.get("Owner-language", observed)


def report_cmd(a):
    _begin(a)
    ap = _opt_str(a, "assets") or def_assets()
    assets = _assets_at(ap)
    repo_dir = os.path.expanduser(a.repo) if a.repo is not None else _default_repo_dir()
    if not os.path.isdir(repo_dir):
        _action("pass an existing reporting checkout with --repo")
        return 1
    policy = _project_options(repo_dir)
    if a.conversation_language is not None and not _LANGUAGE(a.conversation_language):
        _action("pass a language tag with --conversation-language")
        return 1
    language = _owner_language(assets, policy, a.conversation_language)
    opt = _preference(assets, "report_acks", False)
    acks = policy.get("Report-acks", opt if _BOOL(opt) else False)
    silent = a.kind == "no-reply" or (a.kind in ("ack", "resource-release") and not acks)
    repo = _log_repo(None, _repo_aliases(assets), root=repo_dir)
    if not repo or not RUN_ID.fullmatch(a.event):
        _action("pass a valid --event ID and a checkout with a canonical repo name")
        return 1
    now = get_now(_opt_str(a, "now"))
    try:
        item_hint, refresh_key = _report_item_hint(a, ap, assets, policy, now)
    except (OSError, UnicodeError):
        _action("restore access to the reporting plan")
        return 1
    except ValueError as exc:
        _action(str(exc))
        return 1
    path = _opt_str(a, "ledger") or def_ledger(ap)
    try:
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        with _file_lock(os.path.realpath(path) + ".reports.lock"):
            seen = refreshed = False
            for _, row in _ledger_entries(path, strict=True):
                if row.get("event") != "report":
                    continue
                seen |= row.get("repo") == repo and row.get("ref") == a.event
                refreshed |= bool(refresh_key and row.get("plan_refresh") == refresh_key)
                if seen and (not refresh_key or refreshed):
                    break
            if refresh_key and (seen or refreshed):
                item_hint = None
            if not seen:
                entry = {"event": "report", "ts": now.isoformat(timespec="seconds"),
                         "repo": repo, "ref": a.event, "kind": a.kind, "silent": silent}
                if item_hint and refresh_key:
                    entry["plan_refresh"] = refresh_key
                _append_ledger(path, entry)
    except (OSError, UnicodeError):
        _action("restore ledger access to record this reporting event")
        return 1
    report = None if seen or silent else f"report once in {language}"
    board_hint = None
    if report and a.kind == "update":
        board_hint = "run " + _orch_command(a, "board", "--mine", "<your-thread-id>",
                                            preserve=("available", "assets", "repo"))
    _action("; then ".join(filter(None, (item_hint, report, board_hint))) or "none")
    return 0


def _is_production_target(target, patterns):
    target = posixpath.normpath(target.replace("\\", "/"))
    for raw in patterns:
        pattern = posixpath.normpath(raw.replace("\\", "/"))
        if "/" in pattern and fnmatch.fnmatchcase(target, pattern):
            return True
        if "/" not in pattern and "/" not in target:
            if fnmatch.fnmatchcase(target.rstrip(".").lower(), pattern.rstrip(".").lower()):
                return True
    return False


def prod_check_cmd(a):
    _begin(a)
    repo_dir = os.path.expanduser(a.repo) if a.repo is not None else _default_repo_dir()
    gate = _Gate(a, "prod-check", a.target, root=repo_dir)
    if not os.path.isdir(repo_dir):
        return gate.hold("checkout-unreadable", "hold production changes; pass an existing checkout with --repo")
    incident = (a.active_incident or "").strip()
    if a.active_incident is not None and not incident:
        _action("provide the active incident ID with --active-incident or omit the flag")
        return 1
    until = _ts({"ts": a.observation_until}, require_offset=True)
    if a.observation_until is not None and not until:
        _action("pass an ISO timestamp with a UTC offset to --observation-until")
        return 1
    loaded = _load_repo_policy(repo_dir, check_fs=False)
    policy = {k: v for k, v in loaded["parsed"].items() if v is not None}
    if loaded["errors"]:
        return gate.hold("prod-policy", "repair repo policy with orch.py policy --check before classifying this target")
    gate.inputs = {"policy": policy.get("Prod", [])}
    if not _is_production_target(a.target, policy.get("Prod", [])):
        gate.passed()
        _action("apply the repository workflow for this target")
        return 0
    assets = _assets_at(_opt_str(a, "assets") or def_assets())
    mode = _process_choice(policy, "Prod-changes", _preference(assets, "prod_changes"), "delegate")
    window_override = _process_choice(policy, "Prod-window-override", _preference(assets, "prod_window_override"), "ask")
    now = get_now(_opt_str(a, "now"))
    gate.now, gate.assets = now, assets
    gate.inputs.update(mode=mode, window_override=window_override, landed=a.landed,
                       inside_window=bool(until and now < until), incident=incident, until=a.observation_until)
    gate.grants = {reason: True for reason, enabled in (
        ("exception", a.plan_exception), ("override", a.window_approved or a.change_approved)) if enabled}
    if not (a.landed or a.plan_exception or incident):
        return gate.hold("pending-land", "wait for the carrying PR to land or record an explicit plan exception")
    if until and now < until and window_override == "ask" and not a.window_approved:
        return gate.hold("observation-window",
                         f"observe until {until.isoformat(timespec='seconds')} or ask the owner to shorten the window")
    if mode == "ask" and not a.change_approved:
        return gate.hold("prod-approval", "ask the owner to authorize the production change")
    gate.passed()
    if mode == "direct-on-incident" and incident:
        _action(f"act directly within incident {_clean_ref(incident)} and log the change")
    else:
        _action("delegate with production scope, rollback, and required evidence")
    return 0


def _refusal_run_recorded(path, repo, ref, role, run):
    """True when the ledger holds a refusal row for this repo, ref, role and run ID (unreadable ledger: False)."""
    if not (run and repo):
        return False
    try:
        return any(row.get("event") == "friction" and row.get("category") == "refusal"
                   and (row.get("repo"), _ledger_ref_key(row.get("ref")), _entry_role(row), row.get("run_id")) == (repo, ref, role, run)
                   for _, row in _ledger_entries(path, strict=False))
    except (OSError, UnicodeError, ValueError):
        return False


def failure_cmd(a):
    _begin(a)
    now = get_now(_opt_str(a, "now"))
    message = _opt_str(a, "message") or ""
    text = " ".join(message.split())
    if not _opt_str(a, "ref"):
        print("error: --ref <item> is required (a short label, no paths)")
        _action("rerun failure with --ref <item>")
        return 1
    ref = _clean_ref(_opt_str(a, "ref"))
    ap = _opt_str(a, "assets") or def_assets()
    explicit_repo = _opt_str(a, "repo")
    repo_dir = os.path.abspath(explicit_repo) if explicit_repo else _default_repo_dir()
    raw_known = [k for k in (getattr(a, "known", None) or []) if isinstance(k, str)]
    repo_notes = []
    if raw_known:
        try:
            known = _parse_known(raw_known)
        except ValueError as exc:
            print(str(exc))
            print("action: fix the --known pattern (REGEX=>ACTION) and rerun failure")
            return 1
    else:
        known, repo_notes = _load_repo_known_failures(repo_dir, explicit_repo=bool(explicit_repo))
    ledger_path = _opt_str(a, "ledger") or def_ledger(ap)
    assets = _assets_at(ap)
    catalog = load_catalog_with_local(_opt_str(a, "catalog") or DEF_CATALOG, ap)
    provider, model = _opt_str(a, "provider"), _opt_str(a, "model")
    refusals = _refusal_patterns(catalog, assets, provider, model, now)
    refusal_text = _refusal_patterns(catalog, assets, provider, model, now, free_text=True)
    cls, hit, reset = classify_failure(message, now, known, refusals, refusal_text=refusal_text,
                                       time_zone=_preference(assets, "quota_reset_timezone"))
    evidence = _failure_evidence(message, text)
    recorded = False
    if _opt_str(a, "run_id"):
        try:
            recorded = _refusal_run_recorded(ledger_path, _log_repo(None, _repo_aliases(assets), root=repo_dir), ref,
                                             _opt_str(a, "role") or DEFAULT_REFUSAL_ROLE, _opt_str(a, "run_id"))
        except (_AssetsReadError, OSError, UnicodeError, ValueError):
            recorded = False  # the refusal path reports repo or ledger problems itself
    if cls == "refusal" or recorded:
        # A run ID that already has a refusal row stays on the refusal path, whatever this call's text classifies as.
        _, family, model_family = _refusal_selectors(catalog, assets, provider, model, now)
        return _refusal_failure(a, ledger_path, repo_dir, assets, now, ref, evidence, model_family or family)
    try:
        repo = _log_repo(None, _repo_aliases(assets), repo_dir) or "unknown"
        cat, sev = _friction_defaults(assets, _map(_project_options(repo_dir).get("Ledger")))
        row = {"ts": now.isoformat(timespec="seconds"), "event": "friction", "repo": repo, "ref": ref,
               "category": FAILURE_CATEGORIES.get(cls, cat), "severity": sev,
               "note": f"Dispatch or worker failure ({cls})", "failure_class": cls, **evidence}
        _append_ledger(ledger_path, row, dedup_keys=("event", "repo", "ref", "error_hash"))
    except (_AssetsReadError, OSError, UnicodeError):
        print("note: failure friction could not be logged; restore read access to assets and write access to the ledger")
    seen = prior_failures(ledger_path, ref)
    n = len(seen)
    _detail(f"class: {cls}")
    _detail(f"retries: {n}/{MAX_RETRIES}")
    for note in _capped(repo_notes):
        print(f"note: {note}")
    tag = f" --ref {ref}"
    if hit:
        _detail(f"known: {hit[1]}")
        _failure_log_hint("<ok|failed>", cls, tag)
        print(f"action: {hit[2]}")
    elif cls == "quota":
        _detail("resets: " + (reset.isoformat(timespec="seconds") if reset else "unknown"))
        _failure_log_hint("quota", cls, tag)
        print(
            f"action: quota (resets {reset.isoformat(timespec='seconds') if reset else 'unknown'}): "
            "if the limit is the model provider's, run orch.py exhaust <provider> \"<error text>\" "
            "(add --model or --group per references/quota-errors.md) and follow the quota order in references/harnesses.md; "
            "otherwise treat it as infra: rerun once"
        )
    elif cls == "infra":
        _failure_log_hint("<ok|failed>", cls, tag)
        print("action: rerun the failed job or command once (references/verification.md); if it fails again, diagnose it as a real failure")
    else:
        _failure_log_hint("failed", cls, tag)
        if n >= MAX_RETRIES:
            print(f"action: stop retrying {ref} and report it to the user with the evidence (error text, last messages, ledger lines)")
        elif cls == "context-cap":
            print(
                "action: confirm the old child stopped (references/supervision.md), then start a replacement with the partial "
                "results (branch, commit, last completed step) and a narrower scope covering only the remaining work"
            )
        elif cls == "tool" and seen[-1:] == ["tool"]:
            print("action: rerun select with the failing model removed from --available and dispatch its candidate")
        elif cls == "tool":
            print("action: retry once on the same model")
        else:
            print("action: retry once")
    return 0


def _failure_log_hint(outcome, cls, tag):
    print(f"log: --event complete --outcome {outcome} --failure-class {cls}{tag}")


MANIFEST_GLOBS = (
    "package.json", "bun.lock*", "package-lock.json", "pnpm-lock.yaml", "yarn.lock", "pyproject.toml",
    "requirements*.txt", "uv.lock", "go.mod", "go.sum", "Cargo.toml", "Cargo.lock", "Gemfile*", "composer.*",
)
STRAY_GLOBS = ("*.orig", "*.rej", "*.log", ".DS_Store", "*.tmp", "*.bak")
STRAY_DIRS = ("scratch", "tmp")
STRAY_TOP = 5  # largest files named when only the size budget is exceeded


def _glob_re(glob, *, subtree=True):
    """`*` and `?` stay inside one directory, `**` crosses them; a bare path or trailing `/` means that file or directory."""
    if glob.endswith("/"):
        glob += "**"
    elif subtree and not re.search(r"[*?[]", glob):
        return re.compile(re.escape(glob) + r"(?:/.*)?\Z")
    out, i = [], 0
    while i < len(glob):
        if glob.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif glob.startswith("**", i):
            out.append(".*")
            i += 2
        elif glob[i] == "[":
            end = glob.find("]", i + 1)
            if end > i + 1 and "/" not in glob[i + 1 : end]:
                inner = glob[i + 1 : end]
                if inner.startswith("!"):
                    inner = "^" + inner[1:]
                out.append("[" + inner + "]")
                i = end + 1
            else:
                out.append(re.escape("["))
                i += 1
        else:
            c = glob[i]
            out.append("[^/]*" if c == "*" else "[^/]" if c == "?" else re.escape(c))
            i += 1
    return re.compile("".join(out) + r"\Z")


def _git(root, *argv):
    try:
        p = subprocess.run(["git", *argv], cwd=root, stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
    except OSError as exc:
        return 127, str(exc)
    return p.returncode, p.stdout if p.returncode == 0 else p.stdout + p.stderr


def _scope_fail(msg):
    print(f"error: {msg}")
    _action("fix the --base or --repo argument and rerun scope")
    return 1


def _scope_route(a, root):
    if not _opt_str(a, "task"):
        return None
    if a.role is None or a.risk is None:
        _action("pass --role and --risk with --task")
        return 1
    if (a.task, a.role, a.risk) != ("implementation", "orchestrator", "high"):
        return None
    ap = _opt_str(a, "assets") or def_assets()
    assets = _assets_at(ap)
    loaded = _load_repo_policy(_default_repo_dir(root), check_fs=False, decode_errors="strict")
    if loaded.get("read_error") or "Surface" in loaded["invalid_fields"]:
        _action("repair the repository's surface policy and rerun scope")
        return 1
    policy = loaded["parsed"]
    if not _process_option(_map(policy.get("Surface")), "delegate_high_risk",
                           _preference(assets, "surface.delegate_high_risk"), SURFACE_DEFAULTS["delegate_high_risk"], _BOOL):
        return None
    if not all(value and value.strip() and value.isprintable() for value in (a.outcome, a.stop)):
        _action("pass a one-line --outcome and --stop criterion for the implementation brief")
        return 1
    print(f"Outcome: {a.outcome.strip()}\nStop criterion: {a.stop.strip()}")
    print(f"OWNER_LANGUAGE: {_owner_language(assets, policy, None)}")
    if implement := policy.get("Implement"):
        print(f"Implement: {implement}")
    print("Review: return the committed range, effective author setting and verification evidence")
    if review := policy.get("Review"):
        print(f"Review policy: {review}")
    print(f"Supervision: handle completion in the delivery turn; tick every {_tick_options(assets, policy)['interval']} min if needed")
    _action("select --role implementer and dispatch the worker with this brief")
    return 0


def _scope_author(a, root, base, head):
    ap = _opt_str(a, "assets") or def_assets()
    catalog = load_catalog_with_local(_opt_str(a, "catalog") or DEF_CATALOG, ap)
    aliases = _repo_aliases(_assets_at(ap))
    repo = _log_repo(None, aliases, root)
    effective = _parse_pme(a.author, allow_slash=True)
    model = resolve_implementer(catalog, effective[1]) if effective else None
    if not model or not repo or not a.ref or not a.author_role or not head:
        raise ValueError("pass --ref, --author P:M@E and --author-role from the effective author of the committed range")
    ref = _review_checkout_ref(root, a.ref)
    path = _opt_str(a, "ledger") or def_ledger(ap)
    row = {"event": "implementation", "repo": repo, "ref": ref, "base": base, "head": head,
           "role": a.author_role, "provider": effective[0], "model": model["id"],
           "effort": effective[2], "family": model["family"]}
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with _file_lock(os.path.realpath(path) + ".reviews.lock"):
        previous = _implementation_receipt(path, repo, ref, aliases, base, head)
        if previous and any(previous.get(key) != value for key, value in row.items()):
            raise ValueError("use the original effective author for this range or reconcile its scope receipt")
        if not previous:
            _append_ledger(path, {**row, "ts": get_now(_opt_str(a, "now")).isoformat(timespec="seconds")})
    print(f"implementation receipt: {ref} {base}..{head}; {row['role']} {row['family']}")


def scope_cmd(a):
    _begin(a)
    root = _opt_str(a, "repo") or os.getcwd()
    base = _opt_str(a, "base")
    if (route := _scope_route(a, root)) is not None:
        return route
    max_files, max_lines = _opt_int(a, "max_files"), _opt_int(a, "max_lines")
    expect = [e for e in (getattr(a, "expect", None) or []) if isinstance(e, str)]
    rc, out = _git(root, "rev-parse", "--is-inside-work-tree")
    if rc != 0 or out.strip() != "true":
        print("error: not a git repository" if rc != 127 else "error: git not found")
        print("action: run scope inside the target repo" if rc != 127 else "action: install git, then rerun scope")
        return 1
    rc, mb = _git(root, "merge-base", base, "HEAD")
    mb = mb.strip()
    if rc != 0 or not mb:
        return _scope_fail(f"cannot find a merge-base with {base} (run: git fetch origin; on a shallow clone run: git fetch --unshallow)")
    if any(_opt_str(a, key) is not None for key in ("author", "author_role", "ref")):
        try:
            rc, status = _git(root, "status", "--porcelain=v1", "--untracked-files=no")
            if rc or status:
                raise ValueError("record the implementation receipt from a clean tracked tree")
            _scope_author(a, root, mb, _review_commit(root, "HEAD"))
        except (OSError, UnicodeError):
            _action("restore access to the implementation ledger")
            return 1
        except ValueError as exc:
            _action(str(exc))
            return 1
    rc, num = _git(root, "diff", "--numstat", "-z", "-M", mb)
    if rc != 0:
        return _scope_fail(f"git diff against merge-base {mb[:7]} failed: {num.strip() or 'no output'}")
    rc, new = _git(root, "ls-files", "--others", "--exclude-standard", "-z")
    if rc != 0:
        return _scope_fail(f"git ls-files failed: {new.strip() or 'no output'}")
    changed = {}  # path -> changed lines
    toks, i = num.split("\0"), 0
    while i < len(toks):
        added, _, rest = toks[i].partition("\t")
        deleted, _, path = rest.partition("\t")
        i += 1
        if not rest:
            continue
        if not path:  # rename record: "added<TAB>deleted<TAB>" NUL old NUL new
            path, i = toks[i + 1], i + 2
        changed[path] = (int(added) + int(deleted)) if added.isdigit() and deleted.isdigit() else 0  # binary: 0 lines
    for path in (r for r in new.split("\0") if r):
        try:
            with open(os.path.join(root, path), "rb") as fh:
                data = fh.read()
            changed[path] = 0 if b"\0" in data else data.count(b"\n") + (1 if data and not data.endswith(b"\n") else 0)
        except OSError:
            changed[path] = 0
    files, lines = len(changed), sum(changed.values())
    manifests = sorted(p for p in changed if any(fnmatch.fnmatchcase(os.path.basename(p), g) for g in MANIFEST_GLOBS))
    patterns = [_glob_re(g) for g in expect]
    outside = sorted(p for p in changed if patterns and not any(r.match(p) for r in patterns))
    stray = sorted(
        p for p in changed
        if any(fnmatch.fnmatchcase(os.path.basename(p), g) for g in STRAY_GLOBS) or set(p.split("/")[:-1]) & set(STRAY_DIRS)
    )
    _detail(f"base: {mb[:7]} (merge-base of {base} and HEAD)")
    _detail(f"files: {files}" + (f"/{max_files}" if max_files is not None else ""))
    _detail(f"lines: {lines}" + (f"/{max_lines}" if max_lines is not None else ""))
    _detail("manifests/lockfiles: " + (", ".join(manifests) or "none"))
    if patterns:
        _detail("outside --expect: " + (", ".join(outside) or "none"))
    _detail("stray: " + (", ".join(stray) or "none"))
    over = []
    if max_files is not None and files > max_files:
        over.append(f"files {files}>{max_files}")
    if max_lines is not None and lines > max_lines:
        over.append(f"lines {lines}>{max_lines}")
    flagged = sorted(set(manifests) | set(outside) | set(stray))
    if over and not flagged:
        flagged = sorted(changed, key=lambda p: (-changed[p], p))[:STRAY_TOP]
    if not flagged and not over:
        _action("ok")
        return 0
    shown = flagged
    if not _FULL:  # compact: say why each file is flagged
        why = {p: [] for p in flagged}
        for label, group in (("manifest", manifests), ("outside", outside), ("stray", stray)):
            for p in group:
                why[p].append(label)
        shown = [f"{p} ({', '.join(why[p])})" if why[p] else f"{p} (largest)" for p in flagged]
    _action(
        "trim: ask the implementer to justify or drop: " + ", ".join(_capped(shown, 5))  # labeled names are long: 5 keep the line short
        + (f"; over budget: {', '.join(over)}" if over else "")
    )
    return 0


def check_install_staleness(now, lockfile_override=None):
    notes = []
    if lockfile_override is not None:
        candidates_locks = [(lockfile_override, "global", "-g")]
    else:
        candidates_locks = [
            (os.path.expanduser("~/.agents/.skill-lock.json"), "global", "-g"),
            (os.path.join(os.getcwd(), "skills-lock.json"), "project", "-p"),
        ]

    for path, scope_name, flag in candidates_locks:
        if not os.path.isfile(path):
            continue
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
        except Exception:
            continue
        skill = ((data.get("skills") or {}) if isinstance(data, dict) else {}).get("agent-orchestration")
        if not isinstance(skill, dict):
            continue
        ts = parse_time(skill.get("updatedAt") or skill.get("installedAt"), now)
        if ts is None:
            try:
                ts = datetime.fromtimestamp(os.path.getmtime(path), timezone.utc)
            except OSError:
                continue
        if (now - ts) > timedelta(days=STALE_INSTALL_DAYS):
            text = (
                f"[note] installed agent-orchestration ({scope_name}) last updated {ts.date().isoformat()} "
                f"(>{STALE_INSTALL_DAYS}d ago); run: npx skills check {flag} && npx skills update agent-orchestration {flag}"
            )
            notes.append((text, "", text))
    return notes


def check_available_notes(catalog, assets_path, loaded_assets, available):
    """`(reason, item, "[note] ...")` for assets, local-catalog, and followup entries the harness's discovery does not offer."""
    names = _catalog_name_map(catalog)
    resolve = _catalog_model_resolver(catalog)

    def canon(x):
        model, _ = resolve(x)
        return norm(model["id"] if model else x)

    notes = []
    avail_models = {}
    pairs = [x.strip() for x in available.split(",") if x.strip()]
    bad = set(bad_available_entries(pairs, catalog))
    for pair in pairs:
        prov, sep, mid = pair.partition(":")
        if pair in bad:
            shown = _show_entry(pair)
            notes.append(("--available entry is not provider:model; ignored", shown, f"[note] --available entry {shown} is not provider:model; ignored"))
            continue
        avail_models.setdefault(norm(prov), set()).add(canon(mid))
    all_models = set().union(*avail_models.values()) if avail_models else set()
    for p in (loaded_assets or {}).get("providers") or []:
        if isinstance(p, dict) and p.get("id") and norm(p["id"]) not in avail_models:
            notes.append(("assets provider has no available model in --available", p["id"], f"[note] assets provider {p['id']} has no available model in --available"))
    local_path = os.path.join(os.path.dirname(os.path.abspath(assets_path)), "catalog.local.yaml")
    loc = load_file(local_path) if os.path.exists(local_path) else None
    for m in (loc.get("models") or []) if isinstance(loc, dict) else []:
        if isinstance(m, dict) and m.get("id") and canon(m["id"]) not in all_models:
            notes.append(("catalog.local.yaml model is not in the available list", m["id"], f"[note] catalog.local.yaml model {m['id']} is not in the available list"))
    for fu in (loaded_assets or {}).get("followups") or []:
        if not isinstance(fu, dict) or not fu.get("needs"):
            continue
        need = str(fu["needs"]).strip()
        if need.lower().startswith("provider:"):
            parts = [x.strip() for x in need[len("provider:"):].split("/") if x.strip()]
            if len(parts) not in (2, 3):
                continue
            models = avail_models.get(norm(parts[0]))
            missing = models is None or (norm(parts[-1]) in names and canon(parts[-1]) not in models)
        else:
            missing = norm(need) in names and canon(need) not in all_models
        if missing:
            notes.append(("followup needs a model that is not available", f"{fu.get('ref', '')} (needs {need})", f"[note] followup {fu.get('ref', '')} needs {need}, which is not available"))
    return notes


def _check_note_lines(items):
    """Lines for check's `(reason, item, text)` notes: grouped by reason (compact) or the original text (--full)."""
    if _FULL:
        return [text for _, _, text in items]
    groups = {}
    for reason, item, text in items:
        groups.setdefault(reason, []).append(item)
    lines = []
    for reason, members in groups.items():
        if members == [""]:  # a note that carries its own advice: keep its text
            lines.append(next(t for r, _, t in items if r == reason))
        else:
            lines.append(f"note: {reason}: " + ", ".join(_capped(members)))
    return _capped(lines)


def check(a):
    _begin(a)
    now = get_now(_opt_str(a, "now"))
    errs, unlisted_approvals, unknown_windows = [], set(), set()
    ap = _opt_str(a, "assets") or def_assets()
    c = load_catalog_with_local(_opt_str(a, "catalog") or DEF_CATALOG, ap)
    if "quirks" in c:
        if not isinstance(c["quirks"], dict):
            errs.append("catalog quirks: must be a map of provider instance IDs or backends")
        else:
            for key, values in c["quirks"].items():
                if not POOL_ID.fullmatch(key) or not isinstance(values, dict):
                    errs.append(f"catalog quirks.{key}: expected a provider instance or backend map")
                else:
                    if "fast_quota_multiplier" in values and not _valid_fast_multiplier(values["fast_quota_multiplier"]):
                        errs.append(f"catalog quirks.{key}.fast_quota_multiplier: must be a positive finite number")
                    if "standard_service_tiers" in values:
                        names = values["standard_service_tiers"]
                        if not isinstance(names, list) or not all(
                                isinstance(name, str) and _usage_module().TIER_ID.fullmatch(name) for name in names):
                            errs.append(f"catalog quirks.{key}.standard_service_tiers: must be a list of tier names")
                    if "t3_tier_option" in values:
                        option = values["t3_tier_option"]
                        if not isinstance(option, str) or not _usage_module().TIER_ID.fullmatch(option):
                            errs.append(f"catalog quirks.{key}.t3_tier_option: must be an option ID")
    for key in ("refusal_patterns", "refusal_text_patterns"):
        if key in c and not _valid_refusal_patterns(c[key]):
            errs.append(f"catalog {key}: expected a map of selectors to non-empty regex lists")
    ids = set()
    for m in c.get("models", []):
        for k in ("id", "name", "family", "cost", "rating"):
            if k not in m:
                errs.append(f"model {m.get('id')}: missing {k}")
        if m.get("id") in ids:
            errs.append(f"duplicate {m['id']}")
        ids.add(m.get("id"))
        if m.get("cost") not in COST:
            errs.append(f"{m.get('id')}: bad cost {m.get('cost')}")
        if m.get("rating") == "rated" and not (
            m.get("scores") and m.get("source") in (c.get("index_versions") or {})
        ):
            errs.append(f"{m['id']}: rated needs scores + known source")
        if m.get("rating") == "estimated":
            sc = m.get("scores")
            if not isinstance(sc, dict) or not sc or any(
                isinstance(v, bool) or not isinstance(v, (int, float)) for v in sc.values()
            ):
                errs.append(f"{m.get('id')}: estimated needs numeric scores (references/research-unrated.md)")
        aliases = m.get("aliases")
        if aliases is not None and (
            not isinstance(aliases, list)
            or not aliases
            or any(not isinstance(x, str) or not x.strip() for x in aliases)
        ):
            errs.append(f"{m.get('id')}: aliases must be a non-empty list of strings")
        if "context_window" in m and not _POSITIVE_INT(m["context_window"]):
            errs.append(f"{m.get('id')}: context_window must be a positive integer")
        if "usage_usd_per_million" in m and not _usage_module().valid_prices(m["usage_usd_per_million"]):
            errs.append(f"{m.get('id')}: usage_usd_per_million must have non-negative uncached, cached, and output rates")
        coord = m.get("coordinator")
        if coord is not None and not isinstance(coord, bool):
            errs.append(f"{m.get('id')}: coordinator must be true or false")
    loaded_assets, harness_notes = {}, []
    no_assets = not os.path.exists(ap)
    if no_assets:
        _detail(f"[note] no assets file at {ap}: defaults apply (all discovered providers ok, policy normal)")
    else:
        loaded_assets = _read_assets(ap) or {}
        errs.extend(_provider_choice_errors(ap, loaded_assets))
        if isinstance(loaded_assets, dict):
            harness_errors, harness_notes = _harness_config().configuration_issues(loaded_assets)
            errs.extend(harness_errors)
            if _has_scoped_legacy_item_refs(loaded_assets):
                errs.append(f"assets: {_LEGACY_REFS_BASE_ONLY}")
            if not harness_errors:
                for harness in _map(loaded_assets.get("harnesses")):
                    scoped = _harness_config().effective_assets(loaded_assets, harness)
                    for path in _invalid_preference_namespaces(scoped):
                        errs.append(f"assets harnesses.{harness}.preferences.{path}: must be a map")
                    for error in _process_preference_errors(scoped):
                        errs.append(error.replace("assets preferences.", f"assets harnesses.{harness}.preferences.", 1))
            provider_ids = {
                p["id"] for p in loaded_assets.get("providers") or []
                if isinstance(p, dict) and isinstance(p.get("id"), str)
            }
            for key, entries in _approval_lists(loaded_assets).items():
                for _, target, until, detail in _approval_entries(c, key, entries):
                    if target is None:
                        errs.append(f"assets preferences.{key}: {detail}")
                        continue
                    if key == "approved_fast" or target.endswith(":*"):
                        provider = target.removesuffix(":*")
                        if provider not in provider_ids:
                            unlisted_approvals.add(provider)
                    if isinstance(until, str) and (window := until.partition(":")[2]):
                        if not _known_approval_window(loaded_assets, target, detail, window):
                            unknown_windows.add(f"{key} {target} ({until})")
            uif = _preference(loaded_assets, "ui_fallback")
            if uif is not None and uif not in VALID_UI_FALLBACK:
                errs.append(f"assets preferences.ui_fallback: bad value {uif} (expected {'|'.join(VALID_UI_FALLBACK)})")
            ppu = _preference(loaded_assets, "pay_per_use")
            if ppu is not None and ppu not in VALID_PAY_PER_USE:
                errs.append(f"assets preferences.pay_per_use: bad value {ppu} (expected {'|'.join(VALID_PAY_PER_USE)})")
            bt = _preference(loaded_assets, "below_tier")
            if bt is not None and bt not in VALID_BELOW_TIER:
                errs.append(f"assets preferences.below_tier: bad value {bt} (expected {'|'.join(VALID_BELOW_TIER)})")
            nc = _preference(loaded_assets, "new_conversations")
            if nc is not None and nc not in VALID_NEW_CONVERSATIONS:
                errs.append(
                    f"assets preferences.new_conversations: bad value {nc} (expected {'|'.join(VALID_NEW_CONVERSATIONS)})"
                )
            dc = _preference(loaded_assets, "design_checkpoints")
            if dc is not None and dc not in VALID_DESIGN_CHECKPOINTS:
                errs.append(
                    f"assets preferences.design_checkpoints: bad value {dc} "
                    f"(expected {'|'.join(VALID_DESIGN_CHECKPOINTS)})"
                )
            family = _preference(loaded_assets, "implementer_family")
            if family is not None and not _catalog_family(c, family):
                errs.append("assets preferences.implementer_family: expected a catalog family or null")
            ev = _preference(loaded_assets, "evidence")
            if ev is not None and (
                isinstance(ev, bool)
                or not isinstance(ev, (str, list, dict))
                or (isinstance(ev, str) and not ev.strip())
                or (isinstance(ev, (list, dict)) and not ev)
            ):
                errs.append(
                    f"assets preferences.evidence: bad value {ev} (expected non-empty string, list, or map)"
                )
            uct = _preference(loaded_assets, "usage_cache_ttl_seconds")
            if uct is not None and (isinstance(uct, bool) or not isinstance(uct, (int, float)) or uct < 0):
                errs.append(f"assets preferences.usage_cache_ttl_seconds: bad value {uct} (expected number >= 0)")
            lhh = _preference(loaded_assets, "land_hold_hours")
            if lhh is not None and (isinstance(lhh, bool) or not isinstance(lhh, (int, float)) or lhh < 0):
                errs.append(f"assets preferences.land_hold_hours: bad value {lhh} (expected number >= 0)")
            lt = _preference(loaded_assets, "low_threshold")
            if lt is not None and (isinstance(lt, bool) or not isinstance(lt, (int, float)) or not (0 < lt <= 100)):
                errs.append(f"assets preferences.low_threshold: bad value {lt} (expected number in (0, 100])")
            et = _preference(loaded_assets, "exhausted_threshold")
            if et is not None and (isinstance(et, bool) or not isinstance(et, (int, float)) or not (0 < et <= 100)):
                errs.append(f"assets preferences.exhausted_threshold: bad value {et} (expected number in (0, 100])")
            if (
                isinstance(lt, (int, float))
                and not isinstance(lt, bool)
                and isinstance(et, (int, float))
                and not isinstance(et, bool)
                and lt > et
            ):
                errs.append(
                    f"assets preferences: low_threshold ({lt}) must not exceed exhausted_threshold ({et})"
                )
            for path in _invalid_preference_namespaces(loaded_assets):
                errs.append(f"assets preferences.{path}: must be a map")
            errs.extend(_process_preference_errors(loaded_assets))
            ot = _preference(loaded_assets, "orchestrator.tiers")
            ome = _preference(loaded_assets, "orchestrator.max_effort")
            od = _preference(loaded_assets, "orchestrator.defaults")
            oe = _preference(loaded_assets, "orchestrator.max_escalations")
            ol = _preference(loaded_assets, "orchestrator.ladder")
            if ot is not None and not isinstance(ot, dict):
                errs.append("assets preferences.orchestrator.tiers: must be a map")
            elif isinstance(ot, dict):
                for k, v in ot.items():
                    if _parse_orch_tier_key(k) is None:
                        errs.append(f"assets preferences.orchestrator.tiers: bad key {k} (expected 0|1|2)")
                    if not (isinstance(v, str) and v in FLOORS):
                        errs.append(f"assets preferences.orchestrator.tiers[{k}]: bad tier {v} (expected T1|T2|T3|T4)")
            if ome is not None and not (isinstance(ome, str) and ome in ORCH_EFFORTS):
                errs.append(f"assets preferences.orchestrator.max_effort: bad value {ome} (expected {'|'.join(ORCH_EFFORTS)})")
            if od is not None and not isinstance(od, dict):
                errs.append("assets preferences.orchestrator.defaults: must be a map")
            elif isinstance(od, dict):
                for k, v in od.items():
                    if not isinstance(k, str) or not k.strip():
                        errs.append(f"assets preferences.orchestrator.defaults: bad provider key {k!r}")
                    if not (isinstance(v, str) and v in ORCH_EFFORTS):
                        errs.append(f"assets preferences.orchestrator.defaults[{k}]: bad effort {v} (expected {'|'.join(ORCH_EFFORTS)})")
            if oe is not None and (isinstance(oe, bool) or not isinstance(oe, int) or not (0 <= oe <= 3)):
                errs.append(f"assets preferences.orchestrator.max_escalations: bad value {oe} (expected int 0..3)")
            if ol is not None and ol != "auto":
                if not isinstance(ol, list) or not ol:
                    errs.append(f"assets preferences.orchestrator.ladder: bad value {ol} (expected auto or list of provider:model@effort)")
                else:
                    for idx, item in enumerate(ol):
                        if not _parse_pme(item):
                            errs.append(f"assets preferences.orchestrator.ladder[{idx}]: bad value {item} (expected provider:model@effort)")
            ouf, ope = _preference(loaded_assets, "orchestrator.unflagged_findings"), _preference(loaded_assets, "orchestrator.phase_effort")
            if ouf is not None and not (_is_int(ouf) and ouf >= 1):
                errs.append(f"assets preferences.orchestrator.unflagged_findings: bad value {ouf} (expected int >= 1)")
            if ope is not None and ope not in ("on", "off"):
                errs.append(f"assets preferences.orchestrator.phase_effort: bad value {ope} (expected on|off)")
            ef, em = _preference(loaded_assets, "escalation.findings"), _preference(loaded_assets, "escalation.max")
            if ef is not None and not (_is_int(ef) and ef >= 1):
                errs.append(f"assets preferences.escalation.findings: bad value {ef} (expected int >= 1)")
            if em is not None and not (_is_int(em) and 0 <= em <= 3):
                errs.append(f"assets preferences.escalation.max: bad value {em} (expected int 0..3)")
        else:
            errs.append("assets: must be a map")
            loaded_assets = {}
        for p in loaded_assets.get("providers", []) or []:
            if "id" not in p:
                errs.append("assets: provider without id")
            if "manual_reset" in p and not isinstance(p["manual_reset"], bool):
                errs.append(f"assets {p.get('id')}: manual_reset must be true or false")
            if p.get("effort_key") is not None and (not isinstance(p.get("effort_key"), str) or not p.get("effort_key").strip()):
                errs.append(f"assets {p.get('id')}: effort_key must be a non-empty string")
            groups = p.get("groups")
            if groups is not None:
                if not isinstance(groups, list):
                    errs.append(f"assets {p.get('id')}: groups must be a list")
                else:
                    for g in groups:
                        if not isinstance(g, dict) or not g.get("name"):
                            errs.append(f"assets {p.get('id')}: group missing name")
                            continue
                        if g.get("models") is not None and not isinstance(g.get("models"), list):
                            errs.append(f"assets {p.get('id')} group {g.get('name')}: models must be a list")
                        em = g.get("exhausted_models")
                        if em is not None and (not isinstance(em, dict) or any(parse_time(v, now) is None for v in em.values())):
                            errs.append(f"assets {p.get('id')} group {g.get('name')}: exhausted_models must map model ids to timestamps")
        followups = loaded_assets.get("followups")
        if followups is not None:
            if not isinstance(followups, list):
                errs.append("assets followups: must be a list")
            else:
                for idx, fu in enumerate(followups):
                    if not isinstance(fu, dict):
                        errs.append(f"assets followups[{idx}]: must be a map")
                        continue
                    for req_k in ("kind", "ref", "needs"):
                        if not fu.get(req_k):
                            errs.append(f"assets followups[{idx}]: missing {req_k}")
                    if fu.get("kind") and fu.get("kind") not in VALID_FOLLOWUP_KINDS:
                        errs.append(
                            f"assets followups[{idx}].kind: bad value {fu.get('kind')} "
                            f"(expected {'|'.join(VALID_FOLLOWUP_KINDS)})"
                        )
                    for stamp in ("recorded_at", "seen_at"):
                        if stamp in fu and not _ts({"ts": fu[stamp]}, require_offset=True):
                            errs.append(f"assets followups[{idx}].{stamp}: expected ISO time with an offset")
                    for flag in ("on_recovery", "fail_on_low"):
                        if flag in fu and not isinstance(fu.get(flag), bool):
                            errs.append(f"assets followups[{idx}].{flag}: must be true or false")
                    needs_val = str(fu.get("needs") or "").strip()
                    if needs_val.lower().startswith("provider:"):
                        parts = [p.strip() for p in needs_val[len("provider:"):].split("/") if p.strip()]
                        if len(parts) not in (2, 3):
                            errs.append(
                                f"assets followups[{idx}].needs: bad value {needs_val} "
                                "(expected provider:<id>/<tier|model> or provider:<id>/<group>/<tier>)"
                            )
                    elif needs_val.startswith("!"):
                        fam, _, tier = needs_val[1:].lower().partition("/")
                        if fam not in {str(m.get("family") or "").lower() for m in c.get("models", [])} or tier.upper() not in FLOORS:
                            errs.append(
                                f"assets followups[{idx}].needs: bad value {needs_val} (expected !<family>/<tier>: a catalog family and T1-T4)"
                            )
        if "compat" in loaded_assets:
            errs.append("assets compat: removed in 0.14.0 (legacy repo policy is no longer supported); delete the key")
    if errs:
        for line in _capped(["error: " + e for e in errs]):
            print(line)
        print(f"error: {len(errs)} problem(s); action: fix the entries above in catalog.yaml or assets.yaml and rerun check")
        return 1
    items = []
    avail_str = _opt_str(a, "available")
    if avail_str:
        items += check_available_notes(c, ap, loaded_assets, avail_str)
    items += check_install_staleness(now, lockfile_override=_opt_str(a, "lockfile"))
    for line in _check_note_lines(items):
        print(line)
    for note in _capped(harness_notes):
        print("warning: " + note)
    if unlisted_approvals:
        print("warning: approvals reference providers absent from assets: " + ", ".join(_capped(sorted(unlisted_approvals))))
    if unknown_windows:
        label = "warning: unknown approval reset windows"
        print(f"{label}: " + ", ".join(sorted(unknown_windows)) if _FULL else _cap_inline_list(label, sorted(unknown_windows)))
    if fast_defaults := _fast_default_actions(c, _asset_view(loaded_assets), now):
        _print_tier_actions(fast_defaults)
    else:
        print("ok: catalog and assets valid" + (" (no assets file: defaults apply)" if no_assets else ""))
    return 0


def status_cmd(a):
    _begin(a)
    now = get_now(a.now)
    ap = a.assets or def_assets()
    clear = ("exhausted_until", "status_note", "unparsed") if a.state == "ok" else ()
    edit_provider(ap, a.provider, {"status": a.state}, now=now, clear_keys=clear)
    print(f"ok: {a.provider}: {a.state}")
    return 0


# ---------- repo orchestration policy ----------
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
_NONNEGATIVE_INT = lambda v: _is_int(v) and 0 <= v <= 2**31 - 1  # noqa: E731 (bounded for timedelta conversions)
_POSITIVE_INT = lambda v: _NONNEGATIVE_INT(v) and v > 0  # noqa: E731
_CONTEXT_PERCENT = lambda v: _is_int(v) and 1 <= v <= 100  # noqa: E731
_NAMES = lambda v: isinstance(v, list) and all(isinstance(name, str) and re.fullmatch(r"[\w.-]+", name) for name in v)  # noqa: E731
_LANGUAGE = lambda v: isinstance(v, str) and bool(re.fullmatch(r"[A-Za-z]{2,8}(?:-[A-Za-z0-9]{1,8})*", v))  # noqa: E731
_RATIO = lambda v: type(v) in (int, float) and 0 <= v <= 1  # noqa: E731
_ARGV = lambda v: isinstance(v, list) and bool(v) and all(isinstance(arg, str) and arg for arg in v)  # noqa: E731
_FRICTION_CATEGORY = lambda v: v in RETRO_CATEGORIES  # noqa: E731
_FRICTION_SEVERITY = lambda v: v in SEVERITIES  # noqa: E731
_WORK_TYPE = re.compile(r"[a-z][a-z0-9_-]*")


def _stall_bounds(value):
    return isinstance(value, dict) and all(
        isinstance(key, str) and _WORK_TYPE.fullmatch(key) and _POSITIVE_INT(minutes)
        for key, minutes in value.items()
    )


def _ledger_zone(name):
    if name == "local":
        return None
    return timezone.utc if name == "UTC" else ZoneInfo(name)


def _timezone_valid(value):
    if not isinstance(value, str):
        return False
    try:
        _ledger_zone(value)
        return True
    except (ValueError, ZoneInfoNotFoundError):
        return False


_BOOL = lambda v: isinstance(v, bool)  # noqa: E731
_RETRY_COUNT = lambda v: _is_int(v) and v >= 0  # noqa: E731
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
        if not isinstance(key, str) or not (key == "*" or RUN_ID.fullmatch(key)) or not _ARGV(patterns):
            return False
        try:
            for pattern in patterns:
                re.compile(pattern)
        except re.error:
            return False
    return True


def _review_blocking_classes(value):
    return (isinstance(value, list) and all(isinstance(kind, str) and kind in REVIEW_BLOCKING_CLASSES for kind in value)
            and len(set(value)) == len(value))


def _review_nonblocking_classes(value):
    if not isinstance(value, list) or any(kind not in REVIEW_NONBLOCKING_CLASSES for kind in value):
        return False
    return "follow-up" in value and len(set(value)) == len(value)



_BOARD_PREFIXES = {
    "needs-owner": ("needs owner", "needs-owner", "owner decision"),
    "in-progress": ("in progress", "in-progress", "running", "review", "implementing", "queued"),
    "pending": ("pending", "open", "opened", "backlog", "not started", "scheduled", "observing", "waiting", "ready"),
    "done": ("done", "closed", "complete", "completed", "landed", "merged", "cancelled", "canceled", "aborted"),
    "blocked": ("blocked", "failed", "held", "quota"),
}
_FORGE_REPO_PATTERN = r"[a-z0-9][a-z0-9-]*/[a-z0-9_.-]+"


def _forge_repo(value):
    if isinstance(value, str) and re.fullmatch(_FORGE_REPO_PATTERN, value, re.I) and value.split("/")[1] not in (".", ".."):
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
    "nudge_timezone": ("UTC", _timezone_valid, "local or an IANA time zone"),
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
    "Ledger": {"daily_min_ratio": _RATIO, "daily_min_baseline_rows": _POSITIVE_INT, "daily_timezone": _timezone_valid,
               "friction_default_category": _FRICTION_CATEGORY, "friction_default_severity": _FRICTION_SEVERITY,
               "usage_enabled": _BOOL, "usage_source_bytes": _POSITIVE_INT, "usage_max_rows": _POSITIVE_INT},
    "Tick": {"interval_minutes": _POSITIVE_INT, "jitter_seconds": _NONNEGATIVE_INT, "stall_minutes": _POSITIVE_INT,
             "stall_minutes_by_work_type": _stall_bounds, "max_quiet_ticks": _POSITIVE_INT,
             "pr_hold_hours": _POSITIVE_INT, "signal_timeout_seconds": _POSITIVE_INT, "signals": _NAMES},
    "Board": {key: valid for key, (_, valid, _) in _BOARD_OPTIONS.items()},
    "Supervision": {"report_progress": ("on-state-change", "always").__contains__},
    "Release": {"notify": ("active-only", "all", "none").__contains__},
    "Surface": {key: _BOOL if isinstance(default, bool) else _POSITIVE_INT
                for key, default in SURFACE_DEFAULTS.items()},
    "Review-options": {"max_rounds": _POSITIVE_INT, "stop_on_regression": _BOOL,
                       "after_cap_blocking": _review_blocking_classes,
                       "after_cap_nonblocking": _review_nonblocking_classes, "max_self_passes": _RETRY_COUNT,
                       "cross_family_high_risk": _BOOL, "allow_authorized_exception": _BOOL, "by_harness": _review_harness_scopes},
    "Refusal": {"retries": _RETRY_COUNT, "reword_first": _BOOL, "max_families": _POSITIVE_INT},
    "Retro": {"gate_manual_clear_ratio": _RATIO, "gate_min_resolved": _POSITIVE_INT, "max_groups_per_day": _POSITIVE_INT, "min_gap_hours": lambda v: _RETRY_COUNT(v) and v <= 2**31 - 1,
              "bypass_severity": lambda v: isinstance(v, str) and v in RETRO_BYPASS},
}


def _board_preferences(assets):
    return {
        "language": _preference(assets, "board.language"),
        "close_after_days": _preference(assets, "board.close_after_days"),
        "stale_hours": _preference(assets, "board.stale_hours"),
        "state_prefixes": _preference(assets, "board.state_prefixes"),
        "default_repo": _preference(assets, "board.default_repo"),
        "reconcile": _preference(assets, "board.reconcile"),
        "forge_cache_ttl_seconds": _preference(assets, "board.forge_cache_ttl_seconds"),
        "forge_batch_size": _preference(assets, "board.forge_batch_size"),
        "forge_timeout_seconds": _preference(assets, "board.forge_timeout_seconds"),
        "nudge_timezone": _preference(assets, "board.nudge_timezone"),
        "thread_id_max_chars": _preference(assets, "board.thread_id_max_chars"),
    }


def _board_options(assets, policy):
    local, project = _board_preferences(assets), _map(policy.get("Board"))
    options = {key: _process_option(project, key, local[key], default, valid)
               for key, (default, valid, _) in _BOARD_OPTIONS.items()}
    options["state_prefixes"] = {**_BOARD_PREFIXES, **options["state_prefixes"]}
    return options


def _process_preference_errors(assets):
    retro = _PROCESS_MAPS["Retro"]
    fields = (
        ("dispatch.verify", _preference(assets, "dispatch.verify"), _DISPATCH_VERIFY.__contains__, "check or off"),
        ("context.refresh_tokens", _preference(assets, "context.refresh_tokens"),
         lambda v: v == "auto" or _POSITIVE_INT(v), "positive integer, auto, or null"),
        ("context.refresh_percent", _preference(assets, "context.refresh_percent"), _CONTEXT_PERCENT, "integer from 1 to 100 or null"),
        ("select.early_handback_limit", _preference(assets, "select.early_handback_limit"), _NONNEGATIVE_INT, "non-negative integer"),
        ("select.early_handback_window_hours", _preference(assets, "select.early_handback_window_hours"), _POSITIVE_INT, "positive integer"),
        ("refusal.patterns", _preference(assets, "refusal.patterns"), _valid_refusal_patterns, "map of selectors to non-empty regex lists"),
        ("refusal.text_patterns", _preference(assets, "refusal.text_patterns"), _valid_refusal_patterns, "map of selectors to non-empty regex lists"),
        ("followups.expire_after_days", _preference(assets, "followups.expire_after_days"), _NONNEGATIVE_INT, "non-negative integer"),
        ("supervision.report_progress", _preference(assets, "supervision.report_progress"),
         _PROCESS_MAPS["Supervision"]["report_progress"], "on-state-change or always"),
        ("release.notify", _preference(assets, "release.notify"),
         _PROCESS_MAPS["Release"]["notify"], "active-only, all, or none"),
        ("ledger.repo_aliases", _preference(assets, "ledger.repo_aliases"), _repo_alias_map, "map of old names to canonical repo names"),
        ("ledger.daily_min_ratio", _preference(assets, "ledger.daily_min_ratio"), _RATIO, "number in [0, 1]"),
        ("ledger.daily_min_baseline_rows", _preference(assets, "ledger.daily_min_baseline_rows"), _POSITIVE_INT, "positive integer"),
        ("ledger.daily_timezone", _preference(assets, "ledger.daily_timezone"), _timezone_valid, "local or an IANA time zone"),
        ("ledger.friction_default_category", _preference(assets, "ledger.friction_default_category"), _FRICTION_CATEGORY, "friction category"),
        ("ledger.friction_default_severity", _preference(assets, "ledger.friction_default_severity"), _FRICTION_SEVERITY, "P0 through P3"),
        ("usage.flag_unapproved_fast", _preference(assets, "usage.flag_unapproved_fast"), _BOOL, "boolean"),
        ("ledger.usage_enabled", _preference(assets, "ledger.usage_enabled"), _BOOL, "boolean"),
        ("ledger.usage_source_bytes", _preference(assets, "ledger.usage_source_bytes"), _POSITIVE_INT, "positive integer"),
        ("ledger.usage_max_rows", _preference(assets, "ledger.usage_max_rows"), _POSITIVE_INT, "positive integer"),
        ("ledger.usage_live_seconds", _preference(assets, "ledger.usage_live_seconds"), _NONNEGATIVE_INT, "non-negative integer"),
        ("ledger.session_export_skip_ratio", _preference(assets, "ledger.session_export_skip_ratio"), _RATIO, "number in [0, 1]"),
        ("ledger.context_unknown_window_ratio", _preference(assets, "ledger.context_unknown_window_ratio"), _RATIO, "number in [0, 1]"),
        ("history.quality_events", _preference(assets, "history.quality_events"), _BOOL, "boolean"),
        ("history.quality_window_minutes", _preference(assets, "history.quality_window_minutes"), _POSITIVE_INT, "positive integer"),
        ("history.quality_min_turns", _preference(assets, "history.quality_min_turns"), _POSITIVE_INT, "positive integer"),
        ("history.quality_signals", _preference(assets, "history.quality_signals"),
         lambda value: _usage_module().valid_quality_signals(value), "map of event.field.value selectors to quality signal names"),
        ("tick.interval_minutes", _preference(assets, "tick.interval_minutes"), _POSITIVE_INT, "positive integer"),
        ("tick.jitter_seconds", _preference(assets, "tick.jitter_seconds"), _NONNEGATIVE_INT, "non-negative integer"),
        ("tick.stall_minutes", _preference(assets, "tick.stall_minutes"), _POSITIVE_INT, "positive integer"),
        ("tick.stall_minutes_by_work_type", _preference(assets, "tick.stall_minutes_by_work_type"), _stall_bounds,
         "map of work types to positive minutes"),
        ("tick.max_quiet_ticks", _preference(assets, "tick.max_quiet_ticks"), _POSITIVE_INT, "positive integer"),
        ("tick.pr_hold_hours", _preference(assets, "tick.pr_hold_hours"), _POSITIVE_INT, "positive integer"),
        ("tick.signal_timeout_seconds", _preference(assets, "tick.signal_timeout_seconds"), _POSITIVE_INT, "positive integer"),
        ("tick.signals", _preference(assets, "tick.signals"), _signal_map, "map of names to non-empty lists of strings"),
        ("workspace.branch_prefix", _preference(assets, "workspace.branch_prefix", "work/"),
         lambda v: _workspace_ref(v + "item") if isinstance(v, str) else False, "valid Git branch prefix"),
        ("workspace.base", _preference(assets, "workspace.base", "HEAD"), _workspace_ref, "Git ref or HEAD"),
        ("workspace.root", _preference(assets, "workspace.root"), _workspace_root, "absolute or ~/ path, or null"),
        ("workspace.pr_commands", _preference(assets, "workspace.pr_commands", {}),
         _workspace_pr_commands, "map of forge hosts to PR command argv"),
        ("review.max_rounds", _preference(assets, "review.max_rounds"), _POSITIVE_INT, "positive integer"),
        ("review.stop_on_regression", _preference(assets, "review.stop_on_regression"), _BOOL, "boolean"),
        ("review.after_cap_blocking", _preference(assets, "review.after_cap_blocking"), _review_blocking_classes,
         "list of distinct regression-vs-base, security, or data-loss classes"),
        ("review.after_cap_nonblocking", _preference(assets, "review.after_cap_nonblocking"), _review_nonblocking_classes,
         "list containing follow-up and optionally accepted-risk"),
        ("review.max_self_passes", _preference(assets, "review.max_self_passes"), _RETRY_COUNT, "non-negative integer"),
        ("review.cross_family_high_risk", _preference(assets, "review.cross_family_high_risk"), _BOOL, "boolean"),
        ("review.allow_authorized_exception", _preference(assets, "review.allow_authorized_exception"), _BOOL, "boolean"),
        ("review.authorized_exceptions", _preference(assets, "review.authorized_exceptions"),
         lambda values: isinstance(values, list) and all(_authorized_review_exception(row) for row in values),
         "list of approved repository, item, range and approval links"),
        ("review.legacy_item_refs", _preference(assets, "review.legacy_item_refs", {}),
         lambda value: _legacy_item_refs(value) is not None, "map of canonical forge items to unique legacy repository and ref pairs"),
        ("review.signal", _preference(assets, "review.signal", "none"), _review_signal, "status:<context>, label:<name>, or none"),
        ("review.attest", _preference(assets, "review.attest"), _PROCESS_CHOICES["Review-attest"].__contains__, "reviewer or orchestrator-with-run-id"),
        ("relative_reset_lag_minutes", _preference(assets, "relative_reset_lag_minutes"), _NONNEGATIVE_INT, "non-negative integer"),
        ("quota_reset_timezone", _preference(assets, "quota_reset_timezone"), _quota_reset_zone, "IANA time zone or null"),
        ("refusal.retries", _preference(assets, "refusal.retries"), _RETRY_COUNT, "non-negative integer"),
        ("refusal.reword_first", _preference(assets, "refusal.reword_first"), _BOOL, "boolean"),
        ("refusal.max_families", _preference(assets, "refusal.max_families"), _POSITIVE_INT, "positive integer"),
        ("rebalance", _preference(assets, "rebalance"), _PROCESS_CHOICES["Rebalance"].__contains__, "auto, suggest, or off"),
        ("worker_self_review", _preference(assets, "worker_self_review"), _PROCESS_CHOICES["Worker-self-review"].__contains__, "none, cheap, or full"),
        ("owner_language", _preference(assets, "owner_language"), _LANGUAGE, "language tag or null"),
        ("report_acks", _preference(assets, "report_acks"), _BOOL, "boolean"),
        ("prod_changes", _preference(assets, "prod_changes"), _PROCESS_CHOICES["Prod-changes"].__contains__, "delegate, direct-on-incident, or ask"),
        ("prod_window_override", _preference(assets, "prod_window_override"), _PROCESS_CHOICES["Prod-window-override"].__contains__, "ask or allow"),
        ("retro.max_groups_per_day", _preference(assets, "retro.max_groups_per_day"), retro["max_groups_per_day"], "positive integer"),
        ("retro.gate_manual_clear_ratio", _preference(assets, "retro.gate_manual_clear_ratio"), _RATIO, "number in [0, 1]"),
        ("retro.gate_min_resolved", _preference(assets, "retro.gate_min_resolved"), _POSITIVE_INT, "positive integer"),
        ("retro.min_gap_hours", _preference(assets, "retro.min_gap_hours"), retro["min_gap_hours"], "non-negative integer"),
        ("retro.bypass_severity", _preference(assets, "retro.bypass_severity"), retro["bypass_severity"], ", ".join(RETRO_BYPASS)),
    )
    board = ((f"board.{key}", value, _BOARD_OPTIONS[key][1], _BOARD_OPTIONS[key][2])
             for key, value in _board_preferences(assets).items())
    surface = ((f"surface.{key}", value, _PROCESS_MAPS["Surface"][key],
                "boolean" if isinstance(SURFACE_DEFAULTS[key], bool) else "positive integer")
               for key, value in _surface_preferences(assets).items())
    return [f"assets preferences.{key}: expected {expected}" for key, value, valid, expected in (*fields, *board, *surface)
            if (value is not None or key in ("review.signal", "review.legacy_item_refs",
                                            "workspace.base", "workspace.branch_prefix", "workspace.pr_commands"))
            and not valid(value)]


def _signal_map(value):
    return isinstance(value, dict) and _NAMES(list(value)) and all(_ARGV(argv) for argv in value.values())


def _default_repo_dir(directory=None):
    cwd = os.path.abspath(os.path.expanduser(directory)) if directory is not None else os.getcwd()
    rc, out = _git(cwd, "rev-parse", "--show-toplevel")
    top = out.strip() if rc == 0 else ""
    return top if top and os.path.isdir(top) else cwd


def _read_policy_file(path, decode_errors):
    try:
        mode = os.stat(path).st_mode
    except FileNotFoundError as exc:
        return None, str(exc) if os.path.lexists(path) else None
    except OSError as exc:
        return None, str(exc)
    if not stat.S_ISREG(mode):
        return None, "expected a regular file"
    try:
        with open(path, encoding="utf-8-sig", errors=decode_errors) as fh:
            return fh.read().splitlines(), None
    except (OSError, UnicodeError) as exc:
        return None, str(exc)


def _base_policy_reader(repo_dir, tip):
    """Read policy bytes from the verified tip without consulting the index or worktree."""
    def object_read(*args):
        try:
            return subprocess.check_output(
                ["git", "--no-replace-objects", *args], cwd=repo_dir, stderr=subprocess.DEVNULL,
                env={**os.environ, "GIT_NO_LAZY_FETCH": "1"},
            )
        except (OSError, subprocess.CalledProcessError):
            raise ValueError("fetch the exact live base commit and its tree from the trusted remote") from None

    def entries(revision, *paths):
        rows = object_read("ls-tree", "-z", revision, "--", *paths)
        result = {}
        for row in rows.split(b"\0")[:-1]:
            meta, _, name = row.partition(b"\t")
            mode, _, sha = meta.split()
            result[name.decode("ascii")] = (mode, sha.decode("ascii"))
        return result

    if object_read("cat-file", "-t", tip) != b"commit\n":
        raise ValueError("fetch the exact live base commit from the trusted remote")
    root = entries(tip, ".agents", "AGENTS.md")

    def read(rel):
        if rel.startswith(".agents/"):
            parent = root.get(".agents")
            if parent is None:
                return None, None
            if parent[0] != b"040000":
                return None, "expected a committed .agents directory"
            filename = "orchestration.md"
            entry = entries(parent[1], filename).get(filename)
        else:
            entry = root.get(rel)
        if entry is None:
            return None, None
        if entry[0] not in (b"100644", b"100755"):
            return None, "expected a regular committed policy file"
        try:
            return object_read("cat-file", "blob", entry[1]).decode("utf-8-sig").splitlines(), None
        except UnicodeError:
            return None, "expected UTF-8 policy text"

    return read


def _extract_agents_orchestration(agents_path, all_lines, err):
    """Return `(found, sec_lines, read_err)` for `AGENTS.md` `## Orchestration`."""
    if err is not None:
        return True, [], f"cannot read {agents_path}: {err}"
    if all_lines is None:
        return False, [], None
    fence = None
    in_sec = False
    sec_lines = []
    for line in all_lines:
        if fence:
            m = re.match(r"^\s{0,3}(`{3,}|~{3,})\s*$", line)
            if m and m.group(1)[0] == fence[0] and len(m.group(1)) >= len(fence):
                fence = None
            if in_sec:
                sec_lines.append(line)
            continue
        fm = re.match(r"^\s{0,3}(`{3,}|~{3,})", line)
        if fm:
            fence = fm.group(1)
            if in_sec:
                sec_lines.append(line)
            continue
        if in_sec and re.match(r"^#{1,2}\s+", line):
            break
        if not in_sec and re.match(r"^##\s+Orchestration(?:\s+#*)?\s*$", line, _I):
            in_sec = True
            continue
        if in_sec:
            sec_lines.append(line)
    return in_sec, sec_lines, None


def _has_policy_bullets(lines):
    return any(re.match(r"^[-*]\s+[^:\n]+?:", l) for l in lines)


def _locate_repo_policy(repo_dir, decode_errors="replace", *, read_file=None):
    """Return `(rel_label, file_path, lines, warnings, read_err)` or None."""
    dot_path = os.path.join(repo_dir, ".agents", "orchestration.md")
    agents_path = os.path.join(repo_dir, "AGENTS.md")
    if read_file is None:
        def read_file(rel):
            return _read_policy_file(os.path.join(repo_dir, rel), decode_errors)

    lines, err = read_file(".agents/orchestration.md")
    if err is not None:
        return ".agents/orchestration.md", dot_path, [], [], f"cannot read .agents/orchestration.md: {err}"
    if lines is not None:
        warnings = []
        ag_found, ag_lines, _ = _extract_agents_orchestration(agents_path, *read_file("AGENTS.md"))
        if ag_found and _has_policy_bullets(ag_lines):
            warnings.append("both .agents/orchestration.md and AGENTS.md ## Orchestration exist; ignoring AGENTS.md section")
        return ".agents/orchestration.md", dot_path, lines, warnings, None
    ag_found, ag_lines, ag_err = _extract_agents_orchestration(agents_path, *read_file("AGENTS.md"))
    if ag_err is not None:
        return "AGENTS.md", agents_path, [], [], ag_err
    return ("AGENTS.md", agents_path, ag_lines, [], None) if ag_found else None


def _strip_key_markup(raw_key):
    k = raw_key.strip()
    for wrap in ("**", "__", "`"):
        if len(k) > 2 * len(wrap) and k.startswith(wrap) and k.endswith(wrap):
            k = k[len(wrap):-len(wrap)].strip()
    return k


def _parse_policy_bullets(lines):
    """Extract fields, diagnostics, and recognized gate keys affected by structural errors."""
    fields = {}
    warnings = []
    errors = []
    invalid_fields = set()
    fence = None
    last_key = None
    seen_bullet = False

    def reject(line, message):
        errors.append(message)
        invalid_fields.update(POLICY_KEY_MAP[f"review-{match[1].lower()}"] for match in _POLICY_GATE_MENTION.finditer(line))

    for line in lines:
        if fence:
            m = re.match(r"^\s{0,3}(`{3,}|~{3,})\s*$", line)
            if m and m.group(1)[0] == fence[0] and len(m.group(1)) >= len(fence):
                fence = None
            continue
        fm = re.match(r"^\s{0,3}(`{3,}|~{3,})", line)
        if fm:
            fence = fm.group(1)
            last_key = None
            continue
        if not line.strip():
            last_key = None
            continue
        if re.match(r"^#{1,6}\s+", line):
            last_key = None
            continue
        if re.match(r"^[ \t]+[-*+]\s+", line):
            last_key = None
            reject(line, f"nested bullets are not supported in policy: {line.strip()}")
            continue
        if re.match(r"^\+\s+", line):
            last_key = None
            reject(line, f"unsupported '+' bullet (use '- Key: value'): {line.strip()}")
            continue
        if re.match(r"^[ \t]+\S", line):
            if last_key is None or _POLICY_GATE_DECLARATION.match(line):
                reject(line, f"unexpected indented line in policy: {line.strip()}")
                last_key = None
            else:
                fields[last_key] = fields[last_key] + " " + line.strip()
            continue
        if re.match(r"^[-*]\s+", line):
            seen_bullet = True
            last_key = None
            m = re.match(r"^[-*]\s+([^:\n]+?):\s*(.*)$", line)
            if not m:
                reject(line, f"malformed policy line (expected '- Key: value'): {line.strip()}")
                continue
            raw_key = _strip_key_markup(m.group(1))
            val = m.group(2).strip()
            key = POLICY_KEY_MAP.get(raw_key.lower())
            if not key:
                reject(line, f"unknown policy key {raw_key!r} (expected one of: {', '.join(_capped(POLICY_KEYS))})")
                continue
            if key in fields:
                errors.append(f"duplicate policy key {key!r}")
                invalid_fields.add(key)
                continue
            if not val:
                errors.append(f"{key}: empty value")
                invalid_fields.add(key)
                continue
            fields[key] = val
            last_key = key
            continue
        last_key = None
        if not seen_bullet and not _POLICY_GATE_DECLARATION.match(line):
            continue
        reject(line, f"non-bullet line in policy section (expected '- Key: value'): {line.strip()}")
    return fields, warnings, errors, invalid_fields


def _split_policy_items(text, regex_mode=False):
    """Split `;`-separated items outside `(...)`, `[...]`, backticks, and (when `regex_mode`) `/.../`."""
    items, buf = [], []
    paren, bracket, in_tick, in_rx = 0, 0, False, False
    i, n = 0, len(text)
    at_start = True
    while i < n:
        c = text[i]
        if in_rx:
            buf.append(c)
            if c == "\\" and i + 1 < n:
                buf.append(text[i + 1])
                i += 2
                continue
            if c == "/":
                in_rx = False
            i += 1
            continue
        if in_tick:
            buf.append(c)
            if c == "`":
                in_tick = False
            i += 1
            continue
        if regex_mode and at_start and c == "/":
            in_rx = True
            at_start = False
            buf.append(c)
            i += 1
            continue
        if c == "`":
            in_tick = True
        elif c == "(":
            paren += 1
        elif c == ")" and paren > 0:
            paren -= 1
        elif c == "[":
            bracket += 1
        elif c == "]" and bracket > 0:
            bracket -= 1
        elif c == ";" and paren == 0 and bracket == 0:
            item = "".join(buf).strip()
            if item:
                items.append(item)
            buf = []
            at_start = True
            i += 1
            continue
        if not c.isspace():
            at_start = False
        buf.append(c)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        items.append(tail)
    return items


def _balanced_parens(text):
    depth = 0
    for c in text:
        if c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth < 0:
                return False
    return depth == 0


def _parse_models_field(val, known_families):
    items = _split_policy_items(val)
    parsed, warnings, errors = [], [], []
    free_text = False
    for item in items:
        m = re.match(r"^(.*?)\s*(?:→|->)\s*(.+)$", item)
        if not m:
            free_text = True
            continue
        task, rhs = m.group(1).strip(), m.group(2).strip()
        if not task:
            errors.append(f"Models: missing task type before '→' in {item!r} (example: Models: ui → family:anthropic)")
            continue
        fm = re.match(r"^family:([A-Za-z0-9_-]+)(?:\s*(.*))?$", rhs)
        if not fm:
            if rhs.lower().startswith("family:"):
                errors.append(f"Models: invalid family spec in {item!r} (example: Models: ui → family:anthropic)")
            else:
                free_text = True
            continue
        fam = fm.group(1).lower()
        if known_families and fam not in known_families:
            errors.append(
                f"Models: unknown family {fam!r} (known: {', '.join(sorted(known_families))}; "
                "example: Models: ui → family:anthropic)"
            )
            continue
        rest = (fm.group(2) or "").strip()
        note = None
        if rest:
            if rest.startswith("(") and rest.endswith(")") and _balanced_parens(rest[1:-1]):
                note = rest[1:-1].strip()
            else:
                errors.append(
                    f"Models: unexpected trailing text {rest!r} in {item!r} "
                    "(wrap notes in parentheses; example: Models: ui → family:anthropic (note))"
                )
                continue
        parsed.append({"task": task, "family": fam, "note": note})

    if free_text:
        errors.append("Models: free-text format is not supported (example: Models: ui → family:anthropic)")
        return [], warnings, errors
    return parsed, warnings, errors


def _parse_high_risk_field(val, repo_dir, check_fs=True):
    items = _split_policy_items(val)
    parsed, warnings, errors = [], [], []
    free_text = False
    real_repo = os.path.realpath(repo_dir) if repo_dir else None
    ex = "example: High risk: db/migrations/**; source:<path>; class:<phrase>"
    for item in items:
        if item.startswith("source:"):
            path = item[len("source:"):].strip()
            if not path or POLICY_LINK_RE.search(path):
                errors.append(f"High risk: source: takes a plain repo-relative path: {item!r} ({ex})")
            elif path.startswith(("/", "~")) or "\\" in path or any(c.isspace() for c in path) or "*" in path or "?" in path or ".." in path.split("/"):
                errors.append(f"High risk: invalid repo-relative path {path!r} in source: ({ex})")
            elif check_fs and real_repo:
                target = os.path.join(repo_dir, path)
                real_target = os.path.realpath(target)
                if os.path.relpath(real_target, real_repo).startswith(".."):
                    errors.append(f"High risk: source path resolves outside repo: {path} ({ex})")
                elif not os.path.isfile(real_target):
                    errors.append(f"High risk: source file does not exist: {path} ({ex})")
                else:
                    parsed.append({"kind": "source", "value": path})
            else:
                parsed.append({"kind": "source", "value": path})
        elif item.startswith("class:"):
            phrase = item[len("class:"):].strip()
            if not phrase:
                errors.append(f"High risk: empty phrase after 'class:' ({ex})")
            else:
                parsed.append({"kind": "class", "value": phrase})
        elif "{" in item or "}" in item:
            errors.append(f"High risk: brace expansion unsupported in {item!r}; list each glob with ';' ({ex})")
        elif POLICY_LINK_RE.search(item) or "," in re.sub(r"\{[^}]*\}", "", item) or any(c.isspace() for c in item):
            free_text = True
        else:
            if item.startswith(("/", "~")):
                errors.append(f"High risk: glob must be repo-relative: {item!r} ({ex})")
            elif ".." in item.split("/"):
                errors.append(f"High risk: glob must not contain '..': {item!r} ({ex})")
            elif "***" in item:
                errors.append(f"High risk: invalid glob '***' in {item!r} ({ex})")
            elif ":" in item:
                errors.append(f"High risk: unknown prefix in {item!r} ({ex})")
            elif item.count("[") != item.count("]") or "[]" in item:
                errors.append(f"High risk: invalid character class in glob {item!r} ({ex})")
            else:
                parsed.append({"kind": "glob", "value": item})

    if free_text:
        errors.append(f"High risk: free-text format is not supported ({ex})")
        return [], warnings, errors
    return parsed, warnings, errors


def _split_known_failure_entry(item):
    """If `item` starts with `/`, scan past the closing unescaped `/` and parse `flags` + `=> action`."""
    s = item.strip()
    if not s.startswith("/"):
        if "=>" not in s:
            return None, None, None, True
        lhs, _, rhs = s.partition("=>")
        return lhs.strip(), "", rhs.strip(), False
    i, n = 1, len(s)
    escaped = False
    close = -1
    while i < n:
        c = s[i]
        if escaped:
            escaped = False
        elif c == "\\":
            escaped = True
        elif c == "/":
            close = i
            break
        i += 1
    if close < 0:
        if "=>" not in s:
            return None, None, None, True
        lhs, _, rhs = s.partition("=>")
        return lhs.strip(), "", rhs.strip(), False
    rest = s[close + 1:].strip()
    if "=>" not in rest:
        return None, None, None, True
    flags, _, rhs = rest.partition("=>")
    return s[: close + 1], flags.strip(), rhs.strip(), False


def _parse_known_failures_field(val):
    items = _split_policy_items(val, regex_mode=True)
    parsed, warnings, errors = [], [], []
    free_text = False
    ex = "example: Known failures: /ETIMEDOUT/ => rerun"
    for item in items:
        lhs, flags, rhs, is_free_text = _split_known_failure_entry(item)
        if is_free_text:
            free_text = True
            continue
        if flags:
            errors.append(f"Known failures: regex flags unsupported; matching is case-insensitive ({ex})")
            continue
        if not (lhs.startswith("/") and lhs.endswith("/") and len(lhs) >= 3):
            errors.append(f"Known failures: pattern {lhs!r} must be wrapped in /.../ ({ex})")
            continue
        display_rx = lhs[1:-1]
        raw_rx = display_rx.replace("\\/", "/")
        if not raw_rx:
            errors.append(f"Known failures: empty regex in {item!r} ({ex})")
            continue
        try:
            compiled = re.compile(raw_rx, _I)
        except re.error as exc:
            errors.append(f"Known failures: invalid regex {lhs!r}: {exc} ({ex})")
            continue
        if rhs == "rerun":
            parsed.append({
                "regex": raw_rx,
                "display_regex": display_rx,
                "compiled": compiled,
                "action_kind": "rerun",
                "action": RERUN_ACTION_TEXT,
            })
        elif rhs.startswith("`") and rhs.endswith("`") and len(rhs) >= 2 and "`" not in rhs[1:-1]:
            cmd = rhs[1:-1].strip()
            if not cmd:
                errors.append(f"Known failures: empty command in {item!r} ({ex})")
                continue
            parsed.append({
                "regex": raw_rx,
                "display_regex": display_rx,
                "compiled": compiled,
                "action_kind": "command",
                "action": cmd,
            })
        else:
            errors.append(f"Known failures: action {rhs!r} must be 'rerun' or a backticked command ({ex})")

    if free_text:
        errors.append(f"Known failures: free-text format is not supported ({ex})")
        return [], warnings, errors
    return parsed, warnings, errors


def _check_policy_links(key, text, policy_path, repo_dir):
    from urllib.parse import unquote

    errs = []
    stripped = re.sub(r"`[^`\n]*`", "", text)
    base_file = os.path.dirname(os.path.abspath(policy_path))
    real_repo = os.path.realpath(repo_dir)
    for target in POLICY_LINK_RE.findall(stripped):
        if POLICY_SCHEME_RE.match(target) or target.startswith("//"):
            continue
        path, _, _ = target.partition("#")
        if not path:
            continue
        rel_p = unquote(path)
        if rel_p.startswith("/"):
            cands = [os.path.normpath(os.path.join(real_repo, rel_p.lstrip("/")))]
        else:
            cands = [
                os.path.normpath(os.path.join(base_file, rel_p)),
                os.path.normpath(os.path.join(real_repo, rel_p)),
            ]
        inside = [c for c in cands if not os.path.relpath(os.path.realpath(c), real_repo).startswith("..")]
        if not any(os.path.exists(c) for c in inside):
            errs.append(f"{key}: broken link {target!r} (not found in repo)")
            continue
        if os.path.basename(rel_p) == "SKILL.md" and not any(os.path.isfile(c) for c in inside):
            errs.append(f"{key}: linked SKILL.md does not exist: {target!r}")
    return errs


def _typed_process_field(key, raw):
    if key == "Repo-name":
        return raw if re.fullmatch(r"[\w.-]+", raw) and raw not in (".", "..") else None
    if key == "Review-signal":
        return _review_signal(raw)
    if key in _PROCESS_CHOICES:
        return raw if raw in _PROCESS_CHOICES[key] else None
    if key == "Prod":
        patterns = _split_policy_items(raw)
        return patterns if patterns and all(re.fullmatch(r"\S+", p) for p in patterns) else None
    if key == "Owner-language":
        return raw if _LANGUAGE(raw) else None
    if key == "Report-acks":
        return {"true": True, "false": False}.get(raw)
    if key == "Review-skip":
        entries = [tuple(v.strip() for v in item.split("->", 1)) for item in _split_policy_items(raw)]
        for entry in entries:
            if len(entry) != 2 or not RUN_ID.fullmatch(entry[0]) or not entry[1] or "\\" in entry[1]:
                return None
            globs, _, errors = _parse_high_risk_field(entry[1], None, check_fs=False)
            if errors or len(globs) != 1 or globs[0]["kind"] != "glob":
                return None
        return entries or None
    try:
        values = json.loads(raw)
    except ValueError:
        return None
    spec = _PROCESS_MAPS[key]
    return values if isinstance(values, dict) and all(k in spec and spec[k](v) for k, v in values.items()) else None


def _review_signal(value):
    if not isinstance(value, str):
        return None
    kind, _, name = value.partition(":")
    return value if value == "none" or (kind in ("status", "label") and name and name.isprintable() and name == name.strip()) else None


def _project_options(repo_dir=None):
    root = os.path.expanduser(repo_dir) if repo_dir else _default_repo_dir()
    fields = _load_repo_policy(root, check_fs=False)["parsed"]
    return {key: val for key, val in fields.items() if val is not None}


def _process_option(override, key, value, default, valid=_POSITIVE_INT):
    return override.get(key, value if valid(value) else default)


def _friction_defaults(assets, policy):
    category = _process_option(policy, "friction_default_category", _preference(assets, "ledger.friction_default_category"), "unknown", _FRICTION_CATEGORY)
    severity = _process_option(policy, "friction_default_severity", _preference(assets, "ledger.friction_default_severity"), "P3", _FRICTION_SEVERITY)
    return category, severity


def _review_options(assets, policy):
    project = _map(policy.get("Review-options"))
    scoped = _map(_map(project.get("by_harness")).get(getattr(assets, "harness", None)))
    user_scope = getattr(assets, "scoped_review_requirement", None)
    if user_scope is False and project.get("cross_family_high_risk") is True:
        user_scope = None
    requirement = scoped.get("cross_family_high_risk", user_scope)
    global_requirement = _process_option(project, "cross_family_high_risk",
                                         _preference(assets, "review.cross_family_high_risk"), False, _BOOL)
    return {
        "max_rounds": _process_option(project, "max_rounds", _preference(assets, "review.max_rounds"), 3),
        "stop_on_regression": _process_option(project, "stop_on_regression", _preference(assets, "review.stop_on_regression"), True, _BOOL),
        "after_cap_blocking": _process_option(project, "after_cap_blocking", _preference(assets, "review.after_cap_blocking"),
                                              REVIEW_BLOCKING_CLASSES, _review_blocking_classes),
        "after_cap_nonblocking": _process_option(project, "after_cap_nonblocking", _preference(assets, "review.after_cap_nonblocking"),
                                                 REVIEW_NONBLOCKING_CLASSES, _review_nonblocking_classes),
        "max_self_passes": _process_option(project, "max_self_passes", _preference(assets, "review.max_self_passes"), 2, _RETRY_COUNT),
        "cross_family_high_risk": global_requirement if requirement is None else requirement,
        "scoped_cross_family_requirement": requirement,
        "allow_authorized_exception": _process_option(project, "allow_authorized_exception",
                                                      _preference(assets, "review.allow_authorized_exception"), False, _BOOL),
    }


def _review_outcome(record, rounds, options):
    result = record.get("result")
    if result == "clean":
        return "clean"
    if result == "design-gap" or (result == "regression" and options["stop_on_regression"]):
        return "redesign"
    if rounds >= options["max_rounds"]:
        if result in REVIEW_RESULTS and "finding_classes" in record:
            counts = record["finding_classes"]
            if counts is None or counts == {}:
                return "classify"
            if isinstance(counts, dict) and all(
                kind in REVIEW_FINDING_CLASSES and _POSITIVE_INT(count) for kind, count in counts.items()
            ) and not any(kind in counts for kind in options["after_cap_blocking"]):
                return "nonblocking"
        return "redesign"
    return "continue"


def _process_choice(policy, key, value, default):
    return policy.get(key, value if value in _PROCESS_CHOICES[key] else default)


def _worker_self_review(assets, policy):
    return _process_choice(policy, "Worker-self-review", _preference(assets, "worker_self_review"), "cheap")


def _review_availability(a, available, policy=None):
    paths = [path.replace("\\", "/").removeprefix("./") for path in _opt_list(a, "paths")]
    excludes = set(_opt_list(a, "exclude_provider"))
    if paths:
        rules = (policy if policy is not None else _project_options()).get("Review-skip", [])
        for provider, glob in rules:
            pattern = _glob_re(glob.removeprefix("./"))
            if any(pattern.fullmatch(path) for path in paths):
                excludes.add(provider)
    return [pair for pair in available if pair.partition(":")[0] not in excludes]


def _load_repo_policy(repo_dir, catalog=None, check_links=False, check_fs=True, decode_errors="replace", *, base_tip=None):
    reader = _base_policy_reader(repo_dir, base_tip) if base_tip is not None else None
    located = _locate_repo_policy(repo_dir, decode_errors=decode_errors, read_file=reader)
    if located is None:
        return {"found": False, "fields": {}, "parsed": {}, "warnings": [], "errors": [], "invalid_fields": set()}
    source_rel, source_path, sec_lines, loc_warnings, read_err = located
    if read_err is not None:
        return {
            "found": True,
            "source_rel": source_rel,
            "source_path": source_path,
            "fields": {},
            "parsed": {},
            "warnings": loc_warnings,
            "errors": [read_err],
            "invalid_fields": set(),
            "read_error": read_err,
        }
    fields, bullet_warns, errors, invalid_fields = _parse_policy_bullets(sec_lines)
    families = {str(m.get("family")).lower() for m in (catalog or {}).get("models", []) if m.get("family")}
    parsed, warnings = {}, list(loc_warnings) + bullet_warns

    for key, val in fields.items():
        if key == "Models":
            items, w, e = _parse_models_field(val, families)
            parsed[key] = items
            warnings.extend(w)
            errors.extend(e)
            if check_links:
                for it in items:
                    if it.get("note"):
                        errors.extend(_check_policy_links(key, it["note"], source_path, repo_dir))
        elif key == "High risk":
            items, w, e = _parse_high_risk_field(val, repo_dir, check_fs=check_fs)
            parsed[key] = items
            warnings.extend(w)
            errors.extend(e)
            if e:
                invalid_fields.add(key)
        elif key == "Known failures":
            items, w, e = _parse_known_failures_field(val)
            parsed[key] = items
            warnings.extend(w)
            errors.extend(e)
        elif key in ("Repo-name", "Review-signal", "Review-skip", "Prod", "Owner-language", "Report-acks") or key in _PROCESS_MAPS or key in _PROCESS_CHOICES:
            parsed[key] = _typed_process_field(key, val)
            if parsed[key] is None:
                errors.append(f"{key}: invalid value (see references/repo-policy.md)")
                invalid_fields.add(key)
        else:
            parsed[key] = val
            if check_links:
                errors.extend(_check_policy_links(key, val, source_path, repo_dir))

    return {
        "found": True,
        "source_rel": source_rel,
        "source_path": source_path,
        "fields": fields,
        "parsed": parsed,
        "warnings": warnings,
        "errors": errors,
        "invalid_fields": invalid_fields,
    }


def _load_repo_known_failures(repo_dir, explicit_repo=False):
    """Load typed `Known failures` from repo policy; keep valid entries even if others fail."""
    notes = []
    if not repo_dir or not os.path.isdir(repo_dir):
        if explicit_repo:
            notes.append(f"repo directory not found: {repo_dir}")
        return [], notes
    located = _locate_repo_policy(repo_dir)
    if located is None:
        if explicit_repo:
            notes.append(f"no repo policy found in {repo_dir}")
        return [], notes
    _, _, sec_lines, _, read_err = located
    if read_err is not None:
        if explicit_repo:
            notes.append(read_err)
        return [], notes
    fields, _, _, _ = _parse_policy_bullets(sec_lines)
    val = fields.get("Known failures")
    if not val:
        return [], notes
    items, _, errs = _parse_known_failures_field(val)
    if errs:
        n = len(errs)
        noun = "entry" if n == 1 else "entries"
        notes.append(f"repo Known failures has {n} invalid {noun}; run orch.py policy")
    known = [(it["compiled"], it["regex"], it["action"]) for it in items]
    return known, notes


def _cap_inline_list(key, rendered_items):
    """Render `; `-joined list within CAP items and ~240 chars in compact mode."""
    shown, budget = [], 240
    for it in rendered_items[:CAP]:
        next_len = sum(len(x) + 2 for x in shown) + len(it) + len(key) + 2
        if shown and next_len > budget:
            break
        shown.append(it)
    rem = len(rendered_items) - len(shown)
    line = f"{key}: " + "; ".join(shown)
    if rem > 0:
        line += f"; {_more(rem)}"
    return line


def _fmt_known_failure_item(it):
    act = "rerun" if it["action_kind"] == "rerun" else f"`{it['action']}`"
    return f"/{it['display_regex']}/ => {act}"


def _context_refresh_action(a, repo_dir, assets_path, input_tokens):
    window = _opt_int(a, "context_window")
    if input_tokens < 0 or (window is not None and window <= 0):
        _action("pass a non-negative input-token count and a positive context-window size")
        return 1
    policy = _load_repo_policy(repo_dir, check_fs=False)
    if "Context" in policy["invalid_fields"] or policy.get("read_error"):
        print("warn: context policy unavailable; check it with orch.py policy --check")
    assets = _assets_at(assets_path)
    options = _map(policy["parsed"].get("Context"))
    missing = object()
    local = {}
    for key, value, valid in (
        ("refresh_tokens", _preference(assets, "context.refresh_tokens", missing), _POSITIVE_INT),
        ("refresh_percent", _preference(assets, "context.refresh_percent", missing), _CONTEXT_PERCENT),
    ):
        if value is None or valid(value):
            local[key] = value
        elif value is not missing and (key, value) != ("refresh_tokens", "auto"):
            print(f"warn: invalid context.{key} in assets; check it with orch.py check")
    thresholds = ((key, layer[key]) for layer in (options, local)
                  for key in ("refresh_tokens", "refresh_percent") if key in layer)
    key, value = next(thresholds, ("refresh_percent", CONTEXT_REFRESH_PERCENT))
    if value is None:
        _action("keep context (token threshold disabled; refresh on harness signals)")
        return 0
    if key == "refresh_percent" and window is None:
        if model := _opt_str(a, "context_model"):
            catalog = load_catalog_with_local(_opt_str(a, "catalog") or DEF_CATALOG, assets_path)
            window = _map(resolve_implementer(catalog, model)).get("context_window")
        if not _POSITIVE_INT(window):
            _action("keep context (unknown window; pass --context-window or refresh on harness signals)")
            return 0
    threshold = value if key == "refresh_tokens" else (window * value + 99) // 100
    if input_tokens >= threshold:
        _action(f"refresh context (reached {threshold} input tokens)")
    else:
        _action(f"keep context (below {threshold} input tokens)")
    return 0


def policy_cmd(a):
    _begin(a)
    explicit_repo = _opt_str(a, "repo")
    repo_dir = os.path.abspath(explicit_repo) if explicit_repo else _default_repo_dir()
    if not os.path.isdir(repo_dir):
        print(f"error: repo directory not found: {repo_dir}")
        print("error: 1 problem(s); action: proceed with skill defaults and pass an existing path with --repo DIR")
        return 1
    ap = _opt_str(a, "assets") or def_assets()
    if (input_tokens := _opt_int(a, "context_tokens")) is not None:
        return _context_refresh_action(a, repo_dir, ap, input_tokens)
    if _opt_int(a, "context_window") is not None or _opt_str(a, "context_model"):
        _action("use --context-window or --context-model with --context-tokens")
        return 1
    cat_path = _opt_str(a, "catalog") or DEF_CATALOG
    catalog = load_catalog_with_local(cat_path, ap) if os.path.exists(cat_path) else {"models": []}
    res = _load_repo_policy(
        repo_dir,
        catalog=catalog,
        check_links=_opt_bool(a, "check"),
        check_fs=True,
    )
    if not res["found"]:
        print("ok: no policy found (defaults apply)")
        return 0

    print(f"policy: {res['source_rel']}")
    fields = res["fields"]
    parsed = res["parsed"]
    for key, raw_val in fields.items():
        val = parsed.get(key)
        if key == "Models" and val:
            if _FULL:
                print(f"Models ({len(val)}):")
                for it in val:
                    note = f" ({it['note']})" if it.get("note") else ""
                    print(f"  {it['task']} → family:{it['family']}{note}")
            else:
                rendered = [f"{it['task']} → family:{it['family']}" for it in val]
                print(_cap_inline_list("Models", rendered))
        elif key == "High risk" and val:
            if _FULL:
                print(f"High risk ({len(val)}):")
                for it in val:
                    print(f"  {it['kind']}: {it['value']}")
            else:
                rendered = [
                    it["value"] if it["kind"] == "glob" else f"{it['kind']}:{it['value']}"
                    for it in val
                ]
                print(_cap_inline_list("High risk", rendered))
        elif key == "Known failures" and val:
            if _FULL:
                print(f"Known failures ({len(val)}):")
                for it in val:
                    print(f"  {_fmt_known_failure_item(it)}")
            else:
                rendered = [_fmt_known_failure_item(it) for it in val]
                print(_cap_inline_list("Known failures", rendered))
        else:
            txt = raw_val
            if not _FULL and len(txt) > 220:
                txt = txt[:200].rstrip() + " … (rerun with --full)"
            print(f"{key}: {txt}")

    for line in _capped([f"warn: {w}" for w in res["warnings"]]):
        print(line)
    errs = res["errors"]
    for line in _capped([f"error: {e}" for e in errs]):
        print(line)
    if errs:
        print(
            f"error: {len(errs)} problem(s); action: proceed with skill defaults for the invalid field(s) "
            "and tell the user once (converting is their call; references/repo-policy.md)"
        )
        return 1
    n = len(fields)
    print(f"ok: policy valid ({n} field{'s' if n != 1 else ''})")
    return 0


# Durable state (references/supervision.md): a plan's "Current state" is rewritten in place; history goes to <slug>.log.md.
PLAN_MAX_LINES = 150  # about 2K tokens: every resume and supervision tick rereads it
PLAN_MAX_KB = 40  # about 10K tokens for the whole plan file
PLAN_LINE_MAX = 350  # tests/test_output_contract.py LINE_CHARS
_PLAN_HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
_THREAD_SNAPSHOT = ".threads.json"
_CONVERSATION_STATE = ".conversations.tick.json"
_OPEN_STATES = {"queued", "running", "waiting", "idle", "held", "quota"}
_CLOSED_STATES = {"closed", "complete", "completed", "done", "landed", "merged", "cancelled", "canceled", "aborted"}
_STALL_WAIT_KINDS = ("command", "approval", "provider-reset")


def _thread_id(value, max_chars):
    return (isinstance(value, str) and 0 < len(value) <= max_chars and value.isprintable()
            and not any(c.isspace() or c in ",|" for c in value))


def _plans_dir(a, assets_path):
    return os.path.expanduser(_opt_str(a, "plans_dir") or os.path.join(os.path.dirname(os.path.abspath(assets_path)), "plans"))


def _read_json(path):
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def _read_snapshot(path):
    return _snapshot_data(_map(_read_json(path)))


def _snapshot_thread(t):
    return (isinstance(t, dict)
            and all(isinstance(t.get(k), str) and t[k].strip() for k in ("id", "ref", "state"))
            and t["state"] in _OPEN_STATES | _CLOSED_STATES and t.get("role") in VALID_ROLES
            and ("work_type" not in t or (isinstance(t["work_type"], str) and _WORK_TYPE.fullmatch(t["work_type"])))
            and ("wait_kind" not in t or t["wait_kind"] in _STALL_WAIT_KINDS)
            and all(_BOOL(t[key]) for key in ("notifies", "pending_work") if key in t))


def _snapshot_data(data):
    threads = data.get("threads")
    if (not isinstance(data.get("repo"), str) or _suspicious_repo(data["repo"]) or not isinstance(threads, list)
            or not all(_snapshot_thread(t) for t in threads)
            or len({t["id"] for t in threads}) != len(threads)
            or ("owner_thread" in data and data["owner_thread"] not in {t["id"] for t in threads})
            or ("signals" in data and not _NAMES(data["signals"]))):
        raise ValueError("repair invalid thread snapshot")
    return data


def _snapshots(pdir, repo, aliases):
    try:
        names = sorted(os.listdir(pdir))
    except FileNotFoundError:
        return
    for name in names:
        if not name.endswith(_THREAD_SNAPSHOT):
            continue
        plan = name[:-len(_THREAD_SNAPSHOT)]
        try:
            data = _map(_read_json(os.path.join(pdir, name)))
        except (OSError, ValueError):
            if not repo:  # a scoped audit can only attribute errors from a readable repo field
                yield plan, None
            continue
        if not repo or _alias_repo(data.get("repo"), aliases) == repo:
            try:
                data = _snapshot_data(data)
            except ValueError:
                data = None
            yield plan, data


def _tick_options(assets, policy):
    project = _map(policy.get("Tick"))
    sources = _map(_preference(assets, "tick.signals"))
    local_timeout = _process_option({}, "signal_timeout_seconds", _preference(assets, "tick.signal_timeout_seconds"), 5)
    bounds = _preference(assets, "tick.stall_minutes_by_work_type", {})
    return {
        "interval": _process_option(project, "interval_minutes", _preference(assets, "tick.interval_minutes"), 30),
        "jitter": _process_option(project, "jitter_seconds", _preference(assets, "tick.jitter_seconds"), 5, _NONNEGATIVE_INT),
        "stall": _process_option(project, "stall_minutes", _preference(assets, "tick.stall_minutes"), 60),
        "stall_bounds": {**(bounds if _stall_bounds(bounds) else {}), **project.get("stall_minutes_by_work_type", {})},
        "quiet": _process_option(project, "max_quiet_ticks", _preference(assets, "tick.max_quiet_ticks"), 12),
        "hold": _process_option(project, "pr_hold_hours", _preference(assets, "tick.pr_hold_hours"), 24),
        "timeout": min(local_timeout, project.get("signal_timeout_seconds", local_timeout)),
        "signals": sources, "project_signals": project.get("signals", []),
        "review": _review_options(assets, policy),
    }


def _tick_conditions(snapshot, threads, options, now):
    signals = list(dict.fromkeys(snapshot.get("signals", []) + options["project_signals"]))
    conditions = {}
    for t in threads:
        label = _shown(_clean_ref(t["id"]), 50)
        if t["state"] == "quota":
            kind = "orchestrator-quota" if t["role"] == "orchestrator" else "quota"
            conditions[f"{kind}:{t['id']}:{t.get('run_id', '')}"] = f"{label}: stopped on quota"
        recorded = options["rounds"].get(_clean_ref(t["ref"]), [])
        reviews = recorded[-1:]
        rounds = len(recorded)
        if _is_int(t.get("review_rounds")) and t["review_rounds"] > rounds:
            rounds = t["review_rounds"]
            reviews = [(rounds, {"result": t.get("review_result")})]
        elif recorded and (base := recorded[-1][1].get("base")):
            head = recorded[-1][1].get("head")
            reviews = _unresolved_reviews([(n, row) for n, row in recorded
                                           if row.get("base") == base and row.get("head") == head])
        if any(_review_outcome(row, n, options["review"]) == "redesign" for n, row in reviews):
            conditions[f"review:{t['id']}"] = f"{label}: {rounds} review rounds require redesign (cap {options['review']['max_rounds']})"
        held = _ts({"ts": t.get("held_at")})
        if held and now - held >= timedelta(hours=options["hold"]):
            conditions[f"hold:{t['id']}"] = f"{label}: PR held for {options['hold']} hours"
    for name in signals:
        cmd = options["signals"].get(name)
        if not _ARGV(cmd):
            raise ValueError(f"configure signal {_shown(name, 50)} in preferences.tick.signals")
        try:
            result = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                    timeout=options["timeout"], check=False)
        except (OSError, ValueError, subprocess.TimeoutExpired):
            raise ValueError(f"repair signal {_shown(name, 50)}") from None
        if result.returncode == 1:
            conditions[f"signal:{name}"] = f"signal {_shown(name, 50)} tripped"
        elif result.returncode != 0:
            raise ValueError(f"repair signal {_shown(name, 50)} (exit {result.returncode})")
    return conditions


def _stall_limit(options, work):
    return options["stall_bounds"].get(work, options["stall"])


def _tick_stalls(threads, options, now, previous):
    crossings, clocks, labels = {}, {}, {}
    for thread in threads:
        if thread.get("notifies") or thread.get("pending_work") is False:
            continue
        tid = thread["id"]
        run = [thread["ref"], thread.get("run_id")]
        if thread["state"] not in ("running", "waiting", "idle") or thread.get("wait_kind"):
            clocks[tid] = {"run": run, "waiting": True}
            continue
        old = _map(previous.get(tid))
        past_run = old.get("run")
        if old.get("waiting") and isinstance(past_run, list) and past_run[:1] == run[:1]:
            resumed = now
        else:
            resumed = _ts(old) if past_run == run else None
        progress = _ts({"ts": thread.get("progress_at")})
        if resumed and (not progress or resumed > progress):
            clocks[tid] = {"run": run, "ts": resumed.isoformat()}
            since, source = resumed, "runnable since"
        else:
            since, source = progress, "last progress"
        if since is None:
            continue
        work = thread.get("work_type", thread["role"])
        limit = _stall_limit(options, work)
        age = (now - since) // timedelta(minutes=1)
        if age >= limit:
            stamp = since.astimezone(timezone.utc).isoformat(timespec="seconds")
            label = _shown(_clean_ref(tid), 50)
            key = json.dumps([tid, *run, since.astimezone(timezone.utc).isoformat()], separators=(",", ":"))
            key = f"stall:{key}"
            crossings[key] = f"{label}: no progress for {age} min ({source} {stamp}; {_shown(work, 50)} limit {limit} min)"
            labels[key] = _clean_ref(thread["ref"])
    return crossings, clocks, labels


def _managed_tick(snapshot, plan, options):
    if plan["closed"]:
        return None
    receipts = _dispatch_receipts(plan["path"])
    rows = _item_rows(plan)
    if not rows:
        raise ValueError("give the managed plan its Items table before supervising")
    assigned = {row["id"]: row for row in rows}
    ready = _ready_items(plan, options, receipts)
    resumable = {dependency for row in _unreserved_successors(plan, ready, receipts) for dependency in row["after"]}
    completion, verified = [], []
    for t in snapshot["threads"]:
        if "verified" in t:
            event, key = _lifecycle_event(_snapshot_lifecycle_event(t), options)
            if not receipts.get(key, {}).get("applied") or (event["kind"] == "terminal" and event["item"] in resumable):
                verified.append(f"verified lifecycle: {_shown(event['item'], 60)} run {_shown(event['run_id'], 100)}")
            continue
        row = assigned.get(t["ref"])
        run = t.get("run_id")
        if (t["state"] not in _CLOSED_STATES or t["role"] == "orchestrator" or not row
                or t["id"] not in row["threads"]):
            continue
        done = _state_kind(row["state"], options) == "done"
        if not isinstance(run, str) or not RUN_ID.fullmatch(run):
            if done:
                continue
            raise ValueError("refresh the managed snapshot with the closed child's verified run_id")
        record = receipts.get(_completion_key(row["id"], t["id"], run))
        if (record and not record.get("applied")) or (not record and not done):
            completion.append(f"completion: {_shown(row['id'], 60)} child {_shown(t['id'], 100)} run {_shown(run, 100)}")
    pending = bool(_pending_dispatch(receipts, plan, options))
    if not completion and not verified and not pending and all(_state_kind(r["state"], options) == "done" for r in rows):
        return None
    return {"completion": completion, "verified": verified, "pending": pending,
            "ready": sorted(row["id"] for row in ready)}


def _run_tick(a, ap, now, options, snapshot_path, state_path):
    os.stat(snapshot_path)  # do not create a lock when there is no plan to supervise
    lock_path = state_path + ".lock"
    with _file_lock(lock_path):
        snapshot = _read_snapshot(snapshot_path)
        threads = [t for t in snapshot["threads"] if t["state"] not in _CLOSED_STATES]
        plan_path = snapshot_path.removesuffix(_THREAD_SNAPSHOT) + ".md"
        managed = None
        if _opt_bool(a, "managed"):
            plan = _read_plan(plan_path)
            if not plan["span"]:
                raise ValueError("rebuild the managed plan's Current state before supervising")
            managed = _managed_tick(snapshot, plan, options["board"])
            if managed is None:
                threads = []
        if not threads and managed is None:
            with suppress(FileNotFoundError):
                os.unlink(state_path)
            # Windows cannot unlink an open lock. Try again after closing the handle.
            with suppress(FileNotFoundError, PermissionError):
                os.unlink(lock_path)
        else:
            crossings, decision = _observe_tick(a, ap, now, options, snapshot, threads,
                                                plan_path, state_path, managed=managed, snapshot_path=snapshot_path)
            return crossings, decision, {thread["id"] for thread in threads}, snapshot["repo"]
    if os.name == "nt":
        with suppress(FileNotFoundError, PermissionError):
            os.unlink(lock_path)
    return [], "stop supervision; all items closed", set(), snapshot["repo"]


def _observe_tick(a, ap, now, options, snapshot, threads, plan_path, state_path, *, managed=None, snapshot_path=None):
    members = sorted([t["id"], t["ref"]] for t in threads)
    state = _map(_read_json(state_path)) if os.path.isfile(state_path) else {}
    unchanged = state.get("members") == members
    quiet = state.get("quiet", 0) if unchanged else 0
    last_at = _ts(state) if unchanged else None
    options["rounds"] = {}
    for row in _review_rows(options["ledger"], snapshot["repo"]):
        ref = _ledger_ref_key(row.get("ref"))
        recorded = options["rounds"].setdefault(ref, [])
        recorded.append((len(recorded) + 1, row))
    active = _tick_conditions(snapshot, threads, options, now)
    stalls, clocks, stall_labels = _tick_stalls(threads, options, now, _map(state.get("stall_clocks")))
    active.update(stalls)
    day = _nudge_day(now, options["board"])
    try:
        plan = _read_plan(plan_path)
    except FileNotFoundError:  # Threads-only snapshots are supported.
        plan = {"span": None}
    plan_reason = _plan_refresh_reason(plan, snapshot, options["board"], ap, now)
    plan_key = f"plan-{plan_reason}:{day}" if plan_reason else None
    stale_reminded = state.get("stale_hint_day") == day
    if plan_key and not (plan_reason == "stale" and stale_reminded):
        active[plan_key] = "plan Items need a refresh"
    ready_key = None
    completions = managed["completion"] if managed else []
    verified = managed["verified"] if managed else []
    reconcile = managed["pending"] if managed else False
    recovering = any(key.startswith("orchestrator-quota:") for key in active)
    if managed and managed["ready"] and not recovering and not (completions or verified):
        workers = sorted((t["id"], t["state"]) for t in threads if t["role"] != "orchestrator")
        ready_key = _transition_key("ready", managed["ready"], workers)
        active[ready_key] = "ready items changed"
    crossings = {k: v for k, v in active.items() if k not in state.get("active", [])}
    interval = options["interval"] * 60
    quiet_spacing = timedelta(seconds=interval - min(options["jitter"], interval // 2))
    if crossings or completions or verified or reconcile:
        quiet, last_at = 0, now
    elif not last_at or now - last_at >= quiet_spacing:
        quiet, last_at = min(quiet + 1, options["quiet"]), now
    new_state = {"ts": last_at.isoformat(), "members": members, "quiet": quiet, "active": list(active)}
    if clocks:
        new_state["stall_clocks"] = clocks
    if stale_reminded or (plan_reason == "stale" and plan_key in crossings):
        new_state["stale_hint_day"] = day
    claim_rows = {}
    if quality_ledger := options["quality_ledger"]:
        owner = _owning_thread(plan, snapshot, options["board"]["thread_id_max_chars"])
        claims = [(key, owner, {"classification": "stalled", "ref": stall_labels[key]})
                  for key in crossings if key in stall_labels]
        if claims:
            claim_rows = _quality_claim_rows(state_path, "stalled-tick", claims, now, day)
        seen = _map(state.get("quality_claims")).get(day, ())
        seen = {key for key in seen if isinstance(key, str)} if isinstance(seen, list) else set()
        if seen or claim_rows:
            new_state["quality_claims"] = {day: sorted(seen | claim_rows.keys())}
        claim_rows = {key: row for key, row in claim_rows.items() if key not in seen}
    if new_state != state:
        _atomic_text(state_path, json.dumps(new_state) + "\n")
        if note := _append_quality_claims(quality_ledger, claim_rows.values()):
            print("note: " + note)
    ready = bool(crossings.pop(ready_key, None))
    plan_hint = "; " + _plan_refresh_action(a, plan_path, plan_reason) if plan_key in crossings else ""
    actions = []
    if any(key.startswith("orchestrator-quota:") for key in crossings):
        route = " from the allowed unbound route" if managed else ""
        actions.append("recover orchestrator quota with exhaust --self" + route
                       + " (references/orchestrator.md#quota-recovery-from-a-tick)" + plan_hint)
    elif crossings:
        tail = "; check activity and confirm stop before any replacement" if crossings.keys() & stalls.keys() else ""
        actions.append(f"wake orchestrator for {len(crossings)} threshold crossing(s){tail}{plan_hint}")
    if verified and not recovering:
        actions.append("run " + _item_action(a, "lifecycle", plan_path, None, "--snapshot", _item_action_path(snapshot_path)))
    if completions and not recovering:
        actions.append("route the listed completions to the same-turn item handler with their run IDs")
    if (ready or reconcile) and not recovering and not (completions or verified):
        actions.append("run " + _orch_command(a, "item", "ready", plan_path, preserve=("assets", "repo")))
    if actions:
        decision = "; then ".join(actions)
        details = [*crossings.values(), *verified, *completions]
        if len(actions) > 1 and len("action: " + decision) > PLAN_LINE_MAX:
            return [*actions, *details], "follow the listed actions in order"
        return details, decision
    return [], "stop supervision; quiet tick limit reached" if quiet >= options["quiet"] else "none"


_CONVERSATION_STATUSES = ("queued", "running", "waiting", "idle", "unknown")
_CONVERSATION_OUTCOMES = ("unknown", "completed", "failed", "interrupted", "cancelled", "quota")
_CONVERSATION_ALERTS = ("stalled", "failed", "interrupted", "cancelled", "quota", "finished-unreported", "no-thread", "not open")
_CONTINUE_WORK = '"Continue the assigned work and report the outcome."'


_CODEX_QUOTA_ERRORS = {
    "usage_limit_exceeded", "rate_limit_exceeded", "api_key_spend_limit_exceeded",
    "project_spend_limit_exceeded", "organization_spend_limit_exceeded",
}
_CODEX_ZONED_RESET = re.compile(r"\b\d{4}-\d{2}-\d{2}[T ]\d{1,2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:?\d{2})\b")
_CODEX_QUOTA_MESSAGE = re.compile(r"\b(?:usage limit|rate limit|quota)\s+(?:reached|exceeded)\b|\b(?:hit|exceeded) your usage limit\b", re.I)


def _codex_run_error(error, timestamp):
    code = error.get("codex_error_info")
    if isinstance(code, dict):
        code = next(iter(code), None)
    if code in ("thread_rollback_failed", "active_turn_not_steerable"):
        return None, None
    message = error.get("message")
    message = message if isinstance(message, str) else ""
    if not (isinstance(code, str) and code in _CODEX_QUOTA_ERRORS or _CODEX_QUOTA_MESSAGE.search(message)):
        return "failed", None
    reset = _ts({"ts": error.get("reset_at")}, require_offset=True)
    if reset is None and timestamp is not None:
        with suppress(ValueError, OverflowError):
            # Codex can localize absolute reset text without including its time zone.
            reset = _relative_reset(message, timestamp)
            if reset is None and (explicit := _CODEX_ZONED_RESET.search(message)):
                reset = _absolute_reset(explicit.group(), timestamp)
    return "quota", reset.isoformat() if reset else None


def _codex_session_id(value):
    try:
        return isinstance(value, str) and str(uuid.UUID(value)) == value
    except ValueError:
        return False


def _codex_rollout(path):
    thread_id, turn_id, activity, reset = None, None, None, None
    status, outcome, turn_outcome = "unknown", "unknown", None
    with open(path, "rb") as rollout:
        for line in rollout:
            try:
                record = _map(json.loads(line))
            except (UnicodeDecodeError, json.JSONDecodeError):
                if not line.endswith(b"\n"):
                    break  # Open writers may leave a partial final record.
                raise
            payload = _map(record.get("payload"))
            stamp = _ts({"ts": record.get("timestamp")}, require_offset=True)
            if stamp is not None and (activity is None or stamp > activity):
                activity = stamp
            if record.get("type") == "session_meta" and thread_id is None:
                thread_id = payload.get("id")
            if record.get("type") != "event_msg":
                continue
            kind, event_turn = payload.get("type"), payload.get("turn_id")
            if kind in ("task_started", "turn_started"):
                turn_id, status, turn_outcome = event_turn, "running", None
                continue
            if turn_id and event_turn and event_turn != turn_id:
                continue
            if kind == "error":
                if status != "running":
                    continue
                result, new_reset = _codex_run_error(payload, stamp)
            elif kind in ("task_complete", "turn_complete", "turn_aborted"):
                if error := _map(payload.get("error")):
                    result, new_reset = _codex_run_error(error, stamp)
                elif turn_outcome is not None:
                    continue  # A trailing completion must preserve the prior error or abort.
                else:
                    interrupted = kind == "turn_aborted" and payload.get("reason") not in ("replaced", "review_ended")
                    result, new_reset = ("interrupted" if interrupted else "completed"), None
            else:
                continue
            if result is not None:
                status, outcome, turn_outcome, reset = "idle", result, result, new_reset
    if not _codex_session_id(thread_id):
        raise ValueError("missing canonical Codex session ID")
    row = {"id": thread_id, "harness": "codex", "status": status, "last_run_outcome": outcome,
           "last_activity_at": activity.isoformat() if activity else None}
    if reset is not None:
        row["reset_at"] = reset
    return row


def _codex_listing_rows(paths, _max_id_chars, wanted_ids=None):
    files = {}
    directory = False
    unreadable = []

    for arg in paths:
        path = os.path.realpath(os.path.expanduser(arg))
        if os.path.isdir(path):
            directory = True
            for folder, dirs, names in os.walk(path, onerror=unreadable.append):
                dirs.sort()
                for name in sorted(fnmatch.filter(names, "rollout-*.jsonl")):
                    # The canonical basename starts with rollout-<19-character timestamp>-.
                    thread_id = name.removeprefix("rollout-")[20:].removesuffix(".jsonl").partition("_")[0]
                    if wanted_ids is None or thread_id in wanted_ids:
                        files[os.path.realpath(os.path.join(folder, name))] = None
        elif os.path.isfile(path):
            files[path] = None
        else:
            raise ValueError("pass readable Codex rollout JSONL files or a sessions directory")
    rows, skipped = [], 0
    for path in files:
        try:
            rows.append(_codex_rollout(path))
        except (ValueError, OSError):
            skipped += 1
    if not rows and (files or unreadable or not directory):
        raise ValueError("provide readable Codex rollouts with session metadata, or use App Server status in tick --snapshot")
    notes = [f"skipped {skipped} unreadable or invalid Codex rollout(s)"] if skipped else []
    if unreadable:
        notes.append(f"skipped {len(unreadable)} unreadable Codex session directories")
    return rows, notes, "open" if directory else None


_T3_LISTING = {
    "rows": "threads", "id": "threadId", "activity": "updatedAt", "status": "status",
    "blocked": "blockedOnThreadWait", "tasks": "pendingBackgroundTasks", "awaited": "awaited",
    "statuses": {"preparing": "queued", "starting": "queued", "queued": "queued",
                 "running": "running", "waiting": "waiting", "idle": "idle"},
    "outcomes": {"completed": "completed", "failed": "failed", "interrupted": "interrupted",
                 "cancelled": "cancelled", "rolled_back": "interrupted"},
}


def _adapt_listing_row(thread, adapter):
    status = thread.get(adapter["status"])
    if not isinstance(status, str):
        status = "unknown"
    outcome = adapter["outcomes"].get(status, "unknown")
    tasks = thread.get(adapter["tasks"])
    waiting = thread.get(adapter["blocked"]) is True or (
        isinstance(tasks, list) and any(_map(task).get(adapter["awaited"]) is True for task in tasks))
    row = {"id": thread.get(adapter["id"]),
           "status": "waiting" if waiting else adapter["statuses"].get(status, "idle" if outcome != "unknown" else "unknown"),
           "last_activity_at": thread.get(adapter["activity"]), "last_run_outcome": outcome}
    if isinstance(tasks, list):
        row["pending_background_work"] = bool(tasks)
    return row


def _t3_listing_coverage(pages):
    edges = {}
    for data, listing in pages:
        if "nextCursor" not in listing:
            return "partial"
        cursor = data.get("cursor")
        if "cursor" not in data:
            if len(pages) != 1 or type(listing.get("total")) is not int or listing["total"] != len(listing["threads"]):
                return "partial"
            cursor = 0
        next_cursor = listing["nextCursor"]
        if (type(cursor) is not int or cursor < 0 or cursor in edges
                or (next_cursor is not None and (type(next_cursor) is not int or next_cursor <= cursor))):
            return "partial"
        edges[cursor] = next_cursor
    cursor = 0
    while cursor in edges:
        cursor = edges.pop(cursor)
    return "open" if cursor is None and not edges else "partial"


def _t3_listing_rows(paths, max_id_chars, _wanted_ids=None):
    adapter = _T3_LISTING
    observations, invalid_ids, pages = {}, [], []
    for path in paths:
        data = _map(_read_json(os.path.expanduser(path)))
        listing = _map(data.get("structuredContent", data))
        page = listing.get(adapter["rows"])
        if not isinstance(page, list):
            raise ValueError(f"provide t3 listing JSON with a {adapter['rows']} array")
        pages.append((data, listing))
        for thread in page:
            row = _adapt_listing_row(_map(thread), adapter)
            row["harness"] = "t3"
            tid = row["id"]
            if not _thread_id(tid, max_id_chars):
                invalid_ids.append(row)
                continue
            activity = row["last_activity_at"]
            stamp = _ts({"ts": activity}, require_offset=True)
            order = (stamp is not None, stamp, activity is None)
            if tid not in observations or order > observations[tid][0]:
                observations[tid] = (order, row)
    rows = [row for _, row in observations.values()]
    return rows + invalid_ids, [], _t3_listing_coverage(pages)


_LISTING_ADAPTERS = {"codex": _codex_listing_rows, "t3": _t3_listing_rows}


def _adapt_listings(harness, paths, max_id_chars, wanted_ids=None):
    rows, notes, coverage = _LISTING_ADAPTERS[harness](paths, max_id_chars, wanted_ids)
    threads, validation_notes = _conversation_snapshot({"threads": rows}, max_id_chars)
    notes += validation_notes
    listing = {"harness": harness, "coverage": coverage} if coverage and (coverage != "open" or not notes) else {}
    return threads, notes, listing


def snapshot_cmd(a):
    _begin(a)
    assets = _assets_at(_opt_str(a, "assets") or def_assets())
    options = _board_options(assets, _project_options(a.repo))
    adapter = a.harness or getattr(assets, "adapters", {}).get("snapshot")
    if adapter not in _LISTING_ADAPTERS:
        _action("pass --from for a supported snapshot adapter")
        return 1
    try:
        threads, notes, listing = _adapt_listings(adapter, a.listings, options["thread_id_max_chars"])
        data = {"threads": list(threads.values())}
        if listing:
            data["listing"] = listing
        payload = json.dumps(data, ensure_ascii=False) + "\n"
        if a.out:
            _atomic_text(os.path.expanduser(a.out), payload)
        else:
            print(payload, end="", flush=True)
    except (ValueError, OSError) as exc:
        decision = str(exc) if type(exc) is ValueError else "provide readable harness input and a writable --out file"
        print("error: 1 problem(s); action: " + decision)
        return 1
    diagnostics = sys.stdout if a.out else sys.stderr
    for note in notes:
        print("note: " + note, file=diagnostics)
    print("action: run tick --snapshot with the saved snapshot" if a.out
          else "action: use the normalized JSON with tick --snapshot", file=diagnostics)
    return 0


def _conversation_snapshot(data, max_id_chars):
    rows = _map(data).get("threads")
    if not isinstance(rows, list):
        raise ValueError("repair invalid conversation snapshot; provide a threads array")
    threads, seen, duplicates = {}, set(), set()
    invalid = 0
    for row in rows:
        t = _map(row)
        tid = t.get("id")
        if not _thread_id(tid, max_id_chars) or (t.get("harness") == "codex" and not _codex_session_id(tid)):
            invalid += 1
            continue
        if tid in seen:
            duplicates.add(tid)
            threads.pop(tid, None)
            continue
        seen.add(tid)
        if (t.get("status") not in _CONVERSATION_STATUSES or t.get("last_run_outcome") not in _CONVERSATION_OUTCOMES
                or "last_activity_at" not in t
                or any(t.get(k) is not None and not _ts({"ts": t[k]}, require_offset=True)
                       for k in ("last_activity_at", "reset_at"))
                or t.get("wait_kind") not in (None, *_STALL_WAIT_KINDS)
                or ("pending_background_work" in t and not _BOOL(t["pending_background_work"]))
                or ("work_type" in t and (not isinstance(t["work_type"], str) or not _WORK_TYPE.fullmatch(t["work_type"])))):
            invalid += 1
            continue
        threads[tid] = t
    notes = []
    if invalid:
        notes.append(f"skipped {invalid} invalid snapshot row(s); check IDs, status, outcome, and timestamps")
    if duplicates:
        notes.append(f"ignored rows for {len(duplicates)} duplicate conversation ID(s); keep one observation per ID")
    return threads, notes


def _conversation_classification(thread, options, now):
    status, outcome = thread["status"], thread["last_run_outcome"]
    activity = _ts({"ts": thread["last_activity_at"]})
    limit = _stall_limit(options, thread.get("work_type", "implementer"))
    overdue = activity is not None and now - activity >= timedelta(minutes=limit)
    if thread.get("wait_kind") or status in ("waiting", "queued"):
        return "healthy"
    if status == "unknown":
        return "unobserved"
    if status == "running":
        return "slow" if overdue else "healthy"
    if outcome == "cancelled":
        return outcome
    if not thread.get("pending_background_work"):
        if outcome in ("failed", "interrupted", "quota"):
            return outcome
        if outcome == "completed":
            return "finished-unreported"
    if activity is None:
        return "unobserved"
    return "stalled" if overdue else "healthy"


def _active_conversation_items(rows, options):
    index = _item_index(rows)
    return {r["id"]: r for r in rows if r["needs"] is False and _ITEM_ID.fullmatch(r["id"])
            and len(index[r["id"]]) == 1 and _state_kind(r["state"], options) == "in-progress"}


def _conversation_observations(pdir, threads, options, now, listing, item_labels=None):
    complete = listing.get("coverage") == "open"
    harness = listing.get("harness")
    for slug, path, legacy_path in _board_paths(pdir, os.listdir(pdir)):
        if not path:
            continue
        plan = _read_plan(path)
        items = _active_conversation_items(_item_rows(plan), options["board"])
        if not items:
            continue
        max_id_chars = options["board"]["thread_id_max_chars"]
        owner = _owning_thread(plan, {}, max_id_chars)
        if owner is None and legacy_path:
            owner = _owning_thread(plan, _read_snapshot(legacy_path), max_id_chars)
        for item, row in items.items():
            if item_labels is not None:
                item_labels[slug, item] = _clean_ref(_usage_item_label(row))
            for tid in dict.fromkeys(row["threads"] or [None]):
                assignment_harness = row["thread_harnesses"].get(tid)
                thread = threads.get(tid)
                observed_harness = (thread or {}).get("harness", harness)
                if assignment_harness and observed_harness and assignment_harness != observed_harness:
                    thread = None
                if thread is not None:
                    kind = _conversation_classification(thread, options, now)
                elif tid is None:
                    kind = "no-thread"
                elif complete and harness and assignment_harness == harness:
                    kind = "not open"
                else:
                    kind = "unobserved"
                record = {"plan": slug, "item": item, "thread": tid, "owning_thread": owner, "classification": kind}
                if assignment_harness or (thread and observed_harness):
                    record["harness"] = assignment_harness or observed_harness
                if thread:
                    record["last_activity_at"] = thread["last_activity_at"]
                    if kind == "quota" and (reset := _ts({"ts": thread.get("reset_at")})):
                        record["reset_at"] = reset.isoformat()
                    if kind == "stalled":
                        record["stall_minutes"] = _stall_limit(options, thread.get("work_type", "implementer"))
                yield record


def _conversation_item_action(a, pdir, alert, mode, *flags):
    plan = os.path.join(pdir, alert["plan"] + ".md")
    return _item_action(a, mode, plan, alert["item"], *flags, portable=True)


def _conversation_command(label, command):
    # Keep portable paths intact. Break long commands between shell arguments so they can still be copied.
    width = PLAN_LINE_MAX - 4
    if _FULL or len(label + command) <= width:
        return [label + command]
    lines = []
    line = label.rstrip()
    for arg in shlex.split(command):
        word = shlex.quote(arg)
        if len(line) + len(word) + 3 > width:
            lines.append(line + " \\")
            line = "  " + word
        else:
            line += " " + word
    return lines + [line]


def _conversation_steps(a, pdir, assignments):
    alert = assignments[0]
    kind = alert["classification"]
    if kind == "no-thread":
        command = _conversation_item_action(a, pdir, alert, None, "--thread=<id>", "--thread-harness=<harness>")
        return ["fill <id> and <harness> from the dispatch", *_conversation_command("Run: ", command)]
    if kind == "cancelled":
        decision = "whether to keep the worker stopped or authorize a replacement"
        return [f"decide {decision}" if alert["owning_thread"] else f"ask the owning orchestrator {decision}"]
    if kind in ("finished-unreported", "not open"):
        command = _conversation_item_action(a, pdir, alert, None, "--state", "<state>")
        step = ("confirm the outcome and update the item" if kind == "not open" else
                "collect the worker's result and fill <state> with the resulting plan state")
        return [step, *_conversation_command("Run: ", command)]
    codex = alert.get("harness") == "codex"
    if kind not in ("quota", "failed"):
        if codex:
            thread = shlex.quote(alert["thread"])
            command = f"""codex exec resume -c 'service_tier="<tier>"' {thread} {_CONTINUE_WORK}"""
            return ["confirm the turn is idle and resume from its original working directory",
                    "Fill <tier> with the current service_tier from orch.py select.",
                    *_conversation_command("Run: ", command),
                    "Close stdin with < /dev/null for a headless continuation."]
        return [f"resume the worker with {_CONTINUE_WORK}"]

    if kind == "quota":
        reset = f" (reset {alert['reset_at']})" if "reset_at" in alert else ""
        steps = [f"confirm the worker is still stopped on quota{reset}. Re-select with the command below"]
    else:
        steps = ["confirm the worker is still stopped. If the failure reports quota, record the limit and prefer an in-place switch"]
    assets = _opt_str(a, "assets")
    assets_args = ["--assets", os.path.abspath(os.path.expanduser(assets))] if assets else []
    exhaust = "orch.py exhaust " + shlex.join(["<provider>", "<error>", *assets_args])
    steps.append("If the quota stop is unrecorded, fill <provider> with the provider instance and <error> with the run error.")
    steps.append("Run exhaust before selecting, or omit the exhausted pairs from <available>.")
    steps.extend(_conversation_command("Exhaust: ", exhaust))
    select_args = ["--role", "<role>", "--complexity", "<complexity>", "--risk", "<risk>",
                   "--available", "<available>", "--ref", alert["item"], *assets_args]
    steps.extend(_conversation_command("Select: ", "orch.py select " + shlex.join(select_args)))
    steps.append("Fill <role>, <complexity>, and <risk> from the dispatch. Fill <available> with discovery's comma-separated "
                 "provider:model pairs or @file. Carry over dispatch-specific flags and follow select's action.")
    if codex:
        steps.append("After an in-place Codex selection, resume the same ID from its original working directory with --model, model_reasoning_effort and service_tier from select.")
        steps.append("Apply the selected option through this harness. If none can continue this session, follow the selection action.")
    elif kind == "quota":
        steps.append(f"If select permits a switch in place, switch the worker to the selected model and send {_CONTINUE_WORK}")
    else:
        steps.append(f"If the failure reports quota and select permits a switch in place, switch the worker and send {_CONTINUE_WORK}")
    steps.append("If select permits a launch and a new thread is needed, relaunch the assignment using the handoff below.")
    steps.append("After relaunch, fill <worker-id> from Worker ID and <new-id> and <harness> from the replacement.")
    for assignment in assignments[:None if _FULL else CAP]:
        handoff = _conversation_item_action(a, pdir, assignment, "handoff", "--only", assignment["item"])
        steps.extend(_conversation_command("Handoff: ", handoff))
        record = _conversation_item_action(a, pdir, assignment, None, "--replace-thread=<worker-id>", "--thread=<new-id>",
                                           "--thread-harness=<harness>")
        steps.extend(_conversation_command("Record: ", record))
    if not _FULL and len(assignments) > CAP:
        steps.append(_more(len(assignments) - CAP))
        steps.append("Find the remaining assignments to the worker in board --json and repeat their handoff and replacement.")
    return steps


def _conversation_groups(alerts, claimed, day):
    groups = {}
    for alert in alerts:
        owner, tid = alert["owning_thread"], alert["thread"]
        recipient = owner or [alert["plan"]]
        if alert["classification"] == "not open":
            key = json.dumps(["not open", alert["plan"], alert["item"]])
        else:
            key = json.dumps([recipient, tid] if tid else [recipient, alert["plan"], alert["item"]])
        if claimed.get(key) != day:
            groups.setdefault(owner, {}).setdefault(key, []).append(alert)
    return groups


def _claim_conversations(state_path, alerts, now, day, mine, quality_ledger=None, item_labels=None):
    with _file_lock(state_path + ".lock"):
        claimed = _read_nudge_days(state_path)
        eligible = (r for r in alerts if mine is None or r["owning_thread"] == mine)
        groups = _conversation_groups(eligible, claimed, day)
        selected = {}
        limit = None if _FULL else CAP
        for owner, records in list(groups.items())[:limit]:
            selected[owner] = dict(list(records.items())[:limit])
            for key in selected[owner]:
                claimed[key] = day
        state = {"days": {k: d for k, d in claimed.items() if d >= day},
                 "observed_at": now.isoformat(), "alerts": alerts}
        _atomic_text(state_path, json.dumps(state, ensure_ascii=False) + "\n")
        if quality_ledger:
            claims = [(f"{key}:{alert['plan']}:{alert['item']}", owner,
                       {"classification": "stalled", "ref": item_labels[alert["plan"], alert["item"]]})
                      for owner, records in selected.items() for key, assignments in records.items()
                      for alert in assignments if alert["classification"] == "stalled"]
            if claims:
                rows = _quality_claim_rows(state_path, "stalled-tick", claims, now, day)
                if note := _append_quality_claims(quality_ledger, rows.values()):
                    print("note: " + note)
    return groups, selected


def _conversation_refresh(unobserved, budget, partial):
    labels = [shlex.quote(tid) for tid in unobserved]
    prefix = "refresh the snapshot to include " if partial else "provide verified observations for "
    suffix = " and rerun tick"
    if _FULL:
        return prefix + ", ".join(labels) + suffix
    for n in range(min(CAP, len(labels)), 0, -1):
        extra = f" ({_more(len(labels) - n)})" if n < len(labels) else ""
        message = prefix + ", ".join(labels[:n]) + extra + suffix
        if len(message) <= budget:
            return message
    extra = f" ({_more(len(labels) - 1)})" if len(labels) > 1 else " (rerun with --full for the complete ID)"
    width = max(1, budget - len(prefix + extra + suffix))
    return prefix + _shown(labels[0], width) + extra + suffix


def _active_worker_ids(pdir, options):
    return {tid for _, path, _ in _board_paths(pdir, os.listdir(pdir)) if path
            for row in _active_conversation_items(_item_rows(_read_plan(path)), options).values()
            for tid in row["threads"]}


def _batch_tick(a, ap, pdir, options):
    now = get_now(_opt_str(a, "now"))
    try:
        max_id_chars = options["board"]["thread_id_max_chars"]
        if a.harness:
            wanted_ids = _active_worker_ids(pdir, options["board"]) if a.harness == "codex" else None
            threads, notes, listing = _adapt_listings(a.harness, a.snapshot, max_id_chars, wanted_ids)
        else:
            data = _read_json(os.path.expanduser(a.batch_snapshot))
            threads, notes = _conversation_snapshot(data, max_id_chars)
            listing = _map(data.get("listing"))
            if notes and listing.get("coverage") == "open":
                listing = {}
    except (ValueError, OSError) as exc:
        decision = str(exc) if type(exc) is ValueError else "provide readable conversation snapshot JSON"
        print("error: 1 problem(s); action: " + decision)
        return 1
    try:
        item_labels = {} if options["quality_ledger"] else None
        observations = list(_conversation_observations(pdir, threads, options, now, listing, item_labels))
        alerts = [row for row in observations if row["classification"] in _CONVERSATION_ALERTS]
        day = _nudge_day(now, options["board"])
        groups, selected = _claim_conversations(os.path.join(pdir, _CONVERSATION_STATE), alerts, now, day, a.mine,
                                                 options["quality_ledger"], item_labels)
    except (ValueError, OSError, TypeError):
        print("error: 1 problem(s); action: restore access to valid plan and conversation tick state")
        return 1
    if a.mine is not None:
        observations = [r for r in observations if r["owning_thread"] == a.mine]
    summary = {}
    for row in observations:
        kind = row["classification"]
        summary[kind] = summary.get(kind, 0) + 1
    print("conversations: " + ", ".join(f"{count} {kind}" for kind, count in sorted(summary.items())) if summary else
          "conversations: no in-progress items")
    for note in notes:
        print("note: " + note)
    extra_owners = len(groups) - len(selected)
    remaining = bool(extra_owners)
    for owner, records in selected.items():
        print(f"orchestrator: {owner or 'unassigned'}")
        for assignments in records.values():
            alert = assignments[0]
            location = f"{_shown(alert['plan'], 60)}/{alert['item']}"
            if len(assignments) > 1:
                location += f" (+{len(assignments) - 1} assignments)"
            evidence = ""
            if alert["classification"] == "stalled":
                evidence = f" (last activity {alert['last_activity_at']}; limit {alert['stall_minutes']} min)"
            first, *steps = _conversation_steps(a, pdir, assignments)
            if alert["classification"] == "not open":
                print(f"  {location} | not open: {first}")
            else:
                print(f"  {alert['classification']}{evidence} for {location}: {first}")
            for line in _capped(f"Worker ID: {tid}" for tid in dict.fromkeys(
                    row["thread"] for row in assignments if row["thread"])):
                print("    " + line)
            for step in steps:
                print("    " + step)
        if overflow := len(groups[owner]) - len(records):
            remaining = True
            print("  " + _more(overflow))
        print("  action: follow these recovery steps" if a.mine else
              f"  action: send these steps to {shlex.quote(owner)}" if owner else
              "  action: add Owner thread: <id> to each listed plan with its orchestrator's ID and rerun tick")
    if extra_owners:
        print(_more(extra_owners))
    decisions = (["follow the listed recovery steps"] if a.mine else ["route the listed blocks"]) if selected else []
    if remaining:
        decisions.append("rerun with --full to claim the remaining blocks and steps")
    unobserved = list(dict.fromkeys(r["thread"] for r in observations if r["classification"] == "unobserved"))
    if unobserved:
        budget = PLAN_LINE_MAX - len("action: " + "; ".join(decisions + [""]))
        partial = listing.get("coverage") == "partial" and any(tid not in threads for tid in unobserved)
        decisions.append(_conversation_refresh(unobserved, budget, partial))
    elif listing.get("coverage") == "partial":
        decisions.append("refresh the snapshot with the remaining open listing pages and rerun tick")
    active = {row["thread"] for row in observations if row["thread"] in threads
              and row["classification"] not in ("finished-unreported", "not open", "cancelled")}
    if tier_actions := _tick_tier_actions(a, ap, options, now, active):
        _print_tier_actions(tier_actions, then="; ".join(decisions) or None)
    else:
        _action("; ".join(decisions) or "none")
    return 0


def tick_cmd(a):
    _begin(a)
    ap = _opt_str(a, "assets") or def_assets()
    assets = _assets_at(ap)
    policy = _project_options(_opt_str(a, "repo"))
    options = _tick_options(assets, policy)
    options.update(tier_assets=assets, tier_policy=policy)
    options["board"] = _board_options(assets, policy)
    options["ledger"] = def_ledger(ap)
    options["quality_ledger"] = _quality_claim_ledger(ap, assets, _opt_str(a, "repo"))
    if a.mine is not None and not _thread_id(a.mine, options["board"]["thread_id_max_chars"]):
        _action("pass a valid owner conversation ID with --mine")
        return 1
    if _opt_bool(a, "managed") and (a.harness or a.batch_snapshot or len(a.snapshot) != 1
                                      or not a.snapshot[0].endswith(_THREAD_SNAPSHOT)):
        _action("use tick --managed with the single plan's <slug>.threads.json snapshot")
        return 1
    if a.harness or a.batch_snapshot:
        if (a.harness and (a.batch_snapshot or not a.snapshot)) or (a.batch_snapshot and a.snapshot):
            _action("choose tick --snapshot FILE or tick --from HARNESS LISTING...")
            return 1
        return _batch_tick(a, ap, _plans_dir(a, ap), options)
    if len(a.snapshot) != 1 or a.plans_dir or a.mine is not None:
        _action("pass tick <snapshot> or tick --plans-dir <dir> --snapshot <file>")
        return 1
    path = os.path.realpath(os.path.expanduser(a.snapshot[0]))
    state = path.removesuffix(_THREAD_SNAPSHOT) + ".tick.json"
    try:
        now = get_now(_opt_str(a, "now"))
        crossings, decision, active, repo = _run_tick(a, ap, now, options, path, state)
        tier_actions = _tick_tier_actions(a, ap, options, now, active, repo)
    except ValueError as exc:
        print("error: 1 problem(s); action: " + (str(exc) if type(exc) is ValueError else "repair invalid tick or thread JSON"))
        return 1
    except (OSError, TypeError):
        print("error: 1 problem(s); action: restore access to valid tick and thread state files")
        return 1
    for detail in _capped(crossings):
        print("crossing: " + detail)
    if tier_actions:
        _print_tier_actions(tier_actions, then=decision if decision != "none" else None)
    else:
        _action(decision)
    return 0


def rebalance_cmd(a):
    _begin(a)
    ap = _opt_str(a, "assets") or def_assets()
    assets = _assets_at(ap, validate=True)
    policy = _project_options(_opt_str(a, "repo"))
    mode = _process_choice(policy, "Rebalance", _preference(assets, "rebalance"), "suggest")
    if mode == "off":
        print("ok: rebalancing is off")
        return 0
    try:
        threads = _read_snapshot(os.path.expanduser(a.snapshot))["threads"]
    except (ValueError, OSError):
        print("error: 1 problem(s); action: provide a readable thread snapshot for rebalance")
        return 1
    catalog = load_catalog_with_local(_opt_str(a, "catalog") or DEF_CATALOG, ap)
    available = [pair.strip() for pair in a.available.split(",") if pair.strip()]
    if not available or bad_available_entries(available, catalog):
        print("error: 1 problem(s); action: pass valid --available provider:model pairs")
        return 1
    offered = set()
    for pair in available:
        provider, _, model = pair.partition(":")
        if known := resolve_implementer(catalog, model):
            offered.add(f"{provider}:{known['id']}")
    current = []
    for thread in threads:
        selection = _parse_pme(thread.get("current"), allow_slash=True)
        if not selection or thread["state"] not in ("running", "waiting", "idle"):
            continue
        provider, model, effort = selection
        if known := resolve_implementer(catalog, model):
            current.append((thread, f"{provider}:{known['id']}", effort))
    overrides = _preference(assets, "tier_floors")
    overrides = {} if overrides is None else overrides
    if not isinstance(overrides, dict) or any(k not in FLOORS or type(v) not in (int, float) or not 0 <= v <= 100 for k, v in overrides.items()):
        print("error: 1 problem(s); action: fix preferences.tier_floors in assets.yaml")
        return 1
    floors = {**FLOORS, **overrides}
    pairs = sorted(offered | {pair for _, pair, _ in current})
    eligible, _, _ = candidates(catalog, assets, pairs, 0, floors, get_now(_opt_str(a, "now")), task_floor=floors["T3"])
    ranks = {c["pair"]: c["key"] for c in eligible}
    by_model = {}
    for candidate in sorted(eligible, key=lambda c: (c["key"], c["provider"])):
        if candidate["pair"] in offered:
            by_model.setdefault(candidate["model"]["id"], candidate)
    moves = []
    for thread, pair, effort in current:
        target = by_model.get(pair.partition(":")[2])
        if not target or (pair in ranks and target["key"] >= ranks[pair]):
            continue
        can_switch = mode == "auto" and thread.get("can_switch") is True
        automatic = can_switch and thread["state"] == "idle"
        change = "move" if automatic else "wait until idle" if can_switch else "suggest"
        moves.append((automatic, f"{change}: {_shown(_clean_ref(thread['id']), 50)} -> {_shown(target['pair'], 110)}@{effort}"))
    if not moves:
        print("ok: no better instance for any active thread")
        return 0
    for line in _capped([line for _, line in sorted(moves, key=lambda m: not m[0])]):
        print(line)
    if any(auto for auto, _ in moves):
        _action("apply the marked moves on idle threads and preserve model and effort")
    else:
        _action("suggest the listed instance changes; preserve model and effort")
    return 0


def _state_span(lines):
    """(start, end) of the plan's "Current state" section, heading included and the next same-or-higher heading excluded; or None."""
    for i, ln in enumerate(lines):
        m = _PLAN_HEADING.match(ln)
        if m and re.fullmatch(r"current state(?:\s*\(.*\))?:?", m.group(2).lower()):  # "## Current state (rewrite in place)" too
            level = len(m.group(1))
            end = next((j for j in range(i + 1, len(lines)) if (n := _PLAN_HEADING.match(lines[j])) and len(n.group(1)) <= level), len(lines))
            return i, end
    return None


_ITEM_COLS = (("owner", r"needs owner"), ("id", r"^(?:id|item id)$"), ("item", r"item|program|work"),
              ("what", r"what|change"), ("state", r"state|status"), ("ref", r"pr|issue|ref|link"),
              ("note", r"^notes?$"), ("after", r"^(?:after|depends on)$"), ("updated", r"^(?:updated|updated at)$"),
              ("threads", r"^threads?$"), ("thread_harnesses", r"^thread harnesses$"), ("decisions", r"^decisions$"),
              ("failure_class", r"^failure class$"),
              ("asked_at", r"^asked at$"), ("rejected_decisions", r"^rejected decisions$"))
_THREAD_HARNESS = re.compile(r"[a-z0-9][a-z0-9._-]*")
_ITEM_HEADERS = {"id": "ID", "item": "Item", "state": "State", "ref": "PR / issue", "owner": "Needs owner",
                 "note": "Note", "after": "After", "updated": "Updated"}
_OWNER_RE = re.compile(r"(?i)^(?:(no)|yes\s*:\s*(\S.*))$")
_ITEM_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_GENERATED_ITEM_ID = re.compile(r"i-[0-9a-f]{8}(?:-\d+)?", re.I)
_ITEMS_TABLE_REF = "references/supervision.md#items-table"
_TABLE_SEPARATOR = re.compile(r":?-+:?")


def _cells(line):
    # A pipe is a delimiter after an even number of backslashes.
    parts = re.split(r"(?<!\\)((?:\\\\)*)\|", line.strip())
    cells = [(part + escapes).strip() for part, escapes in zip(parts[::2], parts[1::2] + [""])]
    return cells[1:len(cells) - int(parts[-1] == "")] if parts[0] == "" else cells


def _cell_value(cell):
    return re.sub(r"\\([\\|])", r"\1", cell)


def _item_cell(value):
    return value.replace("\\", "\\\\").replace("|", "\\|")


def _item_id(title, used):
    base = "i-" + hashlib.sha256(title.encode("utf-8")).hexdigest()[:8]
    candidate, suffix = base, 1
    while candidate in used:
        suffix += 1
        candidate = f"{base}-{suffix}"
    return candidate


def _unfenced(lines):
    """`lines` with fenced code blocks blanked (same length), so examples in a plan never read as plan data."""
    out, fence = [], None
    for ln in lines:
        m = re.match(r"^\s{0,3}(`{3,}|~{3,})", ln)
        if fence:
            if m and m.group(1)[0] == fence[0] and len(m.group(1)) >= len(fence) and not ln.strip()[len(m.group(1)):].strip():
                fence = None
            out.append("")
        elif m:
            fence = m.group(1)
            out.append("")
        else:
            out.append(ln)
    return out


def _safe_path(p):
    """A path for output: `~`-relative under the home folder, else its last segment; never an absolute local path."""
    full, home = os.path.abspath(os.path.expanduser(p)), os.path.expanduser("~").rstrip(os.sep)
    if full == home or full.startswith(home + os.sep):
        return "~" + full[len(home):]
    return os.path.basename(full.rstrip(os.sep)) or "?"


def _items_layout(lines, start, end):
    for i in range(start, end):
        head = _cells(lines[i]) if lines[i].lstrip().startswith("|") else []
        if "needs owner" not in [c.lower() for c in head]:
            continue
        columns, used = {}, set()
        for key, pattern in _ITEM_COLS:
            index = next((k for k, col in enumerate(head) if k not in used and re.search(rf"\b(?:{pattern})\b", col.lower())), None)
            if index is not None:
                columns[key] = index
                used.add(index)
        rows, j = [], i + 1
        separator = None
        while j < end and lines[j].lstrip().startswith("|"):
            cells = _cells(lines[j])
            if j == i + 1 and cells and all(_TABLE_SEPARATOR.fullmatch(c) for c in cells):
                separator = cells
            else:
                row = {k: _cell_value(cells[n]) if n < len(cells) else "" for k, n in columns.items()}
                for k in _ITEM_HEADERS:
                    row.setdefault(k, "")
                row["threads"] = _after_ids(row.get("threads", ""))
                raw_harnesses = row.get("thread_harnesses")
                row["thread_harnesses"] = {}
                if raw_harnesses:
                    with suppress(ValueError):
                        stored = _map(json.loads(raw_harnesses))
                        row["thread_harnesses"] = {tid: tag for tid in row["threads"]
                                                   if isinstance(tag := stored.get(tid), str) and _THREAD_HARNESS.fullmatch(tag)}
                wide = len(cells) == len(head)
                owner = _OWNER_RE.fullmatch(row["owner"]) if wide else None
                label = row["item"] or ("" if "id" in columns else _cell_value(cells[0]) if cells else "")
                title = row.get("what") or label or row["id"]
                rows.append({**row, "item": " ".join(filter(None, (label or row["id"], row.get("what")))),
                             "title": title, "legacy_key": label if row.get("what") else "", "after": _after_ids(row["after"]),
                             "line": j, "cells": cells, "wide": wide, "needs": None if not owner else not owner[1],
                             "decision": owner[2] if owner else None,
                             "problem": None if owner else row["owner"] if wide else f"row has {len(cells)} cells, header {len(head)}"})
            j += 1
        _assign_legacy_ids(rows, "id" in columns)
        return {"start": i, "end": j, "head": head, "columns": columns, "separator": separator, "rows": rows}
    return None


def _after_ids(value):
    return [part.strip() for part in value.split(",")] if value else []


def _assign_legacy_ids(rows, explicit):
    if explicit:
        return
    # Keep legacy short codes where they were in a separate column from the title.
    legacy_ids = {r["legacy_key"] for r in rows if _ITEM_ID.fullmatch(r["legacy_key"])}
    used = set(legacy_ids)
    for row in rows:
        key = row["legacy_key"]
        row["id"] = key if key in legacy_ids else _item_id(row["title"], used)
        used.add(row["id"])


def _read_plan(path, *, strict=False):
    with open(path, encoding="utf-8", errors="strict" if strict else "replace", newline="") as fh:
        lines = fh.readlines()
        info = os.fstat(fh.fileno())
        updated = datetime.fromtimestamp(info.st_mtime, timezone.utc)
    plain = _unfenced([ln.rstrip("\r\n") for ln in lines])
    span = _state_span(plain)
    closure_markers = [index for index in range(span[0] + 1, span[1])
                       if re.fullmatch(r"<!-- orch:closed [^ ]+ -->", plain[index])] if span else []
    return {"path": path, "lines": lines, "plain": plain, "span": span,
            "closed": bool(closure_markers), "closure_markers": closure_markers,
            "layout": _items_layout(plain, *span) if span else None, "updated": updated, "mode": stat.S_IMODE(info.st_mode)}


def _item_rows(plan):
    layout = plan["layout"]
    return layout["rows"] if layout else []


def _state_kind(state, options):
    state = " ".join(state.casefold().split())
    if state == "dropped":
        return "done"
    matches = [(len(p), kind) for kind, prefixes in options["state_prefixes"].items() for prefix in prefixes
               if state.startswith(p := " ".join(prefix.casefold().split()))
               and (len(state) == len(p) or not state[len(p)].isalnum())]
    return max(matches, default=(0, None))[1]


def _item_index(rows):
    ids = {}
    for row in rows:
        ids.setdefault(row["id"], []).append(row)
    return ids


def _depends_on_self(row, ids):
    pending, seen = list(row["after"]), set()
    while pending:
        ref = pending.pop()
        if ref == row["id"]:
            return True
        if ref not in seen and len(ids.get(ref, ())) == 1:
            pending.extend(ids[ref][0]["after"])
        seen.add(ref)
    return False


def _project_items(rows, options):
    ids = _item_index(rows)
    done_candidates = []
    for row in rows:
        kind = _state_kind(row["state"], options)
        effective_kind = _state_kind(row["effective_state"], options) if row.get("lagging") else kind
        group = "needs-owner" if row["needs"] or kind == "needs-owner" else effective_kind
        blockers = []
        if not _ITEM_ID.fullmatch(row["id"]):
            blockers.append("missing or invalid item ID")
        elif len(ids[row["id"]]) > 1:
            blockers.append(f"duplicate item ID {row['id']}")
        if group == "needs-owner":
            blockers.append(row["decision"] or "owner decision")
        elif row["needs"] is None:
            blockers.append("invalid Needs owner cell")
        if kind == "blocked":
            blockers.append(row["state"])
        if not kind:
            blockers.append("unrecognized state")
        if len(set(row["after"])) != len(row["after"]):
            blockers.append("duplicate dependency")
        if _depends_on_self(row, ids):
            blockers.append("dependency cycle")
        if kind == "done" and not blockers:
            done_candidates.append(row)
        row.update(group=group if group in ("needs-owner", "in-progress", "done") else "pending", blockers=blockers,
                   readiness={"done": "finished", "in-progress": "active"}.get(kind, "ready"))

    # Dependencies are satisfied by recorded completion, including each prerequisite's own dependencies.
    finished = set()
    while True:
        complete = {r["id"] for r in done_candidates if finished.issuperset(r["after"])}
        if complete == finished:
            break
        finished = complete
    for row in rows:
        blockers = row["blockers"]
        for dep in dict.fromkeys(row["after"]):
            matches = ids.get(dep, [])
            if not matches or not _ITEM_ID.fullmatch(dep):
                blockers.append(f"missing dependency {dep or '?'}")
            elif len(matches) != 1:
                blockers.append(f"ambiguous dependency {dep}")
            elif dep not in finished:
                blockers.append(f"{dep} ({matches[0]['state'] or 'unfinished'})")
        if blockers:
            row["readiness"] = "blocked"


def _item_path(a, value, ap):
    path = os.path.expanduser(value)
    if path and os.path.basename(path) == path and not os.path.exists(path):
        path = os.path.join(_plans_dir(a, ap), path if path.endswith(".md") else path + ".md")
    return os.path.realpath(path)


def _item_action_path(value):
    path = os.path.abspath(os.path.expanduser(value))
    try:
        return os.path.relpath(path)
    except ValueError:  # A path on another drive cannot be written relative to the current directory.
        return path


def _item_action(a, mode, plan, selector=None, *flags, portable=False):
    ap = _opt_str(a, "assets") or def_assets()
    path_arg = os.path.abspath if portable else _item_action_path
    options = []
    if os.path.realpath(ap) != os.path.realpath(def_assets()):
        options.extend(("--assets", path_arg(os.path.expanduser(ap))))
    for name in ("repo",) if portable else ("repo", "plans_dir"):
        if value := _opt_str(a, name):
            options.extend(("--" + name.replace("_", "-"), path_arg(os.path.expanduser(value))))
    slug = os.path.basename(plan).removesuffix(".md")
    if portable or slug in ("sync", "handoff", "ready", "lifecycle") or slug.startswith("-") or _item_path(a, slug, ap) != os.path.realpath(plan):
        target = path_arg(plan)
        if os.path.basename(target) == target or target.startswith("-"):
            target = os.path.join(".", target)
    else:
        target = slug
    if mode:
        args = [mode, target, *flags, *options]
    elif selector.startswith("-"):
        args = [*flags, *options, "--", target, selector]
    else:
        args = [target, selector, *flags, *options]
    return "orch.py item " + shlex.join(args)


def _item_target(plan, selector, *, new=False):
    rows = _item_rows(plan)
    matches = [r for r in rows if r["id"] == selector]
    generated = _GENERATED_ITEM_ID.fullmatch(selector)
    if not matches and not generated:
        matches = [r for r in rows if selector in (r["title"], r["item"], r["legacy_key"])]
    if len(matches) > 1 or (matches and len(_item_index(rows)[matches[0]["id"]]) != 1):
        raise ValueError("use a unique item ID")
    if matches:
        return matches[0]
    missing = f"no item {_shown(selector, 60)} in {_shown(_safe_path(plan['path']), 100)}"
    if generated:
        raise ValueError(f"{missing}; use the correct ID or an explicit title for a new item")
    if not new and _ITEM_ID.fullmatch(selector):
        raise ValueError(f"{missing}; pass --new to orch.py item to create it")
    return None


def _item_changes(a, max_id_chars):
    values = {"state": a.state, "note": a.note, "ref": a.ref, "after": a.after}
    if a.replace_thread is not None and (not _thread_id(a.replace_thread, max_id_chars) or not a.thread
                                         or len(a.thread) != 1 or not _thread_id(a.thread[0], max_id_chars)):
        raise ValueError("pass --replace-thread=<old-id> and one --thread=<new-id>")
    if a.thread_harness is not None:
        if not a.thread or a.thread == [""] or not _THREAD_HARNESS.fullmatch(a.thread_harness):
            raise ValueError("pass --thread-harness with at least one --thread and a lowercase harness ID")
        if a.thread_harness == "codex" and any(not _codex_session_id(tid) for tid in a.thread):
            raise ValueError("use a canonical Codex session UUID with --thread-harness codex")
    if a.thread is not None:
        if a.thread != [""] and any(not _thread_id(t, max_id_chars) for t in a.thread):
            raise ValueError(f"give --thread a valid ID (up to {max_id_chars} characters) or pass --thread '' to clear assignments")
        values["threads"] = ", ".join(dict.fromkeys(t for t in a.thread if t))
    if a.needs_owner is not None:
        if not a.needs_owner.strip():
            raise ValueError("give --needs-owner a decision")
        values["owner"] = "yes: " + a.needs_owner.strip()
    elif a.no_needs_owner:
        values["owner"] = "no"
    if any(v and not v.isprintable() for v in values.values()):
        raise ValueError("use single-line item values")
    return {k: v.strip() for k, v in values.items() if v is not None}


def _update_thread_harnesses(row, changes, assigned_ids, harness):
    old = row.get("thread_harnesses", {})
    tags = {tid: old[tid] for tid in _after_ids(changes["threads"]) if tid in old}
    if harness:
        tags.update(dict.fromkeys(assigned_ids, harness))
    if tags != old:
        changes["thread_harnesses"] = json.dumps(tags, ensure_ascii=False) if tags else ""


def _apply_item(plan, selector, changes, options, *, new, replace_thread=None, thread_harness=None):
    rows = _item_rows(plan)
    row = _item_target(plan, selector, new=new)
    if "state" in changes and not _state_kind(changes["state"], options):
        raise ValueError("use a state from preferences.board.state_prefixes")
    if row is None:
        if replace_thread is not None:
            raise ValueError("use --replace-thread on an existing item")
        ids = _item_index(rows)
        row = {"id": _item_id(selector, ids), "title": selector, "line": None, "cells": [],
               "wide": True, "state": options["state_prefixes"]["pending"][0], "owner": "no", "after": []}
        rows.append(row)
    if not row["wide"] or not _ITEM_ID.fullmatch(row["id"]):
        raise ValueError("repair the item's column count or ID, then rerun item")
    changes = dict(changes)
    assigned_ids = _after_ids(changes.get("threads", ""))
    if replace_thread is not None:
        replacement = changes["threads"]
        existing = row["threads"]
        if replace_thread not in existing and replacement not in existing:
            raise ValueError("the old conversation is no longer assigned. Read the item with --json before updating")
        changes["threads"] = ", ".join(dict.fromkeys(replacement if tid == replace_thread else tid for tid in existing))
    if "threads" in changes:
        _update_thread_harnesses(row, changes, assigned_ids, thread_harness)
    if "after" in changes:
        deps = _after_ids(changes.pop("after"))
        ids = _item_index(rows)
        if len(set(deps)) != len(deps) or any(not _ITEM_ID.fullmatch(dep) or len(ids.get(dep, ())) != 1 for dep in deps):
            raise ValueError("give --after a comma-separated list of distinct existing IDs")
        row["after"] = deps
        if _depends_on_self(row, ids):
            raise ValueError("choose --after IDs that keep the dependency graph acyclic")
        changes["after"] = ", ".join(deps)
    row["changes"] = changes
    return row


def _write_items(plan, rows, now, *, close_note=None):
    layout, lines = plan["layout"], plan["lines"]
    if layout:
        start, end = layout["start"], layout["end"]
        head, columns = list(layout["head"]), dict(layout["columns"])
    else:
        start = end = plan["span"][1]
        head, columns = [], {}
    eol = next((chars for ln in lines if (chars := ln[len(ln.rstrip("\r\n")):])), "\n")
    headers = dict(_ITEM_HEADERS)
    for key, label in (("threads", "Threads"), ("thread_harnesses", "Thread harnesses"),
                       ("decisions", "Decisions"), ("failure_class", "Failure class"),
                       ("asked_at", "Asked at"), ("rejected_decisions", "Rejected decisions")):
        if any(key in (r.get("changes") or {}) for r in rows):
            headers[key] = label
    for key, heading in headers.items():
        if key not in columns:
            columns[key] = len(head)
            head.append(heading)

    def table_line(cells):
        return "| " + " | ".join(cells) + " |" + eol

    prefix = []
    if not layout:
        if start and not lines[start - 1].endswith(("\n", "\r")):
            prefix.append(eol)
        level = len(_PLAN_HEADING.match(plan["plain"][plan["span"][0]])[1]) + 1
        prefix.append(eol)
        if level <= 6:
            prefix.append("#" * level + " Items" + eol)
    same_header = layout and len(head) == len(layout["head"])
    rendered = prefix + [lines[start] if same_header else table_line(head)]
    separator = layout["separator"] if layout else None
    if separator and len(separator) != len(layout["head"]):
        separator = None
    rendered.append(lines[start + 1] if same_header and separator else
                    table_line((separator or []) + ["---"] * (len(head) - len(separator or []))))
    stamp = now.astimezone(timezone.utc).isoformat(timespec="seconds")
    for row in rows:
        changes = row.get("changes")
        if changes is None and same_header:
            rendered.append(lines[row["line"]])
            continue
        if not row["wide"]:
            # Keep the width mismatch visible to plan-check when unrelated rows gain columns.
            rendered.append(table_line(row["cells"] + [""] * (len(head) - len(layout["head"]))))
            continue
        cells = row["cells"] + [""] * (len(head) - len(row["cells"]))
        if not same_header:
            cells[columns["id"]] = row["id"]
            if layout and "item" not in layout["columns"]:
                cells[columns["item"]] = _item_cell(row["title"])
        if row["line"] is None:
            title_col = columns.get("what", columns["item"])
            cells[title_col] = _item_cell(row["title"])
            cells[columns["id"]] = row["id"]
            cells[columns["state"]] = _item_cell(row["state"])
            cells[columns["owner"]] = "no"
        if changes is not None:
            for key, value in {**changes, "updated": stamp}.items():
                cells[columns[key]] = _item_cell(value)
        rendered.append(table_line(cells))
    if end < len(lines) and not layout:
        rendered.append(eol)
    result = lines[:start] + rendered + lines[end:]
    if close_note is not None:
        at = plan["span"][0] + 1
        result[at:at] = [f"<!-- orch:closed {stamp} -->{eol}", f"- Closure note: {close_note}{eol}"]
    # Appending after an old final line without a terminator still needs a table row boundary.
    for i in range(len(result) - 1):
        if not result[i].endswith(("\n", "\r")):
            result[i] += eol
    _atomic_text(plan["path"], "".join(result), mode=plan["mode"])
    plan["items_written"] = True


_PLAN_FIELD = re.compile(r"^\s*(?:[-*]\s+)?(?:\*\*)?([a-z][a-z /_-]*?)(?:\*\*)?\s*:\s*(?:\*\*)?(.*)$", re.I)
_HANDOFF_FIELDS = {
    "verified head": "head", "last verified head": "head", "last verified commit": "head",
    "phase": "phase", "checks": "checks", "remaining checks": "checks", "blockers": "blockers",
    "approvals": "approvals", "approved checkpoints": "approvals", "owner decisions": "decisions",
    "artifacts": "artifacts", "skills": "skills", "phase skills": "skills",
}


def _plan_fields(lines, aliases):
    values, section, indent, list_indent = {}, None, -1, None
    for line in lines:
        if heading := _PLAN_HEADING.match(line):
            section, indent, list_indent = aliases.get(heading[2].lower()), -1, None
            continue
        depth = len(line) - len(line.lstrip())
        field = _PLAN_FIELD.match(line)
        if field and (key := aliases.get(field[1].lower())):
            section, indent, list_indent = key, depth, None
            if field[2].strip():
                values.setdefault(section, []).append(field[2].strip())
        elif section and depth > indent and (entry := re.match(r"^\s*[-*]\s+(.+)$", line)):
            list_indent = depth if list_indent is None else list_indent
            if depth == list_indent:
                values.setdefault(section, []).append(entry[1].strip())
        elif line.strip() and depth <= indent:
            section = None
    return values


def _plan_repo(plan, options):
    aliases = {"repo": "repo", "forge repo": "repo", "repository": "repo"}
    values = _plan_fields(plan["plain"][:plan["span"][1]], aliases).get("repo", [])
    return (_forge_repo(values[-1].strip("`")) if values else None) or _forge_repo(options["default_repo"])


_FORGE_REF = re.compile(
    rf"(?<![\w./-])(?:https://github\.com/(?P<url>{_FORGE_REPO_PATTERN})/(?:issues|pull)/|"
    rf"(?:(?P<repo>{_FORGE_REPO_PATTERN})\s*)?#)"
    r"(?P<first>[0-9]+)(?:\s*[-–—]\s*#?(?P<last>[0-9]+))?",
    re.I,
)
_FORGE_MD_LINK = re.compile(
    rf"\[[^\]\n]*\]\((https://github\.com/{_FORGE_REPO_PATTERN}/(?:issues|pull)/[0-9]+[^\s()]*)\)", re.I,
)
_FORGE_CACHE = ".forge-states.json"
_FORGE_STATES = ("open", "closed", "merged")
_WAITING_FOR_REVIEW = re.compile(r"\b(?:awaiting|wait(?:ing)? for) (?:a )?review(?=\s*(?:$|[).,;]))", re.I)
_STATE_BLOCKER = re.compile(r"\b(?:after|awaiting|blocked|depend(?:s|ent)? on|dependency|prerequisite|requires|until|wait(?:ing)? (?:for|on))\b", re.I)
_FORGE_NOTE = "note: forge reconciliation incomplete (unresolved refs or unavailable access)"


def _forge_matches(text):
    # The link target identifies the repo. Its display label may be a bare #N.
    return _FORGE_REF.finditer(_FORGE_MD_LINK.sub(r"\1", text))


def _forge_refs(text, default_repo, limit):
    refs, complete = set(), True
    for match in _forge_matches(text):
        repo = _forge_repo(match["url"] or match["repo"] or default_repo)
        numbers = (match["first"], match["last"] or match["first"])
        if any(len(number) > 10 for number in numbers):
            complete = False
            continue
        first, last = map(int, numbers)
        if not repo or not 0 < first <= last < 2**31 or last - first >= limit:
            complete = False
        else:
            refs.update((repo, n) for n in range(first, last + 1))
    return refs, complete


def _github_states(repo, numbers, timeout):
    """One GraphQL query per batch. Adapter returns known states, even in a partial response."""
    owner, name = repo.split("/")
    fields = " ".join(f"r{n}: issueOrPullRequest(number:{n}) {{ ... on Issue {{ issueState: state }} "
                      "... on PullRequest { pullState: state } }" for n in numbers)
    query = "query($owner:String!,$name:String!) { repository(owner:$owner,name:$name) { " + fields + " } }"
    try:
        res = subprocess.run(["gh", "api", "graphql", "--hostname", "github.com", "-f", "query=" + query,
                              "-f", "owner=" + owner, "-f", "name=" + name],
                             env={**os.environ, "GH_PROMPT_DISABLED": "1"}, timeout=timeout, stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=False)
        nodes = _map(_map(_map(json.loads(res.stdout)).get("data")).get("repository"))
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return {}
    result = {}
    for n in numbers:
        node = _map(nodes.get(f"r{n}"))
        state = node.get("pullState") or node.get("issueState")
        if state in ("OPEN", "CLOSED", "MERGED"):
            result[n] = state.lower()
    return result


def _forge_lookup(wanted, options, cache, now, fetch=_github_states):
    """Batch refs by repository. Fetch accepts (repo, numbers, timeout) and returns {number: state}."""
    ttl = options["forge_cache_ttl_seconds"]
    states, updated = {}, dict(cache)
    for repo, numbers in sorted(wanted.items()):
        stored = {n: entry for n, entry in _map(cache.get(repo)).items() if _map(entry).get("state") in _FORGE_STATES}
        missing, next_repo = [], {}
        for n in sorted(numbers):
            entry = _map(stored.get(str(n)))
            when = _ts(entry, require_offset=True)
            if when and 0 <= (now - when).total_seconds() < ttl:
                next_repo[str(n)] = entry
            else:
                missing.append(n)
        step = options["forge_batch_size"]
        for i in range(0, len(missing), step):
            batch = missing[i:i + step]
            fetched = fetch(repo, batch, options["forge_timeout_seconds"])
            next_repo.update({str(n): {"state": fetched[n], "ts": now.isoformat()} for n in batch
                              if fetched.get(n) in _FORGE_STATES})
        if stored or next_repo:
            updated[repo] = {**stored, **next_repo}
        else:
            updated.pop(repo, None)
        states.update({(repo, int(n)): r["state"] for n, r in next_repo.items()})
    return states, updated


def _forge_states(wanted, options, ap, now):
    if not wanted:
        return {}
    if options["forge_cache_ttl_seconds"]:
        path = os.path.join(os.path.dirname(os.path.realpath(ap)), _FORGE_CACHE)
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with _file_lock(path + ".lock"):
                try:
                    cache = _map(_read_json(path))
                except (OSError, ValueError):
                    cache = {}
                states, updated = _forge_lookup(wanted, options, cache, now)
                if updated != cache:
                    with suppress(OSError):
                        _atomic_text(path, json.dumps(updated) + "\n")
                return states
        except OSError:  # Use the forge without a cache when the local cache is unwritable.
            pass
    return _forge_lookup(wanted, options, {}, now)[0]


def _collect_plan_refs(plans, options):
    wanted = {}
    for plan in plans:
        default_repo = _plan_repo(plan, options) if plan["span"] else None
        for row in _item_rows(plan):
            kind = _state_kind(row["state"], options)
            if not row["wide"] or kind in (None, "done", "blocked") or _STATE_BLOCKER.search(
                    _WAITING_FOR_REVIEW.sub("", row["state"])):
                continue
            refs, row["refs_complete"] = _forge_refs(row["ref"], default_repo, options["forge_batch_size"])
            row["forge_refs"] = refs
            for repo, n in refs:
                wanted.setdefault(repo, set()).add(n)
    return wanted


def _lagging_rows(plan, states):
    lagging, incomplete = [], False
    ids = _item_index(_item_rows(plan))
    for row in _item_rows(plan):
        refs = row.get("forge_refs", ())
        resolved = row.get("refs_complete", True) and all(states.get(ref) is not None for ref in refs)
        incomplete |= not resolved
        if (refs and resolved and all(states[ref] in ("closed", "merged") for ref in refs)
                and _ITEM_ID.fullmatch(row["id"]) and len(ids[row["id"]]) == 1):
            lagging.append(row)
    return lagging, incomplete


def _item_owner_action(a, plan, options, decision="none", *, owner=None):
    if not plan.get("items_written") or _owning_thread(plan, {}, options["thread_id_max_chars"]):
        return decision
    if a is not None:
        marker = {"t3": "T3CODE_THREAD_ID", "codex": "CODEX_THREAD_ID"}.get(_CURRENT_HARNESS)
        owner = _opt_str(a, "owner_thread") or (os.environ.get(marker) if marker else None)
    value = owner if _thread_id(owner, options["thread_id_max_chars"]) else "<owning-thread-id>"
    action = f"add Owner thread: {value} as the first field under Current state in {_shown(os.path.basename(plan['path']))}"
    return action if decision == "none" or decision.startswith("none;") else f"{action}; then {decision}"


def _print_plan_receipt(plan, wanted, states, incomplete):
    observations = [(repo, number, states.get((repo, number)))
                    for repo, numbers in sorted(wanted.items()) for number in sorted(numbers)]
    rows = [{key: row[key] for key in ("id", "state", "ref", "owner", "threads", "thread_harnesses")}
            for row in _item_rows(plan)]
    receipt = {"plan": os.path.basename(plan["path"]), "items": rows, "observations": observations,
               "incomplete": incomplete}
    receipt["id"] = _transition_key("plan", receipt)
    print("plan receipt: " + json.dumps(receipt, ensure_ascii=False, separators=(",", ":")))


def _sync_items(a, plan, options, ap, now):
    wanted = _collect_plan_refs([plan], options)
    states = _forge_states(wanted, options, ap, now)
    lagging, incomplete = _lagging_rows(plan, states)
    state = options["state_prefixes"]["done"][0]
    changed = False
    if (a.apply and lagging) or a.receipt:
        observed = {(r["id"], r["state"], r["ref"], frozenset(r["forge_refs"])) for r in lagging}
        # Reconcile again under the Items lock and apply only the observations still current.
        with _file_lock(plan["path"] + ".items.lock"):
            current = _read_plan(plan["path"], strict=True)
            if current["closed"]:
                _action("none; plan closed")
                return
            if a.receipt and current["lines"] != plan["lines"]:
                _action("rerun item sync for plan changes during reconciliation")
                return
            plan = current
            _collect_plan_refs([plan], options)
            lagging, incomplete = _lagging_rows(plan, states)
            lagging = [r for r in lagging if (r["id"], r["state"], r["ref"], frozenset(r["forge_refs"])) in observed]
            changed = len(lagging) < len(observed)
            if a.apply and lagging:
                for row in lagging:
                    row["changes"] = {"state": state}
                _write_items(plan, _item_rows(plan), now)
                _retire_item_dispatches(plan["path"], {row["id"] for row in lagging})
                if a.receipt:
                    plan = _read_plan(plan["path"], strict=True)
                    plan["items_written"] = True
            if a.receipt:
                _print_plan_receipt(plan, wanted, states, incomplete)
    for line in _capped(
        f"applied: {row['id']} -> {state}" if a.apply else _item_action(a, None, plan["path"], row["id"], "--state", state)
        for row in lagging
    ):
        print(line)
    if incomplete:
        print(_FORGE_NOTE)
    if n_owner := sum(row["needs"] is True for row in lagging):
        print(f"note: {n_owner} item(s) still need the owner")
    if changed:
        _action(_item_owner_action(a, plan, options, "rerun item sync for rows changed during reconciliation"))
    elif lagging and not a.apply:
        _action(f"run the listed item commands or rerun item sync with --apply ({len(lagging)} lagging)")
    else:
        decision = _item_owner_action(a, plan, options)
        _action(decision if decision != "none" or not lagging else f"none; updated {len(lagging)} lagging item(s)")


_HANDOFF_SECRET_FIELD = re.compile(
    r"(?i)\b(?:[\w.-]*(?:api[ _-]*key|(?:access|private)[ _-]*key|password|passwd|pwd|secret|token|credential|cookie|session)"
    r"[\w.-]*|(?:[\w.-]+[._-])?auth|pass)[\"'*`]*\s*[:=]\s*\S.*$"
)
_HANDOFF_AUTH_HEADER = re.compile(r"(?i)^\s*[\"'*`]*authorization[\"'*`]*\s*[:=].*$|\bauthorization\s*:\s*Basic\s+\S+")
_HANDOFF_OPTION_VALUE = r"""(?:"[^"]*"|'[^']*'|\S+)"""
_HANDOFF_PASSWORD_OPTION = re.compile(
    rf"(?i)(?<![\w-])(--?(?:password|passwd|pwd)[ \t]+(?:-p[ \t]+)?){_HANDOFF_OPTION_VALUE}"
    rf"(?:([ \t]+-p[ \t]+){_HANDOFF_OPTION_VALUE})?"
)
_HANDOFF_PASSWORD_WORD = re.compile(r"""(?i)\b(password|passwd|pwd)([ \t]+)(?:"[^"]*"|'[^']*'|(?=\S*(?:\d|[^\w\s-]))\S+)""")
_HANDOFF_CREDENTIAL_URL = re.compile(r"(?<=://)[^\s/@]+@")
_HANDOFF_BEARER = re.compile(r"(?i)\bBearer\s+\S+")
_HANDOFF_TOKEN = re.compile(
    r"\b(?:AIza[A-Za-z0-9_-]{35}|(?:glpat-|xapp-)[A-Za-z0-9_-]+|(?:https?://)?hooks\.slack\.com/services/[^\s<>]+)"
)
_HANDOFF_PEM = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)")


def _handoff_text(value, limit=155):
    value = _HANDOFF_PEM.sub("<redacted>", value)
    value = _HANDOFF_SECRET_FIELD.sub("<redacted>", value)
    value = _HANDOFF_AUTH_HEADER.sub("<redacted>", value)
    value = _HANDOFF_PASSWORD_OPTION.sub(
        lambda match: match[1] + "<redacted>" + (match[2] + "<redacted>" if match[2] else ""), value)
    value = _HANDOFF_PASSWORD_WORD.sub(r"\1\2<redacted>", value)
    value = _HANDOFF_CREDENTIAL_URL.sub("<redacted>@", value)
    value = _HANDOFF_BEARER.sub("Bearer <redacted>", value)
    value = _HANDOFF_TOKEN.sub("<redacted>", value)
    value = _SECRETISH.sub("<redacted>", value)
    value = "".join(ch for ch in value if ch.isprintable())
    return value if limit is None else _shown(value, limit)


def _handoff(plan, options, selector=None):
    state = _HANDOFF_PEM.sub("<redacted>", "\n".join(plan["plain"][slice(*plan["span"])]))
    fields = _plan_fields(state.split("\n"), _HANDOFF_FIELDS)
    head = next((v.strip("`") for v in reversed(fields.get("head", [])) if COMMIT_SHA.fullmatch(v.strip("`"))), "unrecorded")
    rows = _item_rows(plan)
    _project_items(rows, options)
    if selector is not None:
        row = _item_target(plan, selector)
        if row is None:
            raise ValueError("give --only an existing item ID")
        rows = [row]
    ready = [row for row in rows if row["readiness"] == "ready"]
    active = [row for row in rows if row["readiness"] == "active"]
    decisions = [*fields.get("decisions", []), *[r["decision"] or "owner decision for " + r["id"] for r in rows if r["group"] == "needs-owner"]]
    print(f"handoff: {_handoff_text(_safe_path(plan['path']))}; verified head: {head}")
    sections = {
        "phase": fields.get("phase", []), "ready": [f"{r['id']} {r['title']}" for r in ready],
        "active": [f"{r['id']} {r['title']}" for r in active],
        "blocked": fields.get("blockers", []) + [f"{r['id']}: " + ", ".join(_capped(r["blockers"]))
                                                  for r in rows if r["readiness"] == "blocked"],
        "owner decision": decisions, "approval": fields.get("approvals", []),
        "remaining check": fields.get("checks", []), "artifact": fields.get("artifacts", []), "skill": fields.get("skills", []),
    }
    for label, values in sections.items():
        for value in _capped(_handoff_text(v) for v in values):
            print(f"{label}: {value}")
    if ready or active:
        row = (ready or active)[0]
        verb = "take" if ready else "resume"
        decision = f"{verb} {_handoff_text(row['id'] + ' ' + row['title'])} through the existing gates"
    elif decisions:
        decision = "bring the listed decisions to the owner"
    elif sections["remaining check"]:
        decision = "run the first remaining check"
    elif sections["blocked"]:
        decision = "resolve the first blocker"
    else:
        decision = "no remaining work recorded"
    _action(decision)


def _dispatch_receipts(path):
    try:
        receipts = _read_json(path + ".dispatch.json")
    except FileNotFoundError:
        return {}
    if not isinstance(receipts, dict) or any(
        not re.fullmatch(r"(launch|complete|milestone)-[0-9a-f]{32}", key) or not isinstance(record, dict)
        or any(not isinstance(record.get(field), str) for field in ("item", "step", "state"))
        or any(not isinstance(record[field], str) for field in ("thread", "harness", "run", "repo") if field in record)
        or (key.startswith("milestone-") and
            (not _BOOL(record.get("report")) or not isinstance(record.get("event"), dict)
             or not isinstance(record.get("before"), dict) or not isinstance(record.get("changes"), dict)))
        or ("applied" in record and not _BOOL(record["applied"]))
        or ("retired" in record and record["retired"] not in ("item closed", "no child found"))
        or (key.startswith("complete-") and
            (not isinstance(record.get("target"), str) or not isinstance(record.get("thread"), str)))
        for key, record in receipts.items()
    ):
        raise ValueError("restore the plan's dispatch receipts before retrying")
    return receipts


def _write_dispatch_receipts(path, receipts):
    _atomic_text(path + ".dispatch.json", json.dumps(receipts, indent=2) + "\n")


def _transition_key(kind, *identity):
    digest = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
    return f"{kind}-{digest[:32]}"


def _unsettled_dispatch(record):
    return "thread" not in record and "retired" not in record


def _pending_dispatch(receipts, plan, options, item=None):
    closed = {row["id"] for row in _item_rows(plan) if _state_kind(row["state"], options) == "done"}
    return [(key, record) for key, record in receipts.items()
            if _unsettled_dispatch(record) and record["item"] not in closed
            and (item is None or record["item"] == item)]


def _retire_item_dispatches(path, items):
    receipts = _dispatch_receipts(path)
    retired = [r for r in receipts.values() if r["item"] in items and _unsettled_dispatch(r)]
    if retired:
        for record in retired:
            record["retired"] = "item closed"
        _write_dispatch_receipts(path, receipts)
    return len(retired)


def _reconcile_dispatch(key, workspace=""):
    print(f"request: {key}")
    if workspace:
        print(workspace)
    return "reconcile the printed dispatch request with the harness before sending again"


def _workspace_ref(value):
    return (isinstance(value, str) and bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_./-]*", value))
            and all(part and not part.startswith(".") and not part.endswith(".lock")
                    for part in value.split("/")) and ".." not in value and not value.endswith("."))


def _workspace_root(value):
    return value is None or (isinstance(value, str) and value.isprintable()
                             and (os.path.isabs(value) or value.startswith("~/")))


def _workspace_pr_commands(value):
    return isinstance(value, dict) and all(
        isinstance(host, str) and re.fullmatch(r"[a-z0-9][a-z0-9.-]*(?::[0-9]+)?", host)
        and _ARGV(argv) and all(arg.isprintable() for arg in argv)
        for host, argv in value.items()
    )


def _dispatch_repo(row, plan, options):
    ref = row["ref"]
    canonical = re.finditer(rf"(?<![\w./-]){_LANDING_ITEM.pattern}", ref, re.IGNORECASE)
    repos = {_policy_forge_repo(match["repo"]) for match in canonical
             if any(char in match["repo"].split("/", 1)[0] for char in ".:")}
    repos.update(f"github.com/{repo}" for match in _forge_matches(ref)
                 if (repo := _forge_repo(match["url"] or match["repo"])))
    plan_repo = _plan_repo(plan, options)
    target = f"github.com/{plan_repo}" if plan_repo else None
    if len(repos) > 1:
        if target not in repos:
            raise ValueError("use one target repository per item or set Repo: to its target")
        return target
    return next(iter(repos), target)


def _dispatch_workspace(repo, item, assets, ap):
    if repo is None:
        return "note: target repository unknown; add owner/repo to the ref or Repo: to the plan"
    checkout = _default_repo_dir()
    if _checkout_has_forge_repo(checkout, repo):
        return ""
    host, _, repo_path = repo.partition("/")
    if any(part in (".", "..") for part in repo_path.split("/")):
        raise ValueError("use a canonical target repository path")
    name = repo_path.rsplit("/", 1)[-1]
    status, common = _git(checkout, "rev-parse", "--path-format=absolute", "--git-common-dir")
    parent = (Path(common.strip()).parent if status == 0 else Path(checkout)).parent
    source = parent / name
    root = _preference(assets, "workspace.root")
    commands = _preference(assets, "workspace.pr_commands", {})
    errors = [error for error in _process_preference_errors(assets) if error.startswith("assets preferences.workspace.")]
    if errors:
        raise ValueError(f"{ap}: " + "; ".join(errors))
    path = (Path(root).expanduser() if root else parent / f"{name}-wt") / item
    url = f"https://{repo}.git"
    git = ["git", "-C", str(source)]
    remote = next(_checkout_forge_remotes(source, repo), None)
    if remote is None and os.path.lexists(source):
        raise ValueError(f"{source} belongs to another checkout; place the {repo} checkout at that path or move the conflicting directory")
    base = _preference(assets, "workspace.base", "HEAD")
    branch = _preference(assets, "workspace.branch_prefix", "work/") + item
    fetch = shlex.join([*git, "fetch", "--", remote or "origin", base])
    add = [*git, "worktree", "add"]
    existing_branch = shlex.join([*git, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"])
    attach = shlex.join([*add, str(path), branch])
    create_branch = shlex.join([*add, "-b", branch, str(path), "FETCH_HEAD"])
    init = ""
    if remote is None:
        clone = shlex.join(["git", "clone", "--", url, str(source)])
        configured = shlex.join([*git, "config", "--get", "remote.origin.url"])
        source_path = shlex.quote(str(source))
        init = (f'{{ if [ -e {source_path} ] || [ -L {source_path} ]; then '
                f'[ "$({configured})" = {shlex.quote(url)} ]; else {clone}; fi; }} && ')
    worktree = ["git", "-C", str(path)]
    common_dir = ["rev-parse", "--path-format=absolute", "--git-common-dir"]
    actual = shlex.join([*worktree, *common_dir])
    expected = shlex.join([*git, *common_dir])
    actual_branch = shlex.join([*worktree, "symbolic-ref", "--quiet", "--short", "HEAD"])
    status = shlex.join([*worktree, "status", "--short"])
    reuse = (f'actual=$({actual}) && expected=$({expected}) && [ "$actual" = "$expected" ] '
             f'&& [ "$({actual_branch})" = {shlex.quote(branch)} ] && {status}')
    quoted_path = shlex.quote(str(path))
    create = (f"if [ -e {quoted_path} ] || [ -L {quoted_path} ]; then {reuse}; "
              f"else {init}if {existing_branch}; then {attach}; "
              f"else {fetch} && {create_branch}; fi; fi")
    if host in commands:
        publish = shlex.join([*commands[host], repo])
    elif host == "github.com":
        publish = shlex.join(["gh", "pr", "create", "-R", repo_path])
    else:
        raise ValueError(f"configure preferences.workspace.pr_commands for {host} before preparing dispatch")
    return (f"WORKSPACE: {repo}\n"
            f"Path: {path}\n"
            f"Create: {create}\n"
            f"PR fallback (run from the worktree): {publish}")


def _item_dispatch(a, plan, row, changes, options, now, gate, assets, ap):
    try:
        return _item_dispatch_decision(a, plan, row, changes, options, now, gate, assets, ap)
    except ValueError:
        gate.hold("dispatch-guard")
        raise


def _item_dispatch_decision(a, plan, row, changes, options, now, gate, assets, ap):
    path, item = plan["path"], row["id"]
    key = _dispatch_key(plan, row, a.dispatch)
    receipts = _dispatch_receipts(path)
    record = receipts.get(key)
    gate.inputs = {"step": a.dispatch, "worker": a.thread, "run": a.worker_run,
                   "harness": a.thread_harness, "state": row["state"], "owners": row["threads"],
                   "receipts": [entry for entry in receipts.values() if entry["item"] == item]}
    if a.abandon_dispatch:
        if not record or "thread" in record:
            raise ValueError("abandon a prepared dispatch without a recorded child")
        if "retired" not in record:
            record["retired"] = "no child found"
            _write_dispatch_receipts(path, receipts)
        gate.passed(manual="override")
        return "none; dispatch retired (" + record["retired"] + ")"
    if record and record.get("retired") == "no child found" and a.thread is not None:
        raise ValueError("use a non-abandoned dispatch when recording a child")
    if record is not None and "thread" in record:
        if a.thread is not None and a.thread != [record["thread"]]:
            raise ValueError("use the child ID already recorded for this dispatch")
        if a.worker_run and record.get("run") not in (None, a.worker_run):
            raise ValueError("use the run ID already recorded for this dispatch")
        if a.worker_run and record.get("harness") not in (None, a.thread_harness):
            raise ValueError("use the harness already recorded for this dispatch")
        register_run = bool(a.worker_run and "run" not in record)
        if (not register_run and
                (not a.thread or not a.thread_harness or row["thread_harnesses"].get(a.thread[0]) == a.thread_harness)):
            gate.passed()
            return "none; dispatch already recorded"
        if a.thread[0] not in row["threads"]:
            raise ValueError("the recorded dispatch is no longer assigned")
    if a.thread is None:
        closed = _state_kind(row["state"], options) == "done"
        if record is not None:
            if reason := record.get("retired") or ("item closed" if closed else None):
                return f"none; dispatch retired ({reason})"
        elif pending := _pending_dispatch(receipts, plan, options, item):
            key, record = pending[0]
        if record is not None:
            workspace = _dispatch_workspace(record.get("repo"), item, assets, ap)
            gate.hold("dispatch-reconcile")
            return _reconcile_dispatch(key, workspace)
        _project_items(_item_rows(plan), options)
        if row["readiness"] not in ("ready", "active"):
            raise ValueError("resolve the item's recorded blockers before dispatch")
        repo = _dispatch_repo(row, plan, options)
        workspace = _dispatch_workspace(repo, item, assets, ap)
        receipts[key] = {"item": item, "step": a.dispatch, "state": row["state"]}
        if repo:
            receipts[key]["repo"] = repo
        _write_dispatch_receipts(path, receipts)
        gate.passed()
        print(f"request: {key}")
        if workspace:
            print(workspace)
        command = _orch_command(a, "item", path, item, "--dispatch", a.dispatch,
                                "--thread=<child-id>", "--thread-harness=<harness>", "--worker-run=<run-id>",
                                "--expected=<P:M@E,tier>", "--observed=<file>",
                                preserve=("assets", "repo"))
        return ("dispatch with the printed request ID; fill the selection and returned values (omit unavailable run or observation), "
                "then run " + command)
    if record is None:
        raise ValueError("prepare the dispatch with item --dispatch before recording a child")
    thread = a.thread[0]
    for milestone in receipts.values():
        event = milestone.get("event")
        if not event or milestone.get("applied") or event.get("request_id") != key:
            continue
        if (thread != event["worker"] or a.thread_harness not in (None, event["harness"])
                or a.worker_run not in (None, event["run_id"])):
            raise ValueError("match the worker, harness and run in the interrupted milestone")
        _finish_milestone(plan, row, milestone, key, receipts, options, now)
        gate.passed()
        return "none; dispatch recorded"
    update = _dispatch_assignment(row, record, thread, a.thread_harness, changes, options)
    if thread not in row["threads"] or "thread_harnesses" in update:
        _apply_item(plan, item, update, options, new=False)
        _write_items(plan, _item_rows(plan), now)
    _record_dispatch_worker(receipts, key, thread, a.thread_harness, a.worker_run)
    _write_dispatch_receipts(path, receipts)
    gate.passed()
    return "none; dispatch recorded"


def _plan_gate(a, gate, path, item, *, transition=None, assets=None, repo=None, now=None):
    # Item IDs are local to their plan. Qualify them without storing a path or title.
    scope = _gate_digest([os.path.realpath(path), transition])[:12]
    return _Gate(a, gate, f"{scope}:{_gate_label(item)}", assets=assets, repo=repo, now=now)


def _dispatch_key(plan, row, step):
    return _transition_key("launch", plan["path"], row["id"], step)


def _dispatch_assignment(row, record, thread, harness, changes, options):
    update = {"threads": ", ".join(dict.fromkeys([*row["threads"], thread]))}
    _update_thread_harnesses(row, update, [thread], harness)
    if (row["state"] == record["state"] and row["needs"] is False and "retired" not in record
            and _state_kind(row["state"], options) != "done" and thread not in row["threads"]):
        update["state"] = changes.get("state", options["state_prefixes"]["in-progress"][0])
    return update


def _record_dispatch_worker(receipts, key, worker, harness, run):
    record = receipts.pop(key)
    record["thread"] = worker
    if run:
        record.update(harness=harness, run=run)
    receipts[key] = record


def _completion_key(item, thread, run):
    return _transition_key("complete", item, thread, run)


def _item_completion(a, plan, row, state, options, now, *, emit=True):
    path, item = plan["path"], row["id"]
    key = _completion_key(item, a.thread[0], a.complete_event)
    receipts = _dispatch_receipts(path)
    binding = _current_dispatch_worker(row, a.thread[0], receipts)
    if binding and binding["run"] != a.complete_event:
        raise ValueError("use the run ID recorded by item --dispatch")
    record = receipts.get(key)
    if record and record["target"] != state:
        raise ValueError("reuse the state already recorded for this completion")
    if not record:
        if a.thread[0] not in row["threads"]:
            raise ValueError("use a child assigned to this item")
        record = {"item": item, "thread": a.thread[0], "step": a.complete_event, "state": row["state"], "target": state}
        receipts[key] = record
        _write_dispatch_receipts(path, receipts)
    if not record.get("applied"):
        if row["state"] == record["state"] and row["state"] != state and _state_kind(row["state"], options) != "done":
            _apply_item(plan, item, {"state": state}, options, new=False)
            _write_items(plan, _item_rows(plan), now)
            plan = _read_plan(path, strict=True)
            plan["items_written"] = True
        record["applied"] = True
        _write_dispatch_receipts(path, receipts)
    if _state_kind(_item_target(plan, item)["state"], options) == "done":
        if _retire_item_dispatches(path, {item}):
            receipts = _dispatch_receipts(path)
    if emit:
        print(f"event: {key}")
    return plan, receipts


def _ready_items(plan, options, receipts, skip=()):
    rows = _item_rows(plan)
    _project_items(rows, options)
    reserved = {record["item"] for _, record in _pending_dispatch(receipts, plan, options)}
    return [row for row in rows if row["readiness"] == "ready" and row["id"] not in reserved and row["id"] not in skip]


def _successor_step(row):
    return _transition_key("successor", row["id"], sorted(row["after"]))


def _successor_request(plan, row):
    return _dispatch_key(plan, row, _successor_step(row))


def _unreserved_successors(plan, ready, receipts):
    return (row for row in ready if row["after"] and _successor_request(plan, row) not in receipts)


def _advance_items(plan, options, receipts, skip=(), *, a=None, completed=None, report=False, conflicts=False):
    pending = [(key, record) for key, record in _pending_dispatch(receipts, plan, options) if record["item"] not in skip]
    ready = _ready_items(plan, options, receipts, skip)
    lines = [f"reconcile: {_shown(record['item'], 60)} --dispatch {_shown(record['step'], 80)} request {key}"
             for key, record in pending]
    if completed is not None:
        ready = [row for row in _unreserved_successors(plan, ready, receipts) if completed.intersection(row["after"])]
        lines.extend("reserve: " + _item_action(a, None, plan["path"], row["id"], "--dispatch", _successor_step(row))
                     for row in ready)
    else:
        lines.extend(f"ready: {_shown(row['id'], 60)} {_handoff_text(row['title'])}" for row in ready)
    for line in _capped(lines):
        print(line)
    decisions = (["reconcile the listed dispatch requests"] if pending else []) + (
        ["select and prepare the next step for each listed ready item"] if ready else [])
    if completed is not None and ready:
        decisions[-1] = "select the next step and run its listed reservation"
    if report:
        decisions.append("run the listed report commands")
    if len(lines) > CAP and not _FULL:
        decisions.append("rerun with --full for remaining items")
    if conflicts:
        decisions.append("reconcile the listed milestone conflicts and replay those events")
    decision = "; then ".join(decisions) or "none"
    _action(_item_owner_action(a, plan, options, decision))


_LIFECYCLE_FIELDS = ("state", "owner", "ref", "note")


def _lifecycle_inputs(a):
    if a.event_file:
        return [json.load(sys.stdin) if a.event_file == "-" else _read_json(os.path.expanduser(a.event_file))]
    snapshot = _read_snapshot(os.path.expanduser(a.snapshot))
    return [_snapshot_lifecycle_event(thread) for thread in snapshot["threads"] if "verified" in thread]


def _snapshot_lifecycle_event(thread):
    verified = thread["verified"]
    if not isinstance(verified, dict) or verified.keys() - {*_LIFECYCLE_FIELDS, "event_id", "request_id"}:
        raise ValueError("give each verified snapshot row its observed lifecycle fields")
    return {**verified, "item": thread["ref"], "worker": thread["id"], "harness": thread.get("harness"),
            "run_id": thread.get("run_id"), "kind": "terminal" if thread["state"] in _CLOSED_STATES else "milestone"}


def _lifecycle_event(raw, options):
    identity = {"item", "worker", "harness", "run_id", "kind"}
    if (not isinstance(raw, dict) or not identity <= raw.keys()
            or raw.keys() - identity - {*_LIFECYCLE_FIELDS, "event_id", "request_id"}
            or any(not isinstance(v, str) or (v and not v.isprintable()) for v in raw.values())):
        raise ValueError("give the verified lifecycle event its item, worker, harness, run_id and kind")
    item, worker, harness, run = (raw[k] for k in ("item", "worker", "harness", "run_id"))
    if (not _ITEM_ID.fullmatch(item) or not _thread_id(worker, options["thread_id_max_chars"])
            or not _THREAD_HARNESS.fullmatch(harness) or not RUN_ID.fullmatch(run)
            or (harness == "codex" and not _codex_session_id(worker))):
        raise ValueError("use verified item, worker, harness and run IDs")
    changes = {key: raw[key].strip() for key in _LIFECYCLE_FIELDS if key in raw}
    state = _state_kind(changes.get("state", ""), options)
    if ("state" in changes and not state) or ("owner" in changes and not _OWNER_RE.fullmatch(changes["owner"])):
        raise ValueError("use a configured state and a valid Needs owner cell")
    event = {**raw, **changes}
    event_id, request = raw.get("event_id", ""), raw.get("request_id", "")
    if raw["kind"] == "terminal" and state and changes.keys() == {"state"} and "request_id" not in raw:
        if "event_id" not in raw or RUN_ID.fullmatch(event_id):
            return event, _completion_key(item, worker, run)
    elif (raw["kind"] == "milestone" and state != "done" and RUN_ID.fullmatch(event_id)
            and ("request_id" not in raw or re.fullmatch(r"launch-[0-9a-f]{32}", request))
            and (changes or request)):
        return event, _transition_key("milestone", item, worker, harness, run, event_id)
    raise ValueError("give a terminal event its verified state or a milestone its event_id and fields or request_id")


def _lifecycle_worker(event, row, receipts):
    worker, harness, run = (event[k] for k in ("worker", "harness", "run_id"))
    request = event.get("request_id")
    record = receipts.get(request, {})
    current = _current_dispatch_worker(row, worker, receipts)
    if request and record.get("item") == row["id"] and _unsettled_dispatch(record):
        return request
    if (current and (not request or record is current) and worker in row["threads"]
            and row["thread_harnesses"].get(worker) == harness and (current["harness"], current["run"]) == (harness, run)):
        return None
    raise ValueError("match the recorded worker, harness and run; to bind a verified run use "
                     "item PLAN ID --dispatch STEP --thread ID --thread-harness HARNESS --worker-run RUN")


def _current_dispatch_worker(row, worker, receipts):
    return next((receipts[key] for key in reversed(receipts) if key.startswith("launch-")
                 and receipts[key]["item"] == row["id"] and receipts[key].get("thread") == worker
                 and "run" in receipts[key]), None)


def _lifecycle_row_fields(row):
    return {**{key: row[key] for key in _LIFECYCLE_FIELDS}, "threads": ", ".join(row["threads"]),
            "thread_harnesses": json.dumps(row["thread_harnesses"], ensure_ascii=False) if row["thread_harnesses"] else ""}


def _lifecycle_milestone(plan, row, event, key, request, receipts, options, progress, now):
    path, item, worker = plan["path"], row["id"], event["worker"]
    current = _lifecycle_row_fields(row)
    if record := receipts.get(key):
        if record["event"] != event:
            raise ValueError("reuse the fields already recorded for this milestone")
        if record.get("applied"):
            return record["report"]
    else:
        changes = {field: event[field] for field in _LIFECYCLE_FIELDS if field in event}
        if _state_kind(row["state"], options) == "done" and changes.get("state", row["state"]) != row["state"]:
            raise ValueError("reopen the item before applying a new milestone state")
        if request:
            changes = {**_dispatch_assignment(row, receipts[request], worker, event["harness"], changes, options),
                       **changes}
        report = progress == "always" or _relay_state(changes.get("state", row["state"])) != _relay_state(row["state"])
        report |= _state_kind(changes.get("state", row["state"]), options) != _state_kind(row["state"], options)
        report |= changes.get("owner", row["owner"]) != row["owner"]
        record = receipts[key] = {"item": item, "thread": worker, "step": event["event_id"], "state": row["state"],
                                  "event": event, "before": current, "changes": changes, "report": report}
        _write_dispatch_receipts(path, receipts)
    return _finish_milestone(plan, row, record, request, receipts, options, now)


class _MilestoneConflict(ValueError):
    pass


def _finish_milestone(plan, row, record, request, receipts, options, now):
    event = record["event"]
    current = _lifecycle_row_fields(row)
    changes = {field: target for field, target in record["changes"].items() if current[field] != target}
    conflicts = [field for field in changes if current[field] != record["before"][field]]
    if conflicts:
        fields = ", ".join(conflicts)
        raise _MilestoneConflict(f"reconcile milestone on {row['id']} (changed fields: {fields}); "
                                 "keep the current fields until the conflict is resolved")
    if changes:
        written = _apply_item(plan, row["id"], changes, options, new=False)
        if changes.get("owner", "").startswith("yes:") and (row["owner"] != changes["owner"] or not row.get("asked_at")):
            written["changes"].update(asked_at=now.isoformat(timespec="microseconds"), rejected_decisions="")
        _write_items(plan, _item_rows(plan), now)
    if request:
        _record_dispatch_worker(receipts, request, event["worker"], event["harness"], event["run_id"])
    record["applied"] = True
    _write_dispatch_receipts(plan["path"], receipts)
    return record["report"]


def _progress_mode(assets, policy):
    return _process_option(_map(policy.get("Supervision")), "report_progress",
                           _preference(assets, "supervision.report_progress"), "on-state-change",
                           _PROCESS_MAPS["Supervision"]["report_progress"])


def _print_lifecycle_report(a, key):
    print("report: " + _orch_command(a, "report", "--event", key, "--kind", "update", preserve=("assets", "repo")))


def _apply_lifecycle(a, path, options, assets, policy, now):
    events = [_lifecycle_event(raw, options) for raw in _lifecycle_inputs(a)]
    progress = _progress_mode(assets, policy)
    os.stat(path)
    reports, completed, conflicts = {}, set(), []
    with _file_lock(path + ".items.lock"):
        plan = _read_plan(path, strict=True)
        if not plan["span"]:
            raise ValueError("use a plan with a Current state section")
        if plan["closed"]:
            _action("none; plan closed")
            return 0
        receipts = _dispatch_receipts(path)
        written = False
        for event, key in events:
            row = _item_target(plan, event["item"])
            if not row or row["id"] != event["item"] or not row["wide"]:
                raise ValueError("apply lifecycle events using an existing item ID")
            request = _lifecycle_worker(event, row, receipts)
            gate = _plan_gate(a, "item-lifecycle", path, row["id"], transition=key,
                              assets=assets, repo=_plan_repo(plan, options), now=now)
            gate.inputs = {"event": event, "fields": _lifecycle_row_fields(row), "receipt": receipts.get(key)}
            if event["kind"] == "terminal":
                transition = argparse.Namespace(thread=[event["worker"]], complete_event=event["run_id"])
                plan, receipts = _item_completion(transition, plan, row, event["state"], options, now, emit=False)
                completed.add(event["item"])
                report = True
            else:
                try:
                    report = _lifecycle_milestone(plan, row, event, key, request, receipts, options, progress, now)
                except _MilestoneConflict as exc:
                    gate.hold("milestone-conflict")
                    conflicts.append(str(exc))
                    continue
            gate.passed()
            if plan.get("items_written"):
                written = True
                plan = _read_plan(path, strict=True)
            reports[key] = report
        plan["items_written"] = written
    for conflict in _capped(conflicts):
        print("conflict: " + conflict)
    for key, report in reports.items():
        print(f"event: {key}")
        if report:
            _print_lifecycle_report(a, key)
    report = any(reports.values())
    if completed:
        _advance_items(plan, options, receipts, a=a, completed=completed, report=report, conflicts=bool(conflicts))
    else:
        decisions = ["run the listed report commands"] if report else []
        if conflicts:
            decisions.append("reconcile the listed milestone conflicts and replay those events")
        decision = "; then ".join(decisions) or ("silent" if reports else "none")
        _action(_item_owner_action(a, plan, options, decision))
    return int(bool(conflicts))


def _item_decisions(row):
    raw = row.get("decisions")
    if not raw:
        return []
    try:
        entries = json.loads(raw)
    except ValueError:
        entries = None
    if not isinstance(entries, list) or any(
            not isinstance(entry, dict) or any(not isinstance(entry.get(k), str) or not entry[k].isprintable()
                                               for k in ("at", "text"))
            or ("question" in entry and (not isinstance(entry["question"], str) or not entry["question"].isprintable()))
            or (entry.get("source") is not None and
                (not isinstance(entry["source"], str) or not entry["source"].isprintable()))
            for entry in entries):
        raise ValueError("repair the item's Decisions cell")
    return entries


def _decision_keys(raw, repo, options):
    raw = raw.strip()
    if not raw:
        return ()
    if any(_forge_matches(raw)):
        refs, _ = _forge_refs(raw, repo, options["forge_batch_size"])
        return tuple(sorted(refs))
    return (raw,)


def _decision_rows(pdir, options, *extra_plans):
    paths = {os.path.realpath(plan["path"]): plan for plan in extra_plans}
    with suppress(OSError):
        for _, path, _ in _board_paths(pdir, os.listdir(pdir)):
            if path and os.path.realpath(path) not in paths:
                with suppress(OSError):
                    paths[os.path.realpath(path)] = _read_plan(path)
    index = {}
    for plan in paths.values():
        rows = _item_rows(plan)
        if not rows:
            continue
        repo = _plan_repo(plan, options)
        ids = _item_index(rows)
        for row in rows:
            if not row["wide"] or len(ids[row["id"]]) != 1:
                continue
            for key in _decision_keys(row["ref"], repo, options):
                index.setdefault(key, {})[plan["path"], row["line"]] = (plan, row)
    return index


def _decision_matches(index, plan, row, options):
    matches = {}
    here = os.path.realpath(plan["path"]), row["id"]
    for key in _decision_keys(row["ref"], _plan_repo(plan, options), options):
        for location, (other, candidate) in index.get(key, {}).items():
            if (os.path.realpath(other["path"]), candidate["id"]) != here:
                matches[location] = (other, candidate)
    return list(matches.values())


def _decision_id(candidate, decision):
    payload = json.dumps([candidate["id"], decision], sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _rejected_decisions(row):
    entries = json.loads(row.get("rejected_decisions") or "[]")
    if not isinstance(entries, list) or any(not isinstance(entry, str) for entry in entries):
        raise ValueError("repair the item's Rejected decisions cell")
    return set(entries)


def _decision_candidates(plan, row, matches):
    rejected = _rejected_decisions(row)
    candidates = []
    for source, candidate in [(plan, row), *matches]:
        with suppress(ValueError):
            for decision in _item_decisions(candidate):
                key = _decision_id(candidate, decision)
                if key not in rejected and (stamp := _ts({"ts": decision["at"]})):
                    candidates.append((stamp, key, decision, source, candidate))
    return candidates


def _known_answer(plan, row, matches):
    asked_at = _ts({"ts": row.get("asked_at")})
    fresh, earlier = [], []
    try:
        candidates = _decision_candidates(plan, row, matches)
    except ValueError:
        return None, None
    for entry in candidates:
        stamp, _, decision, _, candidate = entry
        same_question = row.get("decision") and decision.get("question") == row["decision"]
        if candidate["id"] == row["id"] and same_question and (asked_at is None or stamp >= asked_at):
            fresh.append(entry)
        else:
            earlier.append(stamp)
    if fresh:
        newest = max(entry[0] for entry in fresh)
        latest = [entry for entry in fresh if entry[0] == newest]
        if len({entry[2]["text"] for entry in latest}) == 1:
            _, key, decision, source, candidate = latest[0]
            return (decision["text"], source, candidate, key), None
    return None, max(earlier, default=None)


def _earlier_decision_note(day):
    return f"note: earlier decision {day.isoformat()} may apply"


def _selection_owner_answer(a, plan):
    ref = _opt_str(a, "ref")
    if not ref:
        return False
    ap = _opt_str(a, "assets") or def_assets()
    pdir = _plans_dir(a, ap)
    if not plan and not os.path.isdir(pdir):
        return False
    options = _board_options(_assets_at(ap), _project_options(None))
    if plan:
        row = _item_target(plan, ref)
        if not _needs_decision(row, options):
            return False
        index = (_decision_rows(pdir, options, plan)
                 if _decision_keys(row["ref"], _plan_repo(plan, options), options) else {})
    else:
        index = _decision_rows(pdir, options)
        keys = _decision_keys(ref, options["default_repo"], options)
        candidates = {location: (source, item) for key in keys for location, (source, item) in index.get(key, {}).items()
                      if not source["closed"] and _needs_decision(item, options)}
        if len(candidates) != 1:
            return False
        plan, row = next(iter(candidates.values()))
    answer, earlier = _known_answer(plan, row, _decision_matches(index, plan, row, options))
    if not answer:
        if earlier:
            print(_earlier_decision_note(earlier.date()))
        return False
    text, source, candidate, key = answer
    print(f"owner answer: {_shown(text, 135)} ({_shown(os.path.basename(source['path']), 60)}/{_shown(candidate['id'], 40)})")
    print(_decision_command_line("apply: ", _decide_action(a, plan, row, text, reuse=key)))
    _action("reuse decision above, then rerun select")
    return True


def _decision_command_line(prefix, command):
    if not _FULL and len(prefix + command) > PLAN_LINE_MAX:
        return prefix + "rerun with --full for the decide command"
    return prefix + command


def _decision_owner(plan, options):
    return _plan_owner(plan, options["thread_id_max_chars"])


def _decide_action(a, plan, row, text, *, reuse=None):
    flags = ("--source", source) if (source := _opt_str(a, "mine") or _opt_str(a, "source")) else ()
    if reuse:
        flags += ("--reuse", reuse)
    target = (os.path.abspath(plan["path"]), row["id"], text)
    preserve = ("assets", "plans_dir", "repo")
    if text.startswith("-"):
        return _orch_command(a, "decide", *flags, preserve=preserve) + " " + shlex.join(("--", *target))
    return _orch_command(a, "decide", *target, *flags, preserve=preserve)


def _needs_decision(row, options):
    return row.get("needs") or _state_kind(row.get("state", ""), options) == "needs-owner"


def _plan_owner(plan, limit):
    owner = _owning_thread(plan, {}, limit)
    if owner is None:
        with suppress(OSError, ValueError):
            snapshot = plan["path"].removesuffix(".md") + _THREAD_SNAPSHOT
            owner = _owning_thread(plan, _read_snapshot(snapshot), limit)
    return owner


def decide_cmd(a):
    _begin(a)
    ap = _opt_str(a, "assets") or def_assets()
    assets = _assets_at(ap)
    options = _board_options(assets, _project_options(a.repo))
    limit = options["thread_id_max_chars"]
    path = _item_path(a, a.plan, ap)
    text, source = (a.decision or "").strip(), a.source
    if not _ITEM_ID.fullmatch(a.item):
        _action("pass an existing item ID")
        return 1
    if a.reject and (a.decision is not None or source is not None or a.reuse):
        _action("pass only a plan and item with decide --reject")
        return 1
    if not a.reject and (not text or not text.isprintable() or (source is not None and not _thread_id(source, limit))):
        _action("pass a nonempty single-line decision and a valid source thread ID")
        return 1

    def target(plan):
        row = _item_target(plan, a.item)
        if row is None or row["id"] != a.item or row["needs"] is None:
            raise ValueError("use the ID of an existing item with a valid Needs owner cell")
        return row

    owner, problem, owner_action = None, None, "none"
    gate = _plan_gate(a, "decide", path, a.item, assets=assets)
    try:
        os.stat(path)
        with _file_lock(path + ".items.lock"):
            plan = _read_plan(path, strict=True)
            owner = _plan_owner(plan, limit)
            gate.repo = _plan_repo(plan, options)
            if plan["closed"]:
                raise ValueError("use an open plan to record the decision")
            row = target(plan)
            if a.reject:
                if not _needs_decision(row, options):
                    raise ValueError("reject advice on an item with an open owner question")
                index = _decision_rows(_plans_dir(a, ap), options, plan)
                matches = _decision_matches(index, plan, row, options)
                keys = {entry[1] for entry in _decision_candidates(plan, row, matches)}
                if keys:
                    keys.update(_rejected_decisions(row))
                    row["changes"] = {"rejected_decisions": json.dumps(sorted(keys))}
                    _write_items(plan, _item_rows(plan), get_now(a.now))
                _action("continue with the open owner question")
                return 0
            if a.reuse:
                index = _decision_rows(_plans_dir(a, ap), options, plan)
                answer, _ = _known_answer(plan, row, _decision_matches(index, plan, row, options))
                if not answer or answer[0] != text or answer[3] != a.reuse:
                    _action("review the current owner question; the suggested answer is no longer current")
                    return 1
            decisions = _item_decisions(row)
            latest = decisions[-1] if decisions else {}
            if row["needs"] or (latest.get("text"), latest.get("source")) != (text, source):
                now = get_now(a.now)
                decisions.append({"at": now.astimezone(timezone.utc).isoformat(timespec="microseconds"),
                                  "text": text, "source": source,
                                  **({"question": row["decision"]} if row["decision"] else {})})
                row["changes"] = {"owner": "no", "decisions": json.dumps(decisions, ensure_ascii=False)}
                if _state_kind(row["state"], options) == "needs-owner":
                    row["changes"]["state"] = options["state_prefixes"]["blocked"][0]
                _write_items(plan, _item_rows(plan), now)
                owner_action = _item_owner_action(None, plan, options, owner=owner)
    except (OSError, UnicodeError):
        problem = "the decision could not be saved to the plan"
        try:
            owner = _plan_owner(_read_plan(path, strict=True), limit)
        except FileNotFoundError:
            problem = "plan not found"
        except (OSError, UnicodeError):
            pass
    except ValueError as exc:
        problem = str(exc)
    if a.reject:
        _action(problem or "check the plan and its item")
        return 1
    gate.inputs = {"owner": owner, "saved": problem is None}
    if problem is not None or owner is None:
        gate.hold("decision-save" if problem is not None else "decision-owner")
    else:
        gate.passed()
    return _route_decision(path, a.item, text, source, owner, problem, owner_action)


def _route_decision(path, item, text, source, owner, problem, owner_action="none"):
    recorded = problem is None
    origin = f" (received in {source})" if source else ""
    message = f"Owner decision for {os.path.basename(path)}/{item}{origin}: {text}"
    if not recorded:
        message += " Record this decision on the item with orch.py decide."
        print("note: " + problem.rstrip(".") + ".")
    message = "message: " + message
    if _FULL or len(message) <= PLAN_LINE_MAX:
        print(message)
        detail = "send the message above to"
    elif not recorded:
        print(message[:PLAN_LINE_MAX])
        width = PLAN_LINE_MAX - 2
        for offset in range(PLAN_LINE_MAX, len(message), width):
            print("  " + message[offset:offset + width])
        detail = "send the message above to"
    else:
        detail = "rerun with --full to get the message, then send it to"
    if owner:
        follow = f"{detail} {shlex.quote(owner)}" if source != owner or not recorded else "continue from the recorded decision"
        _action(follow if owner_action == "none" else f"{owner_action}; then {follow}")
    elif recorded:
        _action("add Owner thread: <id> to the plan and rerun decide to route the recorded decision")
    else:
        _action("find the owning thread and send the decision so it can record it")
    return 0 if recorded else 1


def _relay_state(state):
    return " ".join(state.partition(":")[0].casefold().split())


def item_cmd(a):
    _begin(a)
    mode = a.plan if a.plan in ("sync", "handoff", "ready", "lifecycle") else None
    if (not a.item or ((a.apply or a.receipt) and mode != "sync") or (a.only is not None and mode != "handoff")
            or (bool(a.event_file or a.snapshot) != (mode == "lifecycle"))
            or ((a.multi_item or a.check_plan) and mode != "handoff") or (a.skip and mode != "ready")):
        _action("pass a plan and item, or use item lifecycle <plan> with --event-file or --snapshot; see item --help")
        return 1
    ap = _opt_str(a, "assets") or def_assets()
    assets, policy = _assets_at(ap), _project_options(a.repo)
    options = _board_options(assets, policy)
    now = get_now(a.now)
    path = _item_path(a, a.item if mode else a.plan, ap)
    try:
        changes = _item_changes(a, options["thread_id_max_chars"])
        if (a.expected is not None or a.observed is not None or a.pay_per_use_approved or _dispatch_flags(a)) and (
            not a.dispatch or not a.thread or a.expected is None
        ):
            raise ValueError("use --expected and any observation with item --dispatch STEP --thread ID")
        retired = 0
        report = None
        if a.relayed_from is not None:
            if (mode or a.json or a.dispatch or a.complete_event or
                    not _thread_id(a.relayed_from, options["thread_id_max_chars"])):
                raise ValueError("pass --from with a valid child thread for a regular item update")
        if a.source is not None and (mode or not _thread_id(a.source, options["thread_id_max_chars"])):
            raise ValueError("pass --source with the conversation ID for a regular item update")
        if a.failure_class is not None:
            if a.relayed_from is None:
                raise ValueError("pass --from with --failure-class")
            changes["failure_class"] = "" if a.failure_class == "none" else a.failure_class
        if a.owner_thread is not None and not _thread_id(a.owner_thread, options["thread_id_max_chars"]):
            raise ValueError("pass a valid owning conversation ID with --owner-thread")
        if a.worker_run is not None and (not a.dispatch or not a.thread_harness
                                         or not RUN_ID.fullmatch(a.worker_run)):
            raise ValueError("pass --worker-run with --dispatch, --thread and --thread-harness")
        if a.abandon_dispatch and (a.dispatch is None or changes):
            raise ValueError("pass --dispatch STEP --abandon-dispatch after confirming no child was created")
        if mode and (changes or a.new or a.json or a.dispatch is not None or a.complete_event is not None):
            raise ValueError("pass item fields and --json to item <plan> <id-or-title>")
        if mode == "lifecycle":
            return _apply_lifecycle(a, path, options, assets, policy, now)
        if mode:
            if mode == "handoff" and (a.multi_item or a.check_plan) and not _check_managed_plan(a, path, ap, a.multi_item):
                return 1
            plan = _read_plan(path)
            if not plan["span"] or plan["closed"]:
                raise ValueError("use an open plan with a Current state section")
            if mode == "sync":
                _sync_items(a, plan, options, ap, now)
            elif mode == "ready":
                _advance_items(plan, options, _dispatch_receipts(path), a.skip)
            else:
                pending = _pending_dispatch(_dispatch_receipts(path), plan, options, a.only)
                if pending:
                    key, record = pending[0]
                    print(f"dispatch: {_shown(record['item'], 60)} --dispatch {_shown(record['step'], 80)}")
                    _plan_gate(a, "item-dispatch", path, record["item"], assets=assets,
                               repo=_plan_repo(plan, options), now=now).hold("dispatch-reconcile")
                    _action(_reconcile_dispatch(key))
                else:
                    _handoff(plan, options, a.only)
            return 0
        if not a.item.strip() or not a.item.isprintable():
            raise ValueError("give the item a single-line title or ID")
        if a.complete_event is not None:
            if (not RUN_ID.fullmatch(a.complete_event) or a.new or a.json or a.replace_thread
                    or a.dispatch is not None or a.thread_harness or set(changes) != {"threads", "state"}
                    or len(a.thread) != 1 or not changes["threads"] or not _state_kind(changes["state"], options)):
                raise ValueError("use --complete-event RUN with one assigned --thread and a valid --state")
            os.stat(path)
            with _file_lock(path + ".items.lock"):
                plan = _read_plan(path, strict=True)
                if plan["closed"]:
                    _action("none; plan closed")
                    return 0
                row = _item_target(plan, a.item.strip())
                if row is None or row["id"] != a.item or not row["wide"]:
                    raise ValueError("complete using an existing item ID")
                plan, receipts = _item_completion(a, plan, row, changes["state"], options, now)
            if _current_dispatch_worker(row, a.thread[0], receipts):
                _print_lifecycle_report(a, _completion_key(row["id"], a.thread[0], a.complete_event))
                _advance_items(plan, options, receipts, a=a, completed={row["id"]}, report=True)
            else:
                _advance_items(plan, options, receipts, a=a)
            return 0
        if a.dispatch is not None:
            if (not RUN_ID.fullmatch(a.dispatch) or a.new or a.json or a.replace_thread
                    or set(changes) - {"state", "threads"}
                    or (a.thread is None and a.state is not None)
                    or (a.thread is not None and (len(a.thread) != 1 or not changes["threads"]))
                    or (a.state is not None and _state_kind(a.state, options) != "in-progress")):
                raise ValueError("use --dispatch STEP with an optional single --thread and in-progress --state")
            check = (_check_dispatch(a, ap, assets, now, a.thread_harness or _CURRENT_HARNESS,
                                     worker=a.thread[0], run=a.worker_run) if a.expected is not None else None)
            os.stat(path)
            with _file_lock(path + ".items.lock"):
                plan = _read_plan(path, strict=True)
                if plan["closed"]:
                    raise ValueError("use an open plan to dispatch an item")
                row = _item_target(plan, a.item.strip())
                if (row is None or row["id"] != a.item or not _ITEM_ID.fullmatch(row["id"])
                        or not row["wide"] or "id" not in plan["layout"]["columns"]):
                    raise ValueError("dispatch using an existing explicit item ID")
                gate = _plan_gate(a, "item-dispatch", path, row["id"], assets=assets,
                                  repo=_plan_repo(plan, options), now=now)
                decision = _item_dispatch(a, plan, row, changes, options, now, gate, assets, ap)
            if check is not None:
                success = decision + " and verified" if check[0] == "ok" else decision
                rc, decision = _dispatch_result(a, ap, assets, now, check, row["id"],
                                                request=_dispatch_key(plan, row, a.dispatch),
                                                repo=_plan_repo(plan, options), success=success)
                _action(decision if rc else _item_owner_action(a, plan, options, decision))
                return rc
            if a.thread and _preference(assets, "dispatch.verify", "check") != "off":
                print("dispatch-check: unverified (selection missing)")
            _action(_item_owner_action(a, plan, options, decision))
            return 0
        if a.json and not (changes or a.new):
            plan = _read_plan(path)
            row = _item_target(plan, a.item.strip())
            if row is None or not row["wide"]:
                raise ValueError("use a readable item row or pass --new to create it")
            decisions = _item_decisions(row)
        else:
            os.stat(path)
            with _file_lock(path + ".items.lock"):
                plan = _read_plan(path, strict=True)
                if not plan["span"] or plan["closed"]:
                    raise ValueError("use an open plan with a Current state section")
                row = _apply_item(plan, a.item.strip(), changes, options, new=a.new, replace_thread=a.replace_thread,
                                  thread_harness=a.thread_harness)
                decisions = _item_decisions(row) if not changes or a.json else []
                if a.needs_owner is not None and (row["owner"] != changes["owner"] or not row.get("asked_at")):
                    row["changes"].update(asked_at=now.isoformat(timespec="microseconds"), rejected_decisions="")
                if a.relayed_from is not None:
                    mode = _progress_mode(assets, policy)
                    state_changed = "state" in changes and (
                        _relay_state(changes["state"]) != _relay_state(row["state"]) or
                        _state_kind(changes["state"], options) != _state_kind(row["state"], options))
                    changed = row["line"] is None or state_changed or any(
                        key in changes and changes[key] != row.get(key, "") for key in ("owner", "failure_class"))
                    report = mode == "always" or changed
                rows = _item_rows(plan)
                if not rows:
                    rows = [row]
                if a.relayed_from is None or row["line"] is None or any(
                        value != row.get(key, "") for key, value in row["changes"].items()):
                    _write_items(plan, rows, now)
                if "state" in changes and _state_kind(changes["state"], options) == "done":
                    retired = _retire_item_dispatches(path, {row["id"]})
    except (OSError, UnicodeError):
        _action("use a readable plan file and grant write access for item updates")
        return 1
    except ValueError as exc:
        _action(str(exc))
        return 1
    state = changes.get("state", row["state"])
    written = row.get("changes", {})
    threads = _after_ids(written["threads"]) if "threads" in written else row.get("threads", [])
    decision = "none"
    if _state_kind(state, options) == "in-progress" and not threads:
        decision = "fill <id> and <harness> from the dispatch and run " + _item_action(
            a, None, path, row["id"], "--thread=<id>", "--thread-harness=<harness>")
    if not a.json and ("state" in changes or "owner" in changes):
        updated = {**row, **written}
        owner = _decision_owner(plan, options)
        targets = []
        if a.source and owner != a.source and _OWNER_RE.fullmatch(updated["owner"]):
            if updated["owner"] != "no" or _state_kind(state, options) == "needs-owner":
                targets.append((plan, updated, owner))
        if _decision_keys(updated.get("ref", ""), _plan_repo(plan, options), options):
            index = _decision_rows(_plans_dir(a, ap), options, plan)
            for other, candidate in _decision_matches(index, plan, updated, options):
                if not other["closed"] and _needs_decision(candidate, options):
                    other_owner = _decision_owner(other, options)
                    if other_owner != owner or (a.source and other_owner != a.source):
                        targets.append((other, candidate, other_owner))
        for other, candidate, thread in _capped(targets):
            route = _decide_action(a, other, candidate, "<owner answer>")
            prefix = f"decision route: {_shown(thread, 65)} | " if thread else "decision route: "
            print(_decision_command_line(prefix, route))
    if report is not None:
        decision = "report" if report else "silent"
    decision = _item_owner_action(a, plan, options, decision)
    if a.json:
        harnesses = (json.loads(written["thread_harnesses"] or "{}") if "thread_harnesses" in written
                     else row.get("thread_harnesses", {}))
        print(json.dumps({"id": row["id"], "title": row["title"], "state": state, "threads": threads,
                          **({"thread_harnesses": harnesses} if harnesses else {}),
                          **({"decisions": decisions} if decisions else {}),
                          "decision": "action: " + decision}, ensure_ascii=False))
        return 0
    if retired:
        print(f"note: retired {retired} pending dispatch receipt(s) for the closed item")
    print(f"item: {_shown(row['id'], 40)} {_shown(row['title'], 130)} -> {_shown(state, 80)}")
    if decisions:
        print("owner decision: " + _shown(decisions[-1]["text"], 135))
    _action(decision)
    return 0


def plan_cmd(a):
    _begin(a)
    ap = _opt_str(a, "assets") or def_assets()
    options = _board_options(_assets_at(ap), _project_options(a.repo))
    path = _item_path(a, a.plan, ap)
    note = (a.note or "").strip()
    if a.operation == "reopen" and (a.note is not None or a.outcome is not None):
        _action("pass --note and --outcome only to plan close")
        return 1
    if a.operation == "close" and (not note or not note.isprintable()):
        _action("give --note a single-line closing reason")
        return 1
    try:
        os.stat(path)
        with _file_lock(path + ".items.lock"):
            plan = _read_plan(path, strict=True)
            if a.operation == "reopen":
                if not plan["span"]:
                    raise ValueError("use a plan with a Current state section")
                if plan["closed"]:
                    markers = set(plan["closure_markers"])
                    _atomic_text(path, "".join(line for index, line in enumerate(plan["lines"]) if index not in markers),
                                 mode=plan["mode"])
                _action("none; plan open")
                return 0
            rows = _item_rows(plan)
            if not plan["layout"] or any(not row["wide"] for row in rows):
                raise ValueError("repair the Items table before closing this plan")
            if not plan["closed"]:
                for row in rows:
                    if _state_kind(row["state"], options) != "done" or row["owner"] != "no":
                        row["changes"] = {"owner": "no", "note": " | ".join(filter(None, [row["note"], note]))}
                        if _state_kind(row["state"], options) != "done":
                            row["changes"]["state"] = ("dropped" if (a.outcome or DEFAULT_PLAN_CLOSE_OUTCOME) == "dropped" else
                                                       options["state_prefixes"]["done"][0])
                _write_items(plan, rows, get_now(a.now), close_note=note)
            _retire_item_dispatches(path, {row["id"] for row in rows})
    except (OSError, UnicodeError):
        _action("restore read and write access to the plan and its receipts")
        return 1
    except ValueError as exc:
        _action(str(exc))
        return 1
    _action("none; plan closed")
    return 0


def _plan_check(path, root, *, multi_item=False, max_lines=PLAN_MAX_LINES, max_kb=PLAN_MAX_KB):
    output = []
    try:
        with open(path, "rb") as fh:
            data = fh.read()
    except OSError:
        sp = _safe_path(path)
        shown = sp if len(sp) <= 120 else "…" + sp[-119:]
        output.append(f"error: plan file {shown} is not readable")
        return output, "rebuild the plan file from the orchestrator's state summary (self-healing rule), then rerun plan-check", 1
    lines = data.decode("utf-8", "replace").splitlines()
    plain = _unfenced(lines)
    span = _state_span(plain)
    section = span[1] - span[0] if span else None
    sizes, cur = {}, "(top)"  # bytes per level-1/2 section, to name the bulk when the whole file is over its bound
    for ln in lines:
        m = _PLAN_HEADING.match(ln)
        if m and len(m.group(1)) <= 2:
            cur = m.group(2)
        sizes[cur] = sizes.get(cur, 0) + len(ln.encode("utf-8")) + 1
    layout = _items_layout(plain, *span) if span else None
    items = layout["rows"] if layout else None
    if multi_item:
        if (os.path.dirname(os.path.realpath(path)) != os.path.realpath(root)
                or not any(md for _, md, _ in _board_paths(root, [os.path.basename(path)]))):
            return [], "move the plan to the top level of the board plans directory as <slug>.md, then rerun", 1
        if not items:
            return [], 'add an Items table with rows and an explicit ID column under "Current state", then rerun', 1
        if ("id" not in layout["columns"] or any(not _ITEM_ID.fullmatch(r["id"]) for r in items)
                or len(_item_index(items)) != len(items)):
            return [], "give every Items row a unique, explicit, stable ID, then rerun", 1
    kb = (len(data) + 1023) // 1024
    output.append(f"plan: {len(lines)} lines, {kb} KB; current state: " + (f"{section} lines" if section is not None else "missing"))
    bulk = max(sizes, key=lambda k: sizes[k], default=None)
    bulk_is_state = bool(bulk) and bulk.lower().rstrip(":") == "current state"
    name = (bulk[:39] + "…") if bulk and len(bulk) > 40 else bulk  # a heading is free text: keep the line bounded
    log_name = re.sub(r"(\.md)?$", ".log.md", os.path.basename(path), count=1)
    log_name = log_name if len(log_name) <= 60 else "<slug>.log.md"
    warns, fixes = [], []
    if section is None:
        warns.append('no "Current state" section')
        fixes.append(f'add a "## Current state" section (at most {max_lines} lines) rewritten in place')
    elif section > max_lines:
        warns.append(f"current state {section} lines > {max_lines}")
        fixes.append(f'rewrite "Current state" in place (at most {max_lines} lines)')
    if kb > max_kb:
        warns.append(f"file {kb} KB > {max_kb} KB" + (f" (largest section: {name}, {(sizes[bulk] + 1023) // 1024} KB)" if bulk else ""))
    elif fixes:
        fixes.append(f"move history to {log_name}")
    if items is not None:
        shifted = [r["item"] or "?" for r in items if (r["problem"] or "").startswith("row has ")]
        bad = [r["item"] or "?" for r in items if r["needs"] is None and not (r["problem"] or "").startswith("row has ")]
        output.append(f"items: {len(items)} row(s), {sum(1 for r in items if r['needs'])} need the owner")
        if shifted:
            warns.append(f"{len(shifted)} Items row(s) whose cell count differs from the header: " + ", ".join(_capped(_shown(b, 40) for b in shifted)))
            fixes.append("give each Items row as many cells as its header (escape a literal | as \\|)")
        if bad:
            warns.append(f'{len(bad)} Items row(s) without "no" or "yes: <decision>" in Needs owner: '
                         + ", ".join(_capped(_shown(b, 40) for b in bad)))
            fixes.append('write each Needs owner cell as "no" or "yes: <decision>"')
    for w in warns:
        output.append(f"warn: {w}")
    reference = _ITEMS_TABLE_REF if items is not None and (shifted or bad) else 'references/supervision.md "Durable orchestration state"'

    def decision(nm):
        parts = list(fixes)
        if kb > max_kb:
            parts.append(
                f'bring the file under {max_kb} KB: summarize "Current state" fields and link bulky values from files (history: {log_name})'
                if bulk_is_state
                else f"bring the file under {max_kb} KB: move long briefs or history" + (f" out of {nm}" if nm else "")
                + f" into files linked from the plan (history: {log_name})"
            )
        return "; ".join(parts) + f" ({reference}), then rerun plan-check"

    if fixes or kb > max_kb:
        text = decision(name)
        over = len("action: ") + len(text) - PLAN_LINE_MAX
        if over > 0 and name and not bulk_is_state:  # the whole line stays within the output contract
            text = decision(bulk[: max(8, len(name) - over - 1)] + "…")
        return output, text, 2
    return output, f'ok; keep rewriting "Current state" in place and append history to {log_name}', 0


def _check_managed_plan(a, path, ap, multi_item, *, stale_payload=None):
    lines, decision, result = _plan_check(path, _plans_dir(a, ap), multi_item=multi_item)
    if result:
        _cleanup_stale_payload(stale_payload)
        for line in lines:
            print(line)
        _action(decision)
    return not result


def plan_check_cmd(a):
    _begin(a)
    path = os.path.expanduser(a.plan)
    ap = _opt_str(a, "assets") or def_assets()
    multi = _opt_bool(a, "multi_item")
    lines, decision, result = _plan_check(path, _plans_dir(a, ap), multi_item=multi,
                                         max_lines=_opt_int(a, "max_lines", PLAN_MAX_LINES),
                                         max_kb=_opt_int(a, "max_kb", PLAN_MAX_KB))
    for line in lines:
        print(line)
    _action(decision)
    return int(result == 1 or (multi and result != 0))


_NUDGE_STATE = ".board-nudges.json"


def _plan_close_due(plan, rows, options, now):
    if not rows or not all(row["needs"] is False and _state_kind(row["state"], options) == "done" for row in rows):
        return False
    finished = max(_ts({"ts": row["updated"]}) or plan["updated"] for row in rows)
    return (now - finished).total_seconds() >= options["close_after_days"] * 86400


def _plan_status(plan, snapshot, options, now, states):
    rows = _item_rows(plan)
    threads = [t for t in snapshot.get("threads", []) if t["state"] not in _CLOSED_STATES]
    updated = plan["updated"] if plan["span"] else _ts({"ts": snapshot.get("updated_at")}) or plan["updated"]
    age = max(0, (now - updated).total_seconds())
    lagging, incomplete = _lagging_rows(plan, states)
    lag_ids = {row["id"] for row in lagging}
    active = threads or (plan["span"] and (not rows or any(
        row["needs"] or _state_kind(row["state"], options) != "done" for row in rows)))
    for row in rows:
        row["lagging"] = row["id"] in lag_ids
        row["effective_state"] = options["state_prefixes"]["done"][0] if row["lagging"] else row["state"]
    _project_items(rows, options)
    return {"rows": rows, "threads": threads, "last_updated_at": updated.isoformat(timespec="seconds"),
            "age_hours": round(age / 3600, 2), "stale": bool(active) and age >= options["stale_hours"] * 3600,
            "lag_count": len(lagging), "forge_incomplete": incomplete, "owning_thread": _owning_thread(plan, snapshot, options["thread_id_max_chars"])}


def _owning_thread(plan, snapshot, max_id_chars):
    if plan["span"]:
        fields = _plan_fields(plan["plain"][:plan["span"][1]], {"owner thread": "owner"})
        values = [v.strip("`") for v in fields.get("owner", [])]
        if len(values) == 1 and values[0] != "<owning-thread-id>" and _thread_id(values[0], max_id_chars):
            return values[0]
    threads = [t for t in snapshot.get("threads", [])
               if t["state"] not in _CLOSED_STATES and _thread_id(t["id"], max_id_chars)]
    if explicit := snapshot.get("owner_thread"):
        return explicit if any(t["id"] == explicit for t in threads) else None
    owners = [t["id"] for t in threads if t["role"] == "orchestrator"]
    return owners[0] if len(owners) == 1 else None


def _plan_refresh_reason(plan, snapshot, options, ap, now):
    if plan["span"]:
        states = _forge_states(_collect_plan_refs([plan], options), options, ap, now) if options["reconcile"] else {}
        status = _plan_status(plan, snapshot, options, now, states)
        return "lag" if status["lag_count"] else "stale" if status["stale"] else None
    return None


def _plan_refresh_action(a, path, reason):
    if reason == "lag":
        return "run " + _item_action(a, "sync", path)
    command = _orch_command(a, "item", path, "<item-id>", "--state", "<current-state>", preserve=("assets", "repo"))
    return "record the current state: fill <item-id> and <current-state>, then run " + command


def _report_item_hint(a, ap, assets, policy, now):
    selector, state, plan_arg = _opt_str(a, "item"), _opt_str(a, "state"), _opt_str(a, "plan")
    if (selector is not None or state is not None) and not (selector and state and plan_arg):
        raise ValueError("pass --plan, --item and --state together for an item update")
    if plan_arg is None:
        return None, None
    if a.kind != "update":
        raise ValueError("use --plan with a reporting update")
    path = _item_path(a, plan_arg, ap)
    plan = _read_plan(path)
    if not plan["span"]:
        raise ValueError("use a reporting plan with a Current state section")
    options = _board_options(assets, policy)
    if selector:
        if not selector.isprintable() or not state.isprintable() or not _state_kind(state, options):
            raise ValueError("pass a single-line item and a valid configured state")
        row = _item_target(plan, selector)
        if not row or row["state"] != state:
            return "run " + _item_action(a, None, path, row["id"] if row else selector, "--state", state), None
    if reason := _plan_refresh_reason(plan, {}, options, ap, now):
        key = None
        if reason == "stale":
            key = hashlib.sha256(os.fsencode(path)).hexdigest()[:16] + ":" + _nudge_day(now, options)
        return _plan_refresh_action(a, path, reason), key
    return None, None


def _nudge_day(now, options):
    return now.astimezone(_ledger_zone(options["nudge_timezone"])).date().isoformat()


def _nudge_candidates(a, pdir, plans, day):
    nudges = {}
    for name, plan in plans.items():
        if (plan["stale"] or plan["lag_count"]) and plan["owning_thread"]:
            thread = _shown(plan["owning_thread"], 90)
            slug = _shown(name, 70)
            reason = f"{plan['lag_count']} lagging item(s)" if plan["lag_count"] else "stale plan"
            key = f"plan-{hashlib.sha256(name.encode('utf-8')).hexdigest()[:12]}-{day}"
            reason_key = "lag" if plan["lag_count"] else "stale"
            next_step = _plan_refresh_action(a, os.path.join(pdir, name + ".md"), reason_key)
            nudges[name] = {"key": key, "thread": plan["owning_thread"],
                            "action": f"action: nudge {thread} for {slug} ({reason}); {next_step}"}
    return nudges


_BOARD_NUDGE_NOTE = "board nudge state unreadable; repair it before claiming nudges"


def _read_nudge_days(path):
    try:
        state = _read_json(path)
    except FileNotFoundError:
        return {}
    days = state.get("days") if isinstance(state, dict) else None
    if not isinstance(days, dict) or any(not isinstance(day, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", day)
                                         for day in days.values()):
        raise ValueError("invalid board nudge state")
    return days


def _quality_claim_ledger(assets_path, assets, repo):
    if _preference(assets, "ledger.usage_enabled") is True:
        _, policy = _usage_project_policy(repo)
        if policy is not None and _map(policy.get("Ledger")).get("usage_enabled") is not False:
            return def_ledger(assets_path)
    return None


def _board_nudges(nudges, day, pdir, claim, line_limit, quality_ledger=None, now=None, plans=None):
    if not nudges:
        return {}, 0, None
    path = os.path.join(pdir, _NUDGE_STATE)

    def unclaimed(days):
        available = {name: nudge for name, nudge in nudges.items() if days.get(name) != day}
        emitted = dict(list(available.items())[:line_limit]) if line_limit is not None else available
        return emitted, len(available) - len(emitted)

    if not claim:
        note = None
        try:
            days = _read_nudge_days(path)
        except (OSError, ValueError):
            days, note = {}, _BOARD_NUDGE_NOTE
        return (*unclaimed(days), note)
    with _file_lock(path + ".lock"):
        days = _read_nudge_days(path)
        emitted, extra = unclaimed(days)
        note = None
        if emitted:
            _atomic_text(path, json.dumps({"days": {**days, **dict.fromkeys(emitted, day)}}) + "\n")
            if quality_ledger:
                claims = [(name, plans[name]["owning_thread"], {"reason": "lag" if plans[name]["lag_count"] else "stale"})
                          for name in emitted]
                rows = _quality_claim_rows(path, "board-nudge", claims, now, day)
                note = _append_quality_claims(quality_ledger, rows.values())
        return emitted, extra, note


def _board_paths(pdir, names):
    markdown = {n[:-3] for n in names or () if n.endswith(".md") and not n.endswith(".log.md")}
    snapshots = {n[:-len(_THREAD_SNAPSHOT)] for n in names or () if n.endswith(_THREAD_SNAPSHOT)}
    for n in sorted(markdown | snapshots):
        yield n, os.path.join(pdir, n + ".md") if n in markdown else None, (
            os.path.join(pdir, n + _THREAD_SNAPSHOT) if n in snapshots else None)


def _board_conversations(pdir, plans, notes, options):
    try:
        state = _read_json(os.path.join(pdir, _CONVERSATION_STATE))
        alerts = _map(state).get("alerts")
        stamp = _ts({"ts": _map(state).get("observed_at")}, require_offset=True)
        if not isinstance(alerts, list) or not stamp:
            raise ValueError("invalid conversation state")
        active = {name: _active_conversation_items(plan["rows"], options) for name, plan in plans.items()}
        records = []
        for alert in alerts:
            plan, item, tid, kind = (alert[k] for k in ("plan", "item", "thread", "classification"))
            if kind not in _CONVERSATION_ALERTS:
                raise ValueError("invalid conversation classification")
            row = active.get(plan, {}).get(item)
            if row is not None and tid in (row["threads"] or [None]):
                assigned = row["thread_harnesses"].get(tid)
                if (kind == "not open" and assigned != alert.get("harness")) or (
                        assigned and alert.get("harness") and assigned != alert["harness"]):
                    continue
                records.append({**alert, "owning_thread": plans[plan]["owning_thread"], "observed_at": stamp.isoformat()})
        return records
    except FileNotFoundError:
        return []
    except (OSError, ValueError, TypeError, KeyError):
        notes.append("conversation state unreadable; restore it and rerun tick --snapshot")
        return []


def _board_conversation_lines(a, pdir, alerts, now):
    for alert in alerts[:None if _FULL else CAP]:
        activity = _ts({"ts": alert.get("last_activity_at")})
        stamp = activity or _ts({"ts": alert["observed_at"]})
        age = max(0, int((now - stamp).total_seconds() // 60))
        label = "activity" if activity else "observed"
        plan = alert["plan"]
        recipient = alert["owning_thread"] or "unassigned"
        if not _FULL:
            plan, recipient = _shown(plan, 40), _shown(recipient, 40)
        yield f"conversation: {plan}/{alert['item']} | {alert['classification']} | {label} {age}m ago | recipient {recipient}"
        if _FULL:
            if alert["thread"]:
                yield f"  Worker ID: {alert['thread']}"
            for step in _conversation_steps(a, pdir, [alert]):
                yield "  " + step
    if not _FULL and len(alerts) > CAP:
        yield _more(len(alerts) - CAP)


def _board_item_json(row, keys, path):
    data = {**{k: row[k] for k in keys}, "needs_owner": row["needs"], "updated_at": row["updated"] or None}
    if row["thread_harnesses"]:
        data["thread_harnesses"] = row["thread_harnesses"]
    if row["group"] == "needs-owner":
        data["plan_path"] = path
        data["decision_plans"] = row["decision_plans"]
        if "reuse_decision" in row:
            data.update(needs_owner=False, reuse_decision=row["reuse_decision"])
        if "earlier_decision" in row:
            data["earlier_decision"] = row["earlier_decision"]
    with suppress(ValueError):
        if decisions := _item_decisions(row):
            data["decisions"] = decisions
    return data


def _board_json(pdir, plans, nudges, skipped, unreadable, n_owner, options, decision, notes):
    item_keys = ("item", "title", "id", "state", "ref", "decision", "note", "after", "effective_state",
                 "group", "lagging", "readiness", "blockers", "threads")
    plan_keys = ("plan", "has_items", "last_updated_at", "age_hours", "stale", "lag_count", "owning_thread", "forge_incomplete")
    return {
        "plans_dir": _safe_path(pdir), "skipped": skipped, "unreadable": unreadable, "needs_owner": n_owner,
        "stale_plans": [p["plan"] for p in plans.values() if p["stale"]],
        "language": options["language"], "decision": decision,
        "notes": notes,
        "plans": [
            {**{k: p[k] for k in plan_keys}, "nudge": nudges.get(p["plan"]),
             "items": [_board_item_json(row, item_keys, p["path"]) for row in p["rows"]],
             "threads": [{k: t[k] for k in ("id", "ref", "role", "state", "surface", "surface_rule") if k in t}
                         for t in p["threads"]]}
            for p in plans.values()
        ],
    }


def _board_model_labels(a, ap, assets):
    discovery = _opt_str(a, "available")
    if discovery is None:
        return None
    catalog = load_catalog_with_local(DEF_CATALOG, ap)
    resolve = _catalog_model_resolver(catalog)
    visible, allowed = set(), set()
    for pair in discovery.split(","):
        pid, _, mid = pair.partition(":")
        if not mid:
            continue
        model, _, _ = _resolve_offer_model(resolve, mid, _provider_config(assets, pid))
        allowed.add(mid.casefold())
        if model:
            visible.add(model["id"])
    hidden = set()
    for model in catalog.get("models", []):
        labels = {str(model[key]).casefold() for key in ("id", "name", "family") if model.get(key)}
        labels.update(label.casefold() for label in model.get("aliases") or [])
        (allowed if model["id"] in visible else hidden).update(labels)
    patterns = sorted(hidden - allowed, key=lambda label: (-len(label), label))
    return re.compile(r"(?<![\w.-])(?:" + "|".join(map(re.escape, patterns)) + r")(?![\w-]|\.\w)", re.I) if patterns else None


def release_notification_threads(root):
    ap = def_assets()
    try:
        assets = _assets_at(ap)
    except _AssetsReadError as exc:
        raise OSError("release preferences unreadable") from exc
    policy = _project_options(os.fspath(root))
    mode = _process_option(_map(policy.get("Release")), "notify", _preference(assets, "release.notify"),
                           "active-only", _PROCESS_MAPS["Release"]["notify"])
    if mode == "none":
        return []
    pdir = _plans_dir(None, ap)
    options = _board_options(assets, policy)
    recipients = set()
    try:
        names = os.listdir(pdir)
    except FileNotFoundError:
        return []
    for _, path, snapshot_path in _board_paths(pdir, names):
        if not path and mode != "all":
            continue
        plan = _read_plan(path) if path else {"span": None}
        if not plan["span"] and not snapshot_path:
            continue
        if mode == "active-only" and (plan["closed"] or not any(
                _state_kind(row["state"], options) == "in-progress" for row in _item_rows(plan))):
            continue
        if owner := _plan_owner(plan, options["thread_id_max_chars"]) if path else _owning_thread(
                plan, _read_snapshot(snapshot_path), options["thread_id_max_chars"]):
            recipients.add(owner)
    return sorted(recipients)


def _version_tuple(value):
    if isinstance(value, str) and re.fullmatch(r"\d+\.\d+\.\d+", value):
        return tuple(map(int, value.split(".")))
    return ()


def _skill_version_notes(a, pdir, tracked):
    if not a.mine or not os.path.isdir(pdir):
        return [], None
    skill = os.path.dirname(HERE)
    with open(os.path.join(skill, "SKILL.md"), encoding="utf-8") as fh:
        match = re.search(r'^  version:\s*"(\d+\.\d+\.\d+)"$', fh.read(), re.M)
    if not match:
        raise ValueError("restore the installed version in SKILL.md")
    version = match[1]
    entries = {}
    with open(os.path.join(skill, "references", "changelog.md"), encoding="utf-8") as fh:
        for line in fh:
            if heading := re.fullmatch(r"## (\d+\.\d+\.\d+)\s*", line):
                entries[heading[1]] = []
            elif entries and line.startswith("- "):
                entries[next(reversed(entries))].append(line[2:].strip())
    baseline = max((entry for entry in entries if _version_tuple(entry) < _version_tuple(version)),
                   key=_version_tuple, default=version) if tracked else version
    state = os.path.join(pdir, ".skill-versions.json")
    with _file_lock(state + ".lock"):
        try:
            versions = _read_json(state)
        except FileNotFoundError:
            versions = {}
        if not isinstance(versions, dict):
            raise ValueError("invalid skill versions")
        previous = versions.get(a.mine)
        if previous is not None and not _version_tuple(previous):
            raise ValueError("repair the version acknowledgement for this conversation")
        if a.ack_version and a.ack_version != version:
            raise ValueError(f"acknowledge installed version {version}")
        if a.ack_version or previous is None:
            previous = version if a.ack_version else baseline
        updates = [entries[entry] for entry in sorted(entries, key=_version_tuple, reverse=True)
                   if _version_tuple(previous) < _version_tuple(entry) <= _version_tuple(version)]
        quiet = "No orchestrator-facing changes."
        if version in entries and updates and all(notes == [quiet] for notes in updates):
            previous = version
        if versions.get(a.mine) != previous:
            versions[a.mine] = previous
            _atomic_text(state, json.dumps(versions, sort_keys=True) + "\n")
    if a.ack_version or _version_tuple(previous) >= _version_tuple(version) or not previous:
        return [], None
    notes = [f"skill updated v{previous}→v{version}; re-read SKILL.md and the listed references"]
    notes.extend(note for update in updates for note in update if note != quiet)
    cmd = _orch_command(a, "board", "--ack-version", version, preserve=("mine", "plans_dir", "assets"))
    return notes, cmd


def board_cmd(a):
    _begin(a)
    ap = _opt_str(a, "assets") or def_assets()
    pdir = _plans_dir(a, ap)
    now = get_now(_opt_str(a, "now"))
    assets = _assets_at(ap)
    policy = _project_options(a.repo)
    options = _board_options(assets, policy)
    if a.mine is not None and not _thread_id(a.mine, options["thread_id_max_chars"]):
        _action("pass a valid owner conversation ID with --mine")
        return 1
    publish = _opt_str(a, "publish")
    if a.ack_version and (not a.mine or not os.path.isdir(pdir)):
        _action("pass --mine and an existing plans directory with --ack-version")
        return 1
    if a.nudge and publish:
        print("error: 1 problem(s); action: run --nudge separately from --publish")
        return 1
    try:
        names = os.listdir(pdir)
    except OSError:
        names = None
    records, skipped, unreadable = {}, 0, []
    for n, path, snapshot_path in _board_paths(pdir, names):
        try:
            plan = _read_plan(path) if path else None
            if plan and plan["closed"]:
                continue
            snapshot = _read_snapshot(snapshot_path) if snapshot_path else {}
            if not plan or not plan["span"]:
                if not snapshot_path:  # Briefs and notes share the folder.
                    skipped += 1
                    continue
                plan = {"layout": None, "span": None,
                        "updated": datetime.fromtimestamp(os.path.getmtime(snapshot_path), timezone.utc)}
        except (OSError, ValueError):
            unreadable.append(n)
            continue
        if a.mine is None or _owning_thread(plan, snapshot, options["thread_id_max_chars"]) == a.mine:
            records[n] = plan, snapshot

    states = {}
    if a.reconcile or options["reconcile"]:
        wanted = _collect_plan_refs((p for p, _ in records.values()), options)
        states = _forge_states(wanted, options, ap, now)
    plans = {n: {"plan": n, "path": os.path.abspath(plan["path"]) if "path" in plan else None,
                 "has_items": plan["layout"] is not None,
                 "needs_table": bool(plan["span"] and plan["layout"] is None),
                 **_plan_status(plan, snapshot, options, now, states)} for n, (plan, snapshot) in records.items()}
    rows = [(n, row) for n, plan in plans.items() for row in plan["rows"]]
    pending = [(name, row) for name, row in rows if row["group"] == "needs-owner"]
    answers, earlier_answers = {}, {}
    if pending:
        index = _decision_rows(pdir, options, *(p for p, _ in records.values() if p.get("path")))
        for name, row in pending:
            plan = records[name][0]
            matches = _decision_matches(index, plan, row, options)
            row["decision_plans"] = [{"plan": os.path.basename(other["path"]).removesuffix(".md"),
                                      "item": candidate["id"],
                                      **({"owner": thread} if (thread := _decision_owner(other, options)) else {})}
                                     for other, candidate in [(plan, row), *matches] if not other["closed"]]
            answer, earlier = _known_answer(plan, row, matches)
            if answer:
                text, _, _, key = answer
                row["reuse_decision"] = text
                answers[name, row["id"]] = _decide_action(a, plan, row, text, reuse=key)
            elif earlier:
                row["earlier_decision"] = earlier.date().isoformat()
                earlier_answers.setdefault(earlier.date(), []).append((name, row["id"]))
    close_due = [name for name, plan in plans.items()
                 if _plan_close_due(records[name][0], plan["rows"], options, now)]
    no_table = [p["plan"] for p in plans.values() if p["needs_table"]]
    n_bad = sum(1 for _, row in rows if row["needs"] is None)
    fixes = ([f"add an Items table to {len(no_table)} plan(s)"] if no_table else []) + ([f"fix {n_bad} Needs owner cell(s)"] if n_bad else [])
    n_owner = len(pending) - len(answers)
    parts = (["reuse decision(s) via the listed decide commands before asking the owner"] if answers else []) + (
        [f"bring the {n_owner} owner decision(s) to the owner, one line each (SKILL.md Step 7)"] if n_owner else []) + (
        [f"restore read access to {len(unreadable)} plan file(s) (the board is partial), then rerun board"] if unreadable else []) + (
        [f"{' and '.join(fixes)} ({_ITEMS_TABLE_REF})"] if fixes else [])
    if close_due:
        parts.append(f"review {len(close_due)} finished plan(s) and run orch.py plan close <plan> --note TEXT")
    try:
        version_notes, version_ack = _skill_version_notes(a, pdir, bool(plans)) if not (a.json or publish) or a.ack_version else ([], None)
    except (OSError, ValueError) as exc:
        _action(str(exc) if isinstance(exc, ValueError) else "restore access to the skill and version acknowledgements")
        return 1
    if version_ack:
        parts.append("read the skill update and follow the acknowledgement above")
    day = _nudge_day(now, options)
    try:
        candidates = _nudge_candidates(a, pdir, plans, day)
        limit = None if (_FULL or a.json or publish) else CAP
        nudges, extra, nudge_note = _board_nudges(candidates, day, pdir, a.nudge, limit,
                                                 _quality_claim_ledger(ap, assets, a.repo) if a.nudge else None, now, plans)
    except (OSError, ValueError):
        print("error: 1 problem(s); action: restore access to valid board nudge state")
        return 1
    board_filters = ("mine", "plans_dir", "assets", "repo", "available", "now")
    board_flags = ["--reconcile"] if a.reconcile else []
    if nudges and nudge_note != _BOARD_NUDGE_NOTE:
        claim = _orch_command(a, "board", "--nudge", *board_flags, *(["--full"] if _FULL else []),
                              preserve=board_filters)
        parts.append("send the listed daily nudges" if a.nudge else "claim nudges with " + claim)
    notes = [_FORGE_NOTE.removeprefix("note: ")] if any(p["forge_incomplete"] for p in plans.values()) else []
    if nudge_note:
        notes.append(nudge_note)
    alerts = _board_conversations(pdir, plans, notes, options) if names is not None else []
    if alerts:
        recover = _orch_command(a, "board", "--full", *board_flags, preserve=board_filters)
        parts.append("confirm current worker status and follow the listed recovery steps" if _FULL and not a.json
                     else "show the recovery steps with " + recover)
    if names is None:
        decision = f"ok: no plans folder at {_shown(_safe_path(pdir), 120)}; pass --plans-dir"
    elif parts:
        decision = "action: " + "; ".join(parts)
    else:
        decision = f"ok: {len(rows)} item(s) across {len(plans)} plan(s); none needs the owner"
    if hidden := _board_model_labels(a, ap, assets):
        for _, row in rows:
            for key in ("item", "title", "state", "effective_state", "note", "decision", "problem"):
                if isinstance(row.get(key), str):
                    row[key] = hidden.sub("[unavailable in this harness]", row[key])
    if a.json or publish:
        aliases = _repo_aliases(assets)
        threads = {}
        for name, plan in plans.items():
            repo = _alias_repo(records[name][1].get("repo"), aliases)
            for thread in plan["threads"]:
                key = repo, _clean_ref(thread["ref"]), thread["role"]
                threads.setdefault(key, []).append(thread)
        if threads:
            selections = {}
            for _, entry in _ledger_entries(def_ledger(ap)):
                key = _alias_repo(entry.get("repo"), aliases), _ledger_ref_key(entry.get("ref")), _entry_role(entry)
                if key in threads and entry.get("event") == "select":
                    selections[key] = entry.get("surface_rule")
            for key, rule in selections.items():
                if rule in SURFACE_RULES:
                    for thread in threads[key]:
                        thread.update(surface=_rule_surface(rule), surface_rule=rule)
        data = _board_json(pdir, plans, nudges, skipped, unreadable, n_owner, options, decision, notes)
        data["stalled_conversations"] = alerts
        if close_due:
            data["close_due"] = close_due
        rendered = json.dumps(data, ensure_ascii=False, indent=1) + "\n"
        if publish:
            try:
                if names is None or unreadable:
                    raise OSError("incomplete data")
                target = os.path.abspath(os.path.expanduser(publish))
                local = os.path.join(os.path.realpath(os.path.dirname(target)), os.path.basename(target))
                protected = (".md", _THREAD_SNAPSHOT, ".tick.json", ".tick.json.lock", ".items.lock", ".dispatch.json", _NUDGE_STATE, _NUDGE_STATE + ".lock", ".skill-versions.json", ".skill-versions.json.lock")
                if any(os.path.dirname(path) == os.path.realpath(pdir) and path.endswith(protected)
                       or os.path.basename(path) in (_FORGE_CACHE, _FORGE_CACHE + ".lock")
                       for path in (local, os.path.realpath(target))):
                    raise OSError("target overlaps plan state")
                _atomic_text(target, rendered)
            except OSError:
                print("error: 1 problem(s); action: restore plan access and pass a writable board --publish file")
                return 1
        if a.json:
            print(rendered, end="")
            return 0
    cell = (lambda t: t or "-") if _FULL else (lambda t: _shown(t, 50) if t else "-")
    n_threads = sum(len(p["threads"]) for p in plans.values())
    print(f"board: {len(plans)} plan(s), {len(rows)} item(s), {n_owner} need the owner"
          + (f"; {n_threads} open thread(s)" if n_threads else "")
          + (f"; {len(unreadable)} unreadable" if unreadable else ""))
    for note in _capped(version_notes):
        print("note: " + note)
    if version_ack:
        if not _FULL and len(version_ack) + len("acknowledge: ") > PLAN_LINE_MAX:
            version_ack = "rerun board with --full to show the acknowledgement command"
        print("acknowledge: " + version_ack)
    for name in _capped(close_due):
        print(f"close due: {cell(name)}")
    for cmd in _capped(answers.values()):
        print(_decision_command_line("apply: ", cmd))
    earlier_lines = []
    for day, items in earlier_answers.items():
        note = f"{_earlier_decision_note(day)} ({len(items)} item(s))"
        earlier_lines.append(note)
    for note in _capped(earlier_lines):
        print(note)
    for line in _board_conversation_lines(a, pdir, alerts, now):
        print(line)
    def owner(row):
        if "reuse_decision" in row:
            return "answer available, " + cell(row["reuse_decision"])
        if row["needs"]:
            return "yes, " + cell(row["decision"])
        return "no" if row["needs"] is False else f"? ({cell(row['problem'])})"

    lines = []
    for pl, r in sorted(rows, key=lambda x: x[1]["group"] != "needs-owner"):
        line = (f"{cell(pl)}: {cell(r['item'])} | {cell(r['state'])} | {cell(r['ref'])} | needs owner: {owner(r)}"
                f" | {cell(r['id'])}: {r['group']}, {r['readiness']}"
                + (" (forge done)" if r["lagging"] else "")
                + (f" ({cell(r['blockers'][0])})" if r["blockers"] and r["group"] != "needs-owner" else ""))
        if r["group"] == "needs-owner":
            route = f" | plan {shlex.quote(plans[pl]['path'])} | item {r['id']}"
            if not _FULL and len(line + route) > PLAN_LINE_MAX:
                if len(route) > PLAN_LINE_MAX - 80:
                    route = " | rerun board with --full or --json for the plan path and item ID"
                line = _shown(line, PLAN_LINE_MAX - len(route))
            line += route
            if "earlier_decision" in r:
                line += " | earlier decision: " + r["earlier_decision"]
            peers = r["decision_plans"]
            summary = " | owner: " + cell(peers[0]["owner"]) if peers[0].get("owner") else ""
            if len(peers) > 1:
                labels = [f"{cell(peer['plan'])}/{cell(peer['item'])}"
                          + (f" ({cell(peer['owner'])})" if peer.get("owner") else "") for peer in peers[1:]]
                summary += " | also: " + ", ".join(_capped(labels))
            if _FULL or len(line + summary) <= PLAN_LINE_MAX:
                line += summary
            else:
                line = _shown(line, PLAN_LINE_MAX - len(" | see --full for owner and related plans")) + " | see --full for owner and related plans"
        with suppress(ValueError):
            if r["group"] != "needs-owner" and (decisions := _item_decisions(r)):
                answer = f" | owner decision: {cell(decisions[-1]['text'])}"
                if not _FULL and len(line + answer) > PLAN_LINE_MAX:
                    line = _shown(line, PLAN_LINE_MAX - len(answer))
                line += answer
        lines.append(line)
    lines += [f"{cell(pl)}: unreadable plan file" for pl in unreadable] + [f"{cell(pl)}: no Items table in Current state" for pl in no_table]
    lines += [f"{cell(p['plan'])}: {cell(t['id'])} | {t['role']} | {cell(t['state'])} | {cell(t['ref'])}"
              for p in plans.values() for t in p["threads"]]
    for line in _capped(lines):
        print(line)
    for line in _capped(
        f"{'stale' if p['stale'] else 'plan'}: {cell(p['plan'])} | updated {p['age_hours']:g}h ago"
        f" | {p['lag_count']} lagging | owner: {cell(p['owning_thread'])}" for p in plans.values()
        if _FULL or p["stale"] or p["lag_count"]
    ):
        print(line)
    for note in notes:
        print("note: " + note)
    for line in _capped("  " + nudge["action"] for nudge in nudges.values()):
        print(line)
    if extra:
        print(_more(extra))
    print(decision)
    return 0


EXAMPLES = {  # one example per subcommand, shown at the end of `<command> --help`
    "check": "check --available claude:claude-opus-5-5",
    "probe": "probe --available claude:claude-opus-5-5",
    "surface": "surface --phases 3 --children 4",
    "classify": "classify --size 2 --uncertainty 1 --deps 2 --consequences 1 --verification 1 --coordination 2",
    "select": "select --complexity standard --risk low --available claude:claude-opus-5-5,codex:gpt-6-2-sol",
    "dispatch-check": "dispatch-check --harness t3 --ref PR-42 --expected codex:gpt-6.2-sol@high --observed result.json",
    "launch": "launch task.launch.yaml --available codex:gpt-6.2-sol,claudeAgent:claude-opus-5-5",
    "schedule-codex": "schedule-codex board orchestration-board --calendar hourly",
    "defer": "defer --ref PR-42 --role implementer --complexity standard --risk low --available claude:claude-opus-5-5,codex:gpt-6-2-sol",
    "followups": "followups --due --available claude:claude-opus-5-5",
    "log": "log --complexity standard --risk low --provider claude --model claude-opus-5-5 --effort high",
    "usage": "usage --from codex --sessions ~/.codex/sessions",
    "export-sessions": "export-sessions --from t3 --out t3-sessions.json",
    "history": "history --last 5",
    "escalate": "escalate --role implementer --ref PR-42 --current codex:gpt-6-2-sol@medium --cause rework --available codex:gpt-6-2-sol --complexity standard --risk low",
    "exhaust": 'exhaust claude "You\'ve hit your weekly limit · resets Nov 23, 3am"',
    "status": "status claude low",
    "failure": 'failure "context length exceeded" --ref item-1',
    "scope": "scope --base origin/main --max-files 20 --expect 'src/**'",
    "land-check": "land-check --ref PR-42 --risk high --available claude:claude-opus-5-5,antigravity:gemini-4-neon",
    "policy": "policy --check",
    "item": 'item queue.md "Check dependency" --state pending',
    "plan": 'plan close queue --note "Batch complete"',
    "plan-check": "plan-check ~/.config/agent-orchestration/plans/queue.md",
    "ledger-check": "ledger-check --repo my-app",
    "retro-check": "retro-check --repo my-app",
    "snapshot": "snapshot --from t3 page-1.json page-2.json --out snapshot.json",
    "tick": "tick --from t3 page-1.json page-2.json --mine owner-thread",
    "rebalance": "rebalance queue.threads.json --available pool-1:claude-sonnet-5-5,pool-2:claude-sonnet-5-5",
    "review-round": 'review-round --ref PR-42 --run-id review-1 --base "$base" --head "$head" --evidence unit:passed --result clean',
    "prod-check": "prod-check --target deploy/live/app --landed",
    "report": "report --event resource-42 --kind resource-release --conversation-language es",
    "board": "board --mine owner-thread",
    "decide": 'decide plan.md item-a "Use the current scope" --source coordinator',
}


class _EmptyPathOption(Exception):
    """An explicitly empty CLI path, with its command and flag for recovery."""


def _path_option_type(command, flag):
    def parse(value):
        if not value.strip():
            raise _EmptyPathOption(command, flag)
        return value

    return parse


def _command_example(args):
    return shlex.join(["python3", sys.argv[0], *args])


class _ArgumentHelp(argparse.RawDescriptionHelpFormatter):
    def __init__(self, prog):
        super().__init__(prog, max_help_position=50, width=154)

    def _split_lines(self, text, width):
        if "choices: " in text:
            import textwrap
            return textwrap.wrap(text, width, break_long_words=False, break_on_hyphens=False)
        return super()._split_lines(text, width)


class _ArgumentParser(argparse.ArgumentParser):
    _validating_example = False

    def parse_known_args(self, args=None, namespace=None):
        self._input_args = list(sys.argv[1:] if args is None else args)
        return super().parse_known_args(self._input_args, namespace)

    def _check_value(self, action, value):
        if action.choices is None or value in action.choices:
            return
        choices = list(map(str, action.choices))
        message = f"invalid choice: {value!r}; valid values: {'|'.join(choices)}"
        if not self._validating_example and action.type is not int:
            replacement = _unique_close_choice(str(value), choices)
        else:
            replacement = None
        if replacement is not None:
            message += f"; did you mean {replacement!r}?"
            corrected = self._correct_choice(action, value, replacement)
            if corrected is not None and _valid_example(corrected):
                message += "\ncorrected example: " + _command_example(corrected)
        raise argparse.ArgumentError(action, message)

    def _correct_choice(self, action, value, replacement):
        args = self._input_args.copy()
        skip_value = False
        for index, token in enumerate(args):
            if skip_value:
                skip_value = False
                continue
            flag, equals, inline = token.partition("=")
            if action.option_strings:
                option = self._option_string_actions.get(flag)
                if option is None and flag.startswith("--"):
                    candidates = self._get_option_tuples(flag)
                    if len(candidates) == 1:
                        option = candidates[0][0]
                if option is not action or (not equals and index + 1 == len(args)):
                    continue
                raw = inline if equals else args[index + 1]
            else:
                option = self._option_string_actions.get(flag)
                if option is not None:
                    skip_value = not equals and option.nargs != 0
                    continue
                raw = token
            if raw == str(value):
                if action.option_strings and equals:
                    args[index] = f"{flag}={replacement}"
                else:
                    args[index + bool(action.option_strings)] = replacement
                if hasattr(self, "_parent_parser"):
                    parent_args = self._parent_parser._input_args
                    return [*parent_args[:len(parent_args) - len(args)], *args]
                return args
        return None

    def parse_args(self, args=None, namespace=None):
        parsed, extras = self.parse_known_args(args, namespace)
        if not extras:
            return parsed
        command = getattr(parsed, "cmd", None)
        message = "unrecognized arguments: " + " ".join(extras)
        if command == "item" and parsed.item == "add" and len(extras) == 1 and not extras[0].startswith("-"):
            corrected = self._item_add_example(parsed, extras[0])
            if corrected is not None:
                message += "\ncorrected example: " + _command_example(corrected)
        elif command:
            message += self._command_parsers[command]._flag_hints(extras)
        else:
            message += self._flag_hints(extras)
        self.error(message)

    def _item_add_example(self, parsed, title):
        expected = vars(parsed) | {"item": title, "new": parsed.new or len(title.split()) == 1}
        args = self._input_args
        for index, token in enumerate(args):
            if token != "add":
                continue
            corrected = [*args[:index], *args[index + 1:]]
            if expected["new"] and not parsed.new:
                stop = corrected.index("--") if "--" in corrected else len(corrected)
                corrected.insert(stop, "--new")
            candidate = _parse_example(corrected)
            if candidate is not None and vars(candidate) == expected:
                return corrected
        return None

    def print_help(self, file=None):
        if not self._validating_example:
            super().print_help(file)

    def exit(self, status=0, message=None):
        if self._validating_example:
            raise argparse.ArgumentError(None, message or "example exits during parsing")
        super().exit(status, message)

    def error(self, message):
        if self._validating_example:
            raise argparse.ArgumentError(None, message)
        if "the following arguments are required:" in message:
            unknown = []
            for token in self._input_args:
                if token == "--":
                    break
                flag = token.partition("=")[0]
                if flag.startswith("--") and flag not in self._option_string_actions and not self._get_option_tuples(flag):
                    unknown.append(token)
            if unknown:
                message += "\nunrecognized arguments: " + " ".join(unknown) + self._flag_hints(unknown)
        super().error(message)

    def _flag_hints(self, tokens):
        hints = []
        for token in tokens:
            flag = token.partition("=")[0]
            if not flag.startswith("--") or flag == "--":
                continue
            if getattr(self, "_command", None) == "select" and flag == "--tier":
                hints.append("use --complexity/--risk to specify the selection tier")
                continue
            visible = [option for option, action in self._option_string_actions.items()
                       if action.help != argparse.SUPPRESS]
            matches = get_close_matches(flag, visible, n=1, cutoff=0.8)
            if matches:
                hints.append(f"unknown flag {flag!r}; did you mean {matches[0]!r}?")
            else:
                command = [self._command] if hasattr(self, "_command") else []
                hints.append(f"see {_command_example([*command, '--help'])} for supported flags")
        return "".join("\n" + hint for hint in dict.fromkeys(hints))


def _unique_close_choice(value, choices):
    matches = get_close_matches(value, choices, n=2)
    if len(matches) == 2:
        first, second = (SequenceMatcher(None, option, value).ratio() for option in matches)
        if first == second:
            return None
    return matches[0] if matches else None


def _valid_example(args):
    return _parse_example(args) is not None


def _parse_example(args):
    parser = build_parser()
    for candidate in (parser, *parser._command_parsers.values()):
        candidate._validating_example = True
    try:
        parsed, extras = parser.parse_known_args(args)
    except (argparse.ArgumentError, _EmptyPathOption):
        return None
    return None if extras else parsed


def _dispatch_arguments(parser, *, standalone):
    def show(help_text):
        return help_text if standalone else argparse.SUPPRESS

    parser.add_argument("--expected", required=standalone, metavar="P:M@E[,TIER]|@RECEIPT",
                        help=show("selection from select or a JSON select ledger row"))
    parser.add_argument("--observed", metavar="FILE|-", help=show("harness JSON file or stdin"))
    parser.add_argument("--ledger", metavar="FILE", help=show("ledger path (defaults to ledger.jsonl next to assets)"))
    parser.add_argument("--pay-per-use-approved", action="store_true", help=show("owner approved metered spend for this selection"))
    for key in (*_DISPATCH_FIELDS, "executed_model"):
        parser.add_argument("--" + key.replace("_", "-"), metavar=key.upper(), help=show("observed " + key.replace("_", " ")))


def build_parser():
    ap = _ArgumentParser(
        description=__doc__,
        formatter_class=_ArgumentHelp,
    )
    ap.add_argument("--harness", dest="current_harness", help=argparse.SUPPRESS)
    sub = ap.add_subparsers(dest="cmd", required=True, metavar="<command>")  # the docstring lists the commands
    ap._command_parsers = sub.choices
    for n in EXAMPLES:
        usage = (
            f"orch.py log [options] [--event {'|'.join(LOG_EVENTS)}] [--handback] [--category SLUG --severity P0-P3 --note TEXT] [--phase start [--if-due [--closed-issue REF]] | --claim ID [--defer-rows N,...]] [--ui] [--surface {'|'.join(VALID_SURFACES)}] [--surface-rule RULE] [--service-tier {'|'.join(SERVICE_TIERS)}] [--repo NAME] [--repo-dir DIR] [--assets F] [--catalog F] [--ledger F] [--now ISO] [--full]"
            if n == "log"
            else "orch.py launch <spec> [options]"
            if n == "launch"
            else "orch.py defer [options] [--assets F] [--catalog F] [--now ISO]"
            if n == "defer"
            else "orch.py exhaust [options] [--assets F] [--catalog F] [--now ISO]"
            if n == "exhaust"
            else "orch.py item <plan> <id-or-title> [options] | item lifecycle <plan> (--event-file JSON | --snapshot JSON) | item sync <plan> [--receipt] [--apply] | item ready <plan> | item handoff <plan>"
            if n == "item"
            else "orch.py plan-check <plan.md> [options]"
            if n == "plan-check"
            else "orch.py review-round [options] [--assets FILE]"
            if n == "review-round"
            else f"orch.py {n} [options]"
        )
        p = sub.add_parser(
            n,
            usage=usage,  # the options below list everything; a wrapped usage block would repeat them
            formatter_class=_ArgumentHelp,
            epilog="example: python3 scripts/orch.py " + EXAMPLES[n],
        )
        p._parent_parser = ap
        p._command = n
        p.add_argument(
            "--full",
            action="store_true",
            help=argparse.SUPPRESS if n in ("log", "item", "review-round") else "print every detail line and remove the list caps",
        )
        if n not in ("policy", "classify", "plan-check", "export-sessions"):
            p.add_argument("--assets", help=argparse.SUPPRESS if n in ("log", "defer", "exhaust", "item", "review-round") else None)
            p.add_argument("--now", help=argparse.SUPPRESS if n in ("log", "defer", "exhaust", "review-round", "select", "item", "scope", "usage") else None)
        elif n in ("policy", "classify", "export-sessions"):
            p.add_argument("--assets")
        if n not in ("log", "surface", "classify", "plan-check", "export-sessions", "ledger-check", "retro-check", "tick", "snapshot", "board", "item", "decide", "plan", "prod-check", "report"):
            p.add_argument("--catalog", help=argparse.SUPPRESS if n in ("defer", "exhaust", "review-round") else None)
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
            for k in RUBRIC_KEYS:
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
        if n in ("select", "log"):
            p.add_argument("--surface-rule", choices=SURFACE_RULES, metavar="RULE",
                           help=argparse.SUPPRESS if n == "log" else "from surface")
        if n == "dispatch-check":
            p.add_argument("--ref", required=True, help="item label")
            p.add_argument("--harness", dest="current_harness", default=argparse.SUPPRESS, help="harness that reported the observation")
            p.add_argument("--resumed", action="store_true", help="resolve a mismatch in the existing thread")
            _dispatch_arguments(p, standalone=True)
        if n == "select":
            p.add_argument("--plan", metavar="FILE", help=argparse.SUPPRESS)
            p.add_argument("--plans-dir", metavar="DIR", help=argparse.SUPPRESS)
            p.add_argument("--ledger", help=argparse.SUPPRESS)
            p.add_argument("--role", choices=list(VALID_ROLES), default=None, help=f"default: {DEFAULT_SELECT_ROLE}; reviewer with --implementer")
            p.add_argument("--complexity", choices=list(TIER))
            p.add_argument("--risk", choices=["low", "medium", "high"])
            p.add_argument("--coordination", type=int, choices=[0, 1, 2])
            p.add_argument("--available", required=True)
            p.add_argument("--ui", action="store_true")
            p.add_argument("--prefer-family")
            p.add_argument("--fallback", choices=list(VALID_UI_FALLBACK))
            p.add_argument("--below-tier", choices=list(VALID_BELOW_TIER))
            p.add_argument("--ref")
            p.add_argument("--fail-on-low", action="store_true")
            p.add_argument("--implementer")
            p.add_argument("--phase", choices=list(VALID_PHASES), help="orchestrator: effort for this phase (with --current)")
            p.add_argument("--current", metavar="P:M@E", help="orchestrator: its base rung (with --phase)")
        if n == "launch":
            p.add_argument("--plans-dir", metavar="DIR", help="board root for a managed plan")
            p.add_argument("spec", help="path to <name>.launch.yaml")
            p.add_argument("--available", help="comma-separated provider:model pairs (overrides spec available)")
            p.add_argument("--no-probe", action="store_true", help="skip quota refresh before resolving the model")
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
            p.add_argument("--plans-dir", metavar="DIR", help="plan directory for board or tick")
            p.add_argument("--publish", metavar="FILE", help="write board JSON to a file")
            p.add_argument("--repo", metavar="DIR", help="working directory and repo policy for board or tick")
        if n in ("select", "launch"):
            p.add_argument("--paths", action="extend", nargs="+", metavar="PATH", help="changed paths for Review-skip rules")
            p.add_argument("--exclude-provider", action="append", metavar="P", help=argparse.SUPPRESS if n == "select" else "exclude this provider instance")
        if n == "defer":
            p.add_argument("--plan", metavar="FILE", help=argparse.SUPPRESS)
            p.add_argument("--ref", required=True, help="item or batch label")
            p.add_argument("--role", choices=list(VALID_ROLES))
            p.add_argument("--complexity", choices=list(TIER))
            p.add_argument("--risk", choices=["low", "medium", "high"])
            p.add_argument("--coordination", type=int, choices=[0, 1, 2])
            p.add_argument("--available")
            p.add_argument("--implementer")
            p.add_argument("--ui", action="store_true")
            p.add_argument("--prefer-family")
            p.add_argument("--below-tier", choices=list(VALID_BELOW_TIER))
            p.add_argument("--user-hold", action="store_true", help="the user explicitly asked to wait")
            p.add_argument("--needs", help="with --user-hold (required): follow-up target (e.g. provider:<id>/<tier>)")
            p.add_argument("--after", help="with --user-hold: ISO resume time")
            p.add_argument("--on-recovery", action="store_true", help="with --user-hold: due as soon as the pool recovers")
            p.add_argument("--pool-busy", metavar="POOL=N[,...]", help="running children per pool (e.g. codex=2,antigravity/Gemini=1)")
            p.add_argument("--pool-cap", type=int, default=2, metavar="N", help="max parallel children per pool (default: 2)")
        if n == "followups":
            p.add_argument("--ledger", help="gate ledger used by the held check")
            p.add_argument("--due", action="store_true")
            operation = p.add_mutually_exclusive_group()
            operation.add_argument("--add", action="store_true")
            operation.add_argument("--done")
            p.add_argument("--entry", metavar="ID", help="entry ID printed for an ambiguous ref")
            operation.add_argument("--rekey", metavar="OLD_REF", help="move follow-ups to --ref NEW_REF")
            operation.add_argument("--stale", action="store_true", help="list stale follow-ups")
            operation.add_argument("--expire", action="store_true", help="archive stale follow-ups")
            operation.add_argument("--restore", metavar="REF", help="restore archived follow-ups for this ref")
            p.add_argument("--kind", default="ui-review", choices=list(VALID_FOLLOWUP_KINDS))
            p.add_argument("--ref")
            p.add_argument("--needs")
            p.add_argument("--after")
            p.add_argument(
                "--on-recovery",
                action="store_true",
                help="resume: also due as soon as the needed pool is usable again (quota waits)",
            )
            p.add_argument("--available")
        if n == "log":
            p.add_argument("--ledger", help=argparse.SUPPRESS)
            p.add_argument("--catalog", help=argparse.SUPPRESS)
            p.add_argument("--event", choices=LOG_EVENTS, help=argparse.SUPPRESS)
            p.add_argument("--phase", choices=["start"], help=argparse.SUPPRESS)
            p.add_argument("--if-due", action="store_true", help=argparse.SUPPRESS)
            p.add_argument("--claim", help=argparse.SUPPRESS)
            p.add_argument("--repo-dir", metavar="DIR", help=argparse.SUPPRESS)
            p.add_argument("--defer-rows", help=argparse.SUPPRESS)
            p.add_argument("--closed-issue", action="append", help=argparse.SUPPRESS)
            p.add_argument("--complexity", choices=list(TIER), help="select: required with --risk/--provider/--model/--effort; complete: inherited from its select")
            p.add_argument("--risk", choices=["low", "medium", "high"])
            p.add_argument("--ui", action="store_true", help=argparse.SUPPRESS)
            p.add_argument("--surface", choices=list(VALID_SURFACES), default=None, help=argparse.SUPPRESS)
            p.add_argument("--provider")
            p.add_argument("--model")
            p.add_argument("--effort")
            p.add_argument("--service-tier", help=argparse.SUPPRESS)
            p.add_argument("--reviewer")
            p.add_argument("--outcome", choices=list(VALID_OUTCOMES))
            p.add_argument("--run-id", metavar="ID", help=argparse.SUPPRESS)
            p.add_argument("--findings", type=int)
            p.add_argument("--unflagged", type=int, metavar="N", help="orchestrator: findings exposing a gap in its brief or plan")
            p.add_argument("--handback", action="store_true", help=argparse.SUPPRESS)
            p.add_argument("--repo", help=argparse.SUPPRESS)
            p.add_argument("--provisional", action="store_true",
                           help="work ran below the required tier (below_tier or ui_fallback proceed); needs a tier-meeting re-review")
            p.add_argument("--ref", help="short item label (no paths); makes retries countable")
            p.add_argument("--failure-class", choices=list(VALID_FAILURE_CLASSES))
            p.add_argument("--role", choices=list(VALID_ROLES))
            p.add_argument("--rubric", metavar="K=N,...")
            p.add_argument("--requested", metavar="P:M@E")
            p.add_argument("--effective", metavar="P:M@E")
            for k in ("category", "severity", "note"):  # friction only: listed in the usage line (references/improvement.md)
                p.add_argument(f"--{k}", help=argparse.SUPPRESS)
        if n == "usage":
            p.add_argument("--from", dest="source", required=True, choices=["claude", "codex", "manual", "t3"])
            p.add_argument("--run-id", metavar="ID", help="stable identity for single-run capture")
            p.add_argument("--role", choices=VALID_ROLES, help="role for single-run capture")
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
            p.add_argument("--ledger")
            usage_view = p.add_mutually_exclusive_group()
            usage_view.add_argument("--gates", action="store_true", help="show gate holds, resolutions, and median waits")
            p.add_argument("--since", metavar="ISO", help="with --gates: earliest hold timestamp, with UTC offset")
            p.add_argument("--repo", metavar="NAME", help="with --gates: repository name or alias")
            usage_view.add_argument("--usage", action="store_true", help="summarize the recorded usage metrics and provenance")
            usage_view.add_argument("--context", action="store_true", help="compare refresh costs and quality for orchestrator turns")
            p.add_argument("--quality-events", action=argparse.BooleanOptionalAction, help="include event-weighted quality with --context")
            p.add_argument("--hide-amounts", action="store_true", help="show coverage without usage amounts")
            p.add_argument("--plans-dir", metavar="DIR", help="plan ownership for --context")
            p.add_argument("--ref", help="one item label (no paths)")
            p.add_argument("--last", type=int, metavar="N", help="only the N most recent refs or usage rows")
            p.add_argument("--role", choices=(*VALID_ROLES, "unknown"), help="filter to this role")
            p.add_argument("--by", metavar="GROUP", help="model with --usage, model,effort for role history")
        if n == "escalate":
            p.add_argument("--role", required=True, choices=list(VALID_ROLES))
            p.add_argument("--ref", required=True, help="short item label (no paths)")
            p.add_argument("--current", required=True, metavar="P:M@E", help="the rung that fell short")
            p.add_argument("--cause", required=True, choices=list(VALID_CAUSES), help="use --findings with findings; status means STATUS: ESCALATE")
            p.add_argument("--available", required=True)
            p.add_argument("--findings", type=int, metavar="N", help="important review findings (orchestrator: unflagged ones)")
            p.add_argument("--complexity", choices=list(TIER))
            p.add_argument("--risk", choices=["low", "medium", "high"])
            p.add_argument("--coordination", type=int, choices=[0, 1, 2])
            p.add_argument("--implementer", metavar="P:M", help="reviewer: the implementing model (never escalated to)")
            p.add_argument("--dry-run", action="store_true", help="print the decision without logging it")
            p.add_argument("--approved", action="store_true", help="the user approved an ask: log the switch to --to")
            p.add_argument("--to", metavar="P:M@E", help="with --approved: the approved rung")
            p.add_argument("--ledger")
        if n == "scope":
            p.add_argument("--base", required=True, help="git ref to diff against (the merge-base with HEAD is used)")
            p.add_argument("--max-files", type=int)
            p.add_argument("--max-lines", type=int)
            p.add_argument("--expect", action="extend", nargs="+", metavar="GLOB", help="paths the task should touch")
            p.add_argument("--repo", metavar="DIR", help="repository directory (default: the current directory)")
            p.add_argument("--role", choices=VALID_ROLES, help="current role when routing --task")
            p.add_argument("--task", choices=("implementation", "confirmation"), help="route work before editing")
            p.add_argument("--risk", choices=("low", "medium", "high"))
            p.add_argument("--outcome", help="one-line intended outcome")
            p.add_argument("--stop", help="one-line measurement or stop criterion")
            p.add_argument("--ref", help="stable item reference for the author receipt")
            p.add_argument("--author", metavar="P:M@E", help="effective author of the committed range")
            p.add_argument("--author-role", choices=("implementer", "orchestrator"))
            p.add_argument("--ledger", help=argparse.SUPPRESS)
        if n == "land-check":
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
                           help=f"GitHub direct merge method (default: {DEFAULT_GITHUB_MERGE_METHOD})")
            p.add_argument("--ledger", help=argparse.SUPPRESS)
            p.add_argument("--clear-followup", metavar="REF", help=argparse.SUPPRESS)
            p.add_argument("--entry", metavar="ID", help=argparse.SUPPRESS)
        if n == "failure":
            p.add_argument("message", help="the child's error text")
            p.add_argument("--ref", required=True, help="short item label (no paths)")
            p.add_argument("--known", action="append", metavar="REGEX=>ACTION", help="repo `Known failures:` pattern, checked first")
            p.add_argument("--repo", metavar="DIR", help="repository directory to load Known failures from (default: cwd)")
            p.add_argument("--ledger")
            p.add_argument("--provider", help="effective provider instance")
            p.add_argument("--model", help="effective model ID")
            p.add_argument("--role", choices=VALID_ROLES, help=f"refusal role (default: {DEFAULT_REFUSAL_ROLE})")
            p.add_argument("--run-id", help="refused run ID for idempotent logging")
            p.add_argument("--long-running", action="store_true", help="refused child was a long-running thread (e.g. deploy)")
            p.add_argument("--select", metavar="ARGS", help="refusal: the original select arguments, to rerun with exclusions")
        if n == "plan-check":
            p.add_argument("--multi-item", action="store_true", help="require a board-visible plan with stable item IDs")
            p.add_argument("--plans-dir", metavar="DIR", help="board root (default: plans/ next to assets.yaml)")
            p.add_argument("--assets", help=argparse.SUPPRESS)
            p.add_argument("plan", help="user-local plan file (<slug>.md)")
            p.add_argument("--max-lines", type=int, default=PLAN_MAX_LINES, help=f"Current state section bound (default {PLAN_MAX_LINES})")
            p.add_argument("--max-kb", type=int, default=PLAN_MAX_KB, help=f"whole-file bound in KB (default {PLAN_MAX_KB})")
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
            _dispatch_arguments(p, standalone=False)
            p.add_argument("--abandon-dispatch", action="store_true", help=argparse.SUPPRESS)
            p.add_argument("--multi-item", action="store_true", help=argparse.SUPPRESS)
            p.add_argument("--check-plan", action="store_true", help=argparse.SUPPRESS)
            p.add_argument("--complete-event", metavar="RUN", help=argparse.SUPPRESS)
            p.add_argument("--from", dest="relayed_from", metavar="THREAD", help="classify an update from this child")
            p.add_argument("--source", metavar="THREAD", help=argparse.SUPPRESS)
            p.add_argument("--failure-class", choices=(*VALID_FAILURE_CLASSES, "none"), help=argparse.SUPPRESS)
            p.add_argument("--skip", metavar="ID", action="append", default=[], help=argparse.SUPPRESS)
        if n == "plan":
            p.add_argument("operation", choices=("close", "reopen"))
            p.add_argument("plan", help="plan file or slug")
            p.add_argument("--note", help="reason for closing the plan")
            p.add_argument("--outcome", choices=("done", "dropped"), help=f"closure state for open rows (default: {DEFAULT_PLAN_CLOSE_OUTCOME})")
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
            p.add_argument("--from", dest="harness", choices=_LISTING_ADAPTERS,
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
            p.add_argument("--json", action="store_true", help="one JSON document for a dashboard, every row")
            p.add_argument("--publish", metavar="FILE", help="atomically write the JSON board to a local file")
            p.add_argument("--repo", metavar="DIR", help="repository policy to use for the board")
            p.add_argument("--reconcile", action="store_true", help="check refs against the forge")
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
        if n == "review-round":
            p.add_argument("--repo", metavar="NAME", help="canonical repo name")
            p.add_argument("--repo-dir", metavar="DIR", help="target checkout for review policy")
            p.add_argument("--ref", required=True, help="stable item or PR label across rounds")
            p.add_argument("--run-id", help="reviewer run ID or unique self-review pass ID")
            p.add_argument("--result", choices=REVIEW_RESULTS, metavar="RESULT", help=f"default: {DEFAULT_REVIEW_RESULT}")
            p.add_argument("--finding-class", action="append", default=[], metavar="CLASS[=COUNT]",
                           help=", ".join(REVIEW_FINDING_CLASSES) + " (repeatable)")
            p.add_argument("--from-report", metavar="FILE", help="read VERDICT: RESULT and FINDINGS: CLASS=COUNT ...")
            p.add_argument("--self", dest="self_review", action="store_true", help="record an implementer's self-review pass")
            p.add_argument("--text-only", action="store_true", help="use a diff check for a text-only change")
            p.add_argument("--base", metavar="SHA", help="full reviewed merge-base")
            p.add_argument("--head", metavar="SHA", help="exact reviewed commit")
            p.add_argument("--delta-from", metavar="SHA", help="previous head with a round already recorded on this base")
            p.add_argument("--rebase-from", metavar="SHA|BASE..HEAD", help="previous reviewed range for a range-diff review")
            p.add_argument("--resolves", action="append", default=[], metavar="RUN_ID", help="earlier findings resolved by this clean review (repeatable)")
            p.add_argument("--evidence", action="append", default=[], metavar="RESULT", help="command result label or URL (repeatable)")
            p.add_argument("--dirty", action="store_true", help="mark evidence from an uncommitted tree")
            p.add_argument("--reviewer", metavar="P:M@E", help="reviewer's effective instance, model, and effort")
            p.add_argument("--implementer", metavar="MODEL", help="effective implementing model")
            p.add_argument("--report", metavar="URL", help="link to the independent review report")
            p.add_argument("--ledger", help=argparse.SUPPRESS)
        if n == "prod-check":
            p.add_argument("--repo", metavar="DIR", help="checkout with the production policy")
            p.add_argument("--target", required=True, metavar="PATH_OR_HOST", help="production path or host")
            p.add_argument("--landed", action="store_true", help="the PR carrying the change has landed")
            p.add_argument("--active-incident", metavar="ID", help="active scoped incident named in the plan")
            p.add_argument("--plan-exception", action="store_true", help="the plan records an explicit landing exception")
            p.add_argument("--observation-until", metavar="ISO", help="observation window's end from the plan")
            p.add_argument("--window-approved", action="store_true", help="owner authorized shortening the window")
            p.add_argument("--change-approved", action="store_true", help="owner authorized the production change")
        if n == "report":
            p.add_argument("--repo", metavar="DIR", help="checkout containing the reporting policy")
            p.add_argument("--event", required=True, metavar="ID", help="stable event identifier for deduplication")
            p.add_argument("--kind", required=True, choices=REPORT_KINDS)
            p.add_argument("--conversation-language", metavar="TAG", help="language of the owner's messages")
            p.add_argument("--ledger")
            p.add_argument("--plan", metavar="FILE", help="plan file/slug for an update")
            p.add_argument("--item", help="item ID or title for a state change")
            p.add_argument("--state", help="new state to record for the item")
        if n == "ledger-check":
            p.add_argument("--repo", metavar="NAME", help="limit the audit to one canonical repo")
            p.add_argument("--repo-dir", metavar="DIR", help="repository policy for daily thresholds")
            p.add_argument("--migrate", action="store_true", help="rewrite mapped repo aliases in the entire ledger")
        if n == "retro-check":
            p.add_argument("--repo", required=True, help="repository name, as logged with --repo")
            p.add_argument("--repo-dir", metavar="DIR", help="checkout containing the retro policy")
            modes = p.add_mutually_exclusive_group()
            modes.add_argument("--dispatch", metavar="ITEM", help="check the shared daily cap before dispatch")
            modes.add_argument("--file", metavar="GROUP", help="reserve a group or associate its filed issue")
            p.add_argument("--claim", metavar="ID", help="active session's retro claim")
            filing = p.add_mutually_exclusive_group()
            filing.add_argument("--rows", metavar="N,...", help="ledger line numbers to reserve for a filing group")
            filing.add_argument("--issue", metavar="REF", help="issue actually filed for this reserved group")
            filing.add_argument("--release", action="store_true", help="release a reservation without a filed issue")
            p.add_argument("--closed-issue", metavar="REF", action="append", default=[], help="verified closed issue (repeatable)")
        if n in ("ledger-check", "retro-check"):
            p.add_argument("--plans-dir", metavar="DIR", help="thread snapshots (default: plans/ next to assets.yaml)")
            p.add_argument("--ledger")
        if n == "policy":
            p.add_argument("--repo", metavar="DIR", help="repository directory (default: the current directory)")
            mode = p.add_mutually_exclusive_group()
            mode.add_argument("--check", action="store_true", help="verify relative links and linked SKILL.md files exist")
            mode.add_argument("--context-tokens", type=int, metavar="N", help="compare observed input tokens with the effective refresh threshold")
            context = p.add_mutually_exclusive_group()
            context.add_argument("--context-window", type=int, metavar="N", help="observed context-window size")
            context.add_argument("--context-model", metavar="MODEL", help="resolve the window from the catalog")
        if n in ("exhaust", "status"):
            p.add_argument("provider")
        if n == "exhaust":
            p.add_argument("message")
            p.add_argument("--group")
            p.add_argument("--model")
            p.add_argument("--self", dest="is_self", action="store_true", help="orchestrator's own conversation hit quota (uses --coordination)")
            p.add_argument("--schedule", metavar="ID", help="with --self: the recurring supervision schedule to pause on a hold")
            p.add_argument("--coordination", type=int, choices=[0, 1, 2])
            p.add_argument("--complexity", choices=list(TIER))
            p.add_argument("--risk", choices=["low", "medium", "high"])
            p.add_argument("--available")
            p.add_argument("--role", choices=list(VALID_ROLES))
            p.add_argument("--implementer")
            p.add_argument("--ui", action="store_true")
            p.add_argument("--below-tier", choices=list(VALID_BELOW_TIER))
            p.add_argument("--ref")
        if n == "status":
            p.add_argument("state", choices=["ok", "low"])
        for act in p._actions:
            if act.option_strings and (act.metavar in ("DIR", "FILE", "PATH", "PATH_OR_HOST", "GLOB", ("HARNESS", "FILE"))
                                       or act.dest in ("assets", "catalog", "ledger", "lockfile")):
                act.type = _path_option_type(n, act.option_strings[0])
            if act.choices is not None and act.metavar is not None and act.help != argparse.SUPPRESS:
                choices = "choices: " + "|".join(map(str, act.choices))
                act.help = f"{act.help} ({choices})" if act.help else choices
            if act.option_strings and act.required:
                act.help = "(required) " + (act.help or "")
    return ap


def _t3_discovered_providers(discovery):
    for entry in discovery.get("providers") or []:
        provider = _map(entry)
        pid = provider.get("providerInstanceId") or provider.get("id")
        if isinstance(pid, str) and pid.strip():
            yield pid.strip(), provider


def _t3_child_capability(provider):
    supported = provider.get("canRunChildTask")
    if supported is False or provider.get("disabled") or provider.get("enabled") is False:
        return "unsupported"
    return "supported" if supported is True else "unknown"


def _t3_available_pairs(discovery):
    for pid, provider in _t3_discovered_providers(discovery):
        if _t3_child_capability(provider) == "supported":
            for entry in provider.get("models") or []:
                model = entry.get("id") if isinstance(entry, dict) else entry
                if isinstance(model, str) and model.strip():
                    yield f"{pid}:{model.strip()}"


def _expand_available(a):
    """`--available @path`: read pairs from a file (T3 `orchestrator_capabilities` JSON, or comma/newline-separated pairs
    with `#` comments) into `a.available` for every command. Returns the unreadable path, else None."""
    raw = getattr(a, "available", None)
    if not isinstance(raw, str) or not raw.startswith("@"):
        return None
    path = raw[1:].lstrip()
    if not path:
        return "@"
    try:
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
    except (OSError, UnicodeDecodeError):
        return path or raw
    looks_json = text.lstrip()[:1] in ("{", "[")
    try:
        data = json.loads(text)
    except ValueError:
        data = None
    if looks_json and data is None:
        return f"{path} (not valid JSON)"
    if isinstance(data, dict) and isinstance(data.get("providers"), list):
        pairs = list(_t3_available_pairs(data))
        if not pairs:
            return f"{path} (capabilities JSON lists no provider that can run a child task)"
        a.available = ",".join(pairs)
        a.capabilities_discovery = True
        return None
    a.available = ",".join(x.strip() for ln in text.splitlines() for x in ln.partition("#")[0].split(",") if x.strip())
    return None


def main():
    global _CURRENT_HARNESS
    try:
        a = build_parser().parse_args()
    except _EmptyPathOption as exc:
        command, flag = exc.args
        print(f"error: {flag} requires a non-empty path")
        help_command = shlex.join(["python3", os.path.join(HERE, "orch.py"), command, "--help"])
        print(f"error: 1 problem(s); action: supply a non-empty path to {flag}; see {help_command}")
        return 1
    bad = _expand_available(a)
    if bad:
        print(f"error: --available file {_show_entry(bad)}" + ("" if bad.endswith(")") else " is not readable"))
        print(f"error: 1 problem(s); action: fix --available (comma-separated <provider>:<model-id> pairs, or @<readable file>) and rerun {a.cmd}")
        return 1
    _CURRENT_HARNESS = _harness_config().detect_harness(a.current_harness, os.environ,
                                                        getattr(a, "capabilities_discovery", False))
    available = _opt_str(a, "available")
    a.discovery_supplied = available is not None
    if available is not None:
        ap = _opt_str(a, "assets") or def_assets()
        try:
            offers = _harness_offers(_assets_at(ap), [part.strip() for part in available.split(",") if part.strip()])
        except _AssetsReadError:
            _action("restore read access to assets.yaml and rerun")
            return 1
        except _harness_config().ProviderConfigurationError as exc:
            if a.cmd != "check":
                _action(exc.action)
                return 1
            offers = []
        a.available = ",".join(offers)
        if not offers and a.cmd in ("select", "escalate"):
            _action("discover a model in a pool exposed by this harness and rerun")
            return 2
    handler = {
        "check": check,
        "probe": probe,
        "classify": classify_cmd,
        "select": select,
        "dispatch-check": dispatch_check_cmd,
        "launch": launch_cmd,
        "schedule-codex": schedule_codex_cmd,
        "defer": defer_cmd,
        "followups": followups_cmd,
        "log": log_cmd,
        "usage": usage_cmd,
        "export-sessions": t3_sessions_cmd,
        "history": history_cmd,
        "escalate": escalate_cmd,
        "exhaust": exhaust,
        "status": status_cmd,
        "failure": failure_cmd,
        "scope": scope_cmd,
        "land-check": land_check_cmd,
        "policy": policy_cmd,
        "item": item_cmd,
        "decide": decide_cmd,
        "plan": plan_cmd,
        "plan-check": plan_check_cmd,
        "ledger-check": ledger_check_cmd,
        "retro-check": retro_check_cmd,
        "snapshot": snapshot_cmd,
        "tick": tick_cmd,
        "rebalance": rebalance_cmd,
        "surface": surface_cmd,
        "review-round": review_round_cmd,
        "prod-check": prod_check_cmd,
        "report": report_cmd,
        "board": board_cmd,
    }[a.cmd]
    try:
        return handler(a)
    except _AssetsReadError as exc:
        print(f"error: 1 problem(s); action: restore read access to {_shown(_safe_path(str(exc)), 100)}")
        return 1
    except _AssetsChoiceError as exc:
        _print_assets_choice_errors(*exc.args)
        return 1
    except _AssetsProviderLayoutError:
        _action("write providers as a block list with each entry starting with an unquoted id in assets.yaml, then rerun")
        return 1
    except _harness_config().ProviderConfigurationError as exc:
        _action(exc.action)
        return 1
