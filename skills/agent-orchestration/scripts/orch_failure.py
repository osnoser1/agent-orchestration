"""Worker failure classification and recovery actions."""

import hashlib
import io
import os
import re
import shlex
from contextlib import redirect_stderr

_I = re.IGNORECASE


RETRY_CLASSES = ("context-cap", "tool", "unknown")  # the only classes that count toward the retry limit


MAX_RETRIES = 2
RESERVE_BEFORE_RETRY = "rerun orch.py select and log its new selection with orch.py log --event select before dispatch"


FAILURE_CATEGORIES = {"infra": "no-ops", "tool": "tool-economy", "refusal": "refusal"}


ACCOUNT_QUOTA = (
    r"hit your (?:weekly|usage|daily|monthly|session)\b|(?:weekly|usage|daily|monthly|session) limit"
    r"|quota (?:reached|exceeded|limit)"
)
ACCOUNT_QUOTA_RE = re.compile(ACCOUNT_QUOTA, _I)
QUOTA_RE = re.compile(
    ACCOUNT_QUOTA + r"|rate[ _-]?limit|too many requests|try again (?:at|in)|resource[_ ]exhausted",
    _I,
)


TOKEN_RATE = r"tokens?[ -]*(?:per|/)[ -]*min(?:ute)?s?|per[ -]minute[ -]tokens?"
REQUEST_RATE = r"requests?[ -]*(?:per|/)[ -]*min(?:ute)?s?|per[ -]minute[ -]requests?"
TPM_RE = re.compile(rf"(?<![.\w])(?:tpm|{TOKEN_RATE})\b", _I)
RATE_SIGNAL = (
    r"(?:\b(?:rate[ _-]?limits?|throttl\w*|too many requests)\b"
    r"|\b(?:http(?:/\d(?:\.\d)?)?|status(?:[ _-]code)?|error(?:[ _-]code)?|code)[ /:=]+429\b)"
)
# Keep the rate evidence in the same clause. Bare RPM/TPM next to generic limits
# can refer to packaging, validation, or unrelated metrics.
_RATE_GAP = r"[^.!?;]{0,64}?"
_RATE_UNIT = rf"(?<![.\w])(?:rpm|tpm|{TOKEN_RATE}|{REQUEST_RATE})\b"
_RATE_PHRASE = rf"\b(?:{TOKEN_RATE}|{REQUEST_RATE})\b"
MINUTE_THROTTLE_RE = re.compile(
    rf"{RATE_SIGNAL}{_RATE_GAP}{_RATE_UNIT}|{_RATE_UNIT}{_RATE_GAP}{RATE_SIGNAL}"
    rf"|\b(?:limit(?:s|ed)?|exceeded)\b{_RATE_GAP}{_RATE_PHRASE}"
    rf"|{_RATE_PHRASE}{_RATE_GAP}\b(?:limit(?:s|ed)?|exceeded)\b",
    _I,
)
AUTH_RE = re.compile(r"\b(?:401|403|unauthori[sz]ed|forbidden|authentication failed|invalid api key)\b", _I)
RATE_DELAY_RE = re.compile(r"\b(?:try again in|retry[ -]after[:=]?)\s+(\d{1,9}(?:\.\d{1,9})?)\s*(?:s(?:ec(?:ond)?s?)?\b|$)", _I)
REQUESTED_TOKENS_RE = re.compile(r"\brequested[:=]?\s+(\d{1,18}(?:,\d{3})*)\b", _I)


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
            raise ValueError(f"--known regex {rx.strip()!r}: {exc}") from exc
    return out


_REFUSAL_FIELD = re.compile(
    r'''(?<!\w)["']?(?:finish_?reason|stop_?reason|block_?reason|(?:error_?)?code|(?:error_?)?type)["']?\s*[:=]\s*'''
    r'''(?P<quote>["'])?(?P<value>[\w-]+)(?(quote)(?P=quote))(?=$|[\s,;)}\]])''',
    re.I,
)


def classify_failure(core, message, now, known=(), refusals=(), *, refusal_text=(), time_zone=None):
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
        reset = core.parse_reset(text, now, time_zone=time_zone)
        if reset is None and time_zone and message != text:
            reset = core.parse_reset(message, now, time_zone=time_zone)
    else:
        reset = None
    other_classes = (("context-cap", CONTEXT_RE), ("infra", INFRA_RE), ("tool", TOOL_RE))
    if (not ACCOUNT_QUOTA_RE.search(text) and not AUTH_RE.search(text)
            and not any(pattern.search(text) for _, pattern in other_classes)
            and MINUTE_THROTTLE_RE.search(text)):
        return "rate-limit", None, None
    if quota or reset:
        return "quota", None, reset
    for cls, rx in other_classes:
        if rx.search(text):
            return cls, None, None
    return "unknown", None, None


def prior_failures(core, ledger_path, ref, *, repo=None, role=None, aliases=None):
    """Retry-counting failure classes logged for `ref`, oldest first (references/supervision.md).

    A completion with `outcome: ok` and no `failure_class` ends the item's cycle and restarts the count.
    """
    seen = []
    for _, e in core._ledger.backend(ledger_path).iter_entries():
        if core._ledger_ref_key(e.get("ref")) != ref or e.get("event") == "friction":
            continue
        if repo is not None and core._alias_repo(e.get("repo"), aliases) != repo:
            continue
        if role is not None and core._entry_role(e) != role:
            continue
        if e.get("failure_class") in RETRY_CLASSES:
            seen.append(e["failure_class"])
        elif e.get("outcome") == "ok" and not e.get("failure_class"):
            seen = []
    return seen


def _refusal_selectors(core, catalog, assets, provider, model, now):
    """Return `(backend, harness family, model family)` for a refused provider instance; any may be None."""
    pool, _, _ = core.provider_state(assets, provider, now)
    backend = core._map(core._infer_probe(pool)).get("kind")
    entry = core.resolve_implementer(catalog, model) if model else None
    families = {"antigravity": "google", "claude": "anthropic", "claudeAgent": "anthropic", "codex": "openai"}
    family = families.get(backend) or next((f for prefix, f in families.items() if (provider or "").startswith(prefix)), None)
    return backend, family, core._map(entry).get("family")


def _refusal_patterns(core, catalog, assets, provider, model, now, *, free_text=False):
    local = core._preference(assets, "refusal.text_patterns") if free_text else core._preference(assets, "refusal.patterns")
    sources = (core._map(catalog.get("refusal_text_patterns" if free_text else "refusal_patterns")), core._map(local))
    backend, family, model_family = _refusal_selectors(core, catalog, assets, provider, model, now)
    selectors = dict.fromkeys(("*", backend, family, model_family, provider))
    for source in sources:
        for key in selectors:
            values = source.get(key)
            for pattern in values if isinstance(values, list) else ():
                try:
                    yield re.compile(pattern, re.I if free_text else 0)
                except (re.error, TypeError):
                    continue


def _failure_evidence(core, message, text):
    line = next((line.strip() for line in message.splitlines() if line.strip()), "")
    excerpt = core._handoff_text(core._PROMPTISH.sub("<prompt redacted>", line), limit=None)
    excerpt = core._PATHISH.sub("<path>", excerpt)
    excerpt = re.sub(r"(?<![\w.-])[\w.-]+(?:/[\w.-]+)+", "<path>", excerpt)
    return {"error_excerpt": core._shown(excerpt, core.NOTE_MAX),
            "error_hash": hashlib.sha256(text.encode("utf-8", errors="surrogateescape")).hexdigest()}


def _refusal_options(core, assets, repo_dir):
    """Refusal policy: retries per instance, reword-first, and the family limit (repo `Refusal` overrides assets)."""
    project = core._map(core._project_options(repo_dir).get("Refusal"))
    return (core._process_option(project, "retries", core._preference(assets, "refusal.retries"), 1, core._RETRY_COUNT),
            core._process_option(project, "reword_first", core._preference(assets, "refusal.reword_first"), True, core._BOOL),
            core._process_option(project, "max_families", core._preference(assets, "refusal.max_families"), 2))


REFUSAL_COMMAND_CHARS = 200  # compact limit for the printed select command; --full prints it whole


def _refusal_select(core, a, role):
    """Tokens of the original `select` call from `failure --select`, or None when absent; ValueError when select rejects them."""
    raw = core._opt_str(a, "select")
    if raw is None:
        return None
    try:
        tokens = shlex.split(raw)
    except ValueError as exc:
        raise ValueError(f"--select: {exc}") from exc
    head = next((i for i, t in enumerate(tokens) if t.startswith("-")), len(tokens))
    if "select" in tokens[:head]:  # drop a leading `[python3 ]orch.py select` prefix; keep every argument as given
        tokens = tokens[tokens.index("select") + 1:]
    with redirect_stderr(io.StringIO()):
        try:
            core.build_parser().parse_args(["select", *tokens, "--role", role])
        except SystemExit as exc:
            raise ValueError("--select must hold the original select arguments, including --available") from exc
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


def _unreadable_provider(core, assets, provider):
    pool = core._provider_config(assets, provider)
    groups = pool.get('groups')
    unreadable_policy = isinstance(groups, list) and any(
        isinstance(group, dict) and 'policy' in group and not isinstance(group['policy'], str)
        for group in groups
    )
    return bool(pool) and (('policy' in pool and not isinstance(pool['policy'], str))
                           or unreadable_policy or core._sibling_module('orch_assets').unreadable_groups(pool))


def _unreadable_provider_note(core, a, provider):
    assets_path = core._opt_str(a, "assets") or core.def_assets()
    print(f"note: provider {shlex.quote(provider)} has unreadable configuration; "
          f"run orch.py check --assets {shlex.quote(assets_path)}")


def _refusal_step(core, assets, provider, final, attempts, limit, count, max_families):
    unreadable = _unreadable_provider(core, assets, provider)
    if final or (unreadable and count >= max_families):
        return "stop"  # switching away from an unreadable provider must still respect the family limit
    if attempts >= limit or unreadable:
        return "switch"
    return "retry"


def _refusal_failure(core, a, path, repo_dir, assets, now, ref, evidence, family, write_friction, *, repo, role, capped):
    provider, run = core._opt_str(a, "provider"), core._opt_str(a, "run_id")
    if (provider is not None and not core.RUN_ID.fullmatch(provider)) or (run and not core._runs.key(run)):
        core._action("rerun failure with the target --repo, provider instance, and valid --run-id")
        return 1
    try:
        original = _refusal_select(core, a, role)
    except ValueError as exc:
        print(f"error: {exc}")
        core._action("rerun failure with --select set to the arguments of the original select call")
        return 1
    limit, reword, max_families = _refusal_options(core, assets, repo_dir)
    model = core._opt_str(a, "model")
    try:
        with core._ledger_writes().write_lock(path, ".refusals.lock", write_friction, core._file_lock):
            # Retries count per provider instance; the family limit counts only families recorded on each row.
            # A run ID with a refusal row is idempotent: its decision is replayed from the ledger, never rewritten.
            attempts_by, refused, families, unattributed, replay = {}, set(), set(), 0, None
            for _, row in core._ledger.backend(path).iter_entries(strict=True):
                if (row.get("repo"), core._ledger_ref_key(row.get("ref")), core._entry_role(row)) != (repo, ref, role):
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
                    if run and replay is None and core._runs.same(run, row.get("run_id")):
                        replay = (other, prior, set(refused), set(families), unattributed)
                elif row.get("event") == "complete" and row.get("outcome") == "ok":
                    attempts_by, refused, families, unattributed = {}, set(), set(), 0
            if replay is not None:
                recorded_provider, attempts, refused, families, unattributed = replay
                if recorded_provider is not None and provider != recorded_provider:
                    print(f"error: run {run} already recorded for {recorded_provider}")
                    core._action("rerun failure with a new --run-id")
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
            step = _refusal_step(core, assets, provider, final, attempts, limit, count, max_families)
            if replay is None and write_friction:
                row = {"event": "friction", "ts": now.isoformat(timespec="seconds"), "repo": repo, "ref": ref,
                       "category": "refusal", "severity": "P2", "role": role, "provider": provider,
                       "provider_given": provider is not None, "run_id": run,
                       "component": core._ledger.SKILL_COMPONENT, "note": f"provider refused the task; next: {step}", "failure_class": "refusal", **evidence}
                core._append_ledger(path, {**row, **({"model": model} if model else {}), **({"family": family} if family else {})})
    except (OSError, UnicodeError):
        core._action("restore ledger access and rerun failure to determine whether a retry remains")
        return 1
    if _unreadable_provider(core, assets, provider):
        _unreadable_provider_note(core, a, provider)
    _failure_log_hint("failed", "refusal", repo, ref, role)
    core._detail(f"class: refusal; earlier refusals on this instance: {attempts}/{limit}; families refused: {count}/{max_families}"
            + (f"; unattributed refusals: {unattributed}" if unattributed else ""))
    if step == "stop":
        core._action(f"stop this task and report the refusals from {count} families to the owner with each provider and excerpt; "
                "do not switch providers again")
    elif step == "retry":
        where = ("in a fresh child with a short brief, not in the blocked thread" if getattr(a, "long_running", False)
                 else "in the same thread")
        brief = ("reword the brief to state the task's real, legitimate purpose plainly, describing the same work "
                 "accurately without hiding or changing it" if reword else "repeat the same brief")
        reserve = f"; {RESERVE_BEFORE_RETRY}" if capped else ""
        core._action(f"retry on the same provider instance {where}: {brief}; use the new attempt's --run-id if it refuses" + reserve)
    else:
        excludes = "".join(" " + shlex.join(["--exclude-provider", p]) for p in sorted(refused))
        rerun = (f"run orch.py {shlex.join(['select', *original, '--role', role])}{excludes}" if original is not None
                 else f"rerun the original orch.py select for this item with the same inputs plus --role {role}{excludes}")
        if not core._FULL and len(rerun) > REFUSAL_COMMAND_CHARS:
            names = sorted(refused)
            rerun = ("rerun this failure call with the same --run-id and --full to print the select command excluding "
                     + ", ".join(names[:3]) + (f" {core._more(len(names) - 3)}" if len(names) > 3 else ""))
        fresh = " in a fresh child with a short brief" if getattr(a, "long_running", False) else ""
        receipt = " and log its new selection with orch.py log --event select" if capped else ""
        core._action(f"{rerun}{receipt}, then follow its action line to dispatch the candidate{fresh} with the same accurate brief; "
                "use the new attempt's --provider and --run-id if it refuses")
    return 0


def _refusal_run_recorded(core, path, repo, ref, role, run):
    """True when the ledger holds a refusal row for this repo, ref, role and run ID (unreadable ledger: False)."""
    if not (run and repo):
        return False
    try:
        return any(row.get("event") == "friction" and row.get("category") == "refusal"
                   and (row.get("repo"), core._ledger_ref_key(row.get("ref")), core._entry_role(row)) == (repo, ref, role)
                   and core._runs.same(row.get("run_id"), run)
                   for _, row in core._ledger.backend(path).iter_entries(strict=False))
    except (OSError, UnicodeError, ValueError):
        return False


def _prior_rate_limits(core, path, assets, repo, ref, role):
    aliases = core._repo_aliases(assets)
    count = 0
    for _, row in core._ledger.backend(path).iter_entries():
        if (row.get("event") != "complete" or core._alias_repo(row.get("repo"), aliases) != repo
                or core._ledger_ref_key(row.get("ref")) != ref or core._entry_role(row) != role):
            continue
        if row.get("outcome") == "ok":
            count = 0
        elif row.get("failure_class") == "rate-limit":
            count += 1
    return count


def _rate_limit_action(core, a, assets, ref, text, retries):
    if retries >= MAX_RETRIES:
        _stop_retrying(ref)
        return
    pool = core._provider_config(assets, core._opt_str(a, "provider"))
    cap = pool.get("tpm_limit")
    requested = REQUESTED_TOKENS_RE.search(text) if core._POSITIVE_INT(cap) and TPM_RE.search(text) else None
    oversized = requested and int(requested[1].replace(",", "")) > cap
    delay = RATE_DELAY_RE.search(text)
    wait = delay[1] if delay else "60"
    if oversized or retries:
        core._action("confirm the old child stopped, then resume in a fresh context with a progress summary "
                     f"after {wait}s; {RESERVE_BEFORE_RETRY} (references/supervision.md#failure-mode-retries)")
    elif _unreadable_provider(core, assets, core._opt_str(a, "provider")):
        core._action(f"after {wait}s, {RESERVE_BEFORE_RETRY}; if the rate limit recurs, rerun failure with the new error")
    else:
        core._action(f"retry once after {wait}s; {RESERVE_BEFORE_RETRY}; if the rate limit recurs, rerun failure with the new error")


def failure_cmd(core, a):
    core._begin(a)
    now = core.get_now(core._opt_str(a, "now"))
    message = core._opt_str(a, "message") or ""
    text = " ".join(message.split())
    if not core._opt_str(a, "ref"):
        print("error: --ref <item> is required (a short label, no paths)")
        core._action("rerun failure with --ref <item>")
        return 1
    ref = core._clean_ref(core._opt_str(a, "ref"))
    ap = core._opt_str(a, "assets") or core.def_assets()
    explicit_repo = core._opt_str(a, "repo")
    repo_dir = os.path.expanduser(explicit_repo) if explicit_repo else core._default_repo_dir()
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
        known, repo_notes = core._load_repo_known_failures(repo_dir, explicit_repo=bool(explicit_repo))
    ledger_path = core._opt_str(a, "ledger") or core.def_ledger(ap)
    assets = core._assets_at(ap, validate="shape")
    catalog = core.load_catalog_with_local(core._opt_str(a, "catalog") or core.DEF_CATALOG, ap)
    provider, model = core._opt_str(a, "provider"), core._opt_str(a, "model")
    refusals = _refusal_patterns(core, catalog, assets, provider, model, now)
    refusal_text = _refusal_patterns(core, catalog, assets, provider, model, now, free_text=True)
    cls, hit, reset = classify_failure(core, message, now, known, refusals, refusal_text=refusal_text,
                                       time_zone=core._preference(assets, "quota_reset_timezone"))
    evidence = _failure_evidence(core, message, text)
    limits = core._sibling_module("orch_instance_limits")
    capped = bool(limits.configured_caps(core, assets))
    try:
        repo = core._log_repo(None, core._repo_aliases(assets), repo_dir)
    except (OSError, UnicodeError):
        repo = None
    if not repo or repo == "unknown":
        core._action("set Repo-name in repo policy or pass --repo <item checkout> with a known name, then rerun failure")
        return 1
    role = core._opt_str(a, "role")
    if capped and role is None:
        role = limits.active_role(core, ledger_path, assets, now, repo, ref)
    if role is None:
        core._action("rerun failure with --role set to the role recorded on the selection receipt")
        return 1
    recorded = _refusal_run_recorded(core, ledger_path, repo, ref, role, core._opt_str(a, "run_id"))
    write_friction = core._ledger_writes().may_write(a)
    if cls == "refusal" or recorded:
        # A run ID that already has a refusal row stays on the refusal path, whatever this call's text classifies as.
        _, family, model_family = _refusal_selectors(core, catalog, assets, provider, model, now)
        return _refusal_failure(core, a, ledger_path, repo_dir, assets, now, ref, evidence, model_family or family,
                                write_friction, repo=repo, role=role, capped=capped)
    try:
        cat, sev = core._friction_defaults(assets, core._map(core._project_options(repo_dir).get("Ledger")))
        row = {"ts": now.isoformat(timespec="seconds"), "event": "friction", "repo": repo, "ref": ref,
               "category": FAILURE_CATEGORIES.get(cls, cat), "severity": sev, "component": core._ledger.SKILL_COMPONENT,
               "note": f"Dispatch or worker failure ({cls})", "failure_class": cls, **evidence}
        if write_friction:
            core._append_ledger(ledger_path, row, dedup_keys=("event", "repo", "ref", "error_hash"))
    except (core._AssetsReadError, OSError, UnicodeError):
        print("note: failure friction could not be logged; restore read access to assets and write access to the ledger")
    return _failure_action(core, a, assets, ledger_path, repo, ref, text, cls, hit, reset, repo_notes,
                           role=role, capped=capped)


def _failure_action(core, a, assets, ledger_path, repo, ref, text, cls, hit, reset, repo_notes, *, role, capped):
    seen = []
    if cls == "rate-limit":
        n = _prior_rate_limits(core, ledger_path, assets, repo, ref, role)
    elif not capped:
        seen = prior_failures(core, ledger_path, ref)
        n = len(seen)
    else:
        seen = prior_failures(core, ledger_path, ref, repo=repo, role=role, aliases=core._repo_aliases(assets))
        n = len(seen)
    reserve = f"; {RESERVE_BEFORE_RETRY}" if capped else ""
    child_retry = f"; for any child retry, {RESERVE_BEFORE_RETRY}" if capped else ""
    core._detail(f"class: {cls}")
    core._detail(f"retries: {n}/{MAX_RETRIES}")
    for note in core._capped(repo_notes):
        print(f"note: {note}")
    provider = core._opt_str(a, "provider")
    unreadable = _unreadable_provider(core, assets, provider)
    if unreadable:
        _unreadable_provider_note(core, a, provider)
    if hit:
        core._detail(f"known: {hit[1]}")
        _failure_log_hint("<ok|failed>", cls, repo, ref, role)
        print(f"action: {hit[2]}" + child_retry)
    elif cls == "quota":
        core._detail("resets: " + (reset.isoformat(timespec="seconds") if reset else "unknown"))
        _failure_log_hint("quota", cls, repo, ref, role)
        print(
            f"action: quota (resets {reset.isoformat(timespec='seconds') if reset else 'unknown'}): "
            "if the limit is the model provider's, run orch.py exhaust <provider> \"<error text>\" "
            "(add --model or --group per references/quota-errors.md) and follow the quota order in references/harnesses.md; "
            "otherwise treat it as infra: rerun once" + reserve
        )
    elif cls == "rate-limit":
        _failure_log_hint("failed", cls, repo, ref, role)
        _rate_limit_action(core, a, assets, ref, text, n)
    elif cls == "infra":
        _failure_log_hint("<ok|failed>", cls, repo, ref, role)
        print("action: rerun the failed job or command once (references/verification.md); "
              "if it fails again, diagnose it as a real failure" + child_retry)
    else:
        _failure_log_hint("failed", cls, repo, ref, role)
        if n >= MAX_RETRIES:
            _stop_retrying(ref)
        elif cls == "context-cap":
            print(
                "action: confirm the old child stopped (references/supervision.md), then start a replacement with the partial "
                "results (branch, commit, last completed step) and a narrower scope covering only the remaining work" + reserve
            )
        elif cls == "tool" and seen[-1:] == ["tool"]:
            if capped:
                print("action: rerun select with the failing model removed from --available and log its new selection "
                      "with orch.py log --event select before dispatch")
            else:
                print("action: rerun select with the failing model removed from --available and dispatch its candidate")
        elif unreadable:
            core._action(RESERVE_BEFORE_RETRY)
        elif cls == "tool":
            print("action: retry once on the same model" + reserve)
        else:
            print("action: retry once" + reserve)
    return 0


def _stop_retrying(ref):
    print(f"action: stop retrying {ref} and report it to the user with the evidence (error text, last messages, ledger lines)")


def _failure_log_hint(outcome, cls, repo, ref, role):
    identity = f"--ref {shlex.quote(ref)} --role {shlex.quote(role)} --repo {shlex.quote(repo)}"
    print(f"log: --event complete --outcome {outcome} --failure-class {cls} {identity}")
