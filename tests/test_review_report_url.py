from tests._isolation import isolate_module
from tests.test_retro_stack import RetroWorkspace

setUpModule = isolate_module


class ReviewReportUrlTests(RetroWorkspace):
    def test_review_report_rejects_credentials_query_and_fragment(self):
        for role, provider, model in (("implementer", "pool-a", "gpt-6-2-sol"), ("reviewer", "pool-b", "claude-sonnet-5-5")):
            observed = f"{provider}:{model}@high"
            rc, out = self.orch("log", "--event", "select", "--ref", "PR-7", "--role", role, "--complexity", "standard",
                                "--risk", "low", "--provider", provider, "--model", model, "--effort", "high",
                                "--requested", observed, "--effective", observed)
            self.assertEqual(rc, 0, out)
        head = "a" * 40
        args = ("review-round", "--ref", "PR-7", "--run-id", "review-1", "--head", head,
                "--reviewer", "pool-b:claude-sonnet-5-5@high", "--implementer", "gpt-6-2-sol", "--result", "clean")
        rc, out = self.orch(*args, "--report", "https://example.invalid/report")
        self.assertEqual(rc, 0, out)
        self.ledger.unlink()
        for url in ("https://user:secret@example.invalid/report", "https://example.invalid/report?token=secret",
                    "https://example.invalid/report#secret"):
            with self.subTest(url=url):
                rc, out = self.orch(*args, "--report", url)
                self.assertEqual(rc, 1, out)
                self.assertFalse(self.ledger.exists())

