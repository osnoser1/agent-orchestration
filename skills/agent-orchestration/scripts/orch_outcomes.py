"""Look up historical evidence used to evaluate run outcomes."""

from bisect import bisect_left
from collections import defaultdict


def quota_usage_lookup(core, ledger):
    """Find the tightest preceding sample across a provider's quota scopes."""
    by_provider = defaultdict(lambda: defaultdict(list))
    for _, row in core._sibling_module("orch_selection_history").ranking_rows(core, ledger):
        if row.get("event") != "quota-sample":
            continue
        provider, group, window = (row.get(key) for key in ("provider", "group", "window"))
        if not isinstance(provider, str) or any(value is not None and not isinstance(value, str) for value in (group, window)):
            continue
        used = core._dispatch_quota_module._window_usage(row)
        if used is not None and (stamp := core._ts(row)) is not None:
            by_provider[provider][group, window].append((stamp, used))
    for scopes in by_provider.values():
        for samples in scopes.values():
            samples.sort(key=lambda sample: sample[0])

    def lookup(provider, start):
        if start is None:
            return None
        used = []
        for samples in by_provider.get(provider, {}).values():
            index = bisect_left(samples, start, key=lambda sample: sample[0])
            if index:
                used.append(samples[index - 1][1])
        return max(used, default=None)

    return lookup
