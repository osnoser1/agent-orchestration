import re
import subprocess
from pathlib import Path
from unittest.mock import patch

from tests._isolation import bind_orch, isolate_module
from tests._orch_test_support import CLI_NOW, _hours_ago, _OrchCliFixture, orch

setUpModule = isolate_module

ORCH = Path(__file__).resolve().parents[1] / "skills/agent-orchestration/scripts/orch.py"
TRACKER = "https://github.com/team/demo-app/issues/12"
TARGET = "maintainers/sample-skill"
UPSTREAM = f"https://github.com/{TARGET}/issues/42"
SAFE_UPSTREAM = f"https://redirect.github.com/{TARGET}/issues/42"


class RetroComponentTests(_OrchCliFixture):
    def check(self, repo, *args, want=0):
        return self.cli("retro-check", "--repo", repo, *args, want=want)

    def test_claim_routes_only_its_skill_rows_and_accepts_them_for_filing(self):
        self.write_assets("  ledger: {repo_aliases: {sample-skill: skill-repo}}\n"
                          "  retro: {upstream_auto: [Maintainers/Sample-Skill]}\n")
        self.seed(
            {"event": "friction", "repo": "demo-app", "severity": "P0", "note": "legacy project"},
            {"event": "friction", "repo": "demo-app", "severity": "P1", "component": "skill:sample-skill", "note": "first"},
            {"event": "friction", "repo": "another-app", "severity": "P3", "component": "skill:sample-skill", "note": "second"},
            {"event": "friction", "repo": "demo-app", "severity": "P0", "component": "skill:another-skill", "note": "other"},
        )
        project = self.check("demo-app", "--full")
        self.assertIn("friction: 2 new row(s)", project)
        self.assertIn("legacy project", project)
        self.assertNotIn("row 2:", project)
        self.assertIn("row 4:", project)
        start = self.cli("log", "--event", "retro", "--phase", "start", "--if-due", "--repo", "sample-skill")
        claim = start.split("--claim ")[-1].strip()
        report = self.check("sample-skill", "--claim", claim, "--full")
        self.assertIn("friction: 2 new row(s) for skill-repo", report)
        self.assertIn("row 3:", report)
        self.assertNotIn("row 4:", report)
        self.check("sample-skill", "--claim", claim, "--file", "fix", "--rows", "2,3", "--severity", "P1")
        self.assertEqual(self.rows()[-1]["rows"], [2, 3])
        finish = self.cli("log", "--event", "retro", "--repo", "sample-skill", "--claim", claim)
        self.assertIn("routed upstream: none\n", finish)
        self.assertIn("friction: 0 new row(s)", self.check("sample-skill"))

    def test_mixed_case_skill_routes_friction_and_gates_with_or_without_alias(self):
        for alias, repo in (("", "Sample-Skill"),
                            ("  ledger: {repo_aliases: {Sample-Skill: Skill-Retro}}\n", "Skill-Retro")):
            with self.subTest(repo=repo):
                self.ledger.unlink(missing_ok=True)
                self.write_assets(alias + "  retro: {upstream_auto: [Maintainers/Sample-Skill], gate_min_resolved: 1}\n")
                self.seed(
                    {"event": "friction", "repo": "demo-app", "severity": "P0", "note": "consumer project"},
                    {"event": "friction", "repo": repo, "severity": "P0", "note": "skill project"},
                    {"event": "friction", "repo": repo, "severity": "P0", "component": "skill:sample-skill", "note": "local skill"},
                    {"event": "friction", "repo": "demo-app", "severity": "P0", "component": "skill:sample-skill", "note": "routed skill"},
                    *({"event": "gate", "gate": "land-check", "ref": "demo-app/PR-42", "ts": _hours_ago(hours),
                       "reason": reason, "component": "skill:sample-skill"}
                      for hours, reason in ((2, "hold"), (1, "resolved-override"))),
                )
                consumer = self.check("demo-app", "--full")
                self.assertIn("friction: 1 new row(s)", consumer)
                self.assertNotIn("routed skill", consumer)
                self.assertNotIn("gate friction:", consumer)
                skill = self.check("Sample-Skill", "--full")
                self.assertIn("friction: 3 new row(s)", skill)
                for note in ("skill project", "local skill", "routed skill"):
                    self.assertIn(note, skill)
                self.assertIn("gate friction: land-check manual clears 1/1", skill)

    def test_unlisted_skill_remains_claimable_in_consumer_retro(self):
        self.seed({"event": "friction", "repo": "demo-app", "severity": "P0",
                   "component": "skill:sample-skill", "note": "stays in the consumer"})
        for preferences in ("", "  retro: {upstream_auto: [maintainers/sample-skill-extra]}\n"):
            with self.subTest(preferences=preferences):
                self.write_assets(preferences)
                self.assertIn("stays in the consumer", self.check("demo-app", "--full"))
                self.assertIn("friction: 0 new row(s)", self.check("sample-skill"))
        self.write_assets()
        start = self.cli("log", "--event", "retro", "--phase", "start", "--if-due", "--repo", "demo-app")
        claim = start.split("--claim ")[-1].strip()
        self.check("demo-app", "--claim", claim, "--file", "fix", "--rows", "1", "--severity", "P0")
        self.assertEqual(self.rows()[-1]["rows"], [1])
        finish = self.cli("log", "--event", "retro", "--repo", "demo-app", "--claim", claim)
        self.assertEqual(finish, "ok: logged retro for demo-app\n")

    def test_friction_defaults_explicit_components_and_failure_attribution(self):
        args = ("log", "--event", "friction", "--ref", "task", "--note", "Navigation", "--repo", "demo-app")
        self.cli(*args)
        self.cli(*args, "--component", "skill:sample-skill")
        self.cli(*args, "--component", "skill:../private", want=1)
        self.cli("failure", "tool execution failed", "--ref", "task", "--role", "implementer", "--repo", str(self.root))
        self.cli("failure", "stop_reason: refusal", "--ref", "task", "--role", "reviewer", "--repo", str(self.root),
                 "--run-id", "refused", "--provider", "claudeAgent")
        self.assertEqual([row["component"] for row in self.rows()],
                         ["project", "skill:sample-skill", "skill:agent-orchestration", "skill:agent-orchestration"])


class RetroUpstreamTests(_OrchCliFixture):
    def setUp(self):
        super().setUp()
        self.seed({"event": "retro", "phase": "start", "repo": "demo-app", "ts": _hours_ago(1), "claim": "c1"},
                  {"event": "filing", "repo": "demo-app", "ts": _hours_ago(1), "claim": "c1", "ref": "group", "issue": "#12"})
        self.body = self.root / "finding.md"
        self.body.write_text("# retro: Fix routing\n\n## Observed problem\n\nRouting goes to the source repo.\n", encoding="utf-8")
        self.invoke = bind_orch(ORCH, self.root, "--assets", str(self.assets), "--ledger", str(self.ledger), "--now", CLI_NOW)
        module = orch._sibling_module("orch_retro_upstream")
        self.forge = self.enterContext(patch.object(module, "_upstream_github", side_effect=self.github))
        self.issues, self.comments = [], []
        self.fail_comment = False
        self.full_name = "Maintainers/Sample-Skill"

    def github(self, *args, body=None, raw=False):
        resource = args[-1]
        if resource == "repos/team/demo-app/issues/12":
            return {"labels": [{"name": "retro:upstream"}]}
        if resource == "repos/maintainers/sample-skill":
            return {"full_name": self.full_name}
        if resource == "repos/maintainers/sample-skill/contents/.github/ISSUE_TEMPLATE/retro-finding.md":
            self.assertTrue(raw)
            return "## Observed problem\n"
        if resource == "repos/maintainers/sample-skill/issues?state=open&per_page=100":
            self.assertEqual(args[:2], ("--paginate", "--slurp"))
            return [[], self.issues.copy()]
        if resource == "repos/maintainers/sample-skill/issues/42":
            return {"number": 42}
        if resource == "repos/maintainers/sample-skill/issues":
            self.assertEqual(args[:2], ("-X", "POST"))
            self.assertEqual(body["labels"], ["retro-finding"])
            self.assertEqual(body["title"], "retro: Fix routing")
            self.assertNotIn(TRACKER, body["body"])
            self.assertNotIn("demo-app", body["body"].casefold())
            match = re.fullmatch(
                r"## Observed problem\n\nRouting goes to the source repo\.\n\n<!-- retro-tracking: ([0-9a-f]{32}) -->",
                body["body"])
            self.assertIsNotNone(match)
            pending = self.rows()[-1]
            self.assertEqual((pending["event"], pending["ref"], pending["target"], pending["marker"]),
                             ("retro-upstream", TRACKER, TARGET, match[1]))
            self.assertNotIn("issue", pending)
            issue = {"number": 42, **body}
            self.issues.append(issue)
            return issue
        if resource == "repos/team/demo-app/issues/12/comments?per_page=100":
            return [self.comments.copy()]
        if resource == "repos/team/demo-app/issues/12/comments":
            if self.fail_comment:
                raise subprocess.CalledProcessError(1, "mock gh")
            self.comments.append(body)
            return body
        self.fail(f"unexpected GitHub call: {args!r}")

    def route(self, *flags, want=0, repo="demo-app", claim="c1"):
        rc, out = self.invoke("retro-check", "--repo", repo, "--claim", claim,
                              "--upstream", TRACKER, "--target-repo", TARGET, *flags)
        self.assertEqual(rc, want, out)
        return out

    def test_unlisted_requires_approval_then_records_manual_filing(self):
        self.assertIn("obtain owner approval", self.route("--issue-body", self.body))
        self.forge.assert_not_called()
        self.write_assets(f"  retro: {{upstream_auto: [{TARGET}-extra]}}\n")
        self.assertIn("obtain owner approval", self.route("--issue-body", self.body))
        self.forge.assert_not_called()
        self.write_assets()
        terms = self.root / "private-terms.txt"
        terms.write_bytes(b"\xff")
        with patch.dict("os.environ", AO_PRIVATE_TERMS=str(terms)):
            self.assertIn("obtain owner approval", self.route("--issue-body", self.body))
            self.forge.assert_not_called()
            self.assertIn(SAFE_UPSTREAM, self.route("--upstream-issue", UPSTREAM))
        self.assertEqual(self.issues, [])
        self.assertEqual(self.comments, [{"body": f"Upstream retro finding: {SAFE_UPSTREAM}"}])
        self.assertIn(f"routed upstream: {SAFE_UPSTREAM}\n",
                      self.cli("log", "--event", "retro", "--repo", "demo-app", "--claim", "c1"))

    def test_redirect_issue_input_and_all_routing_output_are_safe(self):
        for flags in (("--upstream-issue", SAFE_UPSTREAM), ("--upstream-issue", UPSTREAM)):
            with self.subTest(flags=flags):
                output = self.route(*flags)
                self.assertIn(SAFE_UPSTREAM, output)
                for line in output.splitlines():
                    self.assertNotIn(UPSTREAM, line)
                self.assertEqual(self.rows()[-1]["issue"], UPSTREAM)
        self.assertEqual(self.comments, [{"body": f"Upstream retro finding: {SAFE_UPSTREAM}"}])

    def test_auto_filing_reconciles_after_comment_failure_and_reports_on_close(self):
        self.write_assets("  retro: {upstream_auto: [Maintainers/Sample-Skill]}\n")
        self.fail_comment = True
        self.assertIn("retry the same retro-check", self.route("--issue-body", self.body, want=1))
        self.assertEqual(len(self.issues), 1)
        pending = self.rows()[-1]
        self.assertEqual(len(self.rows()), 3)
        self.assertNotIn("issue", pending)
        self.issues[0]["title"] = "A different title"
        self.fail_comment = False
        self.route("--issue-body", self.body)
        self.assertEqual((len(self.issues), len(self.comments), len(self.rows())), (1, 1, 4))
        self.assertEqual(self.comments, [{"body": f"Upstream retro finding: {SAFE_UPSTREAM}"}])
        self.assertEqual(self.rows()[-2], pending)
        self.issues.clear()
        self.forge.reset_mock()
        self.assertIn(SAFE_UPSTREAM, self.route("--issue-body", self.body))
        self.forge.assert_not_called()
        self.assertEqual((len(self.issues), len(self.comments), len(self.rows())), (0, 1, 4))
        rc, out = self.invoke("log", "--event", "retro", "--repo", "demo-app", "--claim", "c1")
        self.assertEqual(rc, 0, out)
        self.assertIn(f"routed upstream: {SAFE_UPSTREAM}\n", out)

    def test_auto_filing_blocks_private_terms_in_each_field(self):
        self.write_assets(f"  retro: {{upstream_auto: [{TARGET}]}}\n")
        terms = self.root / "private-terms.txt"
        terms.write_text("\ufeff# Fix routing\n\n  example-strasse-token  \n", encoding="utf-8")
        for field, title, body in (
            ("title", "Fix pre-Example-Straße-Token-post", "Routing goes to the source repo."),
            ("body", "Fix routing", "Routing includes pre-Example-Straße-Token-post."),
        ):
            with self.subTest(field=field), patch.dict("os.environ", AO_PRIVATE_TERMS=str(terms)):
                self.body.write_text(f"# retro: {title}\n\n## Observed problem\n\n{body}\n", encoding="utf-8")
                out = self.route("--issue-body", self.body, want=1)
                self.assertEqual([line for line in out.splitlines() if line.startswith("action:")],
                                 [f"action: remove the private term from the upstream issue {field} in --issue-body, "
                                  "then retry the same retro-check command"])
                self.assertNotIn("example-strasse-token", out.casefold())
                self.assertFalse(any(call.args[:2] == ("-X", "POST") for call in self.forge.call_args_list))
        self.body.write_text("# retro: Fix routing\n\n## Observed problem\n\nRouting goes to the source repo.\n",
                             encoding="utf-8")
        with patch.dict("os.environ", AO_PRIVATE_TERMS=str(terms)):
            self.assertIn(SAFE_UPSTREAM, self.route("--issue-body", self.body))
        self.assertEqual(len(self.issues), 1)

    def test_auto_filing_rejects_consumer_references_and_accepts_corrected_draft(self):
        self.write_assets(f"  retro: {{upstream_auto: [{TARGET}]}}\n")
        self.seed({"event": "retro-upstream", "repo": "other-app", "ref": "https://github.com/other/consumer/issues/3"})
        for field, span in (("body", TRACKER), ("title", "TeAm/DeMo-App#12"),
                            ("body", "https://redirect.github.com/team/demo-app/issues/12"),
                            ("body", "other/consumer#99")):
            with self.subTest(field=field, span=span):
                title = f"Fix routing {span}" if field == "title" else "Fix routing"
                body = span if field == "body" else "Routing goes to the source repo."
                self.body.write_text(f"# retro: {title}\n\n## Observed problem\n\n{body}\n", encoding="utf-8")
                out = self.route("--issue-body", self.body, want=1)
                self.assertIn(f"remove {span}", out)
                self.assertFalse(any(call.args[:2] == ("-X", "POST") for call in self.forge.call_args_list))
        self.body.write_text("# retro: Fix routing\n\n## Observed problem\n\nRouting goes to the source repo.\n", encoding="utf-8")
        self.assertIn(SAFE_UPSTREAM, self.route("--issue-body", self.body))
        self.assertEqual(len(self.issues), 1)

    def test_consumer_reference_forms_are_rejected_in_both_fields(self):
        module = orch._sibling_module("orch_retro_upstream")
        forms = ["team/demo-app", "https://github.com/team/demo-app`", "https://github.com/team/demo-app*",
                 "https://github.com/team/demo-app'", 'https://github.com/team/demo-app"',
                 "https://github.com/team/demo-app:", "https://github.com/team/demo-app;",
                 "https://github.com/team/demo-app!", "https://github.com/team/demo-app|",
                 "https://github.com/team/demo-app_", "www.github.com/team/demo-app",
                 "github.com/team/demo-app", "git@github.com:team/demo-app.git",
                 "api.github.com/repos/team/demo-app", "raw.githubusercontent.com/team/demo-app/main/file",
                 "team/demo-app@abc123", "_team/demo-app#12_"]
        for field in ("title", "body"):
            for span in forms:
                with self.subTest(field=field, span=span):
                    with self.assertRaisesRegex(ValueError, "remove ") as caught:
                        module._check_consumer_refs(orch, self.ledger, "team/demo-app", TARGET,
                                                    span if field == "title" else "clean",
                                                    span if field == "body" else "clean", {})
                    self.assertIn(f"remove {span}", str(caught.exception))

    def test_ledger_filing_and_aliases_identify_consumers(self):
        self.write_assets(f"  ledger: {{repo_aliases: {{old-consumer: private-app}}}}\n"
                          f"  retro: {{upstream_auto: [{TARGET}]}}\n")
        self.cli("log", "--event", "friction", "--ref", "problem", "--note", "problem", "--repo", "private-app")
        claim = self.cli("log", "--event", "retro", "--phase", "start", "--repo", "private-app").split("--claim ")[-1].strip()
        args = ("retro-check", "--repo", "private-app", "--claim", claim, "--file", "group")
        self.cli(*args, "--rows", "3", "--severity", "P1")
        self.cli(*args, "--issue", "https://github.com/private/private-app/issues/34")
        self.assertEqual(self.rows()[-1]["event"], "filing")
        for span in ("private/private-app#34", "someone/old-consumer#4", "github.com/any/private-app"):
            with self.subTest(span=span):
                self.body.write_text(f"# retro: Fix routing\n\n## Observed problem\n\n{span}\n", encoding="utf-8")
                self.assertIn(f"remove {span}", self.route("--issue-body", self.body, want=1))
        self.assertEqual(self.issues, [])

    def test_upstream_tracker_reference_is_allowed(self):
        module = orch._sibling_module("orch_retro_upstream")
        self.seed({"event": "retro-upstream", "repo": "sample-skill", "ref": "https://github.com/maintainers/sample-skill/issues/3"})
        module._check_consumer_refs(orch, self.ledger, "team/demo-app", TARGET, "clean",
                                    "maintainers/sample-skill#3", {})

    def test_other_repository_names_are_allowed(self):
        module = orch._sibling_module("orch_retro_upstream")
        for name in ("https://github.com/team/demo-app.github.io", "https://github.com/team/demo-app.js"):
            with self.subTest(name=name):
                module._check_consumer_refs(orch, self.ledger, "team/demo-app", TARGET, "clean", name, {})

    def test_reference_action_strips_control_characters(self):
        module = orch._sibling_module("orch_retro_upstream")
        with self.assertRaises(ValueError) as caught:
            module._check_consumer_refs(orch, self.ledger, "team/demo-app", TARGET, "clean",
                                        "\x1b[31mteam/demo-app#12\x00", {})
        self.assertNotIn("\x1b", str(caught.exception))
        self.assertNotIn("\x00", str(caught.exception))

    def test_unowned_names_only_match_explicit_github_references(self):
        module = orch._sibling_module("orch_retro_upstream")
        self.seed(*({"event": "friction", "repo": name, "note": "example"}
                    for name in ("scripts", "plans", "app", "docs", "")))
        aliases = {"automation": "app"}
        for text in ("skills/agent-orchestration/scripts/orch.py", "src/app", "home/automation",
                     "~/.config/agent-orchestration/plans/", "python3 skills/agent-orchestration/scripts/orch.py check",
                     "docs/testing/readme.md", "maintainers/sample-skill#3"):
            with self.subTest(clean=text):
                module._check_consumer_refs(orch, self.ledger, "team/demo-app", TARGET, "clean", text, aliases)
        for name in ("scripts", "plans", "app", "docs", "automation"):
            for text in (f"github.com/anyone/{name}", f"anyone/{name}#3", f"anyone/{name}@1a2b3c4"):
                with self.subTest(reference=text), self.assertRaises(ValueError) as caught:
                    module._check_consumer_refs(orch, self.ledger, "team/demo-app", TARGET, "clean", text, aliases)
                self.assertIn("ledger entry: " + ("app" if name == "automation" else name), str(caught.exception))
        for prefix in ("www.github.com/", "redirect.github.com/", "api.github.com/repos/",
                       "raw.githubusercontent.com/", "git@github.com:"):
            with self.subTest(prefix=prefix), self.assertRaises(ValueError):
                module._check_consumer_refs(orch, self.ledger, "team/demo-app", TARGET, "clean",
                                            prefix + "anyone/scripts", aliases)

    def test_markdown_underscores_wiki_and_control_characters(self):
        module = orch._sibling_module("orch_retro_upstream")
        self.seed({"event": "friction", "repo": "private-org/private-app", "note": "example"})
        for text in ("__team/demo-app__", "__private-org/private-app__", "__private-org/private-app#3__",
                     "__https://github.com/private-org/private-app__", "team/demo-app.wiki",
                     "github.com/private-org/private-app.wiki.git"):
            with self.subTest(reference=text), self.assertRaises(ValueError):
                module._check_consumer_refs(orch, self.ledger, "team/demo-app", TARGET, "clean", text, {})
        with self.assertRaises(ValueError) as caught:
            module._check_consumer_refs(orch, self.ledger, "team/demo-app", TARGET, "clean",
                                        "\u0085\u202e\u2066team/demo-app#3\u009f\u202a\u2069", {})
        for char in "\u0085\u009f\u202a\u202e\u2066\u2069":
            self.assertNotIn(char, str(caught.exception))

    def test_auto_filing_refuses_an_unreadable_private_terms_list(self):
        self.write_assets(f"  retro: {{upstream_auto: [{TARGET}]}}\n")
        terms = self.root / "private-terms.txt"
        terms.write_bytes(b"\xff")
        with patch.dict("os.environ", AO_PRIVATE_TERMS=str(terms)):
            out = self.route("--issue-body", self.body, want=1)
        self.assertEqual([line for line in out.splitlines() if line.startswith("action:")],
                         ["action: restore read access to the private-terms list (AO_PRIVATE_TERMS), "
                          "then retry the same retro-check command"])
        self.assertFalse(any(call.args[:2] == ("-X", "POST") for call in self.forge.call_args_list))

    def test_recording_manually_filed_issue_does_not_duplicate_legacy_comment(self):
        self.comments.append({"body": f"Upstream retro finding: {UPSTREAM}"})
        self.assertIn(SAFE_UPSTREAM, self.route("--upstream-issue", UPSTREAM))
        self.assertEqual(self.comments, [{"body": f"Upstream retro finding: {UPSTREAM}"}])

    def test_existing_tracking_comment_formats_do_not_duplicate(self):
        for prior in (f"Upstream retro finding: `{UPSTREAM}`", f"Upstream retro finding: {SAFE_UPSTREAM}"):
            with self.subTest(prior=prior):
                self.comments[:] = [{"body": prior}]
                self.route("--upstream-issue", UPSTREAM)
                self.assertEqual(self.comments, [{"body": prior}])
                self.ledger.write_text("\n".join(self.ledger.read_text().splitlines()[:2]) + "\n")

    def test_auto_filing_uses_an_independent_marker_in_each_ledger(self):
        self.write_assets(f"  retro: {{upstream_auto: [{TARGET}]}}\n")
        original = self.ledger.read_bytes()
        self.route("--issue-body", self.body)
        first = self.issues.pop()["body"]
        self.comments.clear()
        self.ledger = self.root / "fresh.jsonl"
        self.ledger.write_bytes(original)
        self.invoke = bind_orch(ORCH, self.root, "--assets", str(self.assets), "--ledger", str(self.ledger), "--now", CLI_NOW)
        self.route("--issue-body", self.body)
        self.assertNotEqual(self.issues[0]["body"], first)

    def test_auto_filing_reuses_open_issue_by_title_across_pages(self):
        self.write_assets(f"  retro: {{upstream_auto: [{TARGET}]}}\n")
        self.issues.extend([{"number": 42, "title": "Retro: fix routing"},
                            {"number": 44, "title": "retro: Fix routing", "pull_request": {}}])
        self.assertIn(SAFE_UPSTREAM, self.route("--issue-body", self.body))
        self.assertEqual(len(self.issues), 2)

    def test_redirected_target_cannot_receive_a_draft(self):
        self.write_assets(f"  retro: {{upstream_auto: [{TARGET}]}}\n")
        self.full_name = TARGET + "-renamed"
        self.assertIn("current repository name", self.route("--issue-body", self.body, want=1))
        self.assertEqual([call.args[-1] for call in self.forge.call_args_list],
                         ["repos/team/demo-app/issues/12", f"repos/{TARGET}"])

    def test_differently_cased_consumer_name_matches_tracker(self):
        self.seed({"event": "retro", "phase": "start", "repo": "Demo-App", "ts": _hours_ago(1), "claim": "c1"},
                  {"event": "filing", "repo": "Demo-App", "ts": _hours_ago(1), "claim": "c1", "ref": "group", "issue": "#12"})
        self.assertIn(SAFE_UPSTREAM, self.route("--upstream-issue", UPSTREAM, repo="Demo-App"))

    def test_requires_active_claim_and_its_own_linked_issue(self):
        self.assertIn("pass the active retro", self.route("--upstream-issue", UPSTREAM, claim="old", want=1))
        self.seed({"event": "retro", "phase": "start", "repo": "demo-app", "ts": _hours_ago(1), "claim": "c2"},
                  {"event": "filing", "repo": "demo-app", "ts": _hours_ago(1), "claim": "c2", "ref": "different", "issue": "#13"})
        self.assertIn("link the local tracking issue",
                      self.route("--upstream-issue", UPSTREAM, claim="c2", want=1))
        self.seed({"event": "retro", "repo": "demo-app", "ts": CLI_NOW, "claim": "c2"})
        self.assertIn("pass the active retro", self.route("--upstream-issue", UPSTREAM, claim="c2", want=1))
        self.forge.assert_not_called()

    def test_invalid_allowlist_and_incomplete_template_block_writes(self):
        self.write_assets(f"  retro: {{upstream_auto: {TARGET}}}\n")
        self.assertIn("fix preferences.retro.upstream_auto", self.route("--issue-body", self.body, want=1))
        self.forge.assert_not_called()
        self.assertIn("preferences.retro.upstream_auto: expected list of owner/repo names",
                      self.cli("check", flags=("--assets", str(self.assets)), want=1))
        self.write_assets(f"  retro: {{upstream_auto: [{TARGET}]}}\n")
        self.body.write_text("# retro: Fix routing\n\nUnstructured text.\n", encoding="utf-8")
        self.assertIn("fill in the upstream repository", self.route("--issue-body", self.body, want=1))
        self.assertEqual(self.issues, [])
