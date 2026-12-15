"""Release weight refresh stays optional and is included in the verified PR."""

import json
from pathlib import Path
import unittest

from tests import test_repo
from tests._isolation import isolate_module
from tests.test_repo import git, repo, write

setUpModule = isolate_module


class ReleaseWeightsTest(unittest.TestCase):
    prepare = test_repo.TestRelease.prepare
    run_release = test_repo.TestRelease.run_release

    def exercise(self, case):
        root, remote = self.prepare(fragments=((repo.FIX_FRAGMENT_PATH, repo.FIX_FRAGMENT),))
        path = 'tools/suite-weights.json'
        write(root, path, json.dumps({'a': 1.0}))
        config = json.loads(Path(root, repo.VERSIONS_PATH).read_text())
        config['release'] = {'mode': 'pr', 'weight_shards': 1, 'weight_threshold_seconds': 0.5}
        write(root, repo.VERSIONS_PATH, json.dumps(config))
        git(root, 'add', path, repo.VERSIONS_PATH)
        git(root, 'commit', '-qm', 'prepare weights')
        git(root, 'push', '-q', 'origin', 'trunk')
        base = git(root, 'rev-parse', 'HEAD').strip()

        def stub(argv, cwd):
            if argv[:3] == ['gh', 'run', 'list']:
                if case == 'failure':
                    return 1, 'offline'
                return 0, json.dumps([] if case == 'no run' else [{'databaseId': 123, 'headSha': 'group'}])
            if argv[:2] == ['gh', 'api'] and 'commits/group' in argv[2]:
                return 0, json.dumps([base])
            if '--record-weights-from-ci' in argv:
                Path(cwd, path).write_text(json.dumps({'a': 1.1 if case == 'small' else 3.0}))
                return 0, 'recorded'
            return None

        rc, lines, calls = self.run_release(root, True, stub=stub)
        self.assertEqual(rc, 0, lines)
        release = git(remote, 'rev-parse', 'refs/heads/release/v1.0.1').strip()
        content = json.loads(git(remote, 'show', f'{release}:{path}'))
        body = next(call[-1] for call in calls if call[:3] == ('gh', 'pr', 'create'))
        if case == 'refresh':
            self.assertEqual(content, {'a': 3.0})
            self.assertIn('1.00s → 3.00s (+2.00s', body)
            self.assertTrue(repo.repo_release.mechanical_release(root, base,
                repo.repo_release.changed_paths(root, base, release, repo.sh), repo.sh, release))
        else:
            self.assertEqual(content, {'a': 1.0})
            self.assertTrue(any('suite weights refresh skipped' in line for line in lines), lines)
            self.assertNotIn('predicted max-shard', body)

    def test_refreshed_and_included(self):
        self.exercise('refresh')

    def test_no_green_run(self):
        self.exercise('no run')

    def test_under_threshold(self):
        self.exercise('small')

    def test_failure_does_not_block(self):
        self.exercise('failure')
