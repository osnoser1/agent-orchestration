"""Read quota observations from supported providers."""

import glob, hashlib, json, os, re, shutil, subprocess, tempfile
from datetime import timedelta, timezone
from math import isfinite


ANTHROPIC_USAGE_URL = "https://api.anthropic.com/api/oauth/usage"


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


def _codex_active_windows(core, rl, now, now_ts, expired):
    active = []
    for label in ("primary", "secondary"):
        w = rl.get(label)
        if not isinstance(w, dict) or w.get("used_percent") is None:
            continue
        r_at = w.get("resets_at")
        try:
            if isinstance(r_at, (int, float)):
                r_dt = core.datetime.fromtimestamp(r_at, timezone.utc)
                reset_ts = r_at
            else:
                r_dt = core.parse_time(r_at, now)
                reset_ts = r_dt.timestamp() if r_dt else None
            reset = r_dt.astimezone(timezone.utc).isoformat(timespec="seconds") if r_dt else None
        except (OSError, OverflowError, TypeError, ValueError):
            continue
        if reset_ts is not None and reset_ts <= now_ts:
            expired.append(True)
            continue
        try:
            pct = float(w.get("used_percent"))
            if not isfinite(pct):
                continue
            window = _fmt_window_minutes(w.get("window_minutes"))
        except (OverflowError, TypeError, ValueError):
            continue
        active.append({"used_percent": pct, "window": window, "resets_at": reset})
    return active


def probe_codex(core, cfg, now):
    codex_home = core._harness_config().probe_account_home(cfg, "codex")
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
    observed_at = None
    best_windows = None
    expired = []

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
                    if not isinstance(ev, dict):
                        continue
                    payload = ev.get("payload")
                    if not isinstance(payload, dict) or payload.get("type") != "token_count":
                        continue
                    rl = payload.get("rate_limits")
                    if not isinstance(rl, dict):
                        continue
                    ev_dt = core.parse_time(ev.get("timestamp"), now)
                    if not ev_dt:
                        continue
                    try:
                        ev_ts = ev_dt.timestamp()
                        ev_utc = core.datetime.fromtimestamp(ev_ts, timezone.utc)
                    except (OSError, OverflowError, ValueError):
                        continue
                    active = _codex_active_windows(core, rl, now, now_ts, expired)
                    if active and (best_ev_ts is None or ev_ts > best_ev_ts):
                        best_ev_ts = ev_ts
                        best_windows = active
                        observed_at = ev_utc.isoformat(timespec="seconds")
        except OSError:
            continue

    if not best_windows:
        if expired:
            return {"used_percent": 0, "window": "reset", "resets_at": None}, None
        return None, "unverified (no active rate-limit window in today/yesterday logs)"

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


def _hhmmz(core, ts):
    return core.datetime.fromtimestamp(ts, timezone.utc).strftime("%H:%MZ")


def _usage_sample(active, observed_at, *, spend_precision=False):
    windows = [
        {**w, "used_percent": w["used_percent"] if spend_precision and w["window"] in ("monthly", "daily", "weekly") else _fmt_pct(w["used_percent"]), "observed_at": observed_at}
        for w in active
    ]
    summary = max((w for w in windows if not w.get("informational")), key=lambda w: (w["used_percent"], w["resets_at"] or ""))
    return {**summary, "windows": windows}


def _claude_spend_windows(body, active):
    extra = body.get("extra_usage") if isinstance(body.get("extra_usage"), dict) else {}
    spend = body.get("spend") if isinstance(body.get("spend"), dict) else {}
    if extra.get("is_enabled") is True or spend.get("enabled") is True:
        pct = next((value for value in (extra.get("utilization"), spend.get("percent"))
                    if isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(value)), None)
        if pct is None and extra.get("spend_limit_reached") is True:
            pct = 100
        informational = any(isinstance(body.get(key), dict) for key in ("five_hour", "seven_day"))
        if pct is not None:
            cap = {"used_percent": float(pct), "window": "monthly", "resets_at": None}
            if informational:
                cap["informational"] = True
            if extra.get("spend_limit_reached") is True:
                cap["status"] = "exhausted"
            active.append(cap)
        for name in ("daily", "weekly"):
            sub = extra.get(name)
            if not isinstance(sub, dict):
                continue
            used = sub.get("utilization")
            if not (isinstance(used, (int, float)) and not isinstance(used, bool) and isfinite(used)):
                used = 100 if sub.get("spend_limit_reached") is True else None
            if used is not None:
                cap = {"used_percent": float(used), "window": name, "resets_at": None}
                if informational:
                    cap["informational"] = True
                if sub.get("spend_limit_reached") is True:
                    cap["status"] = "exhausted"
                active.append(cap)

    return extra, spend


def _claude_spend_note(extra, spend):
    if extra.get("is_enabled") is True or spend.get("enabled") is True:
        currency = extra.get("currency") or spend.get("currency")
        amounts = []
        for label, key in (("used", "used"), ("limit", "limit")):
            value = spend.get(key)
            if isinstance(value, dict) and isinstance(value.get("amount_minor"), (int, float)) and isinstance(value.get("exponent"), int) and not isinstance(value.get("exponent"), bool) and 0 <= value["exponent"] <= 6:
                amounts.append(f"{label} {value['amount_minor'] / 10 ** value['exponent']:.{value['exponent']}f}")
            elif extra.get("used_credits" if key == "used" else "monthly_limit") is not None:
                raw = extra["used_credits" if key == "used" else "monthly_limit"]
                places = extra.get("decimal_places")
                if isinstance(raw, (int, float)) and isinstance(places, int) and 0 <= places <= 6:
                    amounts.append(f"{label} {raw / 10 ** places:.{places}f}")
        if amounts:
            return f"{currency or 'currency unspecified'}: {', '.join(amounts)}"
    return None


def probe_claude(core, cfg, now):
    """Return (result, note). Reuses a shared cache so concurrent sessions do not hammer the usage endpoint.

    Stale data never becomes a result: it only appears in the note, so callers treat the provider as unverified.
    """
    config_dir = core._harness_config().probe_account_home(cfg, "claude")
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
    windows = core._sampled_windows(res) if res else []
    backoff = entry.get("backoff_until")
    backoff = backoff if isinstance(backoff, (int, float)) else 0

    def stale(reason):
        if res is None:
            return None, f"unverified ({reason})"
        return None, (
            f"unverified ({reason}); last known {res.get('used_percent')}% of {res.get('window')} "
            f"at {_hhmmz(core, fetched)}"
        )

    ttl = cfg.get("_cache_ttl", USAGE_CACHE_TTL)
    if windows and not cfg.get("_fresh") and 0 <= ts - fetched < ttl and all(core._window_active(w, now) for w in windows):
        return dict(res), None
    if ts < backoff:
        return stale(f"HTTP 429, backing off until {_hhmmz(core, backoff)}")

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
            return stale(f"HTTP 429, backing off until {_hhmmz(core, until)}")
        return stale(f"HTTP {e.code}")
    except Exception:
        return stale("usage request failed")

    now_ts = now.timestamp()
    active = []
    for win_name, wkey in (("5h", "five_hour"), ("7d", "seven_day")):
        w = body.get(wkey)
        if not isinstance(w, dict) or w.get("utilization") is None:
            continue
        try:
            r_dt = _utc_reset(core, w.get("resets_at"), now)
        except OverflowError:
            continue
        if r_dt and r_dt.timestamp() <= now_ts:
            continue
        active.append(
            {
                "used_percent": float(w["utilization"]),
                "window": win_name,
                "resets_at": r_dt.isoformat(timespec="seconds") if r_dt else None,
            }
        )

    extra, spend = _claude_spend_windows(body, active)

    if not any(not w.get("informational") for w in active):
        return None, "unverified (no active usage windows returned)"

    result = _usage_sample(active, now.astimezone(timezone.utc).isoformat(timespec="seconds"), spend_precision=True)
    result["spend_observed"] = extra.get("is_enabled") is True or spend.get("enabled") is True
    note = _claude_spend_note(extra, spend)
    if note:
        result["status_note"] = note

    if cpath:
        _usage_cache_write(cpath, {"result": result, "fetched_at": ts, "backoff_until": 0})
    return result, None


def _utc_reset(core, value, now):
    reset = core.parse_time(value, now)
    return reset.astimezone(timezone.utc) if reset else None


def _extract_group_models(core, group, name_map):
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
        cid = name_map.get(core.norm(raw))
        val = cid if cid else raw
        if not cid:
            unmatched.append(raw)
        if val not in seen:
            seen.add(val)
            mapped.append(val)
    return mapped, unmatched


def parse_antigravity_usage(core, data, now, catalog=None, group_filter=""):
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

    name_map = core._catalog_name_map(catalog)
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
            try:
                r_dt = _utc_reset(core, b.get("reset_time") or b.get("resets_at"), now)
                rem = float(rem)
            except OverflowError:
                continue
            if r_dt and r_dt.timestamp() <= now_ts:
                saw_expired = True
                continue
            raw_win = str(b.get("window") or "unknown").strip().lower()
            win = core._WINDOW_ALIAS.get(raw_win, raw_win)
            used_pct = max(0.0, min(100.0, 100.0 - rem * 100.0))
            active.append(
                {
                    "used_percent": used_pct,
                    "window": win,
                    "resets_at": r_dt.isoformat(timespec="seconds") if r_dt else None,
                }
            )

        if active:
            sample = _usage_sample(active, now.astimezone(timezone.utc).isoformat(timespec="seconds"))
        elif saw_expired:
            sample = {"used_percent": 0, "window": "reset", "resets_at": None}
        else:
            continue

        models, unmatched = _extract_group_models(core, item, name_map)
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


def probe_antigravity(core, cfg, now, catalog=None):
    if not shutil.which("agy"):
        return None, "unverified (agy CLI not installed)"
    try:
        res = subprocess.run(
            ["agy", "-p", "/usage", "--output-format", "json"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=20,
            env={**os.environ, "HOME": os.path.expanduser(cfg["home"])} if cfg.get("home") else None,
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

    return parse_antigravity_usage(core, data, now, catalog=catalog, group_filter=cfg.get("group") or "")
