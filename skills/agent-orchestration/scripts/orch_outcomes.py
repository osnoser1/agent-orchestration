"""Look up historical evidence used to evaluate run outcomes."""

from bisect import bisect_left
from collections import defaultdict


_UNKNOWN_WINDOW_MAX_AGE_SECONDS = 24 * 60 * 60


def _fresh_usage(samples, index, start):
    stamp, used, reset, max_age = samples[index]
    # Legacy rows with the same scope and timestamp can include unmarked informational usage.
    if index > 0 and samples[index - 1][0] == stamp:
        return None
    if (reset is not None and reset <= start) or (start - stamp).total_seconds() > max_age:
        return None
    return used


def quota_usage_lookup(core, ledger):
    """Find the tightest fresh sample across scopes, using timestamps strictly before run start."""
    by_provider = defaultdict(lambda: defaultdict(list))
    for _, row in core._sibling_module("orch_selection_history").ranking_rows(core, ledger):
        if row.get("event") != "quota-sample" or row.get("informational") is True:
            continue
        provider, group, window = (row.get(key) for key in ("provider", "group", "window"))
        if not isinstance(provider, str) or any(value is not None and not isinstance(value, str) for value in (group, window)):
            continue
        used = core._dispatch_quota_module._window_usage(row)
        if used is not None and (stamp := core._ts(row)) is not None:
            reset = core.parse_time(row.get("resets_at"), stamp)
            max_age = core._window_seconds(window, reset) or _UNKNOWN_WINDOW_MAX_AGE_SECONDS
            by_provider[provider][group, window].append((stamp, used, reset, max_age))
    for scopes in by_provider.values():
        for samples in scopes.values():
            samples.sort(key=lambda sample: sample[0])

    def lookup(provider, start):
        if start is None:
            return None
        used = []
        for samples in by_provider.get(provider, {}).values():
            index = bisect_left(samples, start, key=lambda sample: sample[0]) - 1
            if index < 0:
                continue
            percent = _fresh_usage(samples, index, start)
            if percent is None:
                return None
            used.append(percent)
        return max(used, default=None)

    return lookup
