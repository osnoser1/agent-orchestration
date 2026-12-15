"""Change identity for external refs (#908 part A1): resolution, ambiguity, owner transfer and cap."""

import json
import re
import shlex
import unittest
from pathlib import Path

from tests._isolation import isolate_module
from tests._orch_test_support import orch
from tests.test_land_receipts import ReceiptFixture

setUpModule = isolate_module
identity = orch._sibling_module("orch_gate_identity_refs")
FORK = ("github.com/me/example", "github.com/team/example")


class Resolution(unittest.TestCase):
    def test_spellings_of_one_change_share_one_key(self):
        repos = ("github.com/team/example",)
        for label in ("github.com/team/example#7", "github.com-team-example#7", "team/example#7", "team-example#7",
                      "Team/Example#7", "GITHUB.COM/Team/Example#7", "example#7",
                      "https://github.com/team/example/pull/7", "https:-github.com-team-example-pull-7"):
            with self.subTest(label=label):
                self.assertEqual(identity.resolve_ref(orch, label, repos).key, "github.com/team/example#7")

    def test_unverified_or_unrelated_spellings_stay_local_labels(self):
        repos = ("github.com/team/example",)
        for label, key in (("github.com/other/example#7", "github.com-other-example#7"), ("#7", "#7"), ("PR-7", "PR-7"),
                           ("forge.example/team/example#7", "forge.example-team-example#7"), ("other#7", "other#7"),
                           ("github.com-team-example#7", "github.com-team-example#7")):
            with self.subTest(label=label):
                resolved = identity.resolve_ref(orch, label, repos if label != "github.com-team-example#7" else ())
                self.assertEqual((resolved.key, resolved.item), (key, None))

    def test_fork_remotes_make_a_bare_name_ambiguous_without_privileging_origin(self):
        for repos in (FORK, FORK[::-1]):
            resolved = identity.resolve_ref(orch, "example#7", repos)
            self.assertIsNone(resolved.item)
            self.assertEqual(resolved.candidates, ("github.com/me/example#7", "github.com/team/example#7"))
        self.assertEqual(identity.resolve_ref(orch, "team-example#7", FORK).key, "github.com/team/example#7")
        self.assertEqual(identity.resolve_ref(orch, "me/example#7", FORK).key, "github.com/me/example#7")

    def test_qualified_keys_are_distinct_across_owners_paths_hosts_and_numbers(self):
        repos = ("github.com/a-b/c", "github.com/a/b-c", "forge.example/g/a-b/c", "forge.example:8443/g/a/b-c",
                 "forge.example/Team/Example", "forge.example/team/example")
        keys = {identity.resolve_ref(orch, f"{repo}#{n}", repos).key for repo in repos for n in ("7", "70")}
        self.assertEqual(len(keys), len(repos) * 2)

    def test_transfers_are_explicit_same_host_and_unchained(self):
        valid = {"github.com/Old/Example": "github.com/new/example"}
        self.assertEqual(identity.parse_transfers(orch, valid), {"github.com/old/example": "github.com/new/example"})
        for value in ([], {"github.com/old/example": "forge.example/new/example"},
                      {"github.com/old/example": "github.com/old/example"}, {"github.com/old/example": 7},
                      {"github.com/a/x": "github.com/b/x", "github.com/b/x": "github.com/c/x"}):
            with self.subTest(value=value):
                self.assertIsNone(identity.parse_transfers(orch, value))
        moved = identity.parse_transfers(orch, valid)
        resolved = identity.resolve_ref(orch, "github.com-old-example#7", ("github.com/new/example",), moved)
        self.assertEqual(resolved.key, "github.com/new/example#7")

    def test_cap_key_reads_pull_urls(self):
        for label in ("https://github.com/team/example/pull/7", "https:-github.com-team-example-pull-7", "x#07", "PR-7"):
            self.assertEqual(identity.cap_key(orch, label), "PR-7")


class IdentityCli(ReceiptFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.policy.write_text("- Repo-name: example\n")

    def remotes(self, *owners):
        for name, owner in zip(("origin", "upstream"), owners):
            self.git("remote", "add", name, f"https://github.com/{owner}/example.git")
        upstream = "upstream" if len(owners) > 1 else "origin"
        self.git("update-ref", f"refs/remotes/{upstream}/main", self.base)
        self.git("symbolic-ref", f"refs/remotes/{upstream}/HEAD", f"refs/remotes/{upstream}/main")

    def capped(self, ref):
        self.ref = ref
        for i in range(3):
            self.record(f"r{i}", self.head, "--finding-class", "security", result="findings")
            self.advance(f"change {i}")

    def assert_cap_holds(self, canonical):
        self.ref = canonical
        fresh = self.record("fresh", self.head, rc=1)
        self.assertIn(f"review-round --cap --ref {shlex.quote(canonical)}", fresh)
        self.assertIn("action: hold landing", self.land(risk="low", rc=3))

    def test_g1_fork_origin_rounds_keep_the_upstream_cap(self):
        """#891 r2 G1: rounds stored under the fork origin count toward the upstream item's cap."""
        self.remotes("me", "team")
        self.capped("github.com/me/example#7")
        self.assert_cap_holds("github.com/team/example#7")

    def test_r1_f1_switching_to_the_canonical_spelling_keeps_the_cap(self):
        self.capped("example#7")
        self.remotes("team")
        self.assert_cap_holds("github.com/team/example#7")

    def test_g1_origin_change_with_the_same_spelling_keeps_the_cap(self):
        self.remotes("old")
        self.capped("example#7")
        self.git("remote", "set-url", "origin", "https://github.com/new/example.git")
        self.ref = "example#7"
        fresh = self.record("fresh", self.head, rc=1)
        self.assertIn("review-round --cap --ref 'github.com/new/example#7'", fresh)
        self.assertIn("action: hold landing", self.land(risk="low", rc=3))

    def test_bare_name_in_a_fork_holds_with_candidates_and_writes_nothing(self):
        self.remotes("me", "team")
        self.ref = "example#7"
        before = self.ledger.read_text() if self.ledger.exists() else ""
        out = self.record("r0", self.head, rc=1)
        self.assertIn("candidate: github.com/me/example#7\ncandidate: github.com/team/example#7\n", out)
        command = re.search(r"run (orch\.py review-round .*)$", out.splitlines()[-1])[1]
        self.assertIn('--ref "$FULL_REF"', command)
        self.assertEqual(self.ledger.read_text() if self.ledger.exists() else "", before)
        held = self.land(risk="low", rc=3)
        self.assertIn("candidate: github.com/team/example#7", held)
        self.assertIn('land-check --ref "$FULL_REF"', held)

    def test_869_printed_flattened_ref_finds_the_canonical_rounds(self):
        self.remotes("team")
        self.ref = "github.com/team/example#7"
        first = self.head
        self.record("r0", first, "--finding-class", "security", result="findings")
        self.advance("fix")
        self.ref = "github.com-team-example#7"
        out = self.record("r1", self.head, "--delta-from", first, "--resolves", "r0")
        self.assertIn("round: 2/3 for github.com/team/example#7", out)
        self.assertIn("review complete", out)
        rows = [json.loads(line) for line in self.ledger.read_text().splitlines()]
        self.assertEqual([row["ref"] for row in rows if row.get("event") == "review-round"],
                         ["github.com/team/example#7", "github.com-team-example#7"])

    def test_r1_f2_legacy_pull_url_rows_stay_readable(self):
        """Base stored --ref https://github.com/team/example/pull/7 as its cleaned spelling."""
        self.remotes("team")
        self.ref = "github.com/team/example#7"
        first = self.head
        self.record("r0", first, "--finding-class", "security", result="findings")
        self.ledger.write_text(self.ledger.read_text().replace('"github.com/team/example#7"',
                                                               '"https:-github.com-team-example-pull-7"'))
        self.advance("fix")
        self.ref = "github.com/team/example#7"
        self.assertIn("review complete", self.record("r1", self.head, "--delta-from", first, "--resolves", "r0"))
        for ref in ("https://github.com/team/example/pull/7", "github.com/team/example#7", "Team/Example#7"):
            with self.subTest(ref=ref):
                self.ref = ref
                self.assertIn("action: land now", self.land(risk="low"))


    def test_g3_escalation_reads_findings_recorded_with_the_same_spelling(self):
        """#891 r2 G3: rows keep the typed spelling, so escalate's finding total still finds them."""
        self.remotes("team")
        for index, label in enumerate(("example#7", "team/example#7")):
            with self.subTest(label=label):
                self.ref = label
                self.record(f"f{index}", self.head, *("--finding-class", "security") * 3, result="findings")
                self.assertEqual(orch._finding_total(str(self.ledger), "example", label, "engine-a", {}), 3)

    def test_g4_hostless_authorized_exception_still_applies(self):
        self.remotes("team")
        self.policy.write_text('- Repo-name: example\n'
                               '- Review-options: {"cross_family_high_risk": true, "allow_authorized_exception": true}\n')
        for index, label in enumerate(("example#7", "team-example#7")):
            with self.subTest(label=label):
                self.ref = label
                self.scope()
                self.review(f"same-{index}", "pool-c", "engine-z")
                approval = {"repo": "example", "ref": label, "base": self.base, "head": self.head,
                            "approval": "https://example.invalid/approval/7"}
                Path(self.env["AGENT_ORCHESTRATION_ASSETS"]).write_text(
                    f"version: 1\npreferences:\n  review:\n    authorized_exceptions:\n      - {json.dumps(approval)}\n")
                self.assertIn("review receipt: authorized exception", self.land())

    def test_chained_transfers_hold_landing_with_the_repair_commands(self):
        self.remotes("team")
        self.ref = "github.com/team/example#7"
        Path(self.env["AGENT_ORCHESTRATION_ASSETS"]).write_text(
            'preferences: {review: {repo_transfers: {"github.com/a/example": "github.com/b/example", '
            '"github.com/b/example": "github.com/team/example"}}}\n')
        out = self.land(risk="low", rc=3)
        self.assertIn("repair preferences.review.repo_transfers in base assets.yaml until orch.py check", out)
        self.assertIn("passes, then run orch.py land-check --ref 'github.com/team/example#7'", out)


class TransferChecks(unittest.TestCase):
    def test_assets_check_rejects_scoped_or_malformed_transfers(self):
        scoped = {"harnesses": {"codex": {"preferences": {"review": {"repo_transfers": {}}}}}}
        self.assertTrue(identity.has_scoped_transfers(orch, scoped))
        self.assertFalse(identity.has_scoped_transfers(orch, {"preferences": {"review": {"repo_transfers": {}}}}))
        self.assertIsNone(identity.transfers(orch, {"preferences": {"review": {"repo_transfers": "x"}}}))


if __name__ == "__main__":
    unittest.main()
