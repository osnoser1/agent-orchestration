"""CLI coverage for review-round escalation history."""

import json
import shlex

from tests._isolation import isolate_module
from tests.test_retro_stack import RetroWorkspace

setUpModule = isolate_module


class ReviewEscalationTests(RetroWorkspace):
    def test_review_cap_takes_precedence_over_findings_escalation(self):
        for n in range(1, 4):
            rc, out = self.orch("review-round", "--repo", "app", "--ref", "PR-70", "--run-id", f"r{n}",
                                "--finding-class", "security", "--finding-class", "follow-up=10",
                                "--head", "a" * 40, "--reviewer", "pool-a:gpt-6-1-terra@high", "--implementer", "gpt-6-2-sol")
            self.assertEqual(rc, 0, out)
            if n < 3:
                self.assertNotIn("orch.py escalate", out)
            else:
                self.assertIn("action: run orch.py review-round --cap --ref PR-70", out)
                self.assertNotIn("orch.py escalate", out)

    def test_escalation_uses_selection_receipt_and_deduplicates_round_updates(self):
        rows = [dict(event="select", role="implementer", repo="app", ref="PR-74",
                     effective="pool-a:gpt-6-2-sol@medium"),
                dict(event="review-round", repo="app", ref="PR-74", run_id="r1", result="findings", implementer="gpt-6-2-sol",
                     finding_classes={"security": 1}),
                dict(event="review-round", repo="app", ref="PR-74", run_id="r1", result="findings", implementer="gpt-6-2-sol",
                     finding_classes={"security": 2})]
        self.ledger.write_text("".join(json.dumps(row) + "\n" for row in rows))
        rc, out = self.orch("review-round", "--repo", "app", "--ref", "PR-74", "--run-id", "r2",
                            "--finding-class", "security", "--head", "a" * 40,
                            "--reviewer", "pool-a:gpt-6-1-terra@high", "--implementer", "gpt-6-2-sol")
        self.assertEqual(rc, 0, out)
        self.assertIn("--current pool-a:gpt-6-2-sol@medium --cause findings --findings 3", out)

    def test_configured_threshold_and_redesign_print_escalation(self):
        self.assets.write_text("preferences: {escalation: {findings: 2}, review: {max_rounds: 10}}\n")
        for n in range(1, 3):
            rc, out = self.orch("review-round", "--repo", "app", "--ref", "PR-71", "--run-id", f"r{n}",
                                "--finding-class", "data-loss", "--head", "a" * 40,
                                "--reviewer", "pool-a:gpt-6-1-terra@high", "--implementer", "gpt-6-2-sol")
            self.assertEqual(rc, 0, out)
            self.assertEqual("--findings 2" in out, n == 2)
        rc, out = self.orch("review-round", "--repo", "app", "--ref", "PR-72", "--run-id", "r3",
                            "--result", "design-gap")
        self.assertEqual(rc, 0, out)
        self.assertIn("stop-and-redesign", out)
        self.assertIn("--cause rework", out)

    def test_escalate_derives_findings_and_explicit_count_wins(self):
        rows = [dict(event="review-round", repo="app", ref="PR-73", run_id="r1",
                     implementer="gpt-6-2-sol", finding_classes={"security": 2, "follow-up": 8}),
                dict(event="review-round", repo="app", ref="PR-73", run_id="r2",
                     implementer="other", finding_classes={"security": 7})]
        self.ledger.write_text("".join(json.dumps(row) + "\n" for row in rows))
        (self.root / "AGENTS.md").write_text("## Orchestration\n- Repo-name: app\n")
        args = ("escalate", "--role", "implementer", "--ref", "PR-73", "--current", "pool-a:gpt-6-2-sol@medium",
                "--cause", "findings", "--complexity", "standard", "--risk", "low",
                "--available", "pool-a:gpt-6-2-sol", "--dry-run")
        self.assertIn("findings below threshold: 2 < 3", self.orch(*args)[1])
        self.assertIn("findings below threshold: 1 < 3", self.orch(*args, "--findings", "1")[1])
        empty = list(args)
        empty[empty.index("PR-73")] = "PR-empty"
        self.assertIn("findings below threshold: 0 < 3", self.orch(*empty)[1])


    def test_repo_aliases_isolate_findings_for_both_commands(self):
        self.assets.write_text('preferences: {ledger: {repo_aliases: {old-app: app}}}\n')
        checkout = self.root / 'checkout'
        checkout.mkdir()
        (checkout / 'AGENTS.md').write_text('## Orchestration\n- Repo-name: app\n')
        rows = [dict(event='review-round', repo=repo, ref='PR-7', run_id=run, implementer='gpt-6-2-sol',
                     finding_classes={'security': count})
                for repo, run, count in [('other', 'foreign', 3), ('old-app', 'same', 1), ('app', 'same', 1)]]
        self.ledger.write_text(''.join(json.dumps(row) + '\n' for row in rows))
        identity = ('--head', 'a' * 40, '--reviewer', 'pool-a:gpt-6-1-terra@high', '--implementer', 'gpt-6-2-sol')
        rc, out = self.orch('review-round', '--repo', 'app', '--ref', 'PR-7', '--run-id', 'next',
                            '--finding-class', 'security', *identity)
        self.assertEqual(rc, 0, out)
        self.assertNotIn('orch.py escalate', out)
        args = ('escalate', '--role', 'implementer', '--ref', 'PR-7',
                '--current', 'pool-a:gpt-6-2-sol@medium', '--cause', 'findings', '--complexity', 'standard',
                '--risk', 'low', '--available', 'pool-a:gpt-6-2-sol', '--dry-run')
        self.assertIn('findings below threshold: 2 < 3', self.orch(*args, cwd=checkout)[1])

    def test_nonimplementer_findings_require_an_explicit_count(self):
        for role, extra in [('reviewer', ('--complexity', 'standard', '--risk', 'low', '--implementer', 'gpt-6-2-sol')),
                            ('orchestrator', ('--coordination', '2'))]:
            rc, out = self.orch('escalate', '--role', role, '--ref', 'PR-7', '--current',
                                'pool-a:gpt-6-2-sol@medium', '--cause', 'findings', '--available',
                                'pool-a:gpt-6-2-sol', *extra)
            self.assertEqual(rc, 1, out)
            self.assertIn('--findings N is required', out)

    def test_escalation_resets_findings_and_clean_does_not_escalate(self):
        checkout = self.root / 'checkout'
        checkout.mkdir()
        (checkout / 'AGENTS.md').write_text('## Orchestration\n- Repo-name: app\n')
        rows = [dict(event='review-round', repo='app', ref='PR-7', run_id='old', implementer='gpt-6-2-sol',
                     finding_classes={'security': 3}),
                dict(event='escalate', repo='app', ref='PR-7', role='implementer', cause='findings')]
        self.ledger.write_text(''.join(json.dumps(row) + '\n' for row in rows))
        identity = ('--head', 'a' * 40, '--reviewer', 'pool-a:gpt-6-1-terra@high', '--implementer', 'gpt-6-2-sol')
        rc, out = self.orch('review-round', '--repo', 'app', '--ref', 'PR-7', '--run-id', 'clean',
                            '--result', 'clean', *identity)
        self.assertEqual(rc, 0, out)
        self.assertNotIn('orch.py escalate', out)
        args = ('escalate', '--role', 'implementer', '--ref', 'PR-7', '--current',
                'pool-a:gpt-6-2-sol@high', '--cause', 'findings', '--complexity', 'standard', '--risk', 'low',
                '--available', 'pool-a:gpt-6-2-sol', '--dry-run')
        self.assertIn('findings below threshold: 0 < 3', self.orch(*args, cwd=checkout)[1])

    def test_findings_accumulate_again_after_escalation(self):
        self.assets.write_text("preferences: {review: {max_rounds: 4}}\n")
        checkout = self.root / 'checkout'
        checkout.mkdir()
        (checkout / 'AGENTS.md').write_text('## Orchestration\n- Repo-name: app\n')
        rows = [dict(event='review-round', repo='app', ref='PR-9', run_id='old', implementer='gpt-6-2-sol',
                     finding_classes={'security': 5}),
                dict(event='escalate', repo='app', ref='PR-9', role='implementer'),
                dict(event='review-round', repo='app', ref='PR-9', run_id='new', implementer='gpt-6-2-sol',
                     finding_classes={'security': 2})]
        self.ledger.write_text(''.join(json.dumps(row) + '\n' for row in rows))
        args = ('escalate', '--role', 'implementer', '--ref', 'PR-9', '--current', 'pool-a:gpt-6-2-sol@high',
                '--cause', 'findings', '--complexity', 'standard', '--risk', 'low',
                '--available', 'pool-a:gpt-6-2-sol', '--dry-run')
        self.assertIn('findings below threshold: 2 < 3', self.orch(*args, cwd=checkout)[1])
        rc, out = self.orch('review-round', '--repo', 'app', '--ref', 'PR-9', '--run-id', 'latest',
                            '--finding-class', 'security', '--head', 'a' * 40,
                            '--reviewer', 'pool-a:gpt-6-1-terra@high', '--implementer', 'gpt-6-2-sol')
        self.assertEqual(rc, 0, out)
        self.assertIn('--cause findings --findings 3', out)

    def test_redesign_below_threshold_uses_rework(self):
        for result in ('design-gap', 'regression'):
            rc, out = self.orch('review-round', '--repo', 'app', '--ref', result, '--run-id', f'r-{result}',
                                '--result', result)
            self.assertEqual(rc, 0, out)
            self.assertIn('--cause rework', out)
            self.assertNotIn('--cause findings', out)

    def test_unattributed_findings_are_not_counted_by_either_command(self):
        checkout = self.root / 'checkout'
        checkout.mkdir()
        (checkout / 'AGENTS.md').write_text('## Orchestration\n- Repo-name: app\n')
        row = dict(event='review-round', repo='app', ref='PR-7', run_id='unknown', finding_classes={'security': 3})
        self.ledger.write_text(json.dumps(row) + '\n')
        rc, out = self.orch('review-round', '--repo', 'app', '--ref', 'PR-7', '--run-id', 'known',
                            '--finding-class', 'security')
        self.assertEqual(rc, 0, out)
        self.assertNotIn('orch.py escalate', out)
        args = ('escalate', '--role', 'implementer', '--ref', 'PR-7', '--current',
                'pool-a:gpt-6-2-sol@medium', '--cause', 'findings', '--complexity', 'standard', '--risk', 'low',
                '--available', 'pool-a:gpt-6-2-sol', '--dry-run')
        self.assertIn('findings below threshold: 0 < 3', self.orch(*args, cwd=checkout)[1])

    def test_printed_redesign_command_really_escalates(self):
        rc, out = self.orch('review-round', '--repo', 'app', '--ref', 'EX-1', '--run-id', 'r1',
                            '--result', 'design-gap')
        self.assertEqual(rc, 0, out)
        command = out.split('; run orch.py ', 1)[1].strip()
        for placeholder, value in (('<provider:model@effort>', 'pool-a:gpt-6-2-sol@medium'),
                                   ('<provider:model,...>', 'pool-a:gpt-6-2-sol'),
                                   ('<complexity>', 'standard'), ('<risk>', 'low')):
            command = command.replace(placeholder, value)
        rc, out = self.orch(*shlex.split(command), '--dry-run')
        self.assertEqual(rc, 0, out)
        self.assertIn('escalate: implementer', out)
        self.assertIn('switch the implementer', out)

    def test_clean_does_not_print_escalation_even_above_threshold(self):
        row = dict(event='review-round', repo='app', ref='PR-8', run_id='old', implementer='gpt-6-2-sol',
                   finding_classes={'security': 3})
        self.ledger.write_text(json.dumps(row) + '\n')
        rc, out = self.orch('review-round', '--repo', 'app', '--ref', 'PR-8', '--run-id', 'clean',
                            '--result', 'clean', '--head', 'a' * 40, '--reviewer', 'pool-a:gpt-6-1-terra@high',
                            '--implementer', 'gpt-6-2-sol')
        self.assertEqual(rc, 0, out)
        self.assertNotIn('orch.py escalate', out)
