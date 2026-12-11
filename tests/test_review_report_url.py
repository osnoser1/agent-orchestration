from tests._isolation import isolate_module
from tests.test_retro_stack import RetroWorkspace

setUpModule = isolate_module


class ReviewReportUrlTests(RetroWorkspace):
    def test_review_report_accepts_fragments_and_schemes_and_rejects_credentials_and_queries(self):
        for role, provider, model in (("implementer", "pool-a", "gpt-6-2-sol"), ("reviewer", "pool-b", "claude-sonnet-5-5")):
            observed = f"{provider}:{model}@high"
            rc, out = self.orch("log", "--event", "select", "--ref", "PR-7", "--role", role, "--complexity", "standard",
                                "--risk", "low", "--provider", provider, "--model", model, "--effort", "high",
                                "--requested", observed, "--effective", observed)
            self.assertEqual(rc, 0, out)
        head = "a" * 40
        args = ("review-round", "--ref", "PR-7", "--run-id", "review-1", "--head", head,
                "--reviewer", "pool-b:claude-sonnet-5-5@high", "--implementer", "gpt-6-2-sol", "--result", "clean")
        for url in ("https://github.com/o/r/pull/1#pullrequestreview-123", "https://github.com/o/r/pull/1#issuecomment-9", "file:///tmp/report", "ssh://host/path", "t3://thread/123"):
            rc, out = self.orch(*args, "--report", url)
            self.assertEqual(rc, 0, out)
            self.ledger.unlink()
        for url in ("https://user:secret@example.invalid/report", "https://example.invalid/report?token=secret"):
            with self.subTest(url=url):
                rc, out = self.orch(*args, "--report", url)
                self.assertEqual(rc, 1, out)
                self.assertIn("credentials or query", out)
                self.assertFalse(self.ledger.exists())


    def test_stored_report_predicate_accepts_existing_values(self):
        from tests._orch_test_support import orch
        for value in ("https://github.com/o/r/pull/1#issuecomment-9", "https://user:old@example.invalid/r?old=1", "t3://thread/1", "file:///tmp/report"):
            with self.subTest(value=value):
                self.assertTrue(orch._review_report(value))
