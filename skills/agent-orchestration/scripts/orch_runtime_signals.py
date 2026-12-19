"""Fold runtime evidence into active advisory signals."""
from datetime import datetime, timedelta
import math


def signals(rows, now):
    seen, counts, found = set(), {}, []
    for row in rows:
        if any(not isinstance(row.get(k), str) or not row[k].strip()
               for k in ('id', 'kind', 'version', 'target', 'evidence')):
            continue
        identity = row['id']
        if identity in seen:
            continue
        seen.add(identity)
        kind = row['kind']
        key = (row['target'], 'upgrade' if kind.startswith('upgrade-') else 'slice')
        hit = False
        if kind in ('upgrade-failed', 'slice-missed'):
            counts[key] = counts.get(key, 0) + 1
            hit = counts[key] >= 2
        elif kind in ('upgrade-success', 'slice-success'):
            counts[key] = 0
            failure = 'upgrade-failed' if kind == 'upgrade-success' else 'slice-missed'
            found = [item for item in found if (item['kind'], item['target']) != (failure, row['target'])]
        elif kind in ('compiler-gap', 'primary-outage'):
            try:
                since = datetime.fromisoformat(row['since'].replace('Z', '+00:00'))
                hit = since.tzinfo is not None and now - since > timedelta(days=30 if kind == 'compiler-gap' else 1)
            except (KeyError, ValueError, TypeError, OverflowError):
                pass
        elif kind == 'native-build':
            seconds = row.get('seconds')
            hit = type(seconds) in (int, float) and math.isfinite(seconds) and seconds > 30
        elif kind in ('target-missing', 'npm-need'):
            hit = True
        if hit:
            found.append(row)
    return found



def report_runtime_signals(core, args, ledger, rows):
    active = signals(rows, core.get_now(core._opt_str(args, "now")))
    if active:
        for signal in core._capped(active):
            print("advisory: " + " | ".join(core._shown(signal[k], 100) for k in ("kind", "version", "target")))
        print("advisory: runtime evidence needs review; run " + core._orch_command(args, "runtime-evidence", "--ledger", ledger))
