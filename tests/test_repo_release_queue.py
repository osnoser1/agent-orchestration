"""Exercise queued publication using a local bare remote and a simulated GitHub API."""

import json
from pathlib import Path
import shlex
import unittest

from tests import test_repo
from tests._isolation import isolate_module
from tests.test_repo import git, repo, write

setUpModule = isolate_module
ADMITTED = "2026-12-14T00:00:00Z"
REMOVED = "2026-12-14T00:01:00Z"
READMITTED = "2026-12-14T00:02:00Z"
REMOVED_AGAIN = "2026-12-14T00:03:00Z"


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

    def queue_status(self, root, *, branch="release/v1.0.1", state="OPEN", merged=None, removal=None, removed_at=REMOVED):
        head = git(root, "ls-remote", "--heads", "origin", f"refs/heads/{branch}").split()[0]
        return {"id": "PR-id", "state": state, "headRefOid": head, "headRefName": branch,
                "baseRefName": "trunk", "isCrossRepository": False, "mergeStateStatus": "CLEAN",
                "mergeCommit": {"oid": merged} if merged else None, "mergeQueueEntry": None,
                "timelineItems": {"nodes": [{"reason": removal, "createdAt": removed_at}] if removal else []}}

    def admission(self, timestamp=ADMITTED):
        return 0, json.dumps({"data": {"enqueuePullRequest": {"mergeQueueEntry": {"id": "entry", "enqueuedAt": timestamp}}}})

    def test_queue_waits_for_checks_enqueues_exact_head_and_resumes_after_merge(self):
        root, remote = self.prepare(fragments=((repo.FIX_FRAGMENT_PATH, repo.FIX_FRAGMENT),))
        pr, published = {}, False
        check_status = (8, "checks pending")

        def queue(argv):
            nonlocal published
            if argv[:3] == ["gh", "api", "graphql"]:
                if "pullRequest(number:" in argv[6]:
                    status = pr or self.queue_status(root)
                    return 0, json.dumps({"data": {"repository": {"pullRequest": status}}})
                self.assertIn(f"head={self.queue_status(root)['headRefOid']}", argv)
                self.assertIn("expectedHeadOid", argv[6])
                return self.admission()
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
        pr.update(self.queue_status(root), mergeQueueEntry={"id": "entry", "enqueuedAt": ADMITTED})
        rc, lines, calls = self.run_release(root, True, queue=queue)
        self.assertEqual(rc, 0, lines)
        self.assertFalse(any("enqueuePullRequest" in " ".join(call) for call in calls))

        local = git(root, "rev-parse", "HEAD").strip()
        git(root, "switch", "-q", "--detach", local)
        write(root, "changes/next.md", repo.FIX_FRAGMENT.replace("bump: patch", "bump: minor"))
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
        self.assertIn("1 fragment(s) landed ahead (max bump: minor)", lines[-1])
        rc, lines, calls = self.run_release(root, True, queue=queue)
        self.assertEqual(rc, 0, lines)
        self.assertFalse(any(call[:2] == ("git", "tag") or call[:3] in (
            ("gh", "release", "create"), ("gh", "pr", "create")
        ) for call in calls))

    def test_unstable_release_enqueues_after_its_required_checks_pass(self):
        root, _ = self.prepare(fragments=((repo.FIX_FRAGMENT_PATH, repo.FIX_FRAGMENT),))

        def queue(argv):
            if argv[:3] == ["gh", "api", "graphql"]:
                status = {**self.queue_status(root), "mergeStateStatus": "UNSTABLE"}
                if "pullRequest(number:" in argv[6]:
                    return 0, json.dumps({"data": {"repository": {"pullRequest": status}}})
                self.assertIn(f"head={status['headRefOid']}", argv)
                self.assertIn("expectedHeadOid", argv[6])
                return self.admission()
            if argv[:3] == ["gh", "pr", "checks"]:
                return 0, '[{"bucket": "pass"}]'
            return None

        rc, lines, calls = self.run_release(root, True, queue=queue)
        self.assertEqual(rc, 0, lines)
        self.assertIn("(queued)", lines[-1])
        self.assertTrue(any("enqueuePullRequest" in " ".join(call) for call in calls))

    def test_release_waits_when_github_expects_a_required_check_not_yet_reported(self):
        root, _ = self.prepare(fragments=((repo.FIX_FRAGMENT_PATH, repo.FIX_FRAGMENT),))
        expected = True

        def queue(argv):
            if argv[:3] == ["gh", "api", "graphql"]:
                if "pullRequest(number:" in argv[6]:
                    return 0, json.dumps({"data": {"repository": {"pullRequest": self.queue_status(root)}}})
                if expected:
                    error = 'Pull request Required status check "validate" is expected.'
                    return 1, json.dumps({"data": {"enqueuePullRequest": None},
                                          "errors": [{"type": "UNPROCESSABLE", "message": error}]}) + "gh: " + error
                return self.admission()
            if argv[:3] == ["gh", "pr", "checks"]:
                return 0, '[{"bucket": "pass"}]'
            return None

        rc, lines, _ = self.run_release(root, True, queue=queue)
        self.assertEqual(rc, 0, lines)
        self.assertIn("waiting for required checks", lines[-1])
        expected = False
        rc, lines, _ = self.run_release(root, True, queue=queue)
        self.assertEqual(rc, 0, lines)
        self.assertIn("(queued)", lines[-1])

    def test_release_still_fails_on_other_enqueue_errors(self):
        root, _ = self.prepare(fragments=((repo.FIX_FRAGMENT_PATH, repo.FIX_FRAGMENT),))

        def queue(argv):
            if argv[:3] == ["gh", "api", "graphql"]:
                if "pullRequest(number:" in argv[6]:
                    return 0, json.dumps({"data": {"repository": {"pullRequest": self.queue_status(root)}}})
                return 1, "gh: Pull request is not mergeable"
            if argv[:3] == ["gh", "pr", "checks"]:
                return 0, '[{"bucket": "pass"}]'
            return None

        rc, lines, _ = self.run_release(root, True, queue=queue)
        self.assertNotEqual(rc, 0, lines)
        self.assertTrue(any("not mergeable" in line for line in lines), lines)

    def test_queue_recuts_only_when_base_advance_invalidates_the_release(self):
        root, remote = self.prepare(fragments=((repo.FIX_FRAGMENT_PATH, repo.FIX_FRAGMENT),))
        removal, old_closed = None, False
        removed_at = REMOVED

        def queue(argv):
            nonlocal old_closed
            if argv[:3] == ["gh", "api", "graphql"]:
                if "pullRequest(number:" in argv[6]:
                    branch = "release/v1.1.0" if "number=2" in argv else "release/v1.0.1"
                    status = self.queue_status(root, branch=branch, removal=removal if branch.endswith("1.0.1") else None,
                                               removed_at=removed_at)
                    return 0, json.dumps({"data": {"repository": {"pullRequest": status}}})
                return self.admission(READMITTED if removal == "failed_checks" else ADMITTED)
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
        self.assertEqual(rc, 0, lines)
        self.assertIn("(queued)", lines[-1])
        self.assertFalse(old_closed)

        write(root, repo.FIX_FRAGMENT_PATH, repo.FIX_FRAGMENT.replace("bump: patch", "bump: minor"))
        removed_at = REMOVED_AGAIN
        git(root, "commit", "-qam", "base advanced across a release input")
        git(root, "push", "-q", "origin", "trunk")
        rc, lines, calls = self.run_release(root, True, queue=queue)
        self.assertEqual(rc, 0, lines)
        self.assertTrue(old_closed)
        self.assertIn("/pull/2 (queued)", lines[-1])
        self.assertEqual(git(remote, "branch", "--list", "release/v1.0.1"), "")
        target = git(remote, "rev-parse", "refs/heads/release/v1.1.0").strip()
        self.assertTrue(any(f"head={target}" in call for call in calls), calls)

    def test_unrelated_check_ejection_retries_once_and_ignores_stale_events(self):
        root, _ = self.prepare(fragments=((repo.FIX_FRAGMENT_PATH, repo.FIX_FRAGMENT),))
        removed_at, admissions = "2026-11-01T00:00:00Z", []
        stale_entry = False

        def queue(argv):
            if argv[:3] == ["gh", "api", "graphql"]:
                if "pullRequest(number:" in argv[6]:
                    status = self.queue_status(root, removal="failed_checks", removed_at=removed_at)
                    if stale_entry:
                        status["mergeQueueEntry"] = {"id": "stale", "enqueuedAt": READMITTED}
                    return 0, json.dumps({"data": {"repository": {"pullRequest": status}}})
                head = self.queue_status(root)["headRefOid"]
                self.assertIn(f"head={head}", argv)
                admissions.append(head)
                return self.admission((ADMITTED, READMITTED, "2026-12-14T00:04:00Z")[len(admissions) - 1])
            if argv[:3] == ["gh", "pr", "checks"]:
                return 0, '[{"bucket": "pass"}]'
            return None

        for event, expected_count in ((removed_at, 1), (REMOVED, 2), (REMOVED, 2)):
            removed_at = event
            rc, lines, _ = self.run_release(root, True, queue=queue)
            self.assertEqual(rc, 0, lines)
            self.assertEqual(len(admissions), expected_count)
        removed_at = REMOVED_AGAIN
        rc, lines, _ = self.run_release(root, True, queue=queue)
        self.assertEqual(rc, 1, lines)
        self.assertIn("action: fix the cause, then rerun python3 tools/repo.py release --publish --wait-seconds 0", lines[-1])
        self.assertIn("to re-enqueue https://github.com/acme/widgets/pull/1", lines[-1])
        self.assertEqual(len(admissions), 2)

        repo._append(root, "README.md", "\nFix the merge-group check.\n")
        git(root, "commit", "-qam", "Fix the merge-group check")
        git(root, "push", "-q", "origin", "trunk")
        stale_entry = True
        rc, lines, _ = self.run_release(root, True, queue=queue)
        self.assertEqual(rc, 0, lines)
        self.assertEqual(len(admissions), 2)
        stale_entry = False
        rc, lines, calls = self.run_release(root, True, queue=queue)
        self.assertEqual(rc, 0, lines)
        self.assertIn("/pull/1 (queued)", lines[-1])
        self.assertEqual(len(admissions), 3)
        self.assertEqual(len(set(admissions)), 1)
        self.assertFalse(any(call[:3] in (("gh", "pr", "close"), ("gh", "pr", "create")) for call in calls))
        rc, lines, _ = self.run_release(root, True, queue=queue)
        self.assertEqual(rc, 0, lines)
        self.assertEqual(len(admissions), 3)

    def test_conflict_holds_until_explicit_rerun_then_recuts_after_base_advance(self):
        root, _ = self.prepare(fragments=((repo.FIX_FRAGMENT_PATH, repo.FIX_FRAGMENT),))
        conflict, retired = False, False

        def queue(argv):
            nonlocal retired
            if argv[:3] == ["gh", "api", "graphql"]:
                if "pullRequest(number:" in argv[6]:
                    original = "number=1" in argv
                    branch = "release/v1.0.1" if original else "release/v1.1.0"
                    status = self.queue_status(root, branch=branch, removal="conflict" if conflict and original else None)
                    return 0, json.dumps({"data": {"repository": {"pullRequest": status}}})
                return self.admission(READMITTED if retired else ADMITTED)
            if argv[:3] == ["gh", "pr", "checks"]:
                return 0, '[{"bucket": "pass"}]'
            if argv[:3] == ["gh", "pr", "close"]:
                retired = True
                return 0, ""
            if argv[:3] == ["gh", "pr", "create"]:
                return 0, f"https://github.com/acme/widgets/pull/{2 if retired else 1}"
            return None

        rc, lines, _ = self.run_release(root, True, queue=queue)
        self.assertEqual(rc, 0, lines)
        conflict = True
        rc, lines, _ = self.run_release(root, True, queue=queue)
        self.assertEqual(rc, 1, lines)
        self.assertIn("to re-enqueue https://github.com/acme/widgets/pull/1", lines[-1])
        self.assertNotIn("unset-all", lines[-1])
        self.assertFalse(retired)
        write(root, repo.FIX_FRAGMENT_PATH, repo.FIX_FRAGMENT.replace("bump: patch", "bump: minor"))
        git(root, "commit", "-qam", "Advance the default branch across a release input")
        git(root, "push", "-q", "origin", "trunk")
        rc, lines, _ = self.run_release(root, True, queue=queue)
        self.assertEqual(rc, 0, lines)
        self.assertTrue(retired)
        self.assertIn("/pull/2 (queued)", lines[-1])

    def test_closed_release_is_replaced_in_the_same_pass_from_the_verified_branch(self):
        root, _ = self.prepare(fragments=((repo.FIX_FRAGMENT_PATH, repo.FIX_FRAGMENT),))
        prs, closed, closed_all = [], False, False

        def queue(argv):
            if argv[:3] == ["gh", "pr", "create"]:
                prs.append(len(prs) + 1)
                return 0, f"https://github.com/acme/widgets/pull/{prs[-1]}"
            if argv[:3] == ["gh", "api", "graphql"]:
                if "pullRequest(number:" in argv[6]:
                    status = self.queue_status(root, state="CLOSED" if closed and ("number=1" in argv or closed_all) else "OPEN")
                    return 0, json.dumps({"data": {"repository": {"pullRequest": status}}})
                return self.admission()
            if argv[:3] == ["gh", "pr", "checks"]:
                return 0, '[{"bucket": "pass"}]'
            return None

        rc, lines, calls = self.run_release(root, True, queue=queue)
        self.assertEqual(rc, 0, lines)
        self.assertEqual(prs, [1])
        self.assertIn("/pull/1 (queued)", lines[-1])
        self.assertFalse(any(call[:3] == ("gh", "pr", "close") for call in calls))
        closed = True
        rc, lines, calls = self.run_release(root, True, queue=queue)
        self.assertEqual(rc, 0, lines)
        self.assertEqual(prs, [1, 2])
        self.assertIn("/pull/2 (queued)", lines[-1])
        self.assertEqual(sum("action:" in line for line in lines), 1, lines)

        closed_all = True
        rc, lines, calls = self.run_release(root, True, queue=queue)
        self.assertEqual(rc, 0, lines)
        self.assertEqual(prs, [1, 2, 3])
        self.assertIn("/pull/3 was closed again; action: rerun", lines[-1])
        self.assertFalse(any(call[:2] == ("git", "tag") for call in calls))

    def failed_release_queue(self, root, *, failing, state):
        """Fake gh where the required checks of the PRs listed in `failing` fail and `state` records the PRs it sees."""
        def queue(argv):
            if argv[:3] == ["gh", "api", "graphql"]:
                if "pullRequest(number:" in argv[6]:
                    number = int(argv[argv.index("number=1") if "number=1" in argv else argv.index("number=2")][-1])
                    branch = "release/v1.1.0" if state["recut"] and number == 2 else "release/v1.0.1"
                    status = self.queue_status(root, branch=branch, state="CLOSED" if number in state["closed"] else "OPEN")
                    status["mergeStateStatus"] = "BLOCKED" if number in failing else "CLEAN"
                    return 0, json.dumps({"data": {"repository": {"pullRequest": status}}})
                return self.admission()
            if argv[:3] == ["gh", "pr", "checks"]:
                number = int(argv[3].rsplit("/", 1)[1])
                return (1, '[{"bucket": "fail"}]') if number in failing else (0, '[{"bucket": "pass"}]')
            if argv[:3] == ["gh", "pr", "close"]:
                state["closed"].add(int(argv[3].rsplit("/", 1)[1]))
                return 0, ""
            if argv[:3] == ["gh", "pr", "create"]:
                state["created"] += 1
                return 0, f"https://github.com/acme/widgets/pull/{state['created']}"
            return None
        return queue

    def test_failed_check_after_the_base_advanced_replaces_the_release_in_one_pass(self):
        root, remote = self.prepare(fragments=((repo.FIX_FRAGMENT_PATH, repo.FIX_FRAGMENT),))
        state = {"closed": set(), "created": 0, "recut": False}
        queue = self.failed_release_queue(root, failing={1}, state=state)
        rc, lines, _ = self.run_release(root, True, queue=queue)
        self.assertEqual(rc, 0, lines)
        self.assertIn("/pull/1 (waiting for required checks", lines[-1])

        repo._append(root, "README.md", "\nFix the failing test on the default branch.\n")
        git(root, "commit", "-qam", "Fix the failing test")
        git(root, "push", "-q", "origin", "trunk")
        rc, lines, calls = self.run_release(root, True, queue=queue)
        self.assertEqual(rc, 0, lines)
        self.assertIn("/pull/2 (queued)", lines[-1])
        self.assertEqual(sum("action:" in line for line in lines), 1, lines)
        self.assertEqual(state["closed"], {1})
        self.assertIn(("gh", "pr", "close", "https://github.com/acme/widgets/pull/1"), calls)
        self.assertNotIn("--delete-branch", " ".join(" ".join(call) for call in calls if call[:3] == ("gh", "pr", "close")))
        self.assertTrue(git(remote, "branch", "--list", "release/v1.0.1").strip())

    def test_failed_check_after_the_base_advanced_across_release_inputs_recuts_in_one_pass(self):
        root, remote = self.prepare(fragments=((repo.FIX_FRAGMENT_PATH, repo.FIX_FRAGMENT),))
        state = {"closed": set(), "created": 0, "recut": True}
        queue = self.failed_release_queue(root, failing={1}, state=state)
        rc, lines, _ = self.run_release(root, True, queue=queue)
        self.assertEqual(rc, 0, lines)
        write(root, repo.FIX_FRAGMENT_PATH, repo.FIX_FRAGMENT.replace("bump: patch", "bump: minor"))
        git(root, "commit", "-qam", "Advance the default branch across a release input")
        git(root, "push", "-q", "origin", "trunk")
        rc, lines, calls = self.run_release(root, True, queue=queue)
        self.assertEqual(rc, 0, lines)
        self.assertIn("/pull/2 (queued)", lines[-1])
        self.assertEqual(state["closed"], {1})
        self.assertEqual(git(remote, "branch", "--list", "release/v1.0.1"), "")
        self.assertTrue(git(remote, "branch", "--list", "release/v1.1.0").strip())

    def test_failed_check_on_a_current_base_keeps_the_waiting_action_and_a_replacement_replaces_once_per_base(self):
        root, _ = self.prepare(fragments=((repo.FIX_FRAGMENT_PATH, repo.FIX_FRAGMENT),))
        state = {"closed": set(), "created": 0, "recut": False}
        queue = self.failed_release_queue(root, failing={1, 2, 3}, state=state)
        self.run_release(root, True, queue=queue)
        expected = (1, "/pull/1")
        for step in range(4):
            if step == 2:
                repo._append(root, "README.md", "\nAdvance the default branch.\n")
                git(root, "commit", "-qam", "Advance the default branch")
                git(root, "push", "-q", "origin", "trunk")
                expected = (2, "/pull/2")
            rc, lines, calls = self.run_release(root, True, queue=queue)
            self.assertEqual(rc, 0, lines)
            self.assertIn(f"{expected[1]} (waiting for required checks or queue admission); action: rerun", lines[-1])
            self.assertEqual(state["created"], expected[0])
            self.assertEqual(any(call[:3] == ("gh", "pr", "close") for call in calls), step == 2, step)
        self.assertEqual(state["closed"], {1})

    def test_competing_landed_release_gets_tagged_and_obsolete_state_is_cleared(self):
        root, remote = self.prepare(fragments=((repo.FIX_FRAGMENT_PATH, repo.FIX_FRAGMENT),))
        removal = None
        changed_head, published = False, False

        def queue(argv):
            nonlocal published
            if argv[:3] == ["gh", "api", "graphql"]:
                if "pullRequest(number:" in argv[6]:
                    status = self.queue_status(root, removal=removal)
                    if changed_head:
                        status["headRefOid"] = "0" * 40
                    return 0, json.dumps({"data": {"repository": {"pullRequest": status}}})
                return self.admission()
            if argv[:3] == ["gh", "pr", "checks"]:
                return 0, '[{"bucket": "pass"}]'
            if argv[:3] == ["gh", "pr", "close"]:
                return 0, ""
            if argv[:3] == ["gh", "release", "view"] and published:
                return 0, "already published"
            if argv[:3] == ["gh", "release", "create"]:
                published = True
                return 0, ""
            return None

        rc, lines, _ = self.run_release(root, True, queue=queue)
        self.assertEqual(rc, 0, lines)
        git(root, "fetch", "origin", "refs/heads/release/v1.0.1")
        git(root, "merge", "--squash", "FETCH_HEAD")
        git(root, "commit", "-qm", "A different PR releases v1.0.1")
        landed = git(root, "rev-parse", "HEAD").strip()
        git(root, "push", "-q", "origin", "trunk")
        removal = "failed_checks"
        changed_head = True
        rc, lines, calls = self.run_release(root, True, queue=queue)
        self.assertEqual(rc, 1, lines)
        self.assertIn("config --local --unset-all orchestration.activeRelease", lines[-1])
        self.assertEqual(git(remote, "rev-parse", "refs/tags/v1.0.1^{commit}").strip(), landed)
        self.assertFalse(any(call[:3] == ("gh", "pr", "close") for call in calls))

        changed_head = False
        rc, lines, calls = self.run_release(root, True, queue=queue)
        self.assertEqual(rc, 0, lines)
        self.assertIn("released v1.0.1", lines[-1])
        self.assertEqual(git(remote, "rev-parse", "refs/tags/v1.0.1^{commit}").strip(), landed)
        self.assertFalse(any(call[:3] == ("gh", "release", "create") for call in calls))
        rc, _ = repo.sh(["git", "config", "--local", "--get", "orchestration.activeRelease"], root)
        self.assertEqual(rc, 1)

    def test_saved_release_with_changed_head_names_the_reset_command(self):
        root, _ = self.prepare(fragments=((repo.FIX_FRAGMENT_PATH, repo.FIX_FRAGMENT),))
        closed = False

        def queue(argv):
            nonlocal closed
            if argv[:3] == ["gh", "api", "graphql"]:
                if "pullRequest(number:" in argv[6]:
                    status = self.queue_status(root)
                    if not closed:
                        status["headRefOid"] = "0" * 40
                    return 0, json.dumps({"data": {"repository": {"pullRequest": status}}})
                return self.admission()
            if argv[:3] == ["gh", "pr", "close"]:
                self.assertEqual(argv[3:], ["https://github.com/acme/widgets/pull/1", "--delete-branch"])
                git(root, "push", "-q", "origin", ":refs/heads/release/v1.0.1")
                closed = True
                return 0, ""
            if argv[:3] == ["gh", "pr", "create"] and closed:
                return 0, "https://github.com/acme/widgets/pull/2"
            if argv[:3] == ["gh", "pr", "checks"]:
                return 0, '[{"bucket": "pass"}]'
            return None

        rc, lines, calls = self.run_release(root, True, queue=queue)
        self.assertEqual(rc, 1, lines)
        self.assertIn("config --local --unset-all orchestration.activeRelease", lines[-1])
        self.assertIn(f"--root {root}", lines[-1])
        self.assertIn("release --publish --wait-seconds 0", lines[-1])
        self.assertFalse(any(call[:3] == ("gh", "pr", "close") for call in calls))
        self.assertIn("gh pr close https://github.com/acme/widgets/pull/1 --delete-branch", lines[-1])

        repo._append(root, "README.md", "\nAdvance the default branch.\n")
        git(root, "commit", "-qam", "Advance the default branch")
        git(root, "push", "-q", "origin", "trunk")
        cleanup, rerun = lines[-1].split("action: run ", 1)[1].split(", then rerun ")
        close, reset = [shlex.split(command) for command in cleanup.split(" && ")]
        self.assertEqual(queue(close), (0, ""))
        self.assertEqual(repo.sh(reset, root)[0], 0)
        self.assertEqual(shlex.split(rerun)[2:], ["release", "--publish", "--wait-seconds", "0", "--root", root])
        rc, lines, _ = self.run_release(root, True, queue=queue)
        self.assertEqual(rc, 0, lines)
        self.assertIn("/pull/2 (queued)", lines[-1])
