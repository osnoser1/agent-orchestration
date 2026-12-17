"""Branch and pull request guards, including offline behaviour diagnostics."""

from contextlib import redirect_stdout
from io import StringIO
import ast
import os
import shlex
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tests._isolation import isolate_module
from tests.test_repo import fixture_dir, git, git_fixture, repo, write

setUpModule = isolate_module


class TestCheckOutput(unittest.TestCase):
    def test_lint_action_follows_successful_check_with_warnings(self):
        def lint(*args, out, **kwargs):
            out("error: lint; action: fix the lint failure")
            return 1

        def check(*args, out, **kwargs):
            out("warning: check warning")
            out("ok: check passed")
            return 0

        output = StringIO()
        with patch.object(repo, "cmd_lint", lint), patch.object(repo, "cmd_check", check), redirect_stdout(output):
            self.assertEqual(repo.main(["check"]), 1)
        self.assertEqual(output.getvalue().splitlines(), [
            "warning: check warning", "error: lint; action: fix the lint failure",
        ])

    def test_lint_output_survives_check_exception(self):
        def lint(*args, out, **kwargs):
            out("error: lint; action: fix the lint failure")
            return 1

        output = StringIO()
        with patch.object(repo, "cmd_lint", lint), patch.object(
            repo, "cmd_check", side_effect=RuntimeError("check failed")
        ), redirect_stdout(output), self.assertRaisesRegex(RuntimeError, "check failed"):
            repo.main(["check"])
        self.assertTrue(output.getvalue().endswith("action: fix the lint failure\n"))


class TestKnobCoverage(unittest.TestCase):
    def test_check_names_preference_errors_in_new_script_modules(self):
        root = fixture_dir(self)
        source = "skills/agent-orchestration/scripts/commands/future.py"
        for expression, message in (
            ('core._preference(assets, "demo.missing")', "unregistered preference demo.missing"),
            ('_preference(assets, "demo.missing")', "unregistered preference demo.missing"),
            ("core._preference(assets, key)", "pass a literal key to _preference"),
            ('core._preference_value(assets, "demo.limit")', "use the registered _preference accessor"),
            ('assets["preferences"]', "read assets preferences through _preference"),
        ):
            with self.subTest(expression=expression):
                write(root, source, f"def read(assets, core, key):\n    return {expression}\n")
                self.assertEqual(repo.run_checks(root).errors, [f"knobs: {source}:2: {message}"])

        base = "skills/agent-orchestration/scripts/orch.py"
        alias = "skills/agent-orchestration/scripts/commands/future.py"
        for assignment in ("PREFERENCE_KEYS = REGISTRY", "PREFERENCE_KEYS = registry.PREFERENCE_KEYS"):
            with self.subTest(assignment=assignment):
                write(root, alias, assignment + "\n")
                self.assertEqual(repo.run_checks(root).errors, [])

        write(root, alias, 'PREFERENCE_KEYS = ("demo.limit",)\n')
        errors = repo.run_checks(root).errors
        self.assertEqual(len(errors), 1)
        self.assertIn("must have exactly one literal definition", errors[0])
        self.assertIn(f"{alias}:1", errors[0])
        self.assertIn(f"{base}:", errors[0])


    def test_only_harness_assets_initializer_can_read_raw_preferences(self):
        root = fixture_dir(self)
        source = "skills/agent-orchestration/scripts/orch_harness.py"
        write(root, source, 'class HarnessAssets:\n'
              '    def __init__(self):\n        self["preferences"] = {}\n'
              '    def read(self):\n        return self["preferences"]\n')
        self.assertEqual(repo.run_checks(root).errors, [
            f"knobs: {source}:5: read assets preferences through _preference",
        ])

    def test_registry_counts_annotated_definition_and_rejects_augmentation(self):
        root = fixture_dir(self)
        source = "skills/agent-orchestration/scripts/commands/future.py"
        for assignment, expected in (
            ("PREFERENCE_KEYS: tuple", None),
            ('PREFERENCE_KEYS: tuple = ("demo.limit",)', "must have exactly one literal definition"),
            ('PREFERENCE_KEYS += ("demo.limit",)', "cannot use augmented assignment"),
        ):
            with self.subTest(assignment=assignment):
                write(root, source, assignment + "\n")
                errors = repo.run_checks(root).errors
                if expected:
                    self.assertEqual(len(errors), 1)
                    self.assertIn(expected, errors[0])
                    self.assertIn(f"{source}:1", errors[0])
                else:
                    self.assertEqual(errors, [])


    def test_registry_ignores_conditional_literal_redefinitions(self):
        root = fixture_dir(self)
        source = "skills/agent-orchestration/scripts/commands/future.py"
        for target in ("PREFERENCE_KEYS", "PREFERENCE_KEYS: tuple"):
            with self.subTest(target=target):
                write(root, source, f'if False:\n    {target} = ("demo.limit",)\n')
                self.assertEqual(repo.run_checks(root).errors, [])

    def test_registry_requires_a_top_level_definition(self):
        knobs = repo.load_repo_tool("repo_knobs")
        for target in ("PREFERENCE_KEYS", "PREFERENCE_KEYS: tuple"):
            with self.subTest(target=target):
                tree = ast.parse(f'if False:\n    {target} = ("demo.limit",)\n')
                with self.assertRaisesRegex(ValueError, "is missing PREFERENCE_KEYS"):
                    knobs.knob_registry({"registry.py": tree}, repo.ORCH_SCRIPTS, "PREFERENCE_KEYS")

    def test_registry_rejects_module_if_and_qualified_augmentation(self):
        root = fixture_dir(self)
        source = "skills/agent-orchestration/scripts/commands/future.py"
        for statement, line in (
            ('if enabled:\n    PREFERENCE_KEYS += ("demo.limit",)', 2),
            ('_core.PREFERENCE_KEYS += ("demo.limit",)', 1),
            ('if enabled:\n    pass\nelse:\n    _core.PREFERENCE_KEYS += ("demo.limit",)', 4),
        ):
            with self.subTest(statement=statement):
                write(root, source, statement + "\n")
                self.assertEqual(repo.run_checks(root).errors, [
                    f"knobs: cannot read preference or policy keys ({source}:{line}: PREFERENCE_KEYS cannot use augmented assignment)",
                ])


class TestBaseGuard(unittest.TestCase):
    COMPLETE_BODY = "## Generality\nAny provider.\n## Configurability\nFixed format.\n## Determinism\nCompare fragments.\n## Verification\nOffline checks passed.\n## Not verified\nNo gaps.\n"

    def guards(self, root, body=COMPLETE_BODY):
        errors = repo.run_checks(root, base="HEAD").errors
        git(root, "add", "-A")
        git(root, "commit", "-qm", "change")
        write(root, "body.md", body)
        lines = []
        rc = repo.cmd_check_pr(root, "HEAD~1", os.path.join(root, "body.md"), out=lines.append)
        return errors, rc, lines

    def test_pr_requires_verification_and_not_verified(self):
        body = self.COMPLETE_BODY
        self.assertEqual(list(repo.pr_body_errors(body)), [])
        for section, content in (("Verification", "Offline checks passed."), ("Not verified", "No gaps.")):
            with self.subTest(section=section):
                self.assertEqual(
                    list(repo.pr_body_errors(body.replace(f"## {section}\n{content}\n", ""))),
                    [f"expected one ## {section} section"],
                )
                self.assertEqual(
                    list(repo.pr_body_errors(body.replace(content, "<!-- Template guidance -->"))),
                    [f"fill in ## {section}"],
                )

    def test_comment_only_gate_edit_needs_no_friction(self):
        for friction in ("", "## Friction\n- none: no gate behaviour change\n"):
            with self.subTest(friction=friction):
                root = git_fixture(self)
                write(root, "tests/fixtures/happy-paths.json",
                      '{"workflows": [{"steps": {"dispatch": [{}]}}]}')
                write(root, "tools/happy-path-budgets.json", '{"default": 1, "overrides": {}}')
                write(root, repo.ORCH_CORE, "# Gate comnent.\n")
                git(root, "add", "-A")
                git(root, "commit", "-qm", "baseline for friction")
                write(root, repo.ORCH_CORE, "# Gate comment.\n")
                write(root, repo.FIX_FRAGMENT_PATH, repo.FIX_FRAGMENT)
                _, rc, lines = self.guards(root, self.COMPLETE_BODY + friction)
                self.assertEqual(rc, 0, lines)

    def test_skill_pr_accepts_the_template_suite_cpu_report(self):
        root = git_fixture(self)
        fixtures = "tests/fixtures/happy-paths.json"
        write(root, fixtures, '{"workflows": [{"steps": {"base-step": [{}]}}]}')
        write(root, "tools/happy-path-budgets.json", '{"default": 1, "overrides": {}}')
        git(root, "add", "-A")
        git(root, "commit", "-qm", "baseline for suite CPU report")
        write(root, fixtures, '{"workflows": [{"steps": {"base-step": [{}], "new-step": [{}]}}]}')
        repo._append(root, repo.SKILL_PATH + "SKILL.md", "\nDocument the new step.\n")
        write(root, repo.FIX_FRAGMENT_PATH, repo.FIX_FRAGMENT)

        template = Path(__file__).resolve().parents[1] / ".github/pull_request_template.md"
        body = template.read_text()
        for section, value in (
            ("Generality", "Any provider."), ("Configurability", "Uses existing settings."),
            ("Determinism", "Replay a fixed fixture."), ("Friction", "- new-step: 0 -> 1 | Record the receipt."),
            ("Verification", "Offline checks passed."), ("Not verified", "No gaps."),
        ):
            body = body.replace(f"## {section}\n", f"## {section}\n\n{value}\n", 1)
        guidance = "<!-- Report estimated suite CPU growth from the suite-cpu line in check --base output. -->"
        self.assertIn(guidance, body)
        body = body.replace(guidance, "- Estimated suite CPU: 0.0 s -> 1.2 s | One new test.")
        errors, rc, lines = self.guards(root, body)
        self.assertFalse(errors)
        self.assertEqual(rc, 0, lines)

    def test_budget_only_increase_needs_a_reason(self):
        root = git_fixture(self)
        write(root, "tests/fixtures/happy-paths.json", '{"workflows": [{"steps": {"decide": [{}]}}]}')
        budgets = "tools/happy-path-budgets.json"
        write(root, budgets, '{"default": 1, "overrides": {}}')
        git(root, "add", "-A")
        git(root, "commit", "-qm", "baseline budget")
        write(root, budgets, '{"default": 2, "overrides": {}}')
        _, rc, lines = self.guards(root, "## Friction\n- decide: 1 -> 1\n")
        self.assertEqual(rc, 1, lines)
        self.assertIn("state a reason in ## Friction for raising the decide budget from 1 to 2", "\n".join(lines))
        body = os.path.join(root, "body.md")
        Path(body).write_text("## Friction\n- decide: 1 -> 1 | Reserve a call for a receipt migration.\n")
        self.assertEqual(repo.cmd_check_pr(root, "HEAD~1", body, out=lines.append), 0, lines)

    def test_legacy_gate_paths_are_ignored_and_new_scenario_above_default_requires_reason(self):
        root = git_fixture(self)
        fixtures = "tests/fixtures/happy-paths.json"
        budgets = "tools/happy-path-budgets.json"
        write(root, fixtures, '{"workflows": [{"steps": {"decide": [{}]}}]}')
        write(root, budgets, '{"default": 1, "overrides": {}, "gate_paths": "unused"}')
        git(root, "add", "-A")
        git(root, "commit", "-qm", "baseline with custom gate path")
        write(root, "gate.py", "# updated gate")
        _, rc, lines = self.guards(root, "")
        self.assertEqual(rc, 0, lines)
        self.assertIn("ok: PR does not change the published skill", lines)
        write(root, fixtures, '{"workflows": [{"steps": {"decide": [{}], "new-step": [{}, {}]}}]}')
        write(root, budgets, '{"default": 1, "overrides": {"new-step": 2}}')
        _, rc, lines = self.guards(root, "## Friction\n- new-step: 0 -> 2\n")
        self.assertEqual(rc, 1, lines)
        self.assertIn("- new-step: 0 -> 2 | <reason>", lines)
        body = os.path.join(root, "body.md")
        Path(body).write_text("## Friction\n- new-step: 0 -> 2 | The second call records the receipt.\n")
        self.assertEqual(repo.cmd_check_pr(root, "HEAD~1", body, out=lines.append), 0, lines)

    def test_flag_and_retirement_require_only_affected_friction_rows(self):
        root = git_fixture(self)
        fixtures = "tests/fixtures/happy-paths.json"
        write(root, fixtures,
              '{"workflows": [{"steps": {"kept": [{}], "retired": [{}, {}], "flagged": [{"orch": ["land-check"]}]}}]}')
        write(root, "tools/happy-path-budgets.json", '{"default": 1, "overrides": {"retired": 2}}')
        git(root, "add", "-A")
        git(root, "commit", "-qm", "baseline with a scenario to retire")
        write(root, fixtures,
              '{"workflows": [{"steps": {"kept": [{"orch": ["check"]}], '
              '"flagged": [{"orch": ["land-check", "--receipt=run.json"]}]}}]}')
        write(root, "tools/happy-path-budgets.json", '{"default": 1, "overrides": {}}')
        _, rc, lines = self.guards(root, "")
        self.assertEqual(rc, 1, lines)
        self.assertEqual([line for line in lines if line.startswith("- ")],
                         ["- flagged: 1 -> 1 | <reason>", "- retired: 2 -> 0 | <reason>"])
        body = os.path.join(root, "body.md")
        rows = "## Friction\n- none: no gate behaviour change\n- flagged: 1 -> 1 | The gate needs the receipt.\n"
        Path(body).write_text(rows + "- retired: 2 -> 0\n")
        lines.clear()
        self.assertEqual(repo.cmd_check_pr(root, "HEAD~1", body, out=lines.append), 1, lines)
        self.assertIn("error: check-pr: state a reason in ## Friction for retiring retired", lines)
        self.assertIn("- retired: 2 -> 0 | <reason>", lines)
        self.assertNotIn("unknown or duplicate Friction scenario: none", "\n".join(lines))
        Path(body).write_text(rows + "- retired: 2 -> 0 | The gate was removed.\n")
        self.assertEqual(repo.cmd_check_pr(root, "HEAD~1", body, out=lines.append), 0, lines)

    def test_behaviour_names_each_malformed_json_file(self):
        behaviour = repo.load_behaviour()
        fixtures = {
            f"{behaviour.FIXTURES}/example.json": '{"id": "example"}',
            behaviour.HAPPY_PATHS: '{"workflows": [{"steps": {"current": [{}]}}]}',
            behaviour.BUDGETS: '{"default": 1, "overrides": {}}',
        }
        for broken in fixtures:
            with self.subTest(broken=broken), tempfile.TemporaryDirectory() as directory:
                for path, valid in fixtures.items():
                    write(directory, path, "{" if path == broken else valid)
                args = repo.build_parser().parse_args(["behaviour", "--root", directory])
                lines = []
                with patch.object(repo, "load_behaviour", return_value=behaviour), patch.object(
                    behaviour, "replay_case", return_value="pass"
                ):
                    self.assertEqual(repo.cmd_behaviour(args, out=lines.append), 1)
                self.assertIn(f"action: fix JSON in {broken} at line 1, column 2", lines[-1])

    def test_check_pr_points_to_broken_config(self):
        behaviour = repo.load_behaviour()
        for path, content, action in (
            (behaviour.BUDGETS, "{", f"fix JSON in {behaviour.BUDGETS}"),
            (behaviour.HAPPY_PATHS, "{", f"fix JSON in {behaviour.HAPPY_PATHS}"),
            (behaviour.BUDGETS, '{"default": 1, "overrides": {"retired": 1}}',
             f"remove overrides for unknown scenarios from {behaviour.BUDGETS}: retired"),
        ):
            with self.subTest(action=action):
                root = git_fixture(self)
                write(root, behaviour.HAPPY_PATHS, '{"workflows": [{"steps": {"current": [{}]}}]}')
                write(root, behaviour.BUDGETS, '{"default": 1, "overrides": {}}')
                git(root, "add", "-A")
                git(root, "commit", "-qm", "config")
                write(root, path, content)
                _, rc, lines = self.guards(root)
                self.assertEqual(rc, 1, lines)
                self.assertIn(f"action: {action}", lines[-1])

    def test_check_pr_names_deleted_configs(self):
        behaviour = repo.load_behaviour()
        for path in (behaviour.BUDGETS, behaviour.HAPPY_PATHS):
            with self.subTest(path=path):
                root = git_fixture(self)
                write(root, behaviour.HAPPY_PATHS, '{"workflows": [{"steps": {"current": [{}]}}]}')
                write(root, behaviour.BUDGETS, '{"default": 1, "overrides": {}}')
                git(root, "add", "-A")
                git(root, "commit", "-qm", "config")
                git(root, "rm", path)
                _, rc, lines = self.guards(root)
                self.assertEqual(rc, 1, lines)
                self.assertIn(f"action: restore {path} to check happy-path friction", lines[-1])

    def test_check_pr_names_revision_for_malformed_base_json(self):
        behaviour = repo.load_behaviour()
        root = git_fixture(self)
        write(root, behaviour.HAPPY_PATHS, '{"workflows": [{"steps": {"current": [{}]}}]}')
        write(root, behaviour.BUDGETS, "{")
        git(root, "add", "-A")
        git(root, "commit", "-qm", "broken base budgets")
        base = git(root, "rev-parse", "HEAD").strip()
        write(root, behaviour.BUDGETS, '{"default": 1, "overrides": {}}')
        _, rc, lines = self.guards(root)
        self.assertEqual(rc, 1, lines)
        self.assertIn(f"invalid JSON in {base}:{behaviour.BUDGETS}", lines[-2])
        self.assertIn(f"action: fix {behaviour.BUDGETS} on the base branch, then rebase", lines[-1])

    def test_check_pr_names_happy_paths_missing_only_at_merge_base(self):
        behaviour = repo.load_behaviour()
        root = git_fixture(self)
        write(root, behaviour.BUDGETS, '{"default": 1, "overrides": {}}')
        git(root, "add", "-A")
        git(root, "commit", "-qm", "base budgets without happy paths")
        base = git(root, "rev-parse", "HEAD").strip()
        write(root, behaviour.HAPPY_PATHS, '{"workflows": [{"steps": {"current": [{}]}}]}')
        _, rc, lines = self.guards(root)
        self.assertEqual(rc, 1, lines)
        self.assertIn(f"cannot read {base}:{behaviour.HAPPY_PATHS}", lines[-2])
        self.assertIn(f"action: fix {behaviour.HAPPY_PATHS} on the base branch, then rebase", lines[-1])

    def test_check_pr_missing_body_names_the_path_correction(self):
        root = git_fixture(self)
        repo._append(root, repo.SKILL_PATH + "SKILL.md", "\nSkill update.\n")
        write(root, repo.FIX_FRAGMENT_PATH, repo.FIX_FRAGMENT)
        git(root, "add", "-A")
        git(root, "commit", "-qm", "update skill")
        lines = []
        self.assertEqual(repo.cmd_check_pr(root, "HEAD~1", Path(root, "missing.md"), out=lines.append), 1)
        self.assertIn("error: check-pr: cannot read --body-file", lines)
        self.assertIn("pass an existing UTF-8 file to --body-file (correct the path in the command)", lines[-1])

    def test_retry_moves_long_action_detail_to_a_note(self):
        retries = repo.load_repo_tool("repo_retry")
        detail = "fix " + "long path/" * 40
        lines = []
        retries.emit_retry(lines.append, f"error: 1 problem(s); action: {detail}", "python3 tools/repo.py check")
        self.assertEqual(lines, [
            f"note: {detail}",
            "rerun: python3 tools/repo.py check",
            "error: 1 problem(s); action: address the details above and run the command above",
        ])

    def test_golden_diff_retry_preserves_root_and_full(self):
        for root in (repo.REPO_ROOT, "/repo path", "/" + "long path/" * 40):
            with self.subTest(root=root):
                lines = []
                self.assertEqual(repo.cmd_golden_diff(root, "bad-ref", lambda *_: (1, ""), out=lines.append, full=True), 1)
                command = lines[-2].removeprefix("rerun: ") if len(lines) == 3 else lines[-1].split(", then run ", 1)[-1]
                expected = ["git", "-C", root, "fetch", "origin", "&&", "python3", "tools/repo.py",
                            "golden-diff", "--base", "origin/main"]
                if root != repo.REPO_ROOT:
                    expected.append(f"--root={root}")
                self.assertEqual(shlex.split(command), expected + ["--full"])
                self.assertLessEqual(len(lines[-1]), 350)
                self.assertEqual(len(lines), 3 if root.startswith("/long path/") else 2)

    def test_check_pr_retry_keeps_quoted_arguments(self):
        lines = []
        self.assertEqual(repo.cmd_check_pr("/repo path", "topic", "my body.md", out=lines.append,
                                          run=lambda *_: (1, "")), 1)
        command = shlex.split(lines[-1].split(" and rerun ", 1)[1])
        self.assertEqual(command[:3], ["python3", "tools/repo.py", "check-pr"])
        args = repo.build_parser().parse_args(command[2:])
        self.assertEqual((args.root, args.base, args.body_file), ("/repo path", "topic", "my body.md"))

    def test_check_pr_retry_with_long_paths(self):
        for root, body in (
            ("/" + "root path/" * 40, "body.md"),
            (repo.REPO_ROOT, "/" + "body path/" * 40 + "it's.md"),
        ):
            with self.subTest(root=root, body=body):
                lines = []
                self.assertEqual(repo.cmd_check_pr(root, "topic", body, out=lines.append,
                                                  run=lambda *_: (1, ""), orch_line_warning=12, full=True), 1)
                self.assertLessEqual(len(lines[-1]), 350)
                command = shlex.split(next(line.removeprefix("rerun: ") for line in lines if line.startswith("rerun: ")))
                self.assertEqual(command[:3], ["python3", "tools/repo.py", "check-pr"])
                args = repo.build_parser().parse_args(command[2:])
                self.assertEqual((args.root, args.base, args.body_file), (root, "topic", body))
                self.assertEqual((args.orch_line_warning, args.full), (12, True))
                self.assertEqual(any(arg.startswith("--root=") for arg in command), root != repo.REPO_ROOT)

    def test_behaviour_ends_with_the_stale_override_edit(self):
        behaviour = repo.load_behaviour()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            write(root, behaviour.HAPPY_PATHS, '{"workflows": [{"steps": {"current": [{}]}}]}')
            write(root, behaviour.BUDGETS, '{"default": 1, "overrides": {"retired": 1}}')
            args = repo.build_parser().parse_args(["behaviour", "--root", directory])
            lines = []
            with patch.object(repo, "load_behaviour", return_value=behaviour), patch.object(
                behaviour, "replay", return_value=[]
            ):
                self.assertEqual(repo.cmd_behaviour(args, out=lines.append), 1)
        self.assertEqual(lines, [
            f"error: 1 problem(s); action: remove overrides for unknown scenarios from {behaviour.BUDGETS}: retired",
        ])

    def test_behaviour_reports_overage_slack_and_response_corrections(self):
        behaviour = repo.load_behaviour()
        args = repo.build_parser().parse_args(["behaviour"])
        lines = []
        outcomes = [
            ("over", 2, 1, "exceeds budget", False),
            ("slack", 1, 2, "below budget; unexpected response", True),
        ]
        with patch.object(repo, "load_behaviour", return_value=behaviour), patch.object(
            behaviour, "replay", return_value=[]
        ), patch.object(behaviour, "replay_happy_paths", return_value=outcomes):
            self.assertEqual(repo.cmd_behaviour(args, out=lines.append), 1)
        self.assertIn("shorten the path", lines[-1])
        self.assertIn("lower each unused budget", lines[-1])
        self.assertIn("restore the replay contract or update the fixtures", lines[-1])

    def test_checks_require_exactly_one_new_valid_fragment(self):
        cases = (
            ((), "found 0"),
            (((repo.FIX_FRAGMENT_PATH, repo.FIX_FRAGMENT),), None),
            (((repo.FIX_FRAGMENT_PATH, repo.FIX_FRAGMENT), ("changes/other.md", repo.FIX_FRAGMENT)), "found 2"),
            (((repo.FIX_FRAGMENT_PATH, repo.FIX_FRAGMENT.replace("patch", "tiny")),), "exactly one bump"),
            (((repo.FIX_FRAGMENT_PATH, repo.FIX_FRAGMENT.replace(repo.NO_ORCHESTRATOR_CHANGES, "- TODO")),), "changelog bullets"),
            ((("changes/nested/wrong.md", repo.FIX_FRAGMENT),), "branch-slug"),
        )
        for fragments, finding in cases:
            with self.subTest(fragments=fragments):
                root = git_fixture(self)
                repo._append(root, repo.SKILL_PATH + "SKILL.md", "\nSkill update.\n")
                for path, text in fragments:
                    write(root, path, text)
                errors, rc, lines = self.guards(root)
                if finding is None:
                    self.assertEqual(errors, [])
                    self.assertEqual(rc, 0, lines)
                else:
                    self.assertTrue(any(error.startswith("fragment:") and finding in error for error in errors), errors)
                    self.assertEqual(rc, 1, lines)
                    self.assertIn(finding, "\n".join(lines))

    def test_changelog_pointer_headings_in_committed_fragments(self):
        for section, valid in (("Harnesses", True), ("Missing heading", False)):
            with self.subTest(section=section):
                root = git_fixture(self)
                write(root, repo.FIX_FRAGMENT_PATH,
                      f"---\nbump: patch\n---\n\n- Dispatch: see harnesses.md under {section}.\n")
                errors, rc, lines = self.guards(root)
                if valid:
                    self.assertEqual(errors, [])
                    self.assertEqual(rc, 0, lines)
                else:
                    self.assertTrue(any("has no heading 'Missing heading'" in error for error in errors), errors)
                    self.assertEqual(rc, 1, lines)
                    self.assertIn("has no heading 'Missing heading'", "\n".join(lines))
                    self.assertIn(f"--body-file {root}/body.md", lines[-1])

    def test_existing_fragments_cannot_be_edited_or_removed(self):
        for remove in (True, False):
            with self.subTest(remove=remove):
                root = fixture_dir(self)
                write(root, repo.FIX_FRAGMENT_PATH, repo.FIX_FRAGMENT)
                repo._git_repo(root)
                if remove:
                    Path(root, repo.FIX_FRAGMENT_PATH).unlink()
                else:
                    repo._append(root, repo.FIX_FRAGMENT_PATH, "- Another note.\n")
                errors, rc, lines = self.guards(root)
                self.assertTrue(any("preserve existing fragments" in error for error in errors), errors)
                self.assertEqual(rc, 1, lines)

    def test_direct_version_and_changelog_edits_are_rejected_even_with_fragment(self):
        root = git_fixture(self)
        write(root, repo.FIX_FRAGMENT_PATH, repo.FIX_FRAGMENT)
        for path in (".claude-plugin/plugin.json", repo.SKILL_PATH + "SKILL.md"):
            repo._edit(root, path, "1.0.0", "1.0.1")
        repo._append(root, repo.CHANGELOG_PATH, "\n## 1.0.1\n\n- Hand-edited.\n")
        errors, rc, lines = self.guards(root)
        self.assertEqual(len(errors), 3, errors)
        self.assertEqual(rc, 1, lines)
        self.assertEqual(sum("updated by release" in line for line in lines), 3, lines)

    def test_archive_edits_are_release_owned(self):
        root = git_fixture(self)
        write(root, repo.FIX_FRAGMENT_PATH, repo.FIX_FRAGMENT)
        write(root, repo.SKILL_PATH + "references/changelog-archive-1.0.0.md", "## 1.0.0\n")
        errors, rc, lines = self.guards(root)
        self.assertTrue(any("updated by release" in error for error in errors), errors)
        self.assertEqual(rc, 1, lines)

    def test_committed_rotation_requires_the_exact_archive(self):
        for tamper in (False, True):
            with self.subTest(tamper=tamper):
                root = fixture_dir(self)
                write(root, "tools/lint-limits.json", '{"limits": {"skills/*/references/*.md": 8}}')
                write(root, repo.FIX_FRAGMENT_PATH, repo.FIX_FRAGMENT)
                repo._git_repo(root)
                _, files, removed = repo.release_plan(root, "HEAD")
                for path, content in files.items():
                    write(root, path, content)
                for path in removed:
                    Path(root, path).unlink()
                if tamper:
                    repo._append(root, repo.SKILL_PATH + "references/changelog-archive-1.0.0.md", "- Extra.\n")
                errors, rc, lines = self.guards(root, body="")
                self.assertEqual(bool(errors), tamper, errors)
                self.assertEqual(rc, int(tamper), lines)

    def test_exact_mechanical_release_skips_pr_body_but_tampering_fails(self):
        for tamper in (None, "extra-file", "version-file", "changelog", "fragment"):
            with self.subTest(tamper=tamper):
                root = fixture_dir(self)
                write(root, repo.FIX_FRAGMENT_PATH, repo.FIX_FRAGMENT)
                repo._git_repo(root)
                _, files, removed = repo.release_plan(root, "HEAD")
                for path, content in files.items():
                    write(root, path, content)
                for path in removed:
                    Path(root, path).unlink()
                if tamper == "extra-file":
                    write(root, "other.txt", "unexpected")
                elif tamper == "version-file":
                    repo._append(root, repo.SKILL_PATH + "SKILL.md", "\nUnexpected.\n")
                elif tamper == "changelog":
                    repo._append(root, repo.CHANGELOG_PATH, "\n- Unexpected.\n")
                elif tamper == "fragment":
                    write(root, repo.FIX_FRAGMENT_PATH, repo.FIX_FRAGMENT)
                errors, rc, lines = self.guards(root, body="")
                if tamper is None:
                    self.assertEqual(errors, [])
                    self.assertEqual(rc, 0, lines)
                    self.assertEqual(lines[-1], "ok: mechanical release matches the pending fragments")
                else:
                    self.assertTrue(errors)
                    self.assertEqual(rc, 1, lines)

    def test_renaming_a_guarded_file_still_needs_a_fragment(self):
        root = git_fixture(self)
        git(root, "mv", repo.SKILL_PATH + "references/harnesses.md", "moved.md")
        errors = repo.run_checks(root, base="HEAD").errors
        self.assertTrue(any(error.startswith("fragment:") and "exactly one" in error for error in errors), errors)

    def test_mechanical_pr_must_use_the_current_base(self):
        root = fixture_dir(self)
        write(root, repo.FIX_FRAGMENT_PATH, repo.FIX_FRAGMENT)
        repo._git_repo(root)
        git(root, "branch", "base")
        _, files, fragments = repo.release_plan(root, "HEAD")
        for path, content in files.items():
            write(root, path, content)
        for path in fragments:
            Path(root, path).unlink()
        git(root, "add", "-A")
        git(root, "commit", "-qm", "release")
        git(root, "branch", "release")
        git(root, "switch", "-q", "base")
        write(root, "changes/new.md", repo.FIX_FRAGMENT)
        git(root, "add", "-A")
        git(root, "commit", "-qm", "new pending fragment")
        git(root, "switch", "-q", "release")
        lines = []
        self.assertEqual(repo.cmd_check_pr(root, "base", "unused.md", out=lines.append), 1, lines)
        self.assertIn("the base advanced", "\n".join(lines))

    def test_git_failures_are_errors(self):
        root = git_fixture(self)
        for command in ("ls-files", "diff", "merge-base"):
            with self.subTest(command=command):
                def run(argv, cwd, command=command):
                    return (128, "fatal: boom") if argv[:2] == ["git", command] else repo.sh(argv, cwd)

                report = repo.run_checks(root, base="HEAD", run=run)
                self.assertTrue(any(error.startswith("version-git:") and "boom" in error for error in report.errors), report.errors)
                self.assertIn("run: git fetch", report.closing())
