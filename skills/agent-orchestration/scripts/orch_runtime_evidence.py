"""Record and report offline runtime observations; never alter runtime policy."""
from datetime import datetime
import math
import shlex

KINDS = ('compiler-gap', 'upgrade-failed', 'upgrade-success', 'target-missing',
         'native-build', 'slice-missed', 'slice-success', 'primary-outage', 'npm-need')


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
    for row in core._sibling_module("orch_runtime_signals").signals(rows, now):
        print('advisory: ' + ' | '.join(core._shown(str(row[k]), 200) for k in ('kind', 'version', 'target', 'evidence')))
    core._action('review runtime evidence with ' + shlex.join(['orch.py', 'runtime-evidence', '--ledger', path]))
    return 0
