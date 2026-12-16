import json

from tests._isolation import isolate_module
from tests._orch_test_support import CLI_NOW, _hours_ago, _OrchCliFixture

setUpModule = isolate_module


class EffectivePriorityTest(_OrchCliFixture):
    def plan(self):
        (self.plans / 'priority.md').write_text(
            '# Roadmap\n\n## Current state\nRepo: demo/demo-app\nOwner thread: coord\n\n'
            '| ID | Item | State | PR / issue | Needs owner | After | Note | Threads |\n'
            '|---|---|---|---|---|---|---|---|\n'
            '| a | First | pending | #7 | no | | | |\n'
            '| b | Second | pending | #8 | no | | | |\n', encoding='utf-8')

    @staticmethod
    def fields(body):
        return {key.lower(): value.strip().lower() for line in body.splitlines()
                for key, value in [line.split(':', 1)]}

    def cache(self, first, second='Priority: P3\nReach: repo\nEffort: M'):
        (self.root / '.forge-states.json').write_text(json.dumps({'demo/demo-app': {
            '7': {'state': 'open', 'ts': CLI_NOW, 'priority_fields': self.fields(first)},
            '8': {'state': 'open', 'ts': CLI_NOW, 'priority_fields': self.fields(second)},
        }}), encoding='utf-8')

    def rank(self):
        return self.cli('backlog', '--repo', 'demo-app')

    def test_by_design_counts_as_occurrences(self):
        self.plan()
        self.cache('Priority: P3\nReach: repo\nRecurs: by-design\nEffort: M')
        out = self.rank()
        self.assertIn('2 occurrence(s)', out)
        self.assertEqual(out.splitlines()[-1], 'action: dispatch #7 next')

    def test_skill_reach_outweighs_one_repo_and_policy_default(self):
        self.plan()
        self.cache('Priority: P3\nReach: repo\nEffort: M',
                   'Priority: P3\nReach: skill\nEffort: M')
        self.assertEqual(self.rank().splitlines()[-1], 'action: dispatch #8 next')
        self.cache('Priority: P3\nEffort: M')
        import subprocess
        subprocess.run(['git', 'init', '-q', str(self.root)], check=True)
        subprocess.run(['git', '-C', str(self.root), 'remote', 'add', 'origin', 'https://github.com/demo/demo-app.git'], check=True)
        (self.root / 'AGENTS.md').write_text('## Orchestration\n- Repo-name: demo-app\n- Priority: {"default_reach":"skill"}\n')
        self.assertIn('skill', self.cli('backlog', '--repo', 'demo-app', '--repo-dir', str(self.root)))

    def test_board_advises_effective_priority_using_cached_observation(self):
        self.plan()
        self.cache('Priority: P3\nReach: repo\nEffort: M')
        self.seed(*({'event': 'friction', 'repo': 'demo-app', 'ts': _hours_ago(n),
                     'issue': '#7', 'ref': f'PR-{n}', 'severity': 'P3'} for n in (1, 2, 3)))
        out = self.cli('board')
        self.assertIn('effective P2', out)
        self.assertIn('note: priority: demo/demo-app#7', out)

    def test_effective_cap_exemption_and_disabled_behavior(self):
        self.plan()
        self.cache('Priority: P3\nReach: repo\nRecurs: by-design\nEffort: S')
        self.filing_for_seven(range(2, 12))
        self.linked_rows(10)
        self.write_assets('  retro: {max_groups_per_day: 1}\n  priority: {thresholds: {P1: 8}}\n')
        self.cli('retro-check', '--repo', 'demo-app', '--dispatch', '#8')
        self.assertIn('exempt from the daily cap', self.cli('retro-check', '--repo', 'demo-app', '--dispatch', '#7'))
        self.write_assets('  retro: {max_groups_per_day: 1}\n  priority: {enabled: false, thresholds: {P1: 8}}\n')
        self.assertNotIn('effective P', self.cli('board'))

    def test_board_mine_shows_owned_backlog(self):
        self.plan()
        self.cache('Priority: P3\nReach: repo\nEffort: M')
        out = self.cli('board', '--mine', 'coord')
        self.assertIn('backlog: #7', out)
        self.assertIn('dispatch #7 next', out)

    def test_missing_observations_have_one_runnable_reconcile_command(self):
        self.plan()
        out = self.rank()
        self.assertEqual(out.count('board --reconcile'), 1)
        self.assertNotIn('<owner/repo>', out)

    def test_cache_extracts_only_supported_unambiguous_fields(self):
        from tests._orch_test_support import orch
        from unittest.mock import patch

        forge = orch._sibling_module('orch_item_refs')
        nodes = {'r7': {'issueState': 'OPEN', 'body': 'Priority: P3\nReach: skill\nRecurs: by-design\nEffort: S\nsecret prose'}}
        with patch.object(forge, '_github_graphql', return_value=nodes):
            observations = forge._github_states(orch, 'demo/demo-app', [7], 1)
        self.assertEqual(observations[7]['priority_fields'], {
            'priority': 'p3', 'reach': 'skill', 'recurs': 'by-design', 'effort': 's'})
        self.assertNotIn('secret prose', str(observations))
        self.assertEqual(orch._sibling_module('orch_backlog').issue_fields('Priority: P3\nPriority: P0'), {})

    def test_thresholds_and_effort_order(self):
        self.plan()
        self.cache('Priority: P3\nReach: repo\nRecurs: by-design\nEffort: L',
                   'Priority: P3\nReach: repo\nRecurs: by-design\nEffort: S')
        self.assertEqual(self.rank().splitlines()[-1], 'action: dispatch #8 next')
        self.write_assets('  priority: {thresholds: {P0: 40, P1: 30, P2: 20}}\n')
        self.assertNotIn('effective P', self.cli('board'))

    def test_disabled_ignores_cached_fields(self):
        self.plan()
        self.write_assets('  priority: {enabled: false}\n')
        self.cache('Priority: P0\nReach: skill\nRecurs: by-design\nEffort: S')
        before = self.rank()
        self.cache('')
        self.assertEqual(self.rank(), before)

    def test_stale_observation_cannot_create_cap_exemption(self):
        self.plan()
        self.cache('Priority: P3\nReach: skill\nRecurs: by-design\nEffort: S')
        path = self.root / '.forge-states.json'
        cache = json.loads(path.read_text())
        cache['demo/demo-app']['7']['ts'] = _hours_ago(3)
        path.write_text(json.dumps(cache))
        self.write_assets('  retro: {max_groups_per_day: 1}\n  priority: {thresholds: {P1: 8}}\n')
        self.cli('retro-check', '--repo', 'demo-app', '--dispatch', '#8')
        self.assertIn('hold #7 for the next batch', self.cli('retro-check', '--repo', 'demo-app', '--dispatch', '#7'))

    def test_reconcile_command_covers_all_qualified_repositories(self):
        self.plan()
        (self.plans / 'other.md').write_text(
            '# Roadmap\n\n## Current state\nRepo: other/demo-app\n\n'
            '| ID | Item | State | PR / issue | Needs owner | After | Note | Threads |\n'
            '|---|---|---|---|---|---|---|---|\n'
            '| a | Other | pending | #9 | no | | | |\n', encoding='utf-8')
        self.seed({'event': 'friction', 'repo': 'demo-app', 'ts': CLI_NOW,
                   'issue': 'demo/demo-app#7', 'ref': 'PR-1'},
                  {'event': 'friction', 'repo': 'demo-app', 'ts': CLI_NOW,
                   'issue': 'other/demo-app#9', 'ref': 'PR-2'})
        out = self.rank()
        self.assertIn('demo/demo-app#7', out)
        self.assertIn('other/demo-app#9', out)
        self.assertEqual(out.count('board --reconcile'), 1)
        self.assertNotIn('--forge-repo', out)
        import os
        from unittest.mock import patch
        from tests._isolation import run_orch
        from tests._orch_test_support import ORCH, orch

        forge = orch._sibling_module('orch_item_refs')
        seen = set()

        def fetch(core, repo, query, timeout, *args, **kwargs):
            seen.add(repo)
            return {f'r{number}': {'issueState': 'OPEN'} for number in (7, 8, 9)}

        args = ('board', '--reconcile', '--assets', str(self.assets), '--ledger', str(self.ledger), '--now', CLI_NOW)
        with patch.object(forge, '_github_graphql', side_effect=fetch):
            rc, board = run_orch(orch, ORCH, args, self.root, dict(os.environ))
        self.assertEqual(rc, 0, board)
        self.assertEqual(seen, {'demo/demo-app', 'other/demo-app'})

    def test_invalid_policy_cannot_grant_exemption(self):
        self.plan()
        self.cache('Priority: P3\nReach: skill\nRecurs: by-design\nEffort: S')
        (self.root / 'AGENTS.md').write_text('## Orchestration\n- Repo-name: demo-app\n- Priority: {"enabled": "invalid"}\n')
        self.write_assets('  retro: {max_groups_per_day: 1}\n')
        self.cli('retro-check', '--repo', 'demo-app', '--dispatch', '#8')
        self.assertIn('hold #7 for the next batch', self.cli('retro-check', '--repo', 'demo-app', '--dispatch', '#7'))

    def test_board_promotion_uses_cache_without_forge_calls(self):
        import os
        from unittest.mock import patch
        from tests._isolation import run_orch
        from tests._orch_test_support import ORCH, orch

        self.plan()
        self.cache('Priority: P3\nReach: skill\nRecurs: by-design\nEffort: S')
        forge = orch._sibling_module('orch_item_refs')
        args = ('board', '--assets', str(self.assets), '--ledger', str(self.ledger), '--now', CLI_NOW)
        with patch.object(forge, '_github_graphql', side_effect=AssertionError('unexpected forge call')):
            rc, out = run_orch(orch, ORCH, args, self.root, dict(os.environ))
        self.assertEqual(rc, 0, out)
        self.assertIn('effective P', out)

    def test_structural_recurrence_without_observed_rows_and_signature(self):
        self.plan()
        self.cache('Priority: P3\nReach: repo\nRecurs: by-design\nEffort: S')
        path = self.root / '.forge-states.json'
        cache = json.loads(path.read_text())
        cache['demo/demo-app']['7']['signatures'] = ['capacity:pool:example']
        path.write_text(json.dumps(cache))
        self.assertIn('2 occurrence(s)', self.rank())

    def test_partial_policy_thresholds_inherit_other_asset_thresholds(self):
        from tests._orch_test_support import orch
        self.write_assets('  priority: {thresholds: {P0: 30, P1: 15, P2: 5}}\n')
        cfg = orch._sibling_module('orch_backlog').priority_config(
            orch, orch._assets_at(str(self.assets)), {'Priority': {'thresholds': {'P2': 4}}})
        self.assertEqual(cfg['thresholds'], {'P0': 30, 'P1': 15, 'P2': 4})

    def filing_for_seven(self, rows=()):
        self.seed({'event': 'filing', 'repo': 'demo-app', 'ref': 'group', 'issue': '#7',
                   'severity': 'P3', 'rows': list(rows), 'ts': _hours_ago(5)})

    def linked_rows(self, count):
        self.seed(*({'event': 'friction', 'repo': 'demo-app', 'issue': '#7',
                     'ref': f'worker-{n}', 'severity': 'P3', 'ts': _hours_ago(n + 1)}
                    for n in range(count)))

    def test_r1_body_priority_cannot_exempt_ledger_p3(self):
        self.plan()
        self.cache('Priority: P0\nReach: skill\nRecurs: by-design\nEffort: S')
        self.filing_for_seven()
        self.write_assets('  retro: {max_groups_per_day: 1}\n')
        self.cli('retro-check', '--repo', 'demo-app', '--dispatch', '#8')
        out = self.cli('retro-check', '--repo', 'demo-app', '--dispatch', '#7')
        self.assertIn('hold #7 for the next batch', out)
        self.assertEqual(self.rows()[-1]['severity'], 'P3')

    def test_r1_three_rows_and_self_declared_cheap_effort_cannot_exempt(self):
        self.plan()
        self.cache('Priority: P3\nReach: repo\nEffort: S')
        self.filing_for_seven(range(2, 5))
        self.linked_rows(3)
        self.write_assets('  retro: {max_groups_per_day: 1}\n')
        self.cli('retro-check', '--repo', 'demo-app', '--dispatch', '#8')
        self.assertIn('hold #7 for the next batch', self.cli('retro-check', '--repo', 'demo-app', '--dispatch', '#7'))

    def test_r1_by_design_without_rows_cannot_exempt_even_with_skill_policy(self):
        self.plan()
        self.cache('Priority: P3\nRecurs: by-design\nEffort: S')
        self.filing_for_seven()
        (self.root / 'AGENTS.md').write_text('## Orchestration\n- Repo-name: demo-app\n- Priority: {"default_reach":"skill"}\n')
        self.write_assets('  retro: {max_groups_per_day: 1}\n')
        self.cli('retro-check', '--repo', 'demo-app', '--dispatch', '#8')
        self.assertIn('hold #7 for the next batch', self.cli('retro-check', '--repo', 'demo-app', '--dispatch', '#7'))

    def test_r1_ledger_promotion_records_factors(self):
        self.filing_for_seven(range(2, 12))
        self.linked_rows(10)
        self.write_assets('  retro: {max_groups_per_day: 1}\n')
        self.cli('retro-check', '--repo', 'demo-app', '--dispatch', '#8')
        self.assertIn('exempt from the daily cap', self.cli('retro-check', '--repo', 'demo-app', '--dispatch', '#7'))
        row = self.rows()[-1]
        self.assertEqual(row['event'], 'dispatch-exempt')
        self.assertEqual(row['promotion']['filed'], 'P3')
        self.assertEqual(row['promotion']['occurrences'], 10)
        self.assertEqual(row['promotion']['reach'], 'repo')
        self.assertGreater(row['promotion']['score'], 0)

    def test_r1_effort_does_not_change_displayed_level(self):
        self.plan()
        self.linked_rows(3)
        levels = []
        for effort in ('S', 'M', 'L', None):
            self.cache('Priority: P3\nReach: repo' + (f'\nEffort: {effort}' if effort else ''))
            line = next(line for line in self.cli('board').splitlines() if line.startswith('note: priority: demo/'))
            levels.append(line.split('effective ')[1].split(';')[0])
        self.assertEqual(levels, ['P2'] * 4)

    def test_r1_safe_advisory_label(self):
        self.plan()
        self.cache('Priority: P3\nReach: skill\nRecurs: by-design\nEffort: S')
        out = self.cli('board')
        self.assertIn('note: priority: demo/demo-app#7', out)
        self.assertNotIn('gh issue edit', out)
        self.assertNotIn('--body-file', out)

    def test_r1_board_limits_promotions(self):
        rows = ''.join(f'| {n} | Task {n} | pending | #{n} | no | | | |\n' for n in range(1, 8))
        (self.plans / 'priority.md').write_text('# Roadmap\n\n## Current state\nRepo: demo/demo-app\n\n'
            '| ID | Item | State | PR / issue | Needs owner | After | Note | Threads |\n'
            '|---|---|---|---|---|---|---|---|\n' + rows)
        (self.root / '.forge-states.json').write_text(json.dumps({'demo/demo-app': {
            str(n): {'state': 'open', 'ts': CLI_NOW, 'priority_fields': {
                'priority': 'p3', 'reach': 'skill', 'recurs': 'by-design', 'effort': 's'}} for n in range(1, 8)}}))
        out = self.cli('board')
        self.assertEqual(sum(line.startswith('note: priority: demo/') for line in out.splitlines()), 3)
        self.assertIn('+4 more (run orch.py backlog --repo demo/demo-app', out)

    def test_r1_repo_policy_does_not_apply_to_other_repo(self):
        self.plan()
        (self.root / 'AGENTS.md').write_text('## Orchestration\n- Repo-name: demo-app\n- Priority: {"default_reach":"skill"}\n')
        (self.plans / 'other.md').write_text('# Roadmap\n\n## Current state\nRepo: other/other-repo\n\n'
            '| ID | Item | State | PR / issue | Needs owner | After | Note | Threads |\n'
            '|---|---|---|---|---|---|---|---|\n| c | Other | pending | #9 | no | | | |\n')
        (self.root / '.forge-states.json').write_text(json.dumps({'other/other-repo': {
            '9': {'state': 'open', 'ts': CLI_NOW, 'priority_fields': {'priority': 'p3'}}}}))
        out = self.cli('backlog', '--repo', 'other/other-repo', '--repo-dir', str(self.root))
        self.assertIn('#9:', out)
        self.assertNotIn('skill reach', out)

    def test_r1_unreadable_plan_does_not_stop_dispatch(self):
        self.filing_for_seven()
        (self.plans / 'bad.md').mkdir()
        self.assertIn('dispatch #7', self.cli('retro-check', '--repo', 'demo-app', '--dispatch', '#7'))

    def test_r1_same_basename_foreign_issue_cannot_supply_evidence(self):
        self.filing_for_seven()
        self.seed(*({'event': 'friction', 'repo': 'demo-app', 'issue': 'other/demo-app#7',
                     'ref': f'worker-{n}', 'severity': 'P3', 'ts': _hours_ago(n + 1)} for n in range(10)))
        self.write_assets('  retro: {max_groups_per_day: 1}\n')
        self.cli('retro-check', '--repo', 'demo-app', '--dispatch', '#8')
        self.assertIn('hold #7 for the next batch', self.cli('retro-check', '--repo', 'demo-app', '--dispatch', '#7'))

    def test_r1_missing_effort_matches_medium_for_ordering(self):
        self.plan()
        self.cache('Priority: P3\nReach: repo', 'Priority: P3\nReach: repo\nEffort: M')
        self.assertEqual(self.rank().splitlines()[-1], 'action: dispatch #7 next')
        self.cache('Priority: P3\nReach: repo\nEffort: L', 'Priority: P3\nReach: repo')
        self.assertEqual(self.rank().splitlines()[-1], 'action: dispatch #8 next')

    def test_r1_same_named_repo_does_not_inherit_foreign_policy(self):
        from types import SimpleNamespace
        from tests._orch_test_support import orch
        board = orch._sibling_module('orch_backlog_board')
        backlog = SimpleNamespace(policy_repo='demo-app', policy_forge='owner/demo-app',
                                  priority_config={'default_reach': 'skill'},
                                  global_priority_config={'default_reach': 'repo'})
        other = SimpleNamespace(ref=('demo-app', 7), qualified='other/demo-app')
        own = SimpleNamespace(ref=('demo-app', 7), qualified='owner/demo-app')
        self.assertEqual(board.item_config(backlog, other)['default_reach'], 'repo')
        self.assertEqual(board.item_config(backlog, own)['default_reach'], 'skill')

    def test_r1_filing_rows_with_conflicting_explicit_issue_do_not_promote(self):
        self.seed({'event': 'filing', 'repo': 'demo-app', 'ref': 'group', 'issue': '#7',
                   'severity': 'P3', 'rows': list(range(2, 12)), 'ts': _hours_ago(12)})
        self.seed(*({'event': 'friction', 'repo': 'demo-app', 'issue': '#9', 'ref': f'worker-{n}',
                     'ts': _hours_ago(n + 1), 'severity': 'P3'} for n in range(10)))
        self.write_assets('  retro: {max_groups_per_day: 1}\n')
        self.cli('retro-check', '--repo', 'demo-app', '--dispatch', '#8')
        self.assertIn('hold #7 for the next batch', self.cli('retro-check', '--repo', 'demo-app', '--dispatch', '#7'))

    def test_r1_no_filing_severity_means_no_promotion(self):
        self.linked_rows(10)
        self.write_assets('  retro: {max_groups_per_day: 1}\n')
        self.cli('retro-check', '--repo', 'demo-app', '--dispatch', '#8')
        self.assertIn('hold #7 for the next batch', self.cli('retro-check', '--repo', 'demo-app', '--dispatch', '#7'))

    def test_r1_retro_does_not_use_other_checkout_policy(self):
        self.filing_for_seven(range(2, 7))
        self.linked_rows(5)
        foreign = self.root / 'foreign'
        foreign.mkdir()
        (foreign / 'AGENTS.md').write_text('## Orchestration\n- Repo-name: other-repo\n'
                                         '- Priority: {"default_reach":"skill", "thresholds":{"P1":8}}\n')
        self.write_assets('  retro: {max_groups_per_day: 1}\n')
        self.cli('retro-check', '--repo', 'demo-app', '--dispatch', '#8')
        out = self.cli('retro-check', '--repo', 'demo-app', '--repo-dir', str(foreign), '--dispatch', '#7')
        self.assertIn('hold #7 for the next batch', out)

    def test_r1_qualified_retro_issue_does_not_use_same_named_other_repo_policy(self):
        import subprocess
        subprocess.run(['git', 'init', '-q', str(self.root)], check=True)
        subprocess.run(['git', '-C', str(self.root), 'remote', 'add', 'origin', 'https://github.com/owner/demo-app.git'], check=True)
        (self.root / 'AGENTS.md').write_text('## Orchestration\n- Repo-name: demo-app\n'
                                          '- Priority: {"default_reach":"skill", "thresholds":{"P1":8}}\n')
        self.seed({'event': 'filing', 'repo': 'demo-app', 'ref': 'group', 'issue': 'other-demo-app#7',
                   'severity': 'P3', 'rows': [], 'ts': _hours_ago(6)})
        self.seed(*({'event': 'friction', 'repo': 'demo-app', 'issue': 'other/demo-app#7', 'ref': f'worker-{n}',
                     'ts': _hours_ago(n + 1), 'severity': 'P3'} for n in range(5)))
        self.write_assets('  retro: {max_groups_per_day: 1}\n')
        self.cli('retro-check', '--repo', 'demo-app', '--dispatch', '#8')
        out = self.cli('retro-check', '--repo', 'demo-app', '--dispatch', 'other/demo-app#7')
        self.assertIn('hold other-demo-app#7 for the next batch', out)

    def test_r1_qualified_issue_promotion_uses_linked_ledger_rows(self):
        self.seed({'event': 'filing', 'repo': 'demo-app', 'ref': 'group', 'issue': 'demo-demo-app#7',
                   'severity': 'P3', 'rows': list(range(2, 12)), 'ts': _hours_ago(12)})
        self.seed(*({'event': 'friction', 'repo': 'demo-app', 'issue': 'demo/demo-app#7',
                     'ref': f'worker-{n}', 'ts': _hours_ago(n + 1), 'severity': 'P3'} for n in range(10)))
        self.write_assets('  retro: {max_groups_per_day: 1}\n')
        self.cli('retro-check', '--repo', 'demo-app', '--dispatch', '#8')
        self.assertIn('exempt from the daily cap', self.cli('retro-check', '--repo', 'demo-app', '--dispatch', 'demo/demo-app#7'))

    def test_r1_disabled_repo_policy_keeps_legacy_missing_ref_advice(self):
        import subprocess
        subprocess.run(['git', 'init', '-q', str(self.root)], check=True)
        subprocess.run(['git', '-C', str(self.root), 'remote', 'add', 'origin', 'https://github.com/demo/demo-app.git'], check=True)
        (self.root / 'AGENTS.md').write_text('## Orchestration\n- Repo-name: demo-app\n- Priority: {"enabled":false}\n')
        self.seed({'event': 'friction', 'repo': 'demo-app', 'issue': 'demo/demo-app#7',
                   'ref': 'PR-7', 'ts': CLI_NOW})
        out = self.cli('backlog', '--repo', 'demo/demo-app', '--repo-dir', str(self.root), '--full')
        self.assertIn('board --reconcile --forge-repo demo/demo-app', out)

    def test_r1_backlog_names_unreadable_plan_and_recovery(self):
        (self.plans / 'bad.md').mkdir()
        out = self.cli('backlog', '--repo', 'demo-app', want=1)
        self.assertIn('bad.md', out)
        self.assertIn('restore access', out)
        self.assertIn('rerun orch.py backlog', out)

    def test_r1_explicit_unreadable_plan_has_recovery_command(self):
        (self.plans / 'bad.md').mkdir()
        out = self.cli('backlog', '--repo', 'demo-app', '--plan', 'bad', want=1)
        self.assertIn('bad.md', out)
        self.assertIn('restore access', out)
        self.assertIn('rerun orch.py backlog', out)

    def test_r2_unfiled_log_issue_rows_cannot_exempt(self):
        self.filing_for_seven()
        self.write_assets('  retro: {max_groups_per_day: 1}\n')
        for i in range(12):
            self.cli('log', '--event', 'friction', '--repo', 'demo-app', '--ref', f'PR-{i}',
                     '--issue', '#7', '--category', 'automated-checks', '--severity', 'P3', '--note', f'n{i}')
        self.cli('retro-check', '--repo', 'demo-app', '--dispatch', '#8')
        out = self.cli('retro-check', '--repo', 'demo-app', '--dispatch', '#7')
        self.assertIn('hold #7 for the next batch', out)
        self.assertEqual(self.rows()[-1]['severity'], 'P3')

    def test_r2_duplicate_filed_rows_with_same_ref_count_once(self):
        self.seed({'event': 'filing', 'repo': 'demo-app', 'ref': 'group', 'issue': '#7',
                   'severity': 'P3', 'rows': list(range(2, 14)), 'ts': _hours_ago(14)})
        self.seed(*({'event': 'friction', 'repo': 'demo-app', 'issue': '#7', 'ref': 'PR-1',
                     'severity': 'P3', 'ts': _hours_ago(n + 1)} for n in range(12)))
        self.write_assets('  retro: {max_groups_per_day: 1}\n')
        self.cli('retro-check', '--repo', 'demo-app', '--dispatch', '#8')
        self.assertIn('hold #7 for the next batch', self.cli('retro-check', '--repo', 'demo-app', '--dispatch', '#7'))

    def test_r2_advisory_is_informational_without_update_command(self):
        self.plan()
        self.cache('Priority: P3\nReach: skill\nRecurs: by-design\nEffort: S')
        out = self.cli('board')
        self.assertIn('note: priority: demo/demo-app#7 | filed P3 | effective P2', out)
        self.assertNotIn('gh issue edit', out)

    def test_r2_more_advisory_names_runnable_backlog_command(self):
        rows = ''.join(f'| {n} | Task {n} | pending | #{n} | no | | | |\n' for n in range(1, 8))
        (self.plans / 'priority.md').write_text('# Roadmap\n\n## Current state\nRepo: demo/demo-app\n\n'
            '| ID | Item | State | PR / issue | Needs owner | After | Note | Threads |\n'
            '|---|---|---|---|---|---|---|---|\n' + rows)
        (self.root / '.forge-states.json').write_text(json.dumps({'demo/demo-app': {
            str(n): {'state': 'open', 'ts': CLI_NOW, 'priority_fields': {
                'priority': 'p3', 'reach': 'skill', 'recurs': 'by-design', 'effort': 's'}} for n in range(1, 8)}}))
        out = self.cli('board')
        self.assertIn('+4 more (run orch.py backlog --repo demo/demo-app', out)

    def test_r2_disabled_unreadable_plan_matches_base(self):
        (self.plans / 'bad.md').mkdir()
        self.write_assets('  priority: {enabled: false}\n')
        expected = 'note: unable to read backlog evidence; check access to the assets, plans and ledger\naction: none\n'
        self.assertEqual(self.cli('backlog', '--repo', 'demo-app', want=1), expected)
        self.assertEqual(self.cli('backlog', '--repo', 'demo-app', '--plan', 'bad', want=1), expected)

    def test_r2_promoted_hold_records_factors(self):
        self.seed({'event': 'filing', 'repo': 'demo-app', 'ref': 'group', 'issue': '#7',
                   'severity': 'P3', 'rows': [2, 3, 4], 'ts': _hours_ago(5)})
        self.linked_rows(3)
        self.write_assets('  retro: {max_groups_per_day: 1}\n')
        self.cli('retro-check', '--repo', 'demo-app', '--dispatch', '#8')
        self.assertIn('hold #7 for the next batch', self.cli('retro-check', '--repo', 'demo-app', '--dispatch', '#7'))
        row = self.rows()[-1]
        self.assertEqual(row['severity'], 'P2')
        self.assertEqual(row['promotion']['filed'], 'P3')
        self.assertEqual(row['promotion']['occurrences'], 3)

    def test_r2_disabled_repo_policy_unreadable_plan_matches_base(self):
        import subprocess
        subprocess.run(['git', 'init', '-q', str(self.root)], check=True)
        subprocess.run(['git', '-C', str(self.root), 'remote', 'add', 'origin', 'https://github.com/demo/demo-app.git'], check=True)
        (self.root / 'AGENTS.md').write_text('## Orchestration\n- Repo-name: demo-app\n- Priority: {"enabled":false}\n')
        (self.plans / 'bad.md').mkdir()
        expected = 'note: unable to read backlog evidence; check access to the assets, plans and ledger\naction: none\n'
        self.assertEqual(self.cli('backlog', '--repo', 'demo/demo-app', '--repo-dir', str(self.root), want=1), expected)
        self.assertEqual(self.cli('backlog', '--repo', 'demo/demo-app', '--repo-dir', str(self.root), '--plan', 'bad', want=1), expected)

    def test_r2_promoted_filed_distinct_rows_still_exempt(self):
        self.filing_for_seven(range(2, 12))
        self.linked_rows(10)
        self.write_assets('  retro: {max_groups_per_day: 1}\n')
        self.cli('retro-check', '--repo', 'demo-app', '--dispatch', '#8')
        self.assertIn('exempt from the daily cap', self.cli('retro-check', '--repo', 'demo-app', '--dispatch', '#7'))
        self.assertEqual(self.rows()[-1]['promotion']['occurrences'], 10)

    def test_r2_more_command_runs_with_its_reported_arguments(self):
        import shlex
        from tests._isolation import run_cli
        from tests._orch_test_support import ORCH
        rows = ''.join(f'| {n} | Task {n} | pending | #{n} | no | | | |\n' for n in range(1, 5))
        (self.plans / 'priority.md').write_text('# Roadmap\n\n## Current state\nRepo: demo/demo-app\n\n'
            '| ID | Item | State | PR / issue | Needs owner | After | Note | Threads |\n'
            '|---|---|---|---|---|---|---|---|\n' + rows)
        (self.root / '.forge-states.json').write_text(json.dumps({'demo/demo-app': {
            str(n): {'state': 'open', 'ts': CLI_NOW, 'priority_fields': {
                'priority': 'p3', 'reach': 'skill', 'recurs': 'by-design'}} for n in range(1, 5)}}))
        line = next(line for line in self.cli('board').splitlines() if 'more (run ' in line)
        args = shlex.split(line.split('(run ', 1)[1].removesuffix(')'))
        self.assertEqual(args[0], 'orch.py')
        result = run_cli(ORCH, *args[1:], cwd=self.root, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('#4:', result.stdout)
