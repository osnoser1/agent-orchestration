"""Landing through the GitHub forge adapter."""

import json
import os
import sys
import unittest

from pathlib import Path

from tests._isolation import isolate_module
from tests._landing_adapter_fixture import LandingAdapterFixture

setUpModule = isolate_module


class LandingAdapter(LandingAdapterFixture, unittest.TestCase):
    def github_gate(self, *options, rc=0):
        return self.gate("--adapter", "github", *options, rc=rc)

    def install_github_double(self, *, host="forge.example"):
        gh = self.root / "gh"
        gh.write_text(f"#!{sys.executable}\n" + """
import json
from pathlib import Path
import sys
from urllib.parse import quote

args = sys.argv[1:]
rollup = ["pr", "view", "7", "--repo", "forge.example/team/example",
          "--json", "headRefOid,statusCheckRollup"]
if args != rollup:
    assert args[:3] == ["api", "--hostname", "forge.example"]
    args = args[3:]
with Path("github-calls.jsonl").open("a") as calls:
    calls.write(json.dumps(args) + "\\n")
path = Path("forge.json")
state = json.loads(path.read_text())
if args == rollup:
    response = state["rollup"]
    if response == "fail":
        sys.exit(1)
    print(json.dumps(response))
elif args == ["repos/team/example/pulls/7"]:
    merged = state.get("status", {}).get("merged", False)
    print(json.dumps(dict(node_id="PR_7", number=7, state="closed" if merged else "open", draft=False, merged=merged,
                          base=dict(repo=dict(full_name="team/example"), sha=state["pr_base"], ref=state["base_ref"]),
                          head=dict(repo=dict(full_name="fork/example"), sha=state["head"]))))
elif args == ["repos/team/example/git/ref/" + quote("heads/" + state["base_ref"], safe="/")]:
    print(json.dumps(dict(ref=state.get("returned_ref") or "refs/heads/" + state["base_ref"],
                          object=dict(type="commit", sha=state["base"]))))
    if changes := state.get("changes_after_ref_read"):
        if len(changes) == 1:
            state.update(changes[0])
        path.write_text(json.dumps(dict(state, changes_after_ref_read=changes[1:])))
elif args[0] == "graphql":
    if "enqueuePullRequest" in args[2]:
        assert "id=PR_7" in args and "head=" + state["head"] in args
        if state.get("rejected"):
            print("gh: Queue temporarily locked\\nTry again", file=sys.stderr)
            sys.exit(1)
        if state.get("graphql_error"):
            print(json.dumps(dict(errors=[dict(message="Queue permission denied\\nRetry after restoring access")])))
            sys.exit()
        if state.get("lost_response"):
            if state["lost_response"] == "admitted":
                state["status"] = {"mergeQueueEntry": {"id": "E", "enqueuedAt": "2026-01-02T00:00:00Z"}}
            state.pop("lost_response")
            path.write_text(json.dumps(state))
            print("gh: Bad Gateway (HTTP 502)", file=sys.stderr)
            sys.exit(1)
        if "closingIssuesReferences" in state.get("status", {}):
            state["status"]["mergeQueueEntry"] = {"id": "E"}
            path.write_text(json.dumps(state))
        print(json.dumps(dict(data=dict(enqueuePullRequest=dict(mergeQueueEntry=dict(id="E", enqueuedAt="2026-01-02T00:00:00Z"))))))
    elif "timelineItems" in args[2] or "closingIssuesReferences" in args[2]:
        if state.get("checks_unavailable") and "statusCheckRollup" in args[2]:
            print(state.get("checks_error", "gh: denied access to checks"), file=sys.stderr)
            sys.exit(1)
        status = dict(headRefOid=state["head"], baseRefName=state["base_ref"], merged=False,
                      mergeQueueEntry=None, mergeStateStatus="BLOCKED", timelineItems={"nodes": []})
        status.update(state.get("status", {}))
        if "statusCheckRollup" in args[2]:
            contexts = {"nodes": state.get("required_checks", [])}
            if "cursor=next" in args:
                contexts = {"nodes": state["required_checks_next"]}
            elif "required_checks_next" in state:
                contexts["pageInfo"] = {"hasNextPage": True, "endCursor": "next"}
            commit = {"statusCheckRollup": {"contexts": contexts}}
            if "commit { oid " in args[2]:
                field = "rollup_oid_next" if "cursor=next" in args else "rollup_oid"
                commit["oid"] = state.get(field, state["head"])
            status["commits"] = {"nodes": [{"commit": commit}]}
        if "closingIssuesReferences" in args[2]:
            kinds = {"RemovedFromMergeQueueEvent": "REMOVED_FROM_MERGE_QUEUE_EVENT",
                     "HeadRefForcePushedEvent": "HEAD_REF_FORCE_PUSHED_EVENT",
                     "PullRequestCommit": "PULL_REQUEST_COMMIT"}
            nodes = status["timelineItems"]["nodes"]
            status["timelineItems"] = {"nodes": [
                node for node in nodes
                if node.get("__typename") not in kinds or kinds[node["__typename"]] in args[2]
            ][-1:]}
        print(json.dumps(dict(data=dict(repository=dict(pullRequest=status)))))
    else:
        assert "branch=" + state["base_ref"] in args
        print(json.dumps(dict(data=dict(repository=dict(mergeQueue=state.get("queue"))))))
elif args[:4] == ["-X", "PUT", "repos/team/example/pulls/7/merge", "-f"]:
    print(json.dumps(dict(merged=True)))
else:
    raise AssertionError(args)
""".replace("forge.example", host))
        gh.chmod(0o700)
        self.env["PATH"] = str(self.root) + os.pathsep + self.env["PATH"]
        self.set_forge(pr_base=self.base)
        self.github_calls = self.root / "github-calls.jsonl"

    def check_evidence(self, enabled):
        Path(self.env["AGENT_ORCHESTRATION_ASSETS"]).write_text(
            "preferences: {landing: {github_check_evidence: " + json.dumps(enabled) + "}}\n")

    def rollup_calls(self):
        return sum(json.loads(line)[:2] == ["pr", "view"]
                   for line in self.github_calls.read_text().splitlines())

    def test_check_evidence_disabled_by_default(self):
        self.install_github_double()
        options = ("--write-receipt", str(self.receipt))
        default = self.github_gate(*options)
        receipt = self.receipt.read_bytes()
        self.check_evidence(False)
        self.assertEqual(self.github_gate(*options), default)
        self.assertEqual(self.receipt.read_bytes(), receipt)
        self.assertEqual(self.rollup_calls(), 0)

    def test_opted_in_rollup_uses_exact_head_once_and_keeps_failed_duplicates(self):
        self.install_github_double()
        options = ("--write-receipt", str(self.receipt))
        default = self.github_gate(*options)
        receipt = self.receipt.read_bytes()
        self.check_evidence(True)
        self.set_forge(pr_base=self.base, rollup={"headRefOid": self.head, "statusCheckRollup": [
            {"name": "Unit", "conclusion": "SUCCESS"},
            {"context": "Lint", "state": "SUCCESS"},
            {"name": "Lint", "conclusion": "FAILURE"},
            {"name": "Optional", "conclusion": "SKIPPED"},
            {"name": "In progress", "status": "IN_PROGRESS", "conclusion": ""},
        ]})
        out = self.github_gate(*options)
        summary = f"CI at {self.head}: passed: Unit; failed: Lint; skipped: Optional; pending: In progress"
        advisory = f"advisory: CI failed for Lint at {self.head}"
        self.assertIn(summary, out.splitlines())
        self.assertIn(advisory, out.splitlines())
        self.assertEqual(out.replace(summary + "\n", "").replace(advisory + "\n", ""), default)
        self.assertEqual(self.receipt.read_bytes(), receipt)
        self.assertEqual(self.rollup_calls(), 1)
        self.github_gate("--receipt", str(self.receipt), "--operation", "merge")
        self.assertEqual(self.rollup_calls(), 2)

    def test_clear_followup_replay_reuses_rollup_and_prints_ci_once(self):
        self.install_github_double()
        self.check_evidence(True)
        assets = Path(self.env["AGENT_ORCHESTRATION_ASSETS"])
        with assets.open("a") as stream:
            stream.write("followups: " + json.dumps([
                {"kind": "preferred-review", "ref": "current-task", "needs": "!family-a/T4"},
            ]) + "\n")
        self.set_forge(pr_base=self.base, rollup={"headRefOid": self.head, "statusCheckRollup": []})
        out = self.github_gate("--write-receipt", str(self.receipt), "--clear-followup", "current-task")
        self.assertEqual(self.rollup_calls(), 1)
        self.assertEqual(self.github_calls.read_text().count("mergeQueue("), 1)
        self.assertEqual(out.count(f"CI at {self.head}:"), 1)
        self.assertEqual(out.count("action:"), 1)
        self.assertTrue(self.receipt.exists())
        self.assertNotIn("current-task", assets.read_text())

    def test_unavailable_rollup_does_not_change_decision_or_receipt(self):
        self.install_github_double()
        options = ("--write-receipt", str(self.receipt))
        default = self.github_gate(*options)
        receipt = self.receipt.read_bytes()
        self.check_evidence(True)
        cases = [
            ({"headRefOid": self.base, "statusCheckRollup": []}, f"stale head {self.base}"),
            ("fail", "gh exit 1"),
            ({"headRefOid": self.head, "statusCheckRollup": {}}, "invalid gh check response"),
        ]
        for response, reason in cases:
            with self.subTest(reason=reason):
                self.set_forge(pr_base=self.base, rollup=response)
                out = self.github_gate(*options)
                [advisory] = [line for line in out.splitlines() if line.startswith("advisory: GitHub CI")]
                self.assertIn(self.ref, advisory)
                self.assertIn(reason, advisory)
                self.assertEqual(out.replace(advisory + "\n", ""), default)
                self.assertEqual(self.receipt.read_bytes(), receipt)
        self.assertEqual(self.rollup_calls(), len(cases))

    def test_github_direct_merge_reads_the_exact_base_ref_in_the_base_repo(self):
        self.install_github_double()
        branch = "release/week#12+%"
        self.set_forge(base=self.head, base_ref=branch, pr_base=self.base)
        # Both commits exist locally. The review over base..head is stale when the live base already has head.
        self.assertIn("head already in target", self.github_gate("--write-receipt", str(self.receipt), rc=3))
        self.assertFalse(self.receipt.exists())
        self.set_forge(base_ref=branch, pr_base=self.head)
        self.github_gate("--write-receipt", str(self.receipt))
        self.assertEqual(json.loads(self.receipt.read_text())["base_tip"], self.target["base"])
        self.github_gate("--receipt", str(self.receipt), "--operation", "merge")
        calls = [json.loads(line) for line in self.github_calls.read_text().splitlines()]
        self.assertIn(["repos/team/example/git/ref/heads/release/week%2312%2B%25"], calls)
        self.assertEqual(calls[-1], ["-X", "PUT", "repos/team/example/pulls/7/merge", "-f",
                                     f"sha={self.head}", "-f", "merge_method=squash"])

    def test_github_rejects_base_or_head_drift_with_an_unchanged_snapshot(self):
        self.install_github_double()
        self.github_gate("--write-receipt", str(self.receipt))
        for changes in (dict(base=self.head), dict(base_ref="another"), dict(head=self.base)):
            with self.subTest(changes=changes):
                self.set_forge(pr_base=self.base, changes_after_ref_read=[{}, changes])
                result = self.github_gate("--receipt", str(self.receipt), "--operation", "merge", rc=3)
                self.assertIn("forge range changed before execution", result)
        self.set_forge(pr_base=self.base, returned_ref="refs/heads/main/suffix")
        self.github_gate("--write-receipt", str(self.receipt), rc=3)
        self.assertNotIn('"PUT"', self.github_calls.read_text())

    def test_one_call_lands_review_recorded_under_linked_issue(self):
        self.install_github_double()
        issue = "forge.example/team/example#17"
        self.ledger.write_text(self.ledger.read_text().replace(self.ref, issue))
        self.set_forge(pr_base=self.base, queue={"id": "Q"}, status=dict(
            headRefOid=self.head, baseRefName="main", merged=False, closed=False,
            mergeQueueEntry=None, timelineItems={"nodes": []}, closingIssuesReferences={
                "nodes": [{"number": 17, "repository": {"nameWithOwner": "team/example"}}],
                "pageInfo": {"hasNextPage": False, "endCursor": None},
            },
        ))
        options = ("--ref", issue, "--operation", "merge")
        state = json.loads(self.forge.read_text())
        self.set_forge(**state, required_checks=[{"context": "Build", "state": "EXPECTED", "isRequired": True}])
        held = self.github_gate(*options, rc=3).splitlines()[-1]
        self.assertIn(f"held: wait for required checks on {self.head}, then rerun this command (pending: Build)", held)
        self.assertIn("--operation merge", held)
        self.assertNotIn("--plan", held)
        self.assertNotIn("enqueuePullRequest(", self.github_calls.read_text())
        self.set_forge(**state)
        self.assertEqual(self.github_gate(*options).splitlines()[-1], "queued")
        self.assertFalse(self.receipt.exists())
        self.assertEqual(self.github_gate(*options).splitlines()[-1], "queued")
        self.assertEqual(self.github_calls.read_text().count("enqueuePullRequest("), 1)

        state = json.loads(self.forge.read_text())
        state["status"].update(mergeQueueEntry=None, timelineItems={
            "nodes": [{"__typename": "RemovedFromMergeQueueEvent", "id": "R1",
                       "createdAt": "2026-01-03T00:00:00Z", "reason": "CI failed", "beforeCommit": {"oid": "b" * 40}}],
        })
        self.set_forge(**state)
        held = self.github_gate(*options, rc=3).splitlines()[-1]
        self.assertIn("held: removed from the merge queue: CI failed; action:", held)
        self.assertIn("--retry-removed", held)
        self.assertEqual(self.github_calls.read_text().count("enqueuePullRequest("), 1)
        self.assertEqual(self.github_gate(*options, "--retry-removed", "R1").splitlines()[-1], "queued")

        state["status"].update(merged=True)
        self.set_forge(**state)
        self.assertEqual(self.github_gate(*options).splitlines()[-1], "merged")
        self.assertEqual(self.github_calls.read_text().count("enqueuePullRequest("), 2)

    def test_one_call_rejects_unlinked_and_unscoped_evidence(self):
        self.install_github_double()
        issue = "forge.example/team/example#17"
        evidence = self.ledger.read_text().replace(self.ref, issue)
        status = dict(headRefOid=self.head, baseRefName="main", merged=False, closed=False, mergeQueueEntry=None)
        links = {"nodes": [], "pageInfo": {"hasNextPage": False, "endCursor": None}}
        self.ledger.write_text(evidence)
        self.set_forge(pr_base=self.base, queue={"id": "Q"}, status=dict(status, closingIssuesReferences=links))
        result = self.github_gate("--ref", issue, "--operation", "merge", rc=3)
        self.assertTrue(result.splitlines()[-1].startswith("held: use the PR ref or a forge-confirmed linked issue"))
        friction = [json.loads(line) for line in self.ledger.read_text().splitlines() if '"friction"' in line]
        self.assertIn("forge-confirmed linked issue", friction[-1]["note"])

        links["nodes"] = [{"number": 17, "repository": {"nameWithOwner": "team/example"}}]
        self.set_forge(pr_base=self.base, queue={"id": "Q"}, status=dict(status, closingIssuesReferences=links))
        rows = [json.loads(line) for line in evidence.splitlines()]
        for row in rows:
            if row.get("event") == "implementation":
                row["head"] = self.base
        self.ledger.write_text("".join(json.dumps(row) + "\n" for row in rows))
        result = self.github_gate("--ref", issue, "--operation", "merge", rc=3)
        self.assertRegex(result.splitlines()[-1], r"^held: .*; action: orch\.py (scope|review-round)")
        self.assertNotIn("enqueuePullRequest(", self.github_calls.read_text())

    def test_queue_admission_and_status_after_target_moves(self):
        self.install_github_double()
        self.set_base_policy(self.base_policy())
        self.set_forge(pr_base=self.base, queue={"id": "Q"})
        self.github_gate("--write-receipt", str(self.receipt))
        self.set_base_policy(self.base_policy())
        args = ("--receipt", str(self.receipt))
        out = self.github_gate(*args, "--operation", "merge")
        self.assertIn("action: queued", out)
        self.assertIn("--status", out)
        self.assertIn("expectedHeadOid:$head", self.github_calls.read_text())
        receipt = json.loads(self.receipt.read_text())
        self.assertEqual((receipt["decision"], receipt["head"]), ("queued", self.head))
        calls = self.github_calls.read_text()
        self.assertEqual(calls.count("mergeQueue("), 2)
        self.assertEqual(calls.count("enqueuePullRequest("), 1)
        self.assertNotIn('"PUT"', calls)
        status = dict(headRefOid=self.head, baseRefName="main", merged=False,
                      mergeQueueEntry={"id": "E"}, timelineItems={"nodes": []})
        for expected, changes in [
            ("pending", {}),
            ("CI failed", dict(mergeQueueEntry=None, timelineItems={"nodes": [{"reason": "CI failed", "createdAt": "2026-01-03T00:00:00Z"}]})),
            (self.base, dict(merged=True, mergeCommit={"oid": self.base})),
        ]:
            self.set_forge(status={**status, **changes})
            result = self.github_gate(*args, "--status")
            self.assertIn(expected, result)
            self.assertIn("action:", result)

    def test_queue_never_writes_on_missing_review_or_head_drift(self):
        self.install_github_double()
        self.set_forge(pr_base=self.base, queue={"id": "Q"})
        self.github_gate("--write-receipt", str(self.receipt))
        self.set_forge(pr_base=self.base, queue={"id": "Q"}, changes_after_ref_read=[{}, {"head": self.base}])
        self.github_gate("--receipt", str(self.receipt), "--operation", "merge", rc=3)
        self.set_forge(pr_base=self.base, queue={"id": "Q"})
        self.ledger.write_text("")
        self.github_gate("--write-receipt", str(self.receipt), rc=3)
        self.assertNotIn("enqueuePullRequest(", self.github_calls.read_text())

    def test_rejected_admission_never_claims_queued_or_merges(self):
        self.install_github_double()
        self.set_forge(pr_base=self.base, queue={"id": "Q"}, rejected=True)
        self.github_gate("--write-receipt", str(self.receipt))
        out = self.github_gate("--receipt", str(self.receipt), "--operation", "merge", rc=3)
        self.assertIn("GitHub enqueuePullRequest failed: gh: Queue temporarily locked Try again", out)
        self.assertRegex(out, r"retry with orch\.py land-check .*--operation merge .*--receipt")
        self.assertEqual(json.loads(self.receipt.read_text())["decision"], "land")
        self.assertNotIn('"PUT"', self.github_calls.read_text())

    def test_ambiguous_enqueue_recovers_from_status_before_any_retry(self):
        self.install_github_double()
        execute = ("--receipt", str(self.receipt), "--operation", "merge")
        for outcome in ("admitted", "not admitted"):
            with self.subTest(outcome=outcome):
                self.github_calls.unlink(missing_ok=True)
                self.set_forge(pr_base=self.base, queue={"id": "Q"}, lost_response=outcome)
                self.github_gate("--write-receipt", str(self.receipt))
                self.assertIn("Bad Gateway", self.github_gate(*execute, rc=3))
                self.assertEqual(json.loads(self.receipt.read_text())["decision"], "land")
                before = len(self.github_calls.read_text().splitlines())
                self.assertIn("action: queued", self.github_gate(*execute))
                receipt = json.loads(self.receipt.read_text())
                self.assertEqual(receipt["decision"], "queued")
                self.assertEqual(receipt["enqueued_at"], "2026-01-02T00:00:00Z")
                calls = self.github_calls.read_text().splitlines()[before:]
                status = next(index for index, call in enumerate(calls) if "statusCheckRollup" in call)
                writes = [index for index, call in enumerate(calls) if "enqueuePullRequest(" in call]
                self.assertEqual(len(writes), int(outcome == "not admitted"))
                self.assertTrue(all(index > status for index in writes))

    def test_rollup_for_another_commit_holds_on_every_page(self):
        self.install_github_double()
        options = ("--receipt", str(self.receipt))
        for rollup in ({"rollup_oid": self.base}, {"required_checks_next": [], "rollup_oid_next": self.base}):
            with self.subTest(rollup=rollup):
                self.github_calls.unlink(missing_ok=True)
                self.set_forge(pr_base=self.base, queue={"id": "Q"}, **rollup)
                self.github_gate("--write-receipt", str(self.receipt))
                out = self.github_gate(*options, "--operation", "merge", rc=3)
                self.assertIn("required checks are unknown: check-rollup commit differs", out)
                command = f"verify required checks on {self.head} with gh pr checks 7 --repo forge.example/team/example --web"
                self.assertIn(command, out)
                self.assertIn("then use the repository's Land process", out)
                self.assertIn("Land: ", out)
                self.assertNotIn("retry with", out)
                status = self.github_gate(*options, "--status")
                self.assertIn("required checks are unknown", status)
                self.assertIn("action: not admitted", status)
                self.assertIn(command, status)
                self.assertNotIn("enqueuePullRequest(", self.github_calls.read_text())
                self.assertEqual(json.loads(self.receipt.read_text())["decision"], "land")

    def test_required_checks_wait_then_queue_with_same_receipt(self):
        self.install_github_double()
        self.set_forge(pr_base=self.base, queue={"id": "Q"}, required_checks=[
            {"context": "Lint", "state": "PENDING", "isRequired": False},
        ], required_checks_next=[
            {"name": "Build", "conclusion": None, "isRequired": True},
        ])
        self.github_gate("--write-receipt", str(self.receipt))
        args = ("--receipt", str(self.receipt))
        execute = (*args, "--operation", "merge")
        out = self.github_gate(*execute, rc=3)
        self.assertIn(f"wait for required checks on {self.head}, then rerun this command (pending: Build)", out)
        self.assertNotIn("--plan", out)
        self.assertNotIn("--write-receipt", out)
        self.assertNotIn("enqueuePullRequest(", self.github_calls.read_text())
        self.assertIn(f"required checks pending on {self.head} (Build)", self.github_gate(*args, "--status"))
        self.set_forge(pr_base=self.base, queue={"id": "Q"})
        self.assertIn("action: queued", self.github_gate(*execute))

    def test_status_of_queued_pr_degrades_when_checks_are_unreadable(self):
        self.install_github_double()
        self.set_forge(pr_base=self.base, queue={"id": "Q"})
        self.github_gate("--write-receipt", str(self.receipt))
        args = ("--receipt", str(self.receipt))
        self.github_gate(*args, "--operation", "merge")

        for state, expected in [
            ({"mergeQueueEntry": {"id": "E"}}, "pending; recheck with"),
            ({"merged": True, "mergeCommit": {"oid": self.base}}, f"merged at {self.base}"),
            ({}, "no queue entry and GitHub supplied no reason"),
        ]:
            with self.subTest(state=state):
                self.set_forge(pr_base=self.base, queue={"id": "Q"}, status=state, checks_unavailable=True)
                out = self.github_gate(*args, "--status")
                self.assertIn(expected, out)
                self.assertIn("GitHub checks unreadable: gh: denied access to checks", out)

        self.github_gate("--write-receipt", str(self.receipt))
        self.set_forge(pr_base=self.base, queue={"id": "Q"}, checks_unavailable=True,
                       status={"mergeQueueEntry": {"id": "E"}})
        out = self.github_gate(*args, "--status")
        self.assertIn("pending; recheck with", out)
        self.assertIn("GitHub checks unreadable: gh: denied access to checks", out)

    def test_not_admitted_with_inaccessible_checks_guides_token_recovery(self):
        self.install_github_double()
        self.set_forge(pr_base=self.base, queue={"id": "Q"})
        self.github_gate("--write-receipt", str(self.receipt))
        error = "gh: Resource not accessible by integration (HTTP 403)"
        self.set_forge(pr_base=self.base, queue={"id": "Q"}, checks_unavailable=True, checks_error=error)

        out = self.github_gate("--receipt", str(self.receipt), "--status")
        self.assertIn(f"note: GitHub checks unreadable: {error}", out)
        action = out.splitlines()[-1]
        self.assertIn("not admitted; no queue entry (merge state BLOCKED)", action)
        self.assertIn("grant the token read access to check runs and commit statuses", action)
        self.assertIn("recheck with orch.py land-check --status", action)
        self.assertNotIn("--operation merge", out)
        self.assertNotIn("enqueuePullRequest(", self.github_calls.read_text())

    def test_required_check_wait_records_a_gate_without_friction(self):
        self.install_github_double()
        self.set_forge(pr_base=self.base, queue={"id": "Q"}, required_checks=[
            {"name": "Build", "conclusion": None, "isRequired": True},
        ])
        self.github_gate("--write-receipt", str(self.receipt))
        before = len(self.ledger.read_text().splitlines())
        self.github_gate("--receipt", str(self.receipt), "--operation", "merge", rc=3)
        events = [json.loads(line) for line in self.ledger.read_text().splitlines()[before:]]
        self.assertEqual([row["reason"] for row in events if row["event"] == "gate"], ["checks-pending"])
        self.assertFalse(any(row["event"] == "friction" for row in events))

    def test_queue_check_read_failure_names_the_precheck(self):
        self.install_github_double()
        self.set_forge(pr_base=self.base, queue={"id": "Q"}, checks_unavailable=True)
        self.github_gate("--write-receipt", str(self.receipt))
        out = self.github_gate("--receipt", str(self.receipt), "--operation", "merge", rc=3)
        self.assertIn("enqueue pre-check failed (read required checks): gh: denied access to checks", out)
        self.assertIn("--operation merge", out.splitlines()[-1])
        self.assertNotIn("enqueuePullRequest(", self.github_calls.read_text())

    def test_graphql_enqueue_error_is_reported_on_one_line(self):
        self.install_github_double()
        self.set_forge(pr_base=self.base, queue={"id": "Q"}, graphql_error=True)
        self.github_gate("--write-receipt", str(self.receipt))
        out = self.github_gate("--receipt", str(self.receipt), "--operation", "merge", rc=3)
        self.assertIn("GitHub enqueuePullRequest failed: Queue permission denied Retry after restoring access", out)

    def test_required_verifies_queue_and_never_falls_back_to_merge(self):
        self.install_github_double()
        self.set_base_policy(self.base_policy())
        self.set_forge(pr_base=self.base, queue={"id": "Q"})
        assets = Path(self.env["AGENT_ORCHESTRATION_ASSETS"])
        write = ("--write-receipt", str(self.receipt))
        assets.write_text("preferences: {landing: {merge_queue: off}}\n")
        self.assertIn("target moved", self.github_gate(*write, rc=3))
        assets.write_text("preferences: {landing: {merge_queue: invalid}}\n")
        self.assertIn("preferences.landing.merge_queue", self.github_gate(*write, rc=3))
        assets.write_text("preferences: {landing: {merge_queue: required}}\n")
        self.github_gate(*write)
        self.assertIn("queued", self.github_gate("--receipt", str(self.receipt), "--operation", "queue"))
        replay = self.github_gate("--receipt", str(self.receipt), "--operation", "merge", rc=3)
        self.assertIn("--status", replay)
        calls = self.github_calls.read_text()
        self.assertEqual(calls.count("mergeQueue("), 3)
        self.assertEqual(calls.count("enqueuePullRequest("), 1)
        self.assertNotIn('"PUT"', calls)

    def test_queue_rechecks_policy_and_evidence_at_admission(self):
        self.install_github_double()
        self.set_forge(pr_base=self.base, queue={"id": "Q"})
        write = ("--write-receipt", str(self.receipt))
        execute = ("--receipt", str(self.receipt), "--operation", "merge")
        self.github_gate(*write)
        self.review("later", "pool-b", "engine-b")
        self.assertIn("current policy or evidence", self.github_gate(*execute, rc=3))
        self.github_gate(*write)
        self.set_base_policy(self.base_policy().replace("index.txt", "src/**"))
        self.assertIn("current policy or evidence", self.github_gate(*execute, rc=3))
        self.assertNotIn("enqueuePullRequest(", self.github_calls.read_text())
        self.assertNotIn('"PUT"', self.github_calls.read_text())

    def test_unreadable_queue_warns_and_preserves_direct_checks(self):
        self.install_github_double()
        self.set_forge(pr_base=self.base, queue={})
        out = self.github_gate("--write-receipt", str(self.receipt))
        self.assertIn("warning:", out)
        self.assertIn("merged", self.github_gate("--receipt", str(self.receipt), "--operation", "merge"))
        self.set_base_policy(self.base_policy())
        self.assertIn("target moved", self.github_gate("--write-receipt", str(self.receipt), rc=3))

    def test_status_ignores_old_or_unconfirmed_removal(self):
        self.install_github_double()
        self.set_forge(pr_base=self.base, queue={"id": "Q"})
        self.github_gate("--write-receipt", str(self.receipt))
        status = dict(headRefOid=self.head, baseRefName="main", merged=False, mergeQueueEntry=None)
        args = ("--receipt", str(self.receipt))
        old = {"createdAt": "2026-01-01T00:00:00Z", "reason": "previous failure"}
        for nodes in ([], [old]):
            self.set_forge(pr_base=self.base, queue={"id": "Q"}, status=dict(status, timelineItems={"nodes": nodes}))
            out = self.github_gate(*args, "--status")
            self.assertIn("not admitted; no queue entry (merge state BLOCKED)", out)
            self.assertNotIn("removed:", out)
        self.github_gate(*args, "--operation", "merge")
        out = self.github_gate(*args, "--status")
        self.assertNotIn("previous failure", out)
        self.assertIn("removed:", out)

    def test_no_queue_refuses_explicit_admission(self):
        self.install_github_double()
        self.github_gate("--write-receipt", str(self.receipt))
        self.github_gate("--receipt", str(self.receipt), "--operation", "queue", rc=3)
        self.assertNotIn('"PUT"', self.github_calls.read_text())
        self.assertNotIn("enqueuePullRequest(", self.github_calls.read_text())

    def test_github_rejects_unverified_configured_signal_at_preflight_and_merge(self):
        self.install_github_double()
        self.github_gate("--write-receipt", str(self.receipt))
        attestation, evidence = self.review_attestation()
        attestation.write_text(json.dumps(evidence))
        options = ("--attestation", str(attestation))
        self.assertIn("trusted executable adapter", self.github_gate("--write-receipt", str(self.receipt), *options, rc=3))
        saved = json.loads(self.receipt.read_text())
        saved.update(base_tip=self.target["base"], head=self.head)
        self.receipt.write_text(json.dumps(saved))
        self.assertIn("trusted executable adapter", self.github_gate("--receipt", str(self.receipt),
                                                                    "--operation", "merge", *options, rc=3))
        self.assertNotIn('"PUT"', self.github_calls.read_text())
