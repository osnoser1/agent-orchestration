"""Versioned change facts, legacy compatibility and advisory-only matching."""

import json
import unittest

from tests._isolation import isolate_module
from tests._orch_test_support import orch
from tests.test_land_receipts import ReceiptFixture

setUpModule = isolate_module
refs = orch._refs


def stored(value, *remotes, namespace="example"):
    return {"repo": namespace, "ref": orch._clean_ref(value),
            "ref_identity": refs.resolve_ref(orch, value, namespace, remotes)}


class RefIdentity(unittest.TestCase):
    def test_versioned_rows_ignore_labels_and_invalid_proofs(self):
        repo = "forge.test/group/sub/example"
        target = stored(repo + "#7", repo)
        changed = dict(target, ref="PR-8", repo="renamed")
        self.assertEqual(refs.classify_refs(orch, target, changed), "same")
        for invalid in (None, [], {}, {"version": True}, {"version": 2}, {"proof": {}},
                        {"authority": "other.test"}, {"item_id": 7}, {"kind": "unknown"}):
            fact = dict(target["ref_identity"], **invalid) if invalid else invalid
            bad = dict(target, ref_identity=fact)
            self.assertEqual(refs.classify_refs(orch, target, bad), "unresolved")
            self.assertEqual(refs.classify_refs(orch, bad, bad), "unresolved")

    def test_legacy_spelling_is_not_proof(self):
        repo = "github.com/team/example"
        target = stored(repo + "#7", repo)
        for label in ("PR-7", "#7", "7", "example#7", "team/example#7", "github.com-team-example#7",
                      "https:-github.com-team-example-pull-7", "https:-github.com-team-example-issues-7"):
            legacy = {"ref": label, "repo": "example"}
            self.assertEqual(refs.classify_refs(orch, target, legacy), "unresolved")
            self.assertNotIn("ref_identity", legacy)
        for label in ("GitHub.com/TEAM/example.git#7", "https://github.com/team/example/pull/7/files?q=s#tab"):
            self.assertEqual(refs.classify_refs(orch, target, {"ref": label}), "same")
        for label in ("github.com/other/example#7", "github.com/team/example#8",
                      "https://github.com/team/example/issues/7"):
            self.assertEqual(refs.classify_refs(orch, target, {"ref": label}), "distinct")

    def test_local_ids_are_lossless_and_namespaced(self):
        local = stored("A/B " + "x" * 90)
        other = stored("A-B " + "x" * 90)
        self.assertEqual(local["ref"], other["ref"])
        self.assertEqual(refs.classify_refs(orch, local, other), "distinct")
        self.assertEqual(refs.classify_refs(orch, stored("EX-7"), {"repo": "example", "ref": "EX-7"}), "same")
        self.assertEqual(refs.classify_refs(orch, stored("EX-7"), stored("EX-7", namespace="other")), "distinct")
        self.assertNotIn("private", json.dumps(stored("/private/path/EX-7")))

    def test_f3_tabs_and_f5_ports(self):
        ssh = orch._landing_remote_repo("ssh://git@git.test:443/team/example.git")
        web = orch._landing_remote_repo("https://git.test:443/team/example.git")
        a, b = stored(ssh + "#7", ssh), stored(web + "#7", web)
        self.assertEqual(refs.classify_refs(orch, a, b), "distinct")
        for tab in ("files", "commits", "checks", "conversation", "changes"):
            url = f"https://user:pass@git.test:443/team/example/pull/7/{tab}?diff=split#discussion"
            fact = stored(url, web)
            self.assertEqual(refs.classify_refs(orch, fact, b), "same")
            for token in ("user", "pass", "diff", "discussion"):
                self.assertNotIn(token, json.dumps(fact["ref_identity"]))
        github = orch._landing_remote_repo("ssh://git@ssh.github.com:443/TEAM/EXAMPLE.git")
        self.assertEqual(refs.classify_refs(orch, stored("team/example#7", github),
                                           stored("PR-7", "github.com/team/example")), "same")


class ChangeLedger(ReceiptFixture, unittest.TestCase):
    def rows(self, event):
        return [row for row in map(json.loads, self.ledger.read_text().splitlines()) if row["event"] == event]

    def test_f3_disk_round_trip_and_shadow_only(self):
        repo = "git.test/" + "long-group-" * 6 + "/example"
        self.git("remote", "add", "origin", f"https://login:password@{repo}.git")
        self.ref = f"https://{repo}/pull/7/files?diff=split#discussion"
        self.scope()
        self.assertIn("round: 1/3", self.record("first", self.head))
        self.ref = f"https://{repo}/pull/7/checks"
        self.advance("second change")
        self.assertIn("round: 2/3", self.record("second", self.head))
        self.ref = repo + "#7"
        self.advance("third change")
        output = self.record("third", self.head)
        self.assertIn("round: 1/3", output)
        self.assertIn("current=distinct shadow=same", output)
        rows = self.rows("review-round")
        self.assertEqual(len(rows), 3)
        self.assertEqual(len(rows[0]["ref"]), 64)
        scope = self.rows("implementation")[0]
        for i, row in enumerate(rows, 1):
            self.assertEqual(sum(refs.classify_refs(orch, prior, row) == "same" for prior in rows[:i]), i)
            self.assertEqual(row["ref_identity"], scope["ref_identity"])
            self.assertEqual(row["ref_identity"]["proof"], {"fetch": repo})
        self.assertIn({"reader": "cap", "current": "distinct", "shadow": "same"}, rows[-1]["ref_shadow"])

    def test_f1_owner_change_and_amendment_keep_original_proof(self):
        self.git("remote", "add", "origin", "https://github.com/old/example.git")
        self.ref = "example#7"
        self.record("first", self.head, result="findings")
        self.git("remote", "set-url", "origin", "https://github.com/new/example.git")
        self.record("first", self.head, "--finding-class", "security", result="findings")
        self.record("next", self.head, "--finding-class", "security", result="findings")
        original, amendment, next_round = self.rows("review-round")
        self.assertEqual(original["ref_identity"], amendment["ref_identity"])
        self.assertEqual(refs.classify_refs(orch, original, next_round), "distinct")
        self.assertIn({"reader": "cap", "current": "same", "shadow": "distinct"}, next_round["ref_shadow"])

    def test_f2_collision_and_legacy_amendment(self):
        self.git("remote", "add", "origin", "https://github.com/a-b/example.git")
        self.ref = "https://github.com/a-b/example/pull/7"
        self.record("first", self.head, result="findings")
        self.git("remote", "set-url", "origin", "https://github.com/a/b-example.git")
        self.ref = "https://github.com/a/b-example/pull/7"
        self.record("second", self.head, result="findings")
        first, second = self.rows("review-round")
        self.assertEqual(first["ref"], second["ref"])
        self.assertEqual(refs.classify_refs(orch, first, second), "distinct")
        legacy = {k: v for k, v in first.items() if k not in ("ref_identity", "ref_shadow")}
        prefix = json.dumps(legacy) + "\n"
        self.ledger.write_text(prefix)
        self.record("first", self.head, "--finding-class", "security", result="findings")
        self.assertTrue(self.ledger.read_text().startswith(prefix))
        self.assertEqual(self.rows("review-round")[-1]["ref_identity"]["kind"], "unverified")

    def test_f1_upstream_added_after_blocker_never_rebinds_the_row(self):
        self.ref = "example#7"
        self.git("remote", "add", "origin", "git@github.com:team/example.git")
        self.record("blocking", self.head, "--finding-class", "security", result="findings")
        self.git("remote", "add", "fork", "https://github.com/me/example.git")
        self.ref = "github.com/team/example#7"
        self.record("fresh", self.head)
        blocker, fresh = self.rows("review-round")
        self.assertEqual(refs.classify_refs(orch, blocker, fresh), "same")
        self.assertEqual(blocker["ref_identity"]["repo_path"], "team/example")
        self.assertIn({"reader": "review-round", "current": "distinct", "shadow": "same"}, fresh["ref_shadow"])

    def test_fork_origin_repro_preserves_cap_and_reports_disagreement(self):
        self.policy.write_text("- Repo-name: example\n")
        for remote, owner in (("origin", "me"), ("upstream", "team")):
            self.git("remote", "add", remote, f"https://github.com/{owner}/example.git")
        self.git("update-ref", "refs/remotes/upstream/main", self.base)
        self.git("symbolic-ref", "refs/remotes/upstream/HEAD", "refs/remotes/upstream/main")
        self.ref = "example#7"
        for i in range(3):
            self.record(f"r{i}", self.head, "--finding-class", "security", result="findings")
            (self.checkout / "index.txt").write_text(f"change {i}\n")
            self.git("commit", "-qam", f"change {i}")
            self.head = self.git("rev-parse", "HEAD")
        self.ref = "github.com/team/example#7"
        self.range = ["--base", self.base, "--head", self.head]
        fresh = self.record("fresh", self.head, rc=1)
        self.assertIn("review-round --cap", fresh)
        self.assertEqual(fresh.count("shadow=unresolved"), 1)
        self.assertIn("action: hold landing", self.land(risk="low", rc=3))
        self.assertEqual(len(self.rows("review-round")), 3)
        self.assertIn({"reader": "cap", "current": "same", "shadow": "unresolved"}, self.rows("gate")[-1]["ref_shadow"])
