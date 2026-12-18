"""Round-one regressions for one-call landing and its recovery commands."""

import json
import shlex
import sys
import unittest
from pathlib import Path

from tests._isolation import isolate_module, run_cli
from tests.test_behaviour import SKILL
from tests.test_landing_adapter_github import LandingAdapter as _Base

setUpModule = isolate_module

ISSUE = "forge.example/team/example#17"


def _status(head, **extra):
    status = dict(headRefOid=head, baseRefName="main", merged=False, closed=False,
                  mergeQueueEntry=None, timelineItems={"nodes": []}, closingIssuesReferences={
                      "nodes": [{"number": 17, "repository": {"nameWithOwner": "team/example"}}],
                      "pageInfo": {"hasNextPage": False, "endCursor": None}})
    status.update(extra)
    return status


def _removal(event_id, reason="failed_checks"):
    return {"__typename": "RemovedFromMergeQueueEvent", "id": event_id,
            "createdAt": "2026-01-03T00:00:00Z", "reason": reason,
            "beforeCommit": {"oid": "b" * 40}}


class Review844(_Base):
    def run_orch(self, *args):
        return run_cli(SKILL / "scripts/orch.py", *args, "--catalog", str(self.catalog),
                       cwd=self.root, env=self.env, capture_output=True, text=True)

    def one_call(self, *extra, ref=None, adapter="github", target=True):
        args = ["land-check", "--repo", str(self.checkout), "--ref", ref or self.ref, "--risk", "high"]
        if adapter:
            args += ["--adapter", adapter]
        if target:
            args += ["--target", self.ref]
        return self.run_orch(*args, "--operation", "merge", *extra)

    def enqueues(self):
        return self.github_calls.read_text().count("enqueuePullRequest(") if self.github_calls.exists() else 0

    def issue_ledger(self):
        self.ledger.write_text(self.ledger.read_text().replace(self.ref, ISSUE))

    @staticmethod
    def last(proc):
        return (proc.stdout.strip().splitlines() or [""])[-1]

    def test_due_retro_advised_for_one_call_queue(self):
        self.install_github_double()
        self.set_forge(pr_base=self.base, queue={"id": "Q"}, status=_status(self.head))
        with self.ledger.open("a") as ledger:
            ledger.write(json.dumps({"event": "friction", "repo": "example", "severity": "P1",
                                     "category": "navigation", "ref": "work"}) + "\n")
        result = self.one_call()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("advisory: retro due for example", result.stdout)
        self.assertEqual(self.last(result), "queued")

    def test_required_checks_policy_without_adapter_holds_one_call(self):
        self.set_base_policy(self.base_policy() + '- Retro lanes: {"default": "direct"}\n'
                             '- Retro land: required-checks\n')
        self.adopt_policy_tip()
        result = self.one_call(*self.range, adapter=None, target=False)
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertIn("held: no live forge adapter", self.last(result))
        self.assertIn("land-check", self.recovery(result))
        self.assertNotIn("--operation", self.recovery(result))

    def test_f1_settled_state_checks_admitted_reviewed_head(self):
        self.install_github_double()
        self.set_forge(pr_base=self.base, queue={"id": "Q"}, status=_status(self.head))
        self.assertEqual(self.last(self.one_call()), "queued")
        (self.checkout / "index.txt").write_text("unreviewed\n")
        self.git("commit", "-qam", "unreviewed change")
        moved = self.git("rev-parse", "HEAD")
        state = json.loads(self.forge.read_text())
        state.update(head=moved)
        state["status"].update(headRefOid=moved, mergeQueueEntry={"id": "E2"})
        self.set_forge(**state)
        queued = self.one_call()
        state["status"].update(merged=True, mergeQueueEntry=None)
        self.set_forge(**state)
        merged = self.one_call()
        for status, result in (("queued", queued), ("merged", merged)):
            self.assertEqual(result.returncode, 3, self.last(result))
            self.assertIn(f"held: {status} head {moved}", self.last(result))
            self.assertIn(f"--head {moved}", self.recovery(result))
        self.assertEqual(self.one_call("--retry-removed").returncode, 3)
        self.assertEqual(self.enqueues(), 1)

    def recovery(self, proc):
        return self.last(proc).split("; action: ", 1)[1]

    def run_recovery(self, proc):
        executable, *args = shlex.split(self.recovery(proc))
        self.assertEqual(executable, "orch.py")
        return self.run_orch(*args)

    def test_f1_executable_status_checks_reviewed_head(self):
        adapter = self.root / "status-adapter"
        adapter.write_text(f"#!{sys.executable}\n" + """
import json, sys
from pathlib import Path
request = json.load(sys.stdin)
forge = Path("forge.json")
state = json.loads(forge.read_text())
if request["operation"] == "read":
    print(json.dumps({k: v for k, v in state.items() if k != "status"}))
elif request["operation"] == "status":
    print(json.dumps(state["status"]))
elif request["operation"] == "queue":
    state["status"] = dict(status="pending", head=state["head"], base_ref=state["base_ref"])
    forge.write_text(json.dumps(state))
else:
    raise AssertionError(request)
""")
        adapter.chmod(0o700)
        self.set_forge(merge_queue=True, status={"status": "not admitted"})
        self.assertEqual(self.last(self.one_call(adapter=str(adapter))), "queued")
        for path in self.ledger.parent.glob("*.landing-*.json"):
            path.unlink()
        self.assertEqual(self.last(self.one_call(adapter=str(adapter))), "queued")
        state = json.loads(self.forge.read_text())
        state.update(head=self.base, status={"status": "merged", "head": self.base, "base_ref": "main"})
        self.set_forge(**state)
        result = self.one_call(adapter=str(adapter))
        self.assertEqual(result.returncode, 3)
        self.assertIn(f"held: merged head {self.base}", self.last(result))
        self.assertIn(f"--head {self.base}", self.recovery(result))

    def test_f2_forge_state_hold_points_to_write_receipt(self):
        state = self.root / "state.json"
        state.write_text(json.dumps(self.target))
        proc = self.one_call("--forge-state", str(state), adapter=None)
        self.assertEqual(proc.returncode, 3)
        self.assertIn("--write-receipt", self.recovery(proc))
        next_step = self.run_recovery(proc)
        self.assertEqual(next_step.returncode, 0, next_step.stderr + next_step.stdout)

    def test_f2_missing_target_hold_names_target(self):
        self.install_github_double()
        self.set_forge(pr_base=self.base, queue={"id": "Q"}, status=_status(self.head))
        proc = self.one_call(ref="PR-7", target=False)
        self.assertEqual(proc.returncode, 3)
        self.assertIn("--target", self.recovery(proc))
        self.assertEqual(self.last(self.run_recovery(proc)), "queued")

    def test_f2_adapter_without_status_points_to_receipt_route(self):
        proc = self.one_call(adapter=str(self.adapter))
        self.assertEqual(proc.returncode, 3)
        self.assertIn("--write-receipt", self.recovery(proc))
        next_step = self.run_recovery(proc)
        self.assertEqual(next_step.returncode, 0, next_step.stderr + next_step.stdout)

    def test_f3_manual_route_clear_followup_does_not_crash(self):
        assets = Path(self.env["AGENT_ORCHESTRATION_ASSETS"])
        with assets.open("a") as stream:
            stream.write("followups: " + json.dumps([
                {"kind": "preferred-review", "ref": "current-task", "needs": "!family-a/T4"}]) + "\n")
        before = assets.read_bytes()
        proc = self.one_call("--clear-followup", "current-task", *self.range, adapter=None, target=False)
        self.assertNotIn("Traceback", proc.stderr, proc.stderr[-400:])
        self.assertEqual(proc.returncode, 3)
        self.assertEqual(assets.read_bytes(), before)
        self.assertIn("--clear-followup current-task", self.recovery(proc))
        self.assertNotIn("--operation", self.recovery(proc))

    def test_f4_removal_without_local_admission_is_reported(self):
        self.install_github_double()
        self.set_forge(pr_base=self.base, queue={"id": "Q"}, status=_status(self.head))
        self.assertEqual(self.last(self.one_call()), "queued")
        for path in set(self.ledger.parent.glob("*.landing-*.json")):
            path.unlink()
        state = json.loads(self.forge.read_text())
        state["status"].update(mergeQueueEntry=None, timelineItems={"nodes": [_removal("R1")]})
        self.set_forge(**state)
        proc = self.one_call()
        self.assertEqual(self.enqueues(), 1, self.last(proc))
        self.assertTrue(self.last(proc).startswith("held: removed from the merge queue"), self.last(proc))

    def test_github_reports_removal_with_a_merge_group_commit(self):
        self.install_github_double()
        self.set_forge(pr_base=self.base, queue={"id": "Q"}, status=_status(self.head))
        self.assertEqual(self.last(self.one_call()), "queued")
        state = json.loads(self.forge.read_text())
        state["status"].update(mergeQueueEntry=None, timelineItems={"nodes": [_removal("R1")]})
        self.set_forge(**state)
        result = self.one_call()
        self.assertTrue(self.last(result).startswith("held: removed from the merge queue: failed_checks"), self.last(result))
        self.assertEqual(self.enqueues(), 1)

    def test_github_ignores_removal_followed_by_a_head_update(self):
        self.install_github_double()
        for update in ("PullRequestCommit", "HeadRefForcePushedEvent"):
            with self.subTest(update=update):
                nodes = [{**_removal("R1"), "beforeCommit": None}, {"__typename": update}]
                self.set_forge(pr_base=self.base, queue={"id": "Q"}, status=_status(self.head, timelineItems={"nodes": nodes}))
                self.assertEqual(self.last(self.one_call()), "queued")

    def test_github_settles_reviewed_queued_or_merged_head_without_a_cache(self):
        self.install_github_double()
        self.issue_ledger()
        for status, fields in (("queued", {"mergeQueueEntry": {"id": "E"}}),
                               ("merged", {"closed": True, "merged": True})):
            with self.subTest(status=status):
                for path in self.ledger.parent.glob("*.landing-*.json"):
                    path.unlink()
                self.set_forge(pr_base=self.base, base=self.head if status == "merged" else self.base,
                               queue={"id": "Q"}, status=_status(self.head, **fields))
                result = self.one_call(ref=ISSUE)
                self.assertEqual((result.returncode, self.last(result)), (0, status), self.last(result))
        self.assertEqual(self.enqueues(), 0)

    def test_github_does_not_settle_a_review_for_the_same_head_on_another_range(self):
        self.install_github_double()
        previous = self.git("rev-parse", "HEAD~2")
        self.ledger.write_text(self.ledger.read_text().replace(self.base, previous))
        self.set_forge(pr_base=self.base, queue={"id": "Q"}, status=_status(self.head, closed=True, merged=True))
        result = self.one_call()
        self.assertEqual(result.returncode, 3, self.last(result))
        self.assertIn(f"held: merged head {self.head}", self.last(result))
        self.assertEqual(self.enqueues(), 0)

    def test_github_retry_does_not_acknowledge_a_later_removal(self):
        self.install_github_double()
        self.set_forge(pr_base=self.base, queue={"id": "Q"}, status=_status(self.head))
        self.assertEqual(self.last(self.one_call()), "queued")
        state = json.loads(self.forge.read_text())
        state["status"].update(mergeQueueEntry=None, timelineItems={
            "nodes": [{**_removal("R1"), "beforeCommit": None}]})
        self.set_forge(**state)
        held = self.one_call()
        self.assertEqual(held.returncode, 3)
        retry = shlex.split(self.recovery(held))[1:]
        self.assertEqual(retry[retry.index("--retry-removed") + 1], "R1")
        self.assertEqual(self.last(self.run_orch(*retry)), "queued")
        state["status"].update(timelineItems={"nodes": [{**_removal("R2", "CI failed again"), "beforeCommit": None}]})
        self.set_forge(**state)
        check = self.run_orch(*retry)
        self.assertIn("CI failed again", self.last(check))
        self.assertEqual(self.enqueues(), 2)

    def test_f5_malformed_linked_issues_hold(self):
        adapter = self.root / "adapter2"
        adapter.write_text(f"#!{sys.executable}\n" + """
import json, sys
from pathlib import Path
request = json.load(sys.stdin)
target = json.loads(Path("forge.json").read_text())
if request["operation"] == "read":
    print(json.dumps(dict(target, linked_issues=[17])))
elif request["operation"] == "status":
    print(json.dumps({"status": "not admitted"}))
""")
        adapter.chmod(0o700)
        proc = self.one_call(adapter=str(adapter))
        self.assertNotIn("Traceback", proc.stderr, proc.stderr[-400:])
        self.assertEqual(proc.returncode, 3)
        self.assertIn("linked_issues", self.last(proc))
        self.assertIn(str(adapter), self.recovery(proc))

    def test_f6_one_call_key_cannot_prove_owner_rename(self):
        from tests._orch_test_support import orch
        new, old = "github.com/new-owner/example#7", "github.com/old-owner/example#7"
        receipt_key = orch._sibling_module("orch_landing_check")._github_receipt_key(orch, new)
        self.assertEqual(receipt_key(orch, old), new)
        one_call_key = orch._sibling_module("orch_forge").landing_ref_key(orch, new)
        self.assertEqual(one_call_key(old), new)
        self.ref = "github.com/team/example#7"
        self.git("remote", "set-url", "origin", "https://github.com/team/example.git")
        self.target.update(repo="github.com/team/example", target=self.ref)
        self.ledger.write_text(self.ledger.read_text().replace("forge.example/team/example#7", old))
        self.install_github_double(host="github.com")
        self.set_forge(pr_base=self.base, queue={"id": "Q"}, status=_status(self.head))
        self.assertIn("record scope", self.last(self.one_call()))
        self.assertEqual(self.enqueues(), 0)

    def test_ok_issue_review_for_other_head_does_not_transfer(self):
        self.install_github_double()
        self.issue_ledger()
        self.advance("pr b change")
        self.issue_ledger()
        self.set_forge(pr_base=self.base, head=self.head, queue={"id": "Q"}, status=_status(self.head))
        self.assertEqual(self.one_call(ref=ISSUE).returncode, 3)
        self.assertEqual(self.enqueues(), 0)

    def test_ok_same_family_issue_review_holds(self):
        self.install_github_double()
        rows = [json.loads(line) for line in self.ledger.read_text().splitlines()]
        self.ledger.write_text("".join(json.dumps(r) + "\n" for r in rows if r.get("event") != "review-round"))
        self.review("same", "pool-c", "engine-z")
        self.issue_ledger()
        self.set_forge(pr_base=self.base, queue={"id": "Q"}, status=_status(self.head))
        self.assertEqual(self.one_call(ref=ISSUE).returncode, 3)
        self.assertEqual(self.enqueues(), 0)

    def test_ok_issue_delta_without_its_base_review_holds(self):
        self.install_github_double()
        rows = [json.loads(line) for line in self.ledger.read_text().splitlines()]
        self.ledger.write_text("".join(json.dumps(r) + "\n" for r in rows if r.get("event") != "review-round"))
        h1 = self.head
        self.record("r1", h1, "--finding-class", "security", result="findings")
        self.advance("fix security finding")
        self.record("r2", self.head, "--delta-from", h1)
        self.issue_ledger()
        self.set_forge(pr_base=self.base, head=self.head, queue={"id": "Q"}, status=_status(self.head))
        self.assertEqual(self.one_call(ref=ISSUE).returncode, 3)
        self.assertEqual(self.enqueues(), 0)


def load_tests(loader, tests, pattern):
    return unittest.TestSuite(Review844(name) for name in sorted(dir(Review844))
                              if name.startswith(("test_f", "test_ok_", "test_github_")))
