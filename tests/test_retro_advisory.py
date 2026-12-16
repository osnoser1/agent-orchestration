"""Retro advisories preserve the decisions of existing commands."""
import json

from tests._isolation import isolate_module
from tests._orch_test_support import _OrchCliFixture, _hours_ago
import tests.test_orch_retro as retro_fixtures
from tools.behaviour import fixture_checkout, fixture_env, fixture_target, fixture_git

setUpModule = isolate_module


class RetroAdvisory(_OrchCliFixture):
    def setUp(self):
        super().setUp()
        env = self.env = fixture_env(self.root)
        base, _ = fixture_checkout(self.root, env)
        fixture_target(self.root, env, base)
        (self.root / 'AGENTS.md').write_text('## Orchestration\n- Repo-name: demo-app\n- Review-signal: none\n')
        self.plan = self.plans / 'sample.md'
        self.plan.write_text('## Current state\n- Repo: acme/demo-app\n| ID | Item | State | Needs owner | PR / issue |\n|---|---|---|---|---|\n| work | Work | pending | no | |\n')

    def land(self):
        return self.cli('land-check', '--repo', str(self.root), '--repo-name', 'demo-app', '--ref', 'PR-1', '--risk', 'low')

    def done(self, *extra):
        return self.cli('item', 'sample', 'work', '--state', 'done', *extra, flags=('--assets', str(self.assets), '--now', '2026-11-20T21:00:00Z'))

    def test_land_and_item_due_and_not_due(self):
        self.assertNotIn('retro due', self.land())
        self.seed(retro_fixtures.friction(), retro_fixtures.friction(), retro_fixtures.friction())
        result = self.land()
        self.assertIn('advisory: retro due for demo-app (3 new friction row(s), 3 P3)', result)
        self.assertEqual(result.splitlines()[-1], 'action: land now')
        self.assertIn('retro due for demo-app', self.done())
        self.assertNotIn('retro due', self.done())

    def test_gap_running_and_linked_rows(self):
        self.seed(retro_fixtures.start(hours=1), {'event': 'retro', 'claim': 'c1', 'repo': 'demo-app', 'ts': _hours_ago(1)}, retro_fixtures.friction(), retro_fixtures.friction(), retro_fixtures.friction())
        self.assertNotIn('retro due', self.land())
        self.ledger.unlink()
        self.seed(retro_fixtures.friction(severity='P1'), retro_fixtures.start())
        self.assertNotIn('retro due', self.land())
        self.ledger.unlink()
        self.seed(retro_fixtures.friction(severity='P1'), retro_fixtures.filing(issue='acme/demo-app#1'))
        self.assertNotIn('retro due', self.land())

    def test_preferences_and_repo_override(self):
        self.seed(retro_fixtures.friction(severity='P1'))
        self.write_assets('  retro: {advise_on_land: false, advise_on_item_done: false}\n')
        self.assertNotIn('retro due', self.land())
        self.assertNotIn('retro due', self.done())
        self.plan.write_text(self.plan.read_text().replace('| done |', '| pending |'))
        with (self.root / 'AGENTS.md').open('a') as fh:
            fh.write('- Retro: {"advise_on_land": true, "advise_on_item_done": true}\n')
        env = self.env
        fixture_git(self.root, env, 'add', 'AGENTS.md')
        fixture_git(self.root, env, 'commit', '-m', 'set retro policy')
        fixture_target(self.root, env, fixture_git(self.root, env, 'rev-parse', 'HEAD'))
        fixture_git(self.root, env, 'commit', '--allow-empty', '-m', 'candidate')
        self.assertIn('retro due', self.land())
        self.assertIn('retro due', self.done())

    def test_json_preserves_advisory(self):
        self.seed(retro_fixtures.friction(severity='P1'))
        result = json.loads(self.done('--json'))
        self.assertIn('retro due', result['data']['advisory'])
