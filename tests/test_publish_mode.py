from pathlib import Path
import tempfile
import unittest

from tests._isolation import isolate_module, run_cli
from tests._orch_test_support import ORCH

setUpModule = isolate_module


class PublishModeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def run_policy(self, requirement):
        return run_cli(ORCH, 'policy', '--repo-dir', str(self.root), '--review-required', requirement,
                       capture_output=True, text=True)

    def test_defaults_and_override(self):
        for requirement, expected in [('yes', 'ready+hold'), ('no', 'queue-on-publish')]:
            result = self.run_policy(requirement)
            self.assertEqual(result.returncode, 0, result.stdout)
            self.assertIn(f'PUBLISH_MODE: {expected}', result.stdout)
        (self.root / 'AGENTS.md').write_text('## Orchestration\n- Publish-mode: draft+hold\n')
        for requirement in ('yes', 'no'):
            result = self.run_policy(requirement)
            self.assertEqual(result.returncode, 0, result.stdout)
            self.assertIn('PUBLISH_MODE: draft+hold', result.stdout)

    def test_invalid_policy_names_value_path_and_fix(self):
        (self.root / 'AGENTS.md').write_text('## Orchestration\n- Publish-mode: invalid\n')
        result = self.run_policy('yes')
        self.assertNotEqual(result.returncode, 0)
        for expected in ('invalid', 'AGENTS.md', 'action:', 'Publish-mode', 'policy --check'):
            self.assertIn(expected, result.stdout)
