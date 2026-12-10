import json
from pathlib import Path
import tempfile
import unittest

from tests._isolation import isolate_module, run_cli
from tests._orch_test_support import ORCH

setUpModule = isolate_module


class ProviderCasePolicy(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.assets = self.root / 'assets.yaml'

    def run_orch(self, *args, data=None):
        result = run_cli(ORCH, *args, '--assets', str(self.assets), '--now', '2026-11-20T21:00:00Z',
                         cwd=self.root, input=json.dumps(data) if data else None, capture_output=True, text=True)
        return result.returncode, result.stdout + result.stderr

    def write_assets(self, group, followup=False):
        policy = '    groups: [{name: blocked, models: [gemini-4-neon], policy: avoid}]\n' if group else '    policy: avoid\n'
        self.assets.write_text('providers:\n  - id: antigravity\n' + policy +
                               ('followups:\n  - kind: preferred-review\n    ref: PR-37\n    needs: "!anthropic/T4"\n' if followup else ''))

    def assert_policies(self, args, assertion, *, followup=False, data=None):
        for group in (False, True):
            with self.subTest(group=group):
                self.write_assets(group, followup)
                rc, out = self.run_orch(*args, data=data)
                assertion(rc, out)

    def test_select(self):
        self.assert_policies(('select', '--complexity', 'standard', '--risk', 'low', '--available', 'Antigravity:gemini-4-neon'),
                             lambda rc, out: self.assertNotEqual(rc, 0, out))

    def test_escalate(self):
        args = ('escalate', '--role', 'implementer', '--ref', 'PR-37', '--current', 'codex:gpt-6-2-sol@xhigh',
                '--cause', 'rework', '--complexity', 'standard', '--risk', 'low', '--available', 'codex:gpt-6-2-sol,Antigravity:gemini-4-neon')
        self.assert_policies(args, lambda rc, out: self.assertNotEqual(rc, 0, out))

    def test_defer(self):
        args = ('defer', '--ref', 'PR-37', '--role', 'implementer', '--complexity', 'standard', '--risk', 'low',
                '--available', 'Antigravity:gemini-4-neon')
        self.assert_policies(args, lambda rc, out: self.assertNotIn('dispatch Antigravity/', out))

    def test_followups(self):
        args = ('followups', '--due', '--available', 'Antigravity:gemini-4-neon')
        self.assert_policies(args, lambda rc, out: self.assertNotIn('followup due:', out), followup=True)

    def test_land_check(self):
        args = ('land-check', '--ref', 'PR-37', '--risk', 'high', '--repo', str(self.root), '--available', 'Antigravity:gemini-4-neon')
        self.assert_policies(args, lambda rc, out: self.assertNotIn('usable now', out), followup=True)

    def test_exhaust(self):
        args = ('exhaust', 'codex', 'hit limit; resets Nov 23, 3am (UTC)', '--complexity', 'standard', '--risk', 'low',
                '--available', 'Antigravity:gemini-4-neon', '--ref', 'PR-37')
        self.assert_policies(args, lambda rc, out: self.assertNotIn('dispatch Antigravity', out))

    def test_dispatch_check(self):
        args = ('--harness', 't3', 'dispatch-check', '--ref', 'PR-37', '--expected', 'Antigravity:gemini-4-neon@high', '--observed', '-')
        data = {'providerInstanceId': 'Antigravity', 'model': 'gemini-4-neon', 'options': {'reasoningEffort': 'high', 'serviceTier': 'default'}}
        self.assert_policies(args, lambda rc, out: self.assertIn('provider_policy', out), data=data)

    def test_check_rejects_case_duplicates(self):
        self.assets.write_text('providers:\n  - id: pool-a\n  - id: Pool-A\n')
        rc, out = self.run_orch('check')
        self.assertNotEqual(rc, 0, out)
        self.assertIn('duplicate canonical provider ID', out)
