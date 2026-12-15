from pathlib import Path
import sys
import unittest

ROOT = str(Path(__file__).resolve().parents[1])
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from tools.repo_added_comments import added_comments  # noqa: E402


class AddedCommentsTests(unittest.TestCase):
    def test_counts_and_whitespace(self):
        base = '# existing comment\nx = "# not a comment"\n'
        head = 'x = "# not a comment"\n# existing   comment\n# new comment\n# new comment\n'
        self.assertEqual(added_comments(base, head), ['# new comment', '# new comment'])

    def test_directives_are_exempt(self):
        head = ('#!/usr/bin/env python3\n# SPDX-License-Identifier: MIT\nx = 1  # noqa: F841\n# type: ignore\n# pragma: no cover\n'
                '# run-identity-exempt: snapshot change\n')
        self.assertEqual(added_comments('', head), [])

    def test_multiline_license_header(self):
        self.assertEqual(added_comments('', '# Copyright Example\n# Licensed under MIT\n# See LICENSE for details\nx = 1\n'), [])

    def test_comment_after_license_header_is_not_exempt(self):
        self.assertEqual(added_comments('# Copyright Example\n', '# Copyright Example\n\n# new comment\nx = 1\n'), ['# new comment'])

    def test_strings_are_not_comments(self):
        self.assertEqual(added_comments('', 'x = "# text"\ny = """# text"""\n'), [])

class AddedCommentsRepositoryTests(unittest.TestCase):
    def test_comparison_and_authorization_in_git_repository(self):
        import json
        import subprocess
        import tempfile

        from tools.repo_added_comments import check_added_comments
        from tools.repo_common import Report, sh

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            def git(*args):
                subprocess.run(['git', *args], cwd=root, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            git('init', '-q')
            git('config', 'user.email', 'test@example.invalid')
            git('config', 'user.name', 'Test')
            (root / 'sample.py').write_text('# old\n', encoding='utf-8')
            git('add', 'sample.py')
            git('commit', '-qm', 'base')
            (root / 'sample.py').write_text('# old\n# new\n', encoding='utf-8')
            report = Report()
            check_added_comments(root, report, 'HEAD', sh)
            self.assertIn('1 new comment', '\n'.join(report.render_compact()))
            fragment = root / 'tools/added-comments/sample.py.json'
            fragment.parent.mkdir(parents=True)
            fragment.write_text(json.dumps({'path': 'sample.py', 'request': '#123'}), encoding='utf-8')
            report = Report()
            check_added_comments(root, report, 'HEAD', sh)
            self.assertEqual(report.render_compact(), [])
            fragment.write_text(json.dumps({'path': 'sample.py', 'request': ''}), encoding='utf-8')
            report = Report()
            check_added_comments(root, report, 'HEAD', sh)
            self.assertIn('1 new comment', '\n'.join(report.render_compact()))
            git('reset', '--hard', '-q', 'HEAD')
            git('mv', 'sample.py', 'renamed.py')
            report = Report()
            check_added_comments(root, report, 'HEAD', sh)
            self.assertEqual(report.render_compact(), [])

    def test_untokenizable_file_does_not_hide_other_files(self):
        import subprocess
        import tempfile

        from tools.repo_added_comments import check_added_comments
        from tools.repo_common import Report, sh

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            def git(*args):
                subprocess.run(['git', *args], cwd=root, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            git('init', '-q')
            git('config', 'user.email', 'test@example.invalid')
            git('config', 'user.name', 'Test')
            (root / 'a_bad.py').write_text('x = 1\n', encoding='utf-8')
            (root / 'z_good.py').write_text('y = 1\n', encoding='utf-8')
            git('add', '.')
            git('commit', '-qm', 'base')
            (root / 'a_bad.py').write_text('def f(:\n    """unterminated\n', encoding='utf-8')
            (root / 'z_good.py').write_text('y = 1\n# new\n', encoding='utf-8')
            report = Report()
            check_added_comments(root, report, 'HEAD', sh)
            output = '\n'.join(report.render_compact())
            self.assertIn('a_bad.py: comparison failed', output)
            self.assertIn('z_good.py: 1 new comment', output)
