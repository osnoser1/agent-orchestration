from tests._isolation import isolate_module
from tests.test_retro_stack import RetroWorkspace

setUpModule = isolate_module


class ReviewRoundDiagnosticsTests(RetroWorkspace):
    def assert_rejected(self, args, *details, absent=()):
        rc, out = self.orch("review-round", "--repo-name", "repo", "--ref", "PR-7",
                            "--run-id", "review-1", "--result", "clean", *args)
        self.assertEqual(rc, 1, out)
        actions = [line for line in out.splitlines() if line.startswith("action:")]
        self.assertEqual(actions, [out.splitlines()[-1]], out)
        for detail in details:
            self.assertIn(detail, actions[0])
        for value in absent:
            self.assertNotIn(value, out)
        self.assertFalse(self.ledger.exists())
        return actions[0]

    def test_identity_reports_only_the_failing_field(self):
        head = "a" * 40
        reviewer = "pool-b:claude-sonnet-5-5@high"
        implementer = "gpt-6-2-sol"
        for flag, bad, valid, detail in (
            ("head", "short-sha", (reviewer, implementer), "full reviewed commit SHA"),
            ("reviewer", "bad-reviewer", (head, implementer), "P:M@E"),
            ("implementer", "invalid-model", (head, reviewer), "catalog model ID"),
        ):
            with self.subTest(flag=flag):
                fields = {"head": head, "reviewer": reviewer, "implementer": implementer}
                fields[flag] = bad
                args = [part for k, v in fields.items() for part in ("--" + k, v)]
                action = self.assert_rejected(args, "--" + flag, bad, detail)
                for value in valid:
                    self.assertNotIn(value, action)

    def test_suggests_unique_model_using_local_aliases(self):
        self.assets.with_name("catalog.local.yaml").write_text(
            'models:\n  - id: gpt-6-2-sol\n    aliases: [local-review-alpha]\n', encoding="utf-8")
        self.assert_rejected(
            ("--head", "a" * 40, "--reviewer", "pool-b:local-review@high", "--implementer", "gpt-6-2-sol"),
            "pool-b:local-review@high", "pool-b:gpt-6-2-sol@high")
        self.assert_rejected(
            ("--head", "a" * 40, "--reviewer", "pool-b:claude-sonnet-5-5@high", "--implementer", "local-review"),
            "local-review", "--implementer gpt-6-2-sol")

    def test_ambiguous_aliases_do_not_suggest_a_model(self):
        self.assets.with_name("catalog.local.yaml").write_text(
            "models:\n"
            "  - id: gpt-6-2-sol\n    aliases: [local-review-alpha]\n"
            "  - id: claude-sonnet-5-5\n    aliases: [local-review-beta]\n", encoding="utf-8")
        action = self.assert_rejected(
            ("--head", "a" * 40, "--reviewer", "pool-b:local-review@high", "--implementer", "gpt-6-2-sol"),
            "pool-b:local-review@high", "dispatch receipt")
        self.assertNotIn("replace with", action)

    def test_does_not_suggest_short_or_numeric_model_queries(self):
        self.assets.with_name("catalog.local.yaml").write_text(
            "models:\n  - id: gpt-6-2-sol\n    aliases: [alpha-ab-1234]\n", encoding="utf-8")
        for query in ("ab", "1234", "6"):
            with self.subTest(query=query):
                reviewer = f"pool-b:{query}@high"
                self.assert_rejected(
                    ("--head", "a" * 40, "--reviewer", reviewer, "--implementer", "gpt-6-2-sol"),
                    reviewer, "dispatch receipt", absent=("replace with",))

    def test_names_evidence_by_original_index_and_suggests_slug(self):
        self.git("init")
        self.git("-c", "user.email=test@example.invalid", "-c", "user.name=Test",
                 "commit", "--allow-empty", "-m", "base")
        head = self.git("rev-parse", "HEAD")
        self.git("update-ref", "refs/remotes/origin/main", head)
        self.git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        args = ("--base", head, "--head", head, "--reviewer", "pool-b:claude-sonnet-5-5@high",
                "--implementer", "gpt-6-2-sol")
        self.assert_rejected((*args, "--evidence", "ok", "--evidence", "ok",
                              "--evidence", "Sonnet review: 2 P3 declined (cosmetic)"),
                             "--evidence #3", "Sonnet review: 2 P3 declined (cosmetic)",
                             "result label", "sonnet-review-2-p3-declined-cosmetic")
        for url, reason in (
            ("https://test-bot:fixture-password@example.invalid/report", "credentials"),
            ("https://example.invalid/report?token=fixture-query", "query"),
            ("https://example.invalid/report#fixture-fragment", "fragment"),
            (" HTTPS://test-bot:fixture-password@example.invalid/report?token=fixture-query#fixture-fragment",
             "credentials, a query, a fragment"),
            ("ssh://test-bot:fixture-password@example.invalid/report", "credentials"),
        ):
            with self.subTest(reason=reason):
                self.assert_rejected(
                    (*args, "--evidence", "ok", "--evidence", url), "--evidence #2 URL", reason,
                    "replace with --evidence review-evidence",
                    absent=(url, "test-bot", "fixture-password", "token=", "fixture-query", "fixture-fragment"))
        for value in ("https:/test-bot:fixture-password@example.invalid/report?token=fixture-query",
                      "test-bot:fixture-password@example.invalid/report?token=fixture-query",
                      "example.invalid/report?token=fixture-query"):
            with self.subTest(malformed=value):
                self.assert_rejected(
                    (*args, "--evidence", value), "--evidence value", "malformed URL or path",
                    "replace with --evidence review-evidence",
                    absent=(value, "test-bot", "fixture-password", "token", "fixture-query"))
