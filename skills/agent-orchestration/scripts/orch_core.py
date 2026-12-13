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
                    --event friction --ref ITEM --note TEXT [--repo NAME] [--category SLUG] [--severity P0-P3] [--component project|skill:NAME] | --event retro --repo NAME [--repo-dir DIR] [--phase start [--if-due [--closed-issue REF]] | --claim ID [--defer-rows N,...]]
  orch.py handback --ref ITEM --report FILE [--expect-pr] [--design-block] [--run-id ID --effective P:M@E]
  orch.py usage     --from SOURCE (--run-id ID --role R [--input FILE] | --sessions DIR [--since ISO] | --input FILE)
  orch.py export-sessions --from t3 --out FILE [--state-db FILE]
  orch.py history   [--usage | --context | --gates [--since ISO]] [--ref ITEM] [--last N] [--role implementer|reviewer|orchestrator [--by model,effort]] [--ledger F] [--assets F] [--catalog F]
  orch.py escalate  --role R --ref ITEM --current P:M@E --cause rework|findings|status --available ... (see escalate --help)
  orch.py exhaust   <provider> "<quota error message>" [--group G | --model M]
                    [--self --coordination 0|1|2 --available ... [--schedule ID] | --role orchestrator --coordination 0|1|2 --available ...
                     | --complexity C --risk R --available ... [--role implementer|reviewer] [--implementer M]]
                    [--catalog F] [--assets F] [--now ISO]
  orch.py status    <provider> ok|low [--assets F] [--now ISO]
  orch.py failure   "<error text>" --ref ITEM --role R --repo DIR [--provider P --model M --run-id ID] [--known REGEX=>ACTION ...] [--ledger F] [--dry-run]
  orch.py scope     --base REF [--max-files N] [--max-lines N] [--expect GLOB ...] [--repo DIR]
  orch.py land-check --ref R --risk low|medium|high [--base SHA [--head SHA]] [--available ...]
  orch.py policy    [--repo DIR] [--check | --context-tokens N] [--catalog F] [--assets F]
  orch.py item      <plan> <id-or-title> [--state STATE] | item sync <plan> [--apply] | item handoff <plan>
  orch.py decide    <plan> <id> "<decision>" [--source THREAD]
  orch.py pause|resume --plan PLAN [--item ID | --ref REF] (--reason TEXT for pause)
  orch.py plan      close <plan> --note TEXT | plan reopen <plan> | orch.py plan-check <plan.md> [--max-lines N] [--max-kb N]
  orch.py ledger-check [--repo NAME] [--repo-dir DIR] [--migrate] [--plans-dir DIR] [--ledger F] [--assets F] [--now ISO]
  orch.py backlog --repo NAME [--plan PLAN] | orch.py retro-check --repo NAME [--dispatch ITEM | --file GROUP --claim ID [--rows N,... --severity P0..P3 | --issue REF | --release]]
  orch.py snapshot  --from t3|codex <input>... [--out F]
  orch.py tick      <plan.threads.json> [--repo DIR] [--assets F] [--now ISO] | [--plans-dir DIR] (--snapshot F | --from t3|codex <input>...) [--mine THREAD]
  orch.py rebalance <plan.threads.json> --available provider:model[,...] [--repo DIR]
  orch.py review-round --ref ITEM [--run-id ID --result RESULT --base SHA --head SHA --evidence RESULT | --self --run-id ID | --text-only]
  orch.py prod-check --target PATH_OR_HOST [--landed | --active-incident ID | --plan-exception] [--revision SHA] [--remote NAME] [--observation-until ISO]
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
import argparse as argparse
import sys as sys
import hashlib as hashlib
import json as json
import os, re, subprocess, tempfile
import shlex
from datetime import datetime, timedelta, timezone, date
from functools import lru_cache, partial
from importlib.util import module_from_spec, spec_from_file_location

_CLI_DESCRIPTION = __doc__
HERE = os.path.dirname(os.path.abspath(__file__))


@lru_cache(maxsize=None)
def _sibling_module(name):
    spec = spec_from_file_location(name, os.path.join(HERE, name + ".py"))
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _ledger_writes():
    return _sibling_module("orch_ledger_writes")


class _CoreGlobals:
    def __getattr__(self, name):
        try:
            return globals()[name]
        except KeyError:
            raise AttributeError(name) from None


_core_globals = _CoreGlobals()

_compat = _sibling_module("orch_core_compat").compat_bindings(_core_globals, _sibling_module)
globals().update(_compat)

# Assign names used in this module explicitly so Ruff can resolve them statically.
DEFAULT_EXHAUSTED_THRESHOLD = _compat["DEFAULT_EXHAUSTED_THRESHOLD"]
EFFORT_ORDER = _compat["EFFORT_ORDER"]
PauseStateError = _compat["PauseStateError"]
_AssetsChoiceError = _compat["_AssetsChoiceError"]
_AssetsProviderLayoutError = _compat["_AssetsProviderLayoutError"]
_AssetsReadError = _compat["_AssetsReadError"]
_EmptyPathOption = _compat["_EmptyPathOption"]
_assets = _compat["_assets"]
_catalog_model_resolver = _compat["_catalog_model_resolver"]
_dispatch_launch_module = _compat["_dispatch_launch_module"]
_expand_available = _compat["_expand_available"]
_harness_config = _compat["_harness_config"]
_harness_offers = _compat["_harness_offers"]
_ledger = _compat["_ledger"]
_print_assets_choice_errors = _compat["_print_assets_choice_errors"]
_read_assets = _compat["_read_assets"]
_show_entry = _compat["_show_entry"]
_shown = _compat["_shown"]
board_cmd = _compat["board_cmd"]
build_parser = _compat["build_parser"]
check = _compat["check"]
classify_cmd = _compat["classify_cmd"]
decide_cmd = _compat["decide_cmd"]
def_assets = _compat["def_assets"]
defer_cmd = _compat["defer_cmd"]
dispatch_check_cmd = _compat["dispatch_check_cmd"]
escalate_cmd = _compat["escalate_cmd"]
exhaust = _compat["exhaust"]
failure_cmd = _compat["failure_cmd"]
followups_cmd = _compat["followups_cmd"]
history_cmd = _compat["history_cmd"]
pause_cmd = _compat["pause_cmd"]
work_hold = _compat["work_hold"]
item_cmd = _compat["item_cmd"]
land_check_cmd = _compat["land_check_cmd"]
launch_cmd = _compat["launch_cmd"]
ledger_check_cmd = _compat["ledger_check_cmd"]
log_cmd = _compat["log_cmd"]
norm = _compat["norm"]
plan_check_cmd = _compat["plan_check_cmd"]
plan_cmd = _compat["plan_cmd"]
policy_cmd = _compat["policy_cmd"]
probe = _compat["probe"]
prod_check_cmd = _compat["prod_check_cmd"]
rebalance_cmd = _compat["rebalance_cmd"]
report_cmd = _compat["report_cmd"]
retro_check_cmd = _compat["retro_check_cmd"]
review_round_cmd = _compat["review_round_cmd"]
schedule_codex_cmd = _compat["schedule_codex_cmd"]
scope_cmd = _compat["scope_cmd"]
select = _compat["select"]
snapshot_cmd = _compat["snapshot_cmd"]
status_cmd = _compat["status_cmd"]
surface_cmd = _compat["surface_cmd"]
t3_sessions_cmd = _compat["t3_sessions_cmd"]
tick_cmd = _compat["tick_cmd"]
usage_cmd = _compat["usage_cmd"]
del _compat

HANDBACK_OUTCOMES = ("incomplete", "blocked-design")
VALID_OUTCOMES = ("ok", "failed", "quota", "stall", "rework", *HANDBACK_OUTCOMES)
VALID_SURFACES = ("subagent", "conversation")
VALID_PHASES = ("plan", "review", "supervise")  # orchestrator per-phase effort (references/orchestrator.md)
VALID_FAILURE_CLASSES = ("quota", "rate-limit", "infra", "refusal", "context-cap", "tool", "unknown")
RESUME_MARGIN = timedelta(minutes=2)
RETRO_CATEGORIES = ("navigation", "automated-checks", "coding-standards", "agents-md", "tool-economy", "no-ops", "information-access", "refusal", "unknown")
CONTEXT_REFRESH_PERCENT = 75
SEVERITIES = ("P0", "P1", "P2", "P3")
SEVERITY_SCALE = {
    "P0": "Damage now or imminent: data loss, secret leak, production broken, a gate that routinely lands unreviewed code",
    "P1": "A serious fault in everyday work or a clearly broken gate, no damage yet",
    "P2": "A real fault that can let something wrong through, or costs significant time, in specific conditions",
    "P3": "A rare or low-impact case: a confusing message, a missing test",
    "P4": "Cosmetic or cleanup",
}

COMMIT_SHA = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
RUN_ID = re.compile(r"[A-Za-z0-9._:/-]+")
APPROVAL_RESET = re.compile(r"reset(?::[A-Za-z0-9][A-Za-z0-9_-]*)?")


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
    "unreadable groups; run check --assets <path> to repair",
    "unreadable policy; run check --assets <path> to repair",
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
    pacing_prefix = _sibling_module("orch_quota_pacing").ADVISORY_PREFIX
    notes = list(notes)
    advisories = [note for note in notes if note.startswith(pacing_prefix)]
    notes = [note for note in notes if not note.startswith(pacing_prefix)]
    if _FULL:
        return advisories + ["  note: " + n for n in notes]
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
    return advisories + _capped(lines)


def _print_notes(notes):
    for line in _note_lines(notes):
        print(line)


_CURRENT_HARNESS = None


def _harness_thread_id(max_chars):
    marker = {"t3": "T3CODE_THREAD_ID", "codex": "CODEX_THREAD_ID"}.get(_CURRENT_HARNESS)
    value = os.environ.get(marker, "").strip() if marker else None
    return value if _core_globals._thread_id(value, max_chars) else None


@lru_cache(maxsize=1)
def _usage_module():
    spec = spec_from_file_location("orch_usage", os.path.join(HERE, "orch_usage.py"))
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _asset_view(raw):
    return _assets.effective_asset_view(raw, _CURRENT_HARNESS)


def _assets_at(path, *, validate=False):
    return _asset_view(_read_assets(path, validate=validate))


def _valid_severity_scale(value):
    return (isinstance(value, dict) and set(value) == set(SEVERITY_SCALE)
            and all(isinstance(v, str) and v.strip() and "\n" not in v and "\r" not in v for v in value.values()))


def _severity_text(path, *, harness=...):
    active = _CURRENT_HARNESS if harness is ... else harness
    raw = _read_assets(path)
    view = _assets.effective_asset_view(raw, active)
    overlay = _assets._map(_assets._map(raw.get("harnesses")).get(active))
    scoped = _assets._preference(overlay, "severity_scale")
    value = scoped if scoped is not None and not _valid_severity_scale(scoped) else _assets._preference(view, "severity_scale")
    scale = value if _valid_severity_scale(value) else SEVERITY_SCALE
    return "\n".join(f"{level}: {scale[level]}" for level in SEVERITY_SCALE)


def severity_cmd(a):
    print(_severity_text(_opt_str(a, "assets") or def_assets()))
    return 0

def _atomic_text(path, text, *, mode=None, expected=None):
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(os.path.abspath(path)), prefix=".orch-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(text)
        if mode is not None:
            os.chmod(tmp, mode)
        if expected is not None:
            # External editors do not take our lock. Compare after staging, as late as possible.
            with open(path, "rb") as current:
                if current.read() != expected:
                    return False
        os.replace(tmp, path)
        return True
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


# ---------- model data ----------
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


def _action(text):
    """Print the final `action:` line: the one next step for the outcome `select` just decided (SKILL.md Step 3)."""
    print("action: " + text)


def _orch_command(a, command, *args, preserve=(), executable=("orch.py",)):
    values = [str(value) for value in args]
    if (command == "followups" and "ledger" not in preserve
            and any(value == "--done" or value.startswith("--done=") for value in values)):
        preserve = (*preserve, "ledger")
    for name in preserve:
        value = _opt_str(a, name)
        if name == "repo":
            value = _opt_str(a, "_repo_spelling", value)
        if value is not None:
            values.extend(("--" + name.replace("_", "-"), value))
    harness = ["--harness", current] if (current := _opt_str(a, "current_harness")) else []
    return shlex.join([*executable, *harness, command, *values])


def _uses_landing_forge(a):
    return any(_opt_str(a, option) for option in (
        "adapter", "forge_state", "target", "operation", "receipt", "write_receipt", "merge_method",
    ))


def _land_check_command(a, *args, omit=()):
    options = (
        "ref", "risk", "repo", "repo_name", "base", "head", "available", "ledger", "assets", "catalog",
        "now", "adapter", "forge_state", "target", "write_receipt", "merge_method", "attestation",
        "operation", "receipt",
    )
    return _orch_command(a, "land-check", *args, preserve=tuple(name for name in options if name not in omit))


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


def _quota_status(used_percent, threshold, exhausted_threshold=DEFAULT_EXHAUSTED_THRESHOLD):
    if used_percent >= exhausted_threshold:
        return "exhausted"
    if used_percent >= threshold:
        return "low"
    return "ok"


_forge = _sibling_module("orch_forge")
_forge._ledger = _ledger
_land_ref_key = partial(_forge._land_ref_key, _core_globals)
_LANDING_PATH_PART = _forge._LANDING_PATH_PART
_LANDING_PATH = _forge._LANDING_PATH
_LANDING_REPO = _forge._LANDING_REPO
_LANDING_ID = _forge._LANDING_ID
_LANDING_ITEM = _forge._LANDING_ITEM
_LEGACY_QUALIFIED_REF = _forge._LEGACY_QUALIFIED_REF
_LEGACY_PR_URL = _forge._LEGACY_PR_URL
_forge_repo_identity = _forge._forge_repo_identity
_policy_forge_repo = _forge._policy_forge_repo
_legacy_pr_url_key = _forge._legacy_pr_url_key
ForgeItem = _forge.ForgeItem
_landing_remote_repo = _forge._landing_remote_repo
_checkout_forge_remotes = partial(_forge._checkout_forge_remotes, _core_globals)
_checkout_has_forge_repo = partial(_forge._checkout_has_forge_repo, _core_globals)
_review_checkout_ref = partial(_forge._review_checkout_ref, _core_globals)
ForgeRange = _forge.ForgeRange
LandingDecision = _forge.LandingDecision
LandingPreflight = _forge.LandingPreflight
_is_qualified_policy_ref = _forge._is_qualified_policy_ref
_valid_policy_ref = partial(_forge._valid_policy_ref, _core_globals)
_landing_fingerprint = _forge._landing_fingerprint


_I = re.IGNORECASE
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


globals().update(_sibling_module("orch_policy_schema").policy_bindings(_core_globals))


PLAN_LINE_MAX = 350  # tests/test_output_contract.py LINE_CHARS


def _safe_path(p):
    """A path for output: `~`-relative under the home folder, else its last segment; never an absolute local path."""
    full, home = os.path.abspath(os.path.expanduser(p)), os.path.expanduser("~").rstrip(os.sep)
    if full == home or full.startswith(home + os.sep):
        return "~" + full[len(home):]
    return os.path.basename(full.rstrip(os.sep)) or "?"


def _invalid_pause_state(exc):
    print(f"error: cannot check owner pause scope in {exc.path!r}")
    _action("${EDITOR:-vi} " + shlex.quote(exc.path))
    return 1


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
    if a.cmd in ("select", "defer"):
        _begin(a)
        try:
            if hold := work_hold(a, a.assets or def_assets(), ref=a.ref):
                _action(hold)
                return 0
        except PauseStateError as exc:
            return _invalid_pause_state(exc)
    if a.cmd != "pause" and (bad := _expand_available(a)):
        print(f"error: --available file {_show_entry(bad)}" + ("" if bad.endswith(")") else " is not readable"))
        print(f"error: 1 problem(s); action: fix --available (comma-separated <provider>:<model-id> pairs, or @<readable file>) and rerun {a.cmd}")
        return 1
    _CURRENT_HARNESS = _harness_config().detect_harness(a.current_harness, os.environ,
                                                        getattr(a, "capabilities_discovery", False))
    a.discovery_supplied = (available := _opt_str(a, "available")) is not None
    if available is not None and a.cmd != "pause":
        ap = _opt_str(a, "assets") or def_assets()
        try:
            with _dispatch_launch_module._launch_assets_guard(_core_globals, a):
                offers = _harness_offers(_assets_at(ap, validate=a.cmd in ("select", "escalate", "launch") or (a.cmd == "defer" and not a.user_hold)), [part.strip() for part in available.split(",") if part.strip()])
        except _AssetsChoiceError as exc:
            _print_assets_choice_errors(*exc.args)
            return 1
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
        "severity": severity_cmd,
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
        "handback": partial(_sibling_module("orch_handback").handback_cmd, _core_globals) if a.cmd == "handback" else None,
        "item": item_cmd,
        "decide": decide_cmd,
        "plan": plan_cmd,
        "pause": pause_cmd,
        "resume": pause_cmd,
        "plan-check": plan_check_cmd,
        "ledger-check": ledger_check_cmd,
        "retro-check": retro_check_cmd,
        "backlog": partial(_sibling_module("orch_backlog").backlog_cmd, _core_globals) if a.cmd == "backlog" else None,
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
        with _dispatch_launch_module._launch_assets_guard(_core_globals, a):
            return handler(a)
    except PauseStateError as exc:
        return _invalid_pause_state(exc)
    except _sibling_module("orch_policy").PolicyReadError as exc:
        _action("hold; run " + shlex.join(["orch.py", "policy", "--check", "--repo-dir", str(exc)]) + " and repair the policy")
        return 1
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
