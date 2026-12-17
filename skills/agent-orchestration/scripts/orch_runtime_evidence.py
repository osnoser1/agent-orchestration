"""Record and report offline runtime observations; never alter runtime policy."""
from datetime import datetime, timedelta
import math
import shlex

KINDS = ('compiler-gap', 'upgrade-failed', 'upgrade-success', 'target-missing',
         'native-build', 'slice-missed', 'slice-success', 'primary-outage', 'npm-need')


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


def runtime_evidence_cmd(core, args):
    core._begin(args)
    path = args.ledger or core.def_ledger(args.assets)
    now = core.get_now(args.now)
    if args.kind:
        row = dict(event='runtime-evidence', ts=now.isoformat(), kind=args.kind, id=args.event_id,
                   version=args.version, target=args.target, evidence=args.evidence,
                   since=args.since, seconds=args.seconds)
        if any(not isinstance(row[k], str) or not row[k].strip() for k in ('id', 'version', 'target', 'evidence')):
            core._action('supply --event-id, --version, --target and --evidence; run orch.py runtime-evidence --help')
            return 1
        if args.kind in ('compiler-gap', 'primary-outage'):
            try:
                date = datetime.fromisoformat((args.since or '').replace('Z', '+00:00'))
                if date.tzinfo is None or date > now:
                    raise ValueError()
            except ValueError:
                core._action('supply --since as a past ISO timestamp with timezone; run orch.py runtime-evidence --help')
                return 1
        if args.kind == 'native-build' and (args.seconds is None or not math.isfinite(args.seconds) or args.seconds < 0):
            core._action('supply a non-negative finite --seconds; run orch.py runtime-evidence --help')
            return 1
        try:
            core._append_ledger(path, row, ('event', 'id'))
        except (OSError, ValueError):
            core._action('restore ledger access and rerun orch.py runtime-evidence')
            return 1
    try:
        rows = [row for _, row in core._ledger.backend(path).iter_entries() if row.get('event') == 'runtime-evidence']
    except (OSError, ValueError):
        core._action('restore ledger access and rerun orch.py runtime-evidence')
        return 1
    for row in signals(rows, now):
        print('advisory: ' + ' | '.join(core._shown(str(row[k]), 200) for k in ('kind', 'version', 'target', 'evidence')))
    core._action('review runtime evidence with ' + shlex.join(['orch.py', 'runtime-evidence', '--ledger', path]))
    return 0
