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
        (self.root / 'AGENTS.md').write_text('## Orchestration\n- Priority: {"default_reach":"skill"}\n')
        self.assertIn('skill', self.cli('backlog', '--repo', 'demo-app', '--repo-dir', str(self.root)))

    def test_board_advises_effective_priority_using_cached_observation(self):
        self.plan()
        self.cache('Priority: P3\nReach: repo\nEffort: M')
        self.seed(*({'event': 'friction', 'repo': 'demo-app', 'ts': _hours_ago(n),
                     'issue': '#7', 'ref': f'PR-{n}', 'severity': 'P3'} for n in (1, 2, 3)))
        out = self.cli('board')
        self.assertIn('effective P2', out)
        self.assertIn('gh issue edit', out)

    def test_effective_cap_exemption_and_disabled_behavior(self):
        self.plan()
        self.cache('Priority: P3\nReach: repo\nRecurs: by-design\nEffort: S')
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
