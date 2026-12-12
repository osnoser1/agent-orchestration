"""Project current quota readings for dispatch ranking and history --pacing."""

from dataclasses import dataclass
from datetime import datetime
from math import isfinite
from sys import float_info


ADVISORY_PREFIX = "advisory: quota pacing "
MAX_SURPLUS = 2.5
NEAR_RESET_PERCENT = 15.0
MIN_ELAPSED_FRACTION = 0.1
LARGE_SURPLUS = MAX_SURPLUS / 2
MODES = ("legacy", "advisory", "on")


def nonnegative_number(value, maximum=float_info.max):
    return type(value) in (float, int) and 0 <= value <= maximum


@dataclass(frozen=True)
class Settings:
    mode: str
    max_age: float
    reserve: float


@dataclass(frozen=True)
class Projection:
    label: str
    reset: datetime
    projected_percent: float
    remaining_percent: float
    overconsumption_eligible: bool
    budget_usd: float | None = None

    @property
    def near_reset(self):
        return self.remaining_percent <= NEAR_RESET_PERCENT


def settings(core, assets):
    mode = core._preference(assets, "quota.pacing")
    age = core._preference(assets, "quota.reading_max_age_minutes")
    reserve = core._preference(assets, "quota.high_risk_reserve_percent")
    return Settings(mode if mode in MODES else "advisory",
                    age if nonnegative_number(age) else 120,
                    reserve if nonnegative_number(reserve, 100) else 15)


def preference_fields(core, assets):
    return (
        ("quota.pacing", core._preference(assets, "quota.pacing"), MODES.__contains__, "legacy, advisory, or on"),
        ("quota.reading_max_age_minutes", core._preference(assets, "quota.reading_max_age_minutes"),
         nonnegative_number, "non-negative minutes"),
        ("quota.high_risk_reserve_percent", core._preference(assets, "quota.high_risk_reserve_percent"),
         lambda value: nonnegative_number(value, 100), "number from 0 to 100"),
        ("select.tie_margin", core._preference(assets, "select.tie_margin"), nonnegative_number, "non-negative points"),
    )


def _budget_usage(quota, pool, window, label):
    budget = pool.get("budget_usd")
    budget_window = quota._window_label(pool.get("budget_window"))
    if not nonnegative_number(budget) or budget == 0 or not budget_window or budget_window != quota._window_label(label):
        return None, None
    if "spent_usd" not in window:
        return quota._window_usage(window), budget
    spent = window["spent_usd"]
    return (100 * (spent / budget), budget) if nonnegative_number(spent) else (None, budget)


def metered_errors(core, pool):
    quota = core._sibling_module("orch_dispatch_quota")
    scope = f"assets {pool.get('id')}: "
    if "budget_usd" in pool and not (nonnegative_number(pool["budget_usd"]) and pool["budget_usd"] > 0):
        yield scope + "budget_usd must be a finite number above zero"
    if "budget_window" in pool:
        label = pool["budget_window"]
        if not isinstance(label, str) or (quota._window_label(label) != "monthly" and not quota._window_seconds(label, None)):
            yield scope + "budget_window must be a quota duration such as 5h, 7d, or monthly"
    windows = pool.get("windows")
    samples = ((f"windows[{i}].", w) for i, w in enumerate(windows) if isinstance(w, dict)) if isinstance(windows, list) else ()
    for prefix, reading in (("", pool), *samples):
        if "spent_usd" in reading and not nonnegative_number(reading["spent_usd"]):
            yield scope + prefix + "spent_usd must be a finite non-negative number"


def projections(core, pool, group, now, options):
    if pool.get("manual_reset") is True:
        return []
    metered = bool(pool.get("pay_per_use"))
    quota = core._sibling_module("orch_dispatch_quota")
    result = []
    for scope, window in quota._pacing_windows(core, pool, group):
        if scope.get("unprobed"):
            continue
        label = window.get("window") or (pool.get("budget_window") if metered else None)
        reset = core.parse_time(window.get("resets_at"), now)
        observed = core.parse_time(window.get("observed_at", scope.get("observed_at")), now)
        duration = quota._window_seconds(label, reset)
        if not reset or not observed or not duration or not reset > now:
            continue
        age = (now - observed).total_seconds() / 60
        elapsed = duration - (reset - observed).total_seconds()
        if not 0 <= age < options.max_age or elapsed <= 0:
            continue
        used, budget = _budget_usage(quota, pool, window, label) if metered else (quota._window_usage(window), None)
        if used is None:
            continue
        projected = used * (duration / elapsed)
        if isfinite(projected):
            eligible = elapsed >= duration * MIN_ELAPSED_FRACTION and (metered or used >= quota.PACE_MIN_USED)
            result.append(Projection(quota._window_label(label), reset, projected,
                                     100 * (reset - now).total_seconds() / duration,
                                     overconsumption_eligible=eligible, budget_usd=budget))
    return result


def reserve_penalty(options, windows, policy, *, high_risk):
    if not options.reserve or high_risk or policy in ("ending", "spend-first"):
        return 0.0
    threshold = 100 - options.reserve
    return max((1 + (min(w.projected_percent, 100) - threshold) / options.reserve
                for w in windows if w.overconsumption_eligible and w.budget_usd is None and w.projected_percent >= threshold), default=0.0)


def budget_penalty(windows):
    return max((1 + min(1.0, (w.projected_percent - 100) / 100)
                for w in windows if w.overconsumption_eligible and w.budget_usd is not None and w.projected_percent >= 100), default=0.0)


def surplus(windows, *, cost_class, effort, emergency_efforts, service_tier, pool):
    if (cost_class == "emergency" or effort in emergency_efforts or pool.get("pay_per_use")
            or service_tier in ("fast", "ultrafast") or pool.get("service_tier") in ("fast", "fast-when-approved", "ultrafast")):
        return 0.0
    return max((MAX_SURPLUS * max(0.0, 1 - w.projected_percent / 100)
                for w in windows if w.near_reset), default=0.0)


def advisory(core, rows):
    best = max(rows, key=lambda row: (row["quota_surplus"], row["pair"]), default=None)
    if best is not None and best["quota_surplus"] >= LARGE_SURPLUS:
        pool = core._shown(best["provider"], 40)
        return (f"{ADVISORY_PREFIX}projects spare quota in {pool} near reset. "
                "Consider an owner-approved temporary grant before using premium capacity.")
    return None


def history_report(core, assets, now):
    options = settings(core, assets)
    rows = []
    quota = core._sibling_module("orch_dispatch_quota")
    providers = (p for p in (assets or {}).get("providers") or [] if isinstance(p.get("id"), str))
    for pool in sorted(providers, key=lambda p: p["id"]):
        pool_name = core._shown(pool["id"], 40)
        configured_groups = pool.get("groups")
        groups = [g for g in configured_groups if isinstance(g, dict) and not quota._is_lock_carrier(g)] if (
            isinstance(configured_groups, list) and not pool.get("pay_per_use")
        ) else []
        for group in groups or [None]:
            name = f"{pool_name}/{core._shown(str(group.get('name') or 'group'), 40)}" if group else pool_name
            windows = {w for w in projections(core, pool, group, now, options)
                       if w.overconsumption_eligible or (w.budget_usd is None and w.near_reset)}
            if not windows:
                rows.append(f"{name}: projection unavailable")
            for w in sorted(windows, key=lambda w: (w.label, w.reset, w.projected_percent)):
                reset = w.reset.isoformat(timespec="seconds")
                if w.budget_usd is not None:
                    spend = w.projected_percent / 100 * w.budget_usd
                    rows.append(f"{name}: ${spend:.2f} projected of ${w.budget_usd:g} budget by {reset} ({w.label})")
                else:
                    rows.append(f"{name}: {w.projected_percent:.1f}% projected by {reset} ({w.label})")
    for row in core._capped(dict.fromkeys(rows)):
        print(row)
    print(f"ok: quota pacing {options.mode}; {len(set(rows))} pool/window entries")
    return 0
