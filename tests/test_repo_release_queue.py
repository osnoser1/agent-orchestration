"""Exercise queued publication using a local bare remote and a simulated GitHub API."""

import json
from pathlib import Path
import unittest

from tests import test_repo
from tests._isolation import isolate_module
from tests.test_repo import git, repo, write

setUpModule = isolate_module


class TestQueuedRelease(unittest.TestCase):
    prepare = test_repo.TestRelease.prepare
    run_release = test_repo.TestRelease.run_release

    def test_queue_publication_serializes_same_clone_invocations(self):
        root, _ = self.prepare(fragments=((repo.FIX_FRAGMENT_PATH, repo.FIX_FRAGMENT),))
        lock = Path(root, ".git", "orchestration-release.lock")
        with repo.repo_release.load_orch()._file_lock(lock):
            rc, lines, calls = self.run_release(root, True, queue=lambda argv: None)
        self.assertEqual(rc, 0, lines)
        self.assertIn("already running in this clone", lines[-1])
        self.assertFalse(any(call[:2] == ("git", "push") for call in calls))

    def queue_status(self, root, *, branch="release/v1.0.1", state="OPEN", merged=None, removal=None):
        head = git(root, "ls-remote", "--heads", "origin", f"refs/heads/{branch}").split()[0]
        return {"id": "PR-id", "state": state, "headRefOid": head, "headRefName": branch,
                "baseRefName": "trunk", "isCrossRepository": False, "mergeStateStatus": "CLEAN",
                "mergeCommit": {"oid": merged} if merged else None, "mergeQueueEntry": None,
                "timelineItems": {"nodes": [{"reason": removal}] if removal else []}}

    def test_queue_waits_for_checks_enqueues_exact_head_and_resumes_after_merge(self):
        root, remote = self.prepare(fragments=((repo.FIX_FRAGMENT_PATH, repo.FIX_FRAGMENT),))
        pr, published = {}, False
        check_status = (8, "checks pending")

        def queue(argv):
            nonlocal published
            if argv[:3] == ["gh", "api", "graphql"]:
                if "pullRequest(number:" in argv[6]:
                    return 0, json.dumps({"data": {"repository": {"pullRequest": pr or self.queue_status(root)}}})
                self.assertIn(f"head={self.queue_status(root)['headRefOid']}", argv)
                self.assertIn("expectedHeadOid", argv[6])
                return 0, json.dumps({"data": {"enqueuePullRequest": {"mergeQueueEntry": {"id": "entry"}}}})
            if argv[:3] == ["gh", "pr", "checks"]:
                return check_status
            if argv[:3] == ["gh", "release", "create"]:
                published = True
                return 0, ""
            if argv[:3] == ["gh", "release", "view"] and published:
                return 0, "already published"
            return None

        rc, lines, calls = self.run_release(root, True, queue=queue)
        self.assertEqual(rc, 0, lines)
        self.assertIn("waiting for required checks", lines[-1])
        self.assertFalse(any("enqueuePullRequest" in " ".join(call) for call in calls))
        check_status = (0, '[{"bucket": "pass"}]')
        rc, lines, calls = self.run_release(root, True, queue=queue)
        self.assertEqual(rc, 0, lines)
        self.assertIn("(queued)", lines[-1])
        self.assertFalse(any(call[:3] == ("gh", "pr", "create") for call in calls))
        pr.update(self.queue_status(root), mergeQueueEntry={"id": "entry"})
        rc, lines, calls = self.run_release(root, True, queue=queue)
        self.assertEqual(rc, 0, lines)
        self.assertFalse(any("enqueuePullRequest" in " ".join(call) for call in calls))

        local = git(root, "rev-parse", "HEAD").strip()
        git(root, "switch", "-q", "--detach", local)
        write(root, "changes/next.md", repo.FIX_FRAGMENT)
        git(root, "add", "-A")
        git(root, "commit", "-qm", "new fragment ahead")
        git(root, "fetch", "origin", "refs/heads/release/v1.0.1")
        git(root, "merge", "--squash", "FETCH_HEAD")
        git(root, "commit", "-qm", f"Release v1.0.1 (cut {local}) (#1)")
        merged = git(root, "rev-parse", "HEAD").strip()
        git(root, "push", "-q", "origin", "HEAD:trunk")
        git(root, "switch", "-q", "trunk")
        pr.update(self.queue_status(root, state="MERGED", merged=merged))
        rc, lines, _ = self.run_release(root, True, queue=queue)
        self.assertEqual(rc, 0, lines)
        self.assertEqual(git(remote, "rev-parse", "refs/tags/v1.0.1^{commit}").strip(), merged)
        self.assertEqual(sum("action:" in line for line in lines), 1, lines)
        rc, lines, calls = self.run_release(root, True, queue=queue)
        self.assertEqual(rc, 0, lines)
        self.assertFalse(any(call[:2] == ("git", "tag") or call[:3] in (
            ("gh", "release", "create"), ("gh", "pr", "create")
        ) for call in calls))

    def test_queue_recuts_only_when_base_advance_invalidates_the_release(self):
        root, remote = self.prepare(fragments=((repo.FIX_FRAGMENT_PATH, repo.FIX_FRAGMENT),))
        removal, old_closed = None, False

        def queue(argv):
            nonlocal old_closed
            if argv[:3] == ["gh", "api", "graphql"]:
                if "pullRequest(number:" in argv[6]:
                    branch = "release/v1.1.0" if "number=2" in argv else "release/v1.0.1"
                    status = self.queue_status(root, branch=branch, removal=removal if branch.endswith("1.0.1") else None)
                    return 0, json.dumps({"data": {"repository": {"pullRequest": status}}})
                return 0, json.dumps({"data": {"enqueuePullRequest": {"mergeQueueEntry": {"id": "entry"}}}})
            if argv[:3] == ["gh", "pr", "checks"]:
                return 0, '[{"bucket": "pass"}]'
            if argv[:3] == ["gh", "pr", "close"]:
                old_closed = True
                return 0, ""
            if argv[:3] == ["gh", "pr", "create"]:
                return 0, f"https://github.com/acme/widgets/pull/{2 if old_closed else 1}"
            return None

        rc, lines, _ = self.run_release(root, True, queue=queue)
        self.assertEqual(rc, 0, lines)
        removal = "failed_checks"
        write(root, "changes/ahead.md", repo.FIX_FRAGMENT)
        git(root, "add", "-A")
        git(root, "commit", "-qm", "carry forward another fragment")
        git(root, "push", "-q", "origin", "trunk")
        rc, lines, _ = self.run_release(root, True, queue=queue)
        self.assertEqual(rc, 1, lines)
        self.assertIn("inspect its merge-group checks", "\n".join(lines))
        self.assertFalse(old_closed)

        write(root, repo.FIX_FRAGMENT_PATH, repo.FIX_FRAGMENT.replace("bump: patch", "bump: minor"))
        git(root, "commit", "-qam", "base advanced across a release input")
        git(root, "push", "-q", "origin", "trunk")
        rc, lines, calls = self.run_release(root, True, queue=queue)
        self.assertEqual(rc, 0, lines)
        self.assertTrue(old_closed)
        self.assertIn("/pull/2 (queued)", lines[-1])
        self.assertEqual(git(remote, "branch", "--list", "release/v1.0.1"), "")
        target = git(remote, "rev-parse", "refs/heads/release/v1.1.0").strip()
        self.assertTrue(any(f"head={target}" in call for call in calls), calls)
