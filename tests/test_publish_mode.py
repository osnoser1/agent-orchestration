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

    def test_queue_override_when_review_required(self):
        (self.root / 'AGENTS.md').write_text('## Orchestration\n- Publish-mode: queue-on-publish\n')
        result = self.run_policy('yes')
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn('PUBLISH_MODE: ready+hold', result.stdout)
        self.assertIn('note:', result.stdout)
        self.assertIn('queue-on-publish', result.stdout)
        self.assertIn('PUBLISH_MODE: queue-on-publish', self.run_policy('no').stdout)

    def test_empty_and_duplicate_values_explain_repair(self):
        for policy, reason in [('- Publish-mode:\n', 'empty value'),
                               ('- Publish-mode: draft+hold\n- Publish-mode: ready+hold\n', 'duplicate policy key')]:
            with self.subTest(reason=reason):
                (self.root / 'AGENTS.md').write_text('## Orchestration\n' + policy)
                result = self.run_policy('yes')
                self.assertNotEqual(result.returncode, 0)
                for expected in (reason, 'AGENTS.md', 'action:', 'policy --check', str(self.root)):
                    self.assertIn(expected, result.stdout)
                self.assertNotIn('Traceback', result.stderr)
