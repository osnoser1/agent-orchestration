"""Versioned change facts, legacy compatibility and advisory-only matching."""

import json
import unittest
from pathlib import Path
from unittest.mock import patch

from tests._isolation import isolate_module, run_cli
from tests._orch_test_support import orch
from tests.test_land_receipts import ReceiptFixture, SKILL

setUpModule = isolate_module
refs = orch._refs


def stored(value, *remotes, namespace="example"):
    return {"repo": namespace, "ref": orch._clean_ref(value),
            "ref_identity": refs.resolve_ref(orch, value, namespace, remotes)}


class RefIdentity(unittest.TestCase):
    def test_only_allowlisted_credential_query_parameters_are_removed(self):
        url = "https://storage.example/object"
        cases = (
            (url, "access_token"),
            (url, "private_token"),
            (url, "X-Amz-Signature"),
            (url, "X-Amz-Credential"),
            (url, "X-Amz-Security-Token"),
            ("https://github.com/settings/profile", "token"),
            ("https://gitlab.com/users/sign_in", "token"),
        )
        for base, key in cases:
            with self.subTest(base=base, key=key):
                dirty = f"{base}?id=101&{key.upper()}=FAKE-TOKEN&next=a%2Fb#details"
                self.assertEqual(refs.strip_url_credentials(dirty), f"{base}?id=101&next=a%2Fb#details")
        self.assertEqual(refs.strip_url_credentials(f"{url}?access%5Ftoken=FAKE-TOKEN;id=101"), f"{url}?id=101")
        for base in (url, "https://github.com.example/settings/profile", "https://github.com@tracker.example/view"):
            dirty = (f"{base}?key=ABC-101&issue=7&bug=8&change=9&c=10&p=11&number=12&token=public"
                     "&custom_token=public&apikey=public&client_secret=public&session=public&sig=public"
                     "&access-token=public&X-Amz-Date=public#access_token=public")
            with self.subTest(base=base):
                self.assertEqual(refs.strip_url_credentials(dirty), dirty.replace("github.com@", ""))

    def test_sanitized_url_corpus_preserves_distinct_item_refs(self):
        corpus = (
            ("https://jira.example/secure/ViewIssue.jspa?key=ABC-{}&access_token=FAKE-TOKEN",
             "https://jira.example/secure/ViewIssue.jspa?key=ABC-{}"),
            ("https://bugzilla.example/show_bug.cgi?id={}&private_token=FAKE-TOKEN",
             "https://bugzilla.example/show_bug.cgi?id={}"),
            ("https://review.example.org/?access_token=FAKE-TOKEN#/c/{}/",
             "https://review.example.org/#/c/{}/"),
            ("https://gitlab.com/team/example/-/merge_requests/{}?private_token=FAKE-TOKEN#discussion",
             "https://gitlab.com/team/example/-/merge_requests/{}"),
            ("https://github.com/team/example/pull/{}?tab=files#discussion",
             "https://github.com/team/example/pull/{}"),
            ("ssh://git:FAKE-TOKEN@[2001:db8::1]:22/team/example?rev={}#stable",
             "ssh://[2001:db8::1]:22/team/example?rev={}#stable"),
        )
        for raw, public in corpus:
            with self.subTest(url=public):
                clean = [refs.strip_url_credentials(raw.format(number)) for number in (101, 202)]
                self.assertEqual(clean, [public.format(number) for number in (101, 202)])
                self.assertNotEqual(*clean)
        self.assertEqual(refs.strip_url_credentials("git@forge.test:team/example"), "git@forge.test:team/example")

    def test_versioned_rows_ignore_labels_and_invalid_proofs(self):
        repo = "forge.test/group/sub/example"
        target = stored(f"https://{repo}/pull/7", repo)
        changed = dict(target, ref="PR-8", repo="renamed")
        self.assertEqual(refs.classify_refs(orch, target, changed), "same")
        for invalid in (None, [], {}, {"version": True}, {"version": 2}, {"proof": {}},
                        {"authority": "other.test"}, {"item_id": 7}, {"kind": "unknown"}):
            fact = dict(target["ref_identity"], **invalid) if invalid else invalid
            bad = dict(target, ref_identity=fact)
            self.assertEqual(refs.classify_refs(orch, target, bad), "unresolved")
            self.assertEqual(refs.classify_refs(orch, bad, bad), "unresolved")

    def test_explicit_routes_and_ambiguous_legacy_facts(self):
        for repo in ("github.example/team/example", "gitlab.example/team/example", "host:443/a/b"):
            mr = stored(f"https://{repo}/-/merge_requests/7", repo)
            issue = stored(f"https://{repo}/-/issues/7", repo)
            old = dict(mr, ref_identity=dict(mr["ref_identity"], proof={"fetch": repo}))
            if repo.startswith("host:"):
                self.assertNotIn("proof", mr["ref_identity"])
                continue
            self.assertEqual(refs.classify_refs(orch, mr, issue), "distinct")
            old_issue = dict(issue, ref_identity=dict(issue["ref_identity"], proof={"fetch": repo}))
            self.assertEqual(refs.classify_refs(orch, old_issue, issue), "same")
            for ambiguous in (old, stored(repo + "#7", repo), stored("team/example#7", repo), {"ref": repo + "#7"}):
                for other in (ambiguous, mr, issue):
                    self.assertEqual(refs.classify_refs(orch, ambiguous, other), "unresolved")
                    self.assertEqual(refs.classify_refs(orch, other, ambiguous), "unresolved")
                self.assertEqual(refs.classify_refs(orch, ambiguous, stored(repo + "#8", repo)), "distinct")

    def test_live_github_proof_is_scoped_to_the_target(self):
        from argparse import Namespace

        repo = "code.example/team/example"
        target = repo + "#7"
        args = Namespace(cmd="land-check", target=target, adapter="github")
        landing = orch._sibling_module("orch_landing")
        once = orch._sibling_module("orch_landing_once")
        issue = stored(f"https://{repo}/issues/7", repo)
        with refs.change_input(orch, args), patch.object(orch._forge, "fetch_repositories", return_value=[("origin", repo)]):
            change = refs.current_change()
            self.assertEqual(change.target("example")[0][0], "unknown")
            with patch.object(landing, "github_landing_state", side_effect=ValueError):
                self.assertRaises(ValueError, once._github_landing_state, orch, args)
            self.assertEqual(change.fact["kind"], "unknown")
            with patch.object(landing, "github_landing_state", return_value=("a" * 40, "main", "open", ())):
                once._github_landing_state(orch, args)
            self.assertEqual(change.target("example")[0][0], "github")
            row = change.decorate(dict(event="review-round", repo="example", ref=target))
            self.assertEqual(refs.classify_refs(orch, row, issue), "same")
            self.assertEqual(refs.classify_refs(orch, row, stored(target, repo)), "same")
            row["ref_identity"] = dict(row["ref_identity"], item_id="8")
            self.assertEqual(refs.classify_refs(orch, row, issue), "unresolved")

    def test_legacy_spelling_is_not_proof(self):
        repo = "github.com/team/example"
        target = stored(repo + "#7", repo)
        for label in ("PR-7", "#7", "7", "example#7", "team/example#7", "github.com-team-example#7",
                      "https:-github.com-team-example-pull-7", "https:-github.com-team-example-issues-7"):
            legacy = {"ref": label, "repo": "example"}
            self.assertEqual(refs.classify_refs(orch, target, legacy), "unresolved")
            self.assertNotIn("ref_identity", legacy)
        for label in ("GitHub.com/TEAM/example.git#7", "https://github.com/team/example/pull/7/files?q=s#tab",
                      "https://github.com/team/example/issues/7"):
            self.assertEqual(refs.classify_refs(orch, target, {"ref": label}), "same")
        for label in ("github.com/other/example#7", "github.com/team/example#8"):
            self.assertEqual(refs.classify_refs(orch, target, {"ref": label}), "distinct")

    def test_local_ids_are_lossless_and_namespaced(self):
        local = stored("A/B " + "x" * 90)
        other = stored("A-B " + "x" * 90)
        self.assertEqual(local["ref"], other["ref"])
        self.assertEqual(refs.classify_refs(orch, local, other), "unresolved")
        self.assertEqual(refs.classify_refs(orch, stored("EX-7"), {"repo": "example", "ref": "EX-7"}), "same")
        self.assertEqual(refs.classify_refs(orch, stored("EX-7"), stored("EX-7", namespace="other")), "distinct")
        self.assertNotIn("private", json.dumps(stored("/private/path/EX-7")))

    def test_only_named_repositories_can_supply_fetch_proof(self):
        repo = "github.com/me/example"
        for value in ("PR-7", "#7", "7", "example#7", "github.com-me-example#7"):
            with self.subTest(value=value):
                row = stored(value, repo)
                self.assertNotIn("proof", row["ref_identity"])
                self.assertEqual(refs.classify_refs(orch, row, stored(repo + "#7", repo)), "unresolved")
        for route in ("pulls", "pull-requests", "pull", "-/merge_requests"):
            value = f"https://login:password@forge.test/me/example/{route}/7?diff=split#tab"
            fact = stored(value, "forge.test/me/example")["ref_identity"]
            self.assertEqual(fact["proof"], {"fetch": "forge.test/me/example", "route": route.split("/")[-1]})
            self.assertEqual((fact["kind"], fact["item_id"]), ("pr", "7"))

    def test_identical_unproven_claims_are_unresolved(self):
        for label in ("PR-7", "example#7", "team/example#7", "github.com/team/example#7"):
            self.assertEqual(refs.classify_refs(orch, stored(label), stored(label)), "unresolved")

    def test_unverified_kind_survives_missing_remote(self):
        for route, kind in (("issues", "issue"), ("pull", "pr"), ("-/merge_requests", "pr")):
            fact = stored(f"https://forge.test/team/example/{route}/7")["ref_identity"]
            self.assertEqual((fact["kind"], fact["item_kind"]), ("unverified", kind))

    def test_unverified_kind_is_stored_only_when_the_input_states_it(self):
        for label, kind in (("pr 7", "pr"), ("PR#7", "pr"), ("#7", "unknown"), ("7", "unknown"),
                            ("example#7", "unknown"), ("team/example#7", "unknown"),
                            ("gitlab.com/g/r#7", "unknown"), ("https://github.com/team/example/tree/main", "unknown"),
                            ("https:-github.com-team-example-pull-7", "unknown")):
            fact = stored(label)["ref_identity"]
            self.assertEqual((fact["kind"], fact["item_kind"]), ("unverified", kind), label)
        repo = "gitlab.com/g/r"
        self.assertEqual(stored(f"https://{repo}/-/merge_requests/7", repo)["ref_identity"]["kind"], "pr")

    def test_legacy_local_spellings_are_candidates_only(self):
        for label in ("feature/login", "EX 7", "JIRA-12 fix", "ABC-1+2", "release/2.0"):
            new = stored(label)
            old = {"repo": "example", "ref": new["ref"]}
            self.assertEqual(refs.classify_refs(orch, old, new), "unresolved")
            self.assertEqual(refs.classify_refs(orch, new, old), "unresolved")
            self.assertEqual(refs.classify_refs(orch, stored(old["ref"]), new), "unresolved")

    def test_command_decodes_constant_target_once(self):
        from argparse import Namespace

        repo = "git.test/team/example"
        row = stored(repo + "#7", repo)
        args = Namespace(cmd="review-round", ref=repo + "#7")
        with refs.change_input(orch, args), patch.object(refs, "_decode", wraps=refs._decode) as decode, \
                patch.object(orch._forge, "fetch_repositories", return_value=[("upstream", repo)]):
            for _ in range(20):
                self.assertTrue(refs.shadow_match(row, True, "review-round", "example"))
            self.assertEqual(decode.call_count, 21)

    def test_f3_tabs_and_f5_ports(self):
        ssh = orch._landing_remote_repo("ssh://git@git.test:443/team/example.git")
        web = orch._landing_remote_repo("https://git.test:443/team/example.git")
        a, b = stored(ssh + "#7", ssh), stored(web + "#7", web)
        self.assertEqual(refs.classify_refs(orch, a, b), "distinct")
        for tab in ("files", "commits", "checks", "conversation", "changes"):
            url = f"https://user:pass@git.test:443/team/example/pull/7/{tab}?diff=split#discussion"
            fact = stored(url, web)
            self.assertEqual(refs.classify_refs(orch, fact, b), "unresolved")
            self.assertEqual(refs.classify_refs(orch, fact, stored(f"https://{web}/pull/7", web)), "same")
            for token in ("user", "pass", "diff", "discussion"):
                self.assertNotIn(token, json.dumps(fact["ref_identity"]))
        github = orch._landing_remote_repo("ssh://git@ssh.github.com:443/TEAM/EXAMPLE.git")
        self.assertEqual(refs.classify_refs(orch, stored("team/example#7", github),
                                           stored("github.com/team/example#7", "github.com/team/example")), "same")


class ChangeLedger(ReceiptFixture, unittest.TestCase):
    def rows(self, event):
        return [row for row in map(json.loads, self.ledger.read_text().splitlines()) if row["event"] == event]

    def test_query_and_fragment_changes_do_not_inherit_landing_or_review_evidence(self):
        for index, template in enumerate((
            "https://bugzilla.example/show_bug.cgi?id={}",
            "https://review.example.org/#/c/{}/",
            "https://jira.example/secure/ViewIssue.jspa?key=ABC-{}",
        )):
            with self.subTest(template=template):
                case = self.root / f"items-{index}"
                case.mkdir()
                self.ledger = case / "ledger.jsonl"
                self.env["AGENT_ORCHESTRATION_ASSETS"] = str(case / "assets.yaml")
                self.ref = template.format(101)
                self.scope()
                self.assertIn("round: 1/3", self.record("a1", self.head))
                self.assertIn("action: land now", self.land())
                self.ref = template.format(202)
                self.assertIn("action: hold landing", self.land(rc=3))
                self.advance(f"change {index}")
                self.ref = template.format(101)
                self.assertIn("round: 2/3", self.record("a2", self.head))
                self.ref = template.format(202)
                self.assertIn("round: 1/3", self.record("b1", self.head))

    def test_ref_credentials_are_removed_before_recording_or_output(self):
        self.git("remote", "set-url", "origin", "https://github.com/team/example.git")
        web = "https://github.com/team/example/pull/7"
        gitlab = "https://gitlab.test/g/r/-/merge_requests/7"
        jira = "https://jira.example/secure/ViewIssue.jspa"
        ssh = "git@forge.test:team/example"
        for index, (raw, clean) in enumerate((
            ("https://FAKE-USER:FAKE-TOKEN-1@github.com/team/example/pull/7", web),
            ("https://FAKE-TOKEN-2@github.com/team/example/pull/7", web),
            (web + "?private_token=FAKE-TOKEN-3", web),
            (web + "?access_token=FAKE-TOKEN-4#FAKE-FRAGMENT", web),
            (gitlab + "?private_token=FAKE-TOKEN-5", gitlab),
            (jira + "?key=ABC-101&private_token=FAKE-TOKEN-6&X-Amz-Signature=FAKE-TOKEN-7",
             jira + "?key=ABC-101"),
            (ssh, ssh),
        )):
            self.ledger = self.root / f"ref-{index}.jsonl"
            for event, options in (
                ("gate", ["land-check", "--risk", "high", *self.range]),
                ("implementation", ["scope", "--base", self.base, "--author", "pool-a:engine-a@high",
                                    "--author-role", "orchestrator"]),
                ("review-round", ["review-round", "--run-id", "review", "--result", "clean",
                                  "--evidence", "checks:green", "--implementer", "engine-a",
                                  "--reviewer", "pool-b:engine-b@high", *self.range]),
                ("select-receipt", ["select", "--role", "reviewer", "--implementer", "engine-a",
                                    "--complexity", "hard", "--risk", "high", "--available", "pool-b:engine-b",
                                    "--run-id", "select"]),
                ("friction", ["log", "--event", "friction", "--note", "slow checks",
                              "--category", "automated-checks", "--severity", "P3"]),
            ):
                with self.subTest(ref=raw, command=options[0]):
                    result = run_cli(SKILL / "scripts/orch.py", *options, "--ref", raw,
                                     "--catalog", str(self.catalog), "--ledger", str(self.ledger),
                                     cwd=self.checkout, env=self.env, capture_output=True, text=True)
                    for output in (result.stdout, result.stderr, self.ledger.read_text()):
                        self.assertNotIn("FAKE-", output)
                        self.assertNotIn("_token=", output)
                    self.assertEqual(result.returncode, 3 if event == "gate" else 0, result.stdout + result.stderr)
                    self.assertEqual(result.stderr.count("advisory: removed URL credentials"), int(raw != clean))
                    row = self.rows(event)[-1]
                    if event != "gate":
                        self.assertEqual(row["ref"], orch._clean_ref(clean))
                        if raw == ssh:
                            self.assertEqual(row["ref_identity"]["local_id"], ssh)

    def test_ref_credentials_are_removed_from_corrected_commands(self):
        raw = "https://FAKE-TOKEN-1@forge.test/g/r/pull/7?access_token=FAKE-TOKEN-2"
        result = run_cli(SKILL / "scripts/orch.py", "land-check", f"--ref={raw}", "--risk", "low",
                         "--repo-dir", "missing", cwd=self.checkout, env=self.env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 2)
        self.assertNotIn("FAKE-TOKEN", result.stderr)
        self.assertIn("--ref=https://forge.test/g/r/pull/7", result.stderr)
        self.assertEqual(result.stderr.count("advisory: removed URL credentials"), 1)

    def test_f3_disk_round_trip_and_shadow_only(self):
        repo = "git.test/" + "long-group-" * 6 + "/example"
        self.git("remote", "set-url", "origin", f"https://login:password@{repo}.git")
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
        self.assertIn("current=distinct shadow=unresolved", output)
        rows = self.rows("review-round")
        self.assertEqual(len(rows), 3)
        self.assertEqual(len(rows[0]["ref"]), 64)
        scope = self.rows("implementation")[0]
        for i, row in enumerate(rows[:2], 1):
            self.assertEqual(sum(refs.classify_refs(orch, prior, row) == "same" for prior in rows[:i]), i)
            self.assertEqual(row["ref_identity"], scope["ref_identity"])
            self.assertEqual(row["ref_identity"]["proof"], {"fetch": repo, "route": "pull"})
        self.assertEqual(rows[-1]["ref_identity"]["kind"], "unknown")
        self.assertIn({"reader": "cap", "current": "distinct", "shadow": "unresolved"}, rows[-1]["ref_shadow"])

    def test_f1_owner_change_and_amendment_keep_original_proof(self):
        self.git("remote", "set-url", "origin", "https://github.com/old/example.git")
        self.ref = "old/example#7"
        self.record("first", self.head, result="findings")
        self.git("remote", "set-url", "origin", "https://github.com/new/example.git")
        self.record("first", self.head, "--finding-class", "security", result="findings")
        self.ref = "github.com/new/example#7"
        self.record("next", self.head, "--finding-class", "security", result="findings")
        original, amendment, next_round = self.rows("review-round")
        self.assertEqual(original["ref_identity"], amendment["ref_identity"])
        self.assertEqual(refs.classify_refs(orch, original, next_round), "distinct")
        self.assertIn({"reader": "cap", "current": "same", "shadow": "distinct"}, next_round["ref_shadow"])

    def test_f2_collision_and_legacy_amendment(self):
        self.git("remote", "set-url", "origin", "https://github.com/a-b/example.git")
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
        self.ref = "team/example#7"
        self.git("remote", "set-url", "origin", "git@github.com:team/example.git")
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
        self.git("remote", "remove", "origin")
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

    def test_security_blocker_in_fork_only_checkout(self):
        self.git("remote", "set-url", "origin", "https://github.com/me/example.git")
        self.ref = "PR-7"
        self.record("blocker", self.head, "--finding-class", "security", result="findings")
        self.git("remote", "add", "upstream", "https://github.com/team/example.git")
        self.git("update-ref", "refs/remotes/upstream/main", self.base)
        self.git("symbolic-ref", "refs/remotes/upstream/HEAD", "refs/remotes/upstream/main")
        self.ref = "github.com/team/example#7"
        self.advance("new patch")
        output = self.record("fresh", self.head)
        self.assertIn("round: 2/3", output)
        self.assertIn("advisory: github.com/team/example#7", output)
        self.git("update-ref", "-d", "refs/remotes/upstream/main")
        self.assertIn("hold landing", self.land(risk="low", rc=3))
        blocker, fresh = self.rows("review-round")
        self.assertNotIn("proof", blocker["ref_identity"])
        self.assertEqual(refs.classify_refs(orch, blocker, fresh), "unresolved")
        for reader in ("peers", "cap"):
            self.assertIn({"reader": reader, "current": "same", "shadow": "unresolved"}, fresh["ref_shadow"])

    def test_named_project_accepts_exact_cwd_remote(self):
        repo = "github.com/team/example"
        self.git("remote", "set-url", "origin", f"https://{repo}.git")
        for command, event, options in (
            ("review-round", "review-round", ["--repo-name", "example", "--result", "findings"]),
            ("select", "select-receipt", ["--repo", "example", "--role", "reviewer", "--implementer", "engine-a",
                                          "--complexity", "hard", "--risk", "high", "--available", "pool-b:engine-b"]),
        ):
            result = run_cli(SKILL / "scripts/orch.py", command, *options, "--ref", repo + "#7",
                             "--run-id", command, "--catalog", str(self.catalog), "--ledger", str(self.ledger),
                             cwd=self.checkout, env=self.env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(self.rows(event)[-1]["ref_identity"]["proof"], {"fetch": repo})

    def test_checkout_evidence_across_reviewer_directories(self):
        from shutil import copytree

        self.git("remote", "set-url", "origin", "https://github.com/team/example.git")
        self.ref = "github.com/team/example#7"
        self.cli("select", "--repo-dir", str(self.checkout), "--role", "reviewer", "--implementer", "engine-a",
                 "--complexity", "hard", "--risk", "high", "--available", "pool-b:engine-b",
                 "--ref", self.ref, "--run-id", "reviewer")
        selection, = self.rows("select-receipt")
        self.checkout = copytree(self.checkout, self.root / "reviewer")
        self.record("reviewer", self.head)
        review, = self.rows("review-round")
        self.assertEqual(selection["ref"], "github.com-team-example#7")
        self.assertEqual(review["ref"], self.ref)
        self.assertEqual(refs.classify_refs(orch, selection, review), "same")

    def test_checkout_reader_compares_only_rows_with_commit_evidence(self):
        identity = orch._sibling_module("orch_repo_identity")
        bare = dict(event="dispatch-check", repo="elsewhere", ref="PR-7")
        backed = dict(event="review-round", repo="example", ref="PR-7", head=self.head)
        self.ledger.write_text("".join(json.dumps(row) + "\n" for row in (bare, backed)))
        names = set()
        with patch.object(refs, "shadow_match", side_effect=lambda row, admitted, *_, **__: admitted) as match:
            rows = identity.ref_rows(orch, str(self.ledger), "PR-7", names, str(self.checkout), None)
        self.assertEqual([row["repo"] for _, row in rows], ["example"])
        self.assertEqual([call.args[0]["repo"] for call in match.call_args_list], ["example"])
        self.assertEqual(names, {orch._repo_key("example")})

    def test_default_checkout_writes_what_the_explicit_checkout_writes(self):
        repo = "github.com/team/example"
        self.git("remote", "set-url", "origin", f"https://{repo}.git")
        scope = ["scope", "--base", self.base, "--author", "pool-a:engine-a@high", "--author-role", "orchestrator"]
        review = ["review-round", "--result", "findings", "--evidence", "checks:green", "--implementer", "engine-a",
                  "--reviewer", "pool-b:engine-b@high", *self.range]
        log = ["log", "--event", "friction", "--note", "slow checks", "--category", "automated-checks", "--severity", "P3"]
        for event, command, checkout in (("implementation", scope, ["--repo", "."]),
                                         ("review-round", review, ["--repo-dir", "."]),
                                         ("friction", log, ["--repo-dir", "."])):
            facts = []
            for index, flags in enumerate(([], checkout)):
                self.ledger = self.root / f"{event}-{index}.jsonl"
                run = ["--run-id", f"r{index}"] if event == "review-round" else []
                result = run_cli(SKILL / "scripts/orch.py", *command, *flags, *run, "--ref", "team/example#7",
                                 "--catalog", str(self.catalog), "--ledger", str(self.ledger),
                                 cwd=self.checkout, env=self.env, capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                facts.append(self.rows(event)[-1]["ref_identity"])
            default, explicit = facts
            self.assertEqual(default, explicit, event)
            self.assertEqual(default["proof"], {"fetch": repo}, event)

    def test_default_fork_only_checkout_stays_unproven(self):
        self.git("remote", "set-url", "origin", "https://github.com/me/example.git")
        for index, label in enumerate(("team/example#7", "github.com/team/example#7")):
            result = run_cli(SKILL / "scripts/orch.py", "review-round", "--run-id", f"r{index}", "--ref", label,
                             "--result", "findings", "--evidence", "checks:green", "--implementer", "engine-a",
                             "--reviewer", "pool-b:engine-b@high", *self.range, "--catalog", str(self.catalog),
                             "--ledger", str(self.ledger), cwd=self.checkout, env=self.env,
                             capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertNotIn("proof", self.rows("review-round")[-1]["ref_identity"])

    def test_project_name_never_selects_a_directory(self):
        self.git("remote", "set-url", "origin", "https://github.com/me/unrelated.git")
        (self.checkout / "example").mkdir()
        result = run_cli(SKILL / "scripts/orch.py", "select", "--role", "reviewer", "--ref", "me/unrelated#7",
                         "--repo", "example", "--run-id", "pick", "--implementer", "engine-a",
                         "--complexity", "hard", "--risk", "high", "--available", "pool-b:engine-b",
                         "--catalog", str(self.catalog), "--ledger", str(self.ledger), cwd=self.checkout,
                         env=self.env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("proof", self.rows("select-receipt")[-1]["ref_identity"])

    def test_escalate_binds_the_current_checkout_only_without_a_project_name(self):
        repo = "github.com/me/unrelated"
        self.git("remote", "set-url", "origin", f"https://{repo}.git")
        for name, flags in (("named", ["--repo-name", "other"]), ("default", [])):
            self.ledger = self.root / f"{name}.jsonl"
            result = run_cli(SKILL / "scripts/orch.py", "escalate", "--role", "implementer", *flags,
                             "--ref", "me/unrelated#7", "--current", "pool-a:engine-a@medium", "--cause", "rework",
                             "--available", "pool-a:engine-a,pool-b:engine-b", "--complexity", "hard",
                             "--risk", "high", "--run-id", "probe", "--catalog", str(self.catalog),
                             "--ledger", str(self.ledger), cwd=self.checkout, env=self.env,
                             capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            for event in ("select-receipt", "escalate"):
                fact = self.rows(event)[-1]["ref_identity"]
                if flags:
                    self.assertEqual((fact["kind"], fact["item_kind"]), ("unverified", "unknown"), event)
                else:
                    self.assertEqual(fact["proof"], {"fetch": repo}, event)

    def test_land_check_name_keeps_its_checkout_default(self):
        self.git("remote", "set-url", "origin", "https://github.com/team/example.git")
        self.ref = "team/example#7"
        self.scope()
        self.record("r1", self.head)
        for name, flags in (("example", []), ("example", ["--repo", "."]), ("other", [])):
            size = self.ledger.stat().st_size
            result = run_cli(SKILL / "scripts/orch.py", "land-check", "--repo-name", name, *flags, "--ref", self.ref,
                             "--risk", "low", *self.range, "--catalog", str(self.catalog),
                             "--ledger", str(self.ledger), cwd=self.checkout, env=self.env,
                             capture_output=True, text=True)
            refresh = "advisory: run git fetch origin immediately before land-check to verify the current target"
            advisories = [line for line in result.stdout.splitlines() if "advisory:" in line]
            self.assertEqual(advisories, [] if name == "other" else [refresh], flags)
            rows = [json.loads(line) for line in self.ledger.read_bytes()[size:].splitlines()]
            for row in rows:
                self.assertNotIn("ref_shadow", row, flags)
                if name == "other":
                    self.assertNotIn("ref_identity", row)
        self.assertIn("map other to example", result.stdout)

    def test_selection_cannot_borrow_an_unrelated_checkout(self):
        self.git("remote", "set-url", "origin", "https://github.com/me/unrelated.git")
        for index, label in enumerate(("PR-7", "me/unrelated#7")):
            result = run_cli(SKILL / "scripts/orch.py", "select", "--role", "reviewer", "--ref", label,
                             "--repo", "example", "--run-id", f"pick-{index}", "--implementer", "engine-a",
                             "--complexity", "hard", "--risk", "high", "--available", "pool-b:engine-b",
                             "--catalog", str(self.catalog), "--ledger", str(self.ledger), cwd=self.checkout,
                             env=self.env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            row = self.rows("select-receipt")[-1]
            self.assertEqual(row["repo"], "example")
            self.assertNotIn("proof", row["ref_identity"])

    def test_checkout_commit_keeps_local_identity_across_project_rename(self):
        self.configure_target("- Repo-name: old-name\n")
        self.record("blocker", self.head, "--finding-class", "security", result="findings")
        self.configure_target("- Repo-name: new-name\n")
        self.advance("new patch")
        output = self.record("fresh", self.head)
        self.assertEqual([row["repo"] for row in self.rows("review-round")], ["old-name", "new-name"])
        self.assertNotIn("shadow=distinct", output)

    def test_alias_keeps_security_history_across_project_rename(self):
        self.configure_target("- Repo-name: old-name\n")
        self.record("blocker", self.head, "--finding-class", "security", result="findings")
        self.configure_target("- Repo-name: new-name\n")
        Path(self.env["AGENT_ORCHESTRATION_ASSETS"]).write_text(
            "preferences: {ledger: {repo_aliases: {old-name: new-name}}}\n")
        self.advance("new patch")
        output = self.record("fresh", self.head)
        self.assertIn("round: 2/3", output)
        self.assertNotIn("shadow=distinct", output)
        before, after = self.rows("review-round")
        self.assertEqual(before["ref_identity"]["namespace"], "old-name")
        self.assertEqual(after["ref_identity"]["namespace"], "new-name")
        self.assertNotIn("ref_shadow", after)

    def test_standalone_ledger_attempt_keeps_the_original_filter(self):
        self.ledger.write_text(json.dumps(dict(event="select", ref="EX-7", repo="example", role="reviewer")) + "\n")
        with patch.object(orch._ledger, "_refs", None):
            self.assertIn("select", orch._ledger_attempt(self.ledger, "example", "EX-7", "reviewer", {}))
            self.assertFalse(orch._ledger_attempt(self.ledger, "example", "EX-8", "reviewer", {}))

    def test_legacy_local_blocker_shows_original_input(self):
        self.ref = "feature/login"
        self.record("blocker", self.head, "--finding-class", "security", result="findings")
        legacy = self.rows("review-round")[0]
        legacy.pop("ref_identity")
        self.ledger.write_text(json.dumps(legacy) + "\n")
        output = self.record("fresh", self.head)
        self.assertIn("advisory: feature/login", output)
        self.assertIn("current=same shadow=unresolved", output)
        self.assertNotIn("shadow=distinct", output)
