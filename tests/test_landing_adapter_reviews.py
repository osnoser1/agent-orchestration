"""Landing adapter review evidence and follow-up resolution."""

from contextlib import redirect_stdout
import io
import json
import shlex
from pathlib import Path
import unittest
from unittest.mock import patch
from tests.test_land_receipts import SKILL

from tests._isolation import isolate_module, run_cli
from tests._landing_adapter_fixture import LandingAdapterFixture

setUpModule = isolate_module


class LandingAdapter(LandingAdapterFixture, unittest.TestCase):
    def test_findings_delta_and_inferred_land_replay(self):
        self.ledger.unlink()  # The replay starts before the first independent review.
        tip = self.target["base"]
        self.git("update-ref", "refs/remotes/origin/main", tip)
        self.git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")

        def record(run, *options, rc=0):
            return self.cli("review-round", "--repo-dir", str(self.checkout), "--ref", self.ref,
                            "--run-id", run, "--reviewer", "pool-b:engine-b@high",
                            "--implementer", "engine-a", "--evidence", "checks:green",
                            *self.range, *options, rc=rc)

        previous = self.head
        report = self.root / "review.txt"
        report.write_text("VERDICT: findings\nFINDINGS: regression-vs-base=1\n\nReproduction included below.\n")
        self.assertIn("fix the findings and re-review the delta", record("findings", "--from-report", str(report)))
        (self.checkout / "index.txt").write_text("fixed\n")
        self.git("commit", "-am", "Fix review finding")
        self.head = self.git("rev-parse", "HEAD")
        self.range = ["--base", self.base, "--head", self.head]
        self.scope()
        record("fixed", "--result", "clean", "--delta-from", previous, "--resolves", "findings")
        self.set_forge(head=self.head)
        self.write_legacy_policy(followup_ref="forge.example/team/other#7")

        def land(*options, rc=0):
            return self.cli("land-check", "--repo", str(self.checkout), "--ref", self.ref,
                            "--risk", "high", "--available", "pool-b:engine-b", *options, rc=rc)

        self.assertTrue(land().endswith("action: land now\n"))
        self.prepare("--available", "pool-b:engine-b")
        self.write_legacy_policy(followup_ref="#7")
        self.assertIn("followups --done '#7'", land(rc=3))
        self.write_legacy_policy()
        self.git("commit", "--allow-empty", "-m", "Unreviewed head")
        self.assertIn("--head", land(rc=3))
        self.assertIn("record scope", land("--head", self.git("rev-parse", "HEAD"), rc=3))
        self.git("checkout", "--quiet", "--detach", self.head)
        self.git("symbolic-ref", "--delete", "refs/remotes/origin/HEAD")
        self.assertIn("git remote set-head origin --auto", land(rc=3))

    def test_closed_historical_attempt_is_not_reused_by_completion(self):
        historical = self.ref.replace("/", "-")
        flags = ("--repo-dir", str(self.checkout), "--role", "reviewer")
        self.cli("log", *flags, "--event", "select", "--ref", historical,
                 "--complexity", "standard", "--risk", "high",
                 "--provider", "pool-b", "--model", "engine-b", "--effort", "high")
        self.cli("log", *flags, "--outcome", "ok", "--ref", historical)
        self.cli("log", *flags, "--outcome", "ok", "--ref", self.ref)
        row = json.loads(self.ledger.read_text().splitlines()[-1])
        self.assertEqual(row["ref"], self.ref)
        self.assertTrue(row["select_missing"])

    def test_short_ref_review_lands_after_replay_under_the_forge_ref(self):
        original = [json.loads(line) for line in self.ledger.read_text().splitlines()]
        for short in ("PR-7", "example#7", "team-example#7"):
            with self.subTest(short=short):
                self.ledger.write_text("".join(json.dumps(
                    {**row, "ref": short} if row.get("event") in ("review-round", "scope") else row) + "\n" for row in original))
                self.assertIn("select --role reviewer", self.prepare(rc=3))
                self.review("cross", "pool-b", "engine-b")
                self.assertEqual([row["ref"] for row in map(json.loads, self.ledger.read_text().splitlines())
                                  if row["event"] == "review-round"], [short, self.ref])
                self.assertIn("action: pass the receipt to land-check --receipt FILE", self.prepare())

    def test_legacy_host_spellings_hold_with_the_origin_and_clear_command(self):
        for host in ("github.com", "gitlab.example.com"):
            self.ref = f"{host}/team/example#7"
            self.git("remote", "set-url", "origin", f"https://{host}/team/example.git")
            self.set_forge(repo=f"{host}/team/example", target=self.ref)
            self.scope()
            self.review(f"review-{host}", "pool-b", "engine-b")
            for ref in (f"{host}:443/team/example#7", f"{host}/team/example.git#7"):
                with self.subTest(ref=ref):
                    assets = self.write_legacy_policy(followup_ref=ref)
                    data = json.loads(assets.read_text().split("followups: ", 1)[1])
                    data[0].update(thread="review-7", recorded_at="2026-12-04T10:00:00Z")
                    assets.write_text("followups: " + json.dumps(data) + "\n")
                    result = self.prepare(rc=3)
                    self.assertIn(f"followups --done '{ref}'", result)
                    self.assertIn("thread review-7", result)
                    self.assertIn("recorded at 2026-12-04T10:00:00Z", result)

    def test_delta_requires_prior_evidence_and_explicit_resolution(self):
        previous = self.head
        self.ledger.unlink()
        (self.checkout / "index.txt").write_text("fixed\n")
        self.git("commit", "-am", "Fix findings")
        self.head = self.git("rev-parse", "HEAD")
        self.range = ["--base", self.base, "--head", self.head]
        self.scope()
        evidence = ("--repo-dir", str(self.checkout), "--ref", self.ref,
                    "--reviewer", "pool-b:engine-b@high", "--implementer", "engine-a", "--evidence", "tests:green")
        delta = (*evidence, *self.range, "--run-id", "clean", "--result", "clean", "--delta-from", previous)
        self.assertIn(f"record the review of {previous} first", self.cli("review-round", *delta, rc=1))
        self.cli("review-round", *evidence, "--base", self.base, "--head", previous,
                 "--run-id", "findings", "--finding-class", "security")
        self.cli("review-round", *delta)
        self.assertIn("--resolves findings", self.land(rc=3))
        self.assertIn("resolved findings: findings", self.cli("review-round", *delta, "--resolves", "findings"))
        self.assertIn("run clean", self.land())

    def test_board_joins_forge_ref_selections_with_normalized_threads(self):
        self.cli("log", "--repo-dir", str(self.checkout), "--event", "select", "--ref", self.ref,
                 "--role", "orchestrator", "--complexity", "standard",
                 "--risk", "high", "--provider", "pool-b", "--model", "engine-b", "--effort", "high",
                 "--surface-rule", "phases")
        plans = self.root / "plans"
        plans.mkdir()
        (plans / "example.threads.json").write_text(json.dumps({
            "repo": "example", "threads": [{"ref": self.ref, "role": "orchestrator",
                                            "state": "running", "id": "thread-7"}],
        }))
        result = run_cli(SKILL / "scripts/orch.py", "board", "--json", "--plans-dir", str(plans),
                         cwd=self.root, env=self.env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        board = json.loads(result.stdout)["data"]
        self.assertEqual(board["plans"][0]["threads"][0]["surface_rule"], "phases")

    def test_review_help_and_errors_share_finding_classes(self):
        classes = "regression-vs-base, security, data-loss, follow-up, accepted-risk, false-pass, hang, other"
        help_text = self.cli("review-round", "--help")
        rejected = self.cli("review-round", "--repo-dir", str(self.checkout), "--ref", self.ref,
                            "--run-id", "invalid", "--finding-class", "blocker=3", rc=1)
        for output in (help_text, rejected):
            self.assertIn(classes, " ".join(output.split()))

    def test_report_import_rejects_inconsistent_verdicts(self):
        report = self.root / "review.txt"
        options = ("--repo-dir", str(self.checkout), "--ref", self.ref,
                   "--run-id", "invalid", "--from-report", str(report))
        for contents in ("VERDICT: findings\n", "VERDICT: clean\nFINDINGS: security=1\n"):
            with self.subTest(contents=contents):
                report.write_text(contents)
                self.assertIn("FINDINGS:", self.cli("review-round", *options, rc=1))
        report.write_text("VERDICT: clean\n")
        self.assertIn("use --from-report or --result", self.cli("review-round", *options, "--result", "clean", rc=1))

    def test_clean_report_with_blocking_classes_can_retry_as_findings(self):
        report = self.root / "review evidence.txt"
        options = ("--repo-dir", str(self.checkout), "--ref", self.ref, "--run-id", "blocking-report",
                   "--from-report", str(report), "--reviewer", "pool-b:engine-b@high",
                   "--implementer", "engine-a", "--evidence", "checks:green", *self.range)
        original = self.ledger.read_bytes()
        for kind in ("regression-vs-base", "security", "data-loss", "false-pass", "hang"):
            with self.subTest(kind=kind):
                self.ledger.write_bytes(original)
                report.write_text(f"VERDICT: clean\nFINDINGS: {kind}=1 accepted-risk=1\n")
                out = self.cli("review-round", *options, "--resolves", "earlier", rc=1)
                self.assertIn(f"VERDICT: clean conflicts with blocking FINDINGS: {kind}=1", out)
                self.assertIn("correct the report to VERDICT: findings", out)
                self.assertEqual(self.ledger.read_bytes(), original)
                command = shlex.split(out.split("; then run ", 1)[1])
                self.assertEqual(command[:2], ["orch.py", "review-round"])
                self.assertNotIn("--resolves", command)
                report.write_text(f"VERDICT: findings\nFINDINGS: {kind}=1 accepted-risk=1\n")
                out = self.cli(*command[1:])
                self.assertIn("fix the findings and re-review the delta", out)
                self.assertNotIn("land-check", out)

    def test_report_with_blocking_classes_routes_to_cap_under_permissive_policy(self):
        assets = self.root / "review-policy.yaml"
        assets.write_text("preferences: {review: {max_rounds: 1, stop_on_regression: false, after_cap_blocking: []}}\n")
        report = self.root / "review.txt"
        options = ("--repo-dir", str(self.checkout), "--ref", self.ref, "--assets", str(assets),
                   "--run-id", "capped-report", "--from-report", str(report), "--evidence", "checks:green", *self.range)
        cases = [(kind, "findings") for kind in ("regression-vs-base", "security", "data-loss", "false-pass", "hang")]
        for kind, verdict in (*cases, ("false-pass", "regression")):
            with self.subTest(kind=kind, verdict=verdict):
                self.ledger.unlink()
                report.write_text(f"VERDICT: {verdict}\nFINDINGS: {kind}=1 accepted-risk=1\n")
                out = self.cli("review-round", *options)
                self.assertIn("action: run orch.py review-round --cap", out)
                self.assertNotIn("land-check", out)

    def test_report_with_only_nonblocking_findings_preserves_land_route(self):
        report = self.root / "review.txt"
        options = ("--repo-dir", str(self.checkout), "--ref", self.ref, "--run-id", "nonblocking-report",
                   "--from-report", str(report), "--evidence", "checks:green", *self.range)
        for classes, followups, risks in (("follow-up=2", 2, 0), ("accepted-risk=1", 0, 1), ("nit=3", 3, 0)):
            with self.subTest(classes=classes):
                self.ledger.unlink(missing_ok=True)
                report.write_text(f"VERDICT: findings\nFINDINGS: {classes} false-pass=0\n")
                out = self.cli("review-round", *options)
                self.assertIn(f"group {followups} follow-up finding(s)", out)
                self.assertIn(f"add {risks} line(s) to Accepted risk", out)
                self.assertIn("then run orch.py land-check", out)

    def test_report_severity_and_clean_followups(self):
        report = self.root / "review.txt"
        options = ("--repo-dir", str(self.checkout), "--ref", self.ref,
                   "--reviewer", "pool-b:engine-b@high", "--implementer", "engine-a",
                   "--evidence", "checks:green", *self.range)
        for run, contents, expected in (
            ("clean-severity", "VERDICT: clean\nFINDINGS: blocking=0 important=0 nit=2\n", {"follow-up": 2}),
            ("findings-severity", "VERDICT: findings\nFINDINGS: blocking=0 important=1 nit=2\n", {"other": 1, "follow-up": 2}),
            ("clean-classes", "VERDICT: clean\nFINDINGS: follow-up=2 accepted-risk=1\n", {"follow-up": 2, "accepted-risk": 1}),
            ("classified", "VERDICT: findings\nFINDINGS: blocking=1 important=0 nit=2 security=1 follow-up=2\n", {"security": 1, "follow-up": 2}),
        ):
            with self.subTest(run=run):
                self.ledger.unlink(missing_ok=True)
                report.write_text(contents)
                self.cli("review-round", *options, "--run-id", run, "--from-report", str(report))
                row = next(row for line in self.ledger.read_text().splitlines()
                           if (row := json.loads(line)).get("run_id") == run and row.get("event") == "review-round")
                self.assertEqual(row["finding_classes"], expected)
        self.ledger.unlink(missing_ok=True)
        self.cli("review-round", *options, "--run-id", "clean-flags", "--result", "clean", "--finding-class", "follow-up=2")
        row = next(row for line in self.ledger.read_text().splitlines()
                   if (row := json.loads(line)).get("run_id") == "clean-flags" and row.get("event") == "review-round")
        self.assertEqual(row["finding_classes"], {"follow-up": 2})
        self.ledger.unlink(missing_ok=True)
        self.cli("review-round", *options, "--run-id", "clean-blocking", "--result", "clean",
                 "--finding-class", "security=1", rc=1)

    def test_report_blocking_severity_requires_a_blocking_class(self):
        report = self.root / "review.txt"
        options = ("--repo-dir", str(self.checkout), "--ref", self.ref, "--run-id", "blocking", "--from-report", str(report))
        original = self.ledger.read_bytes()
        for counts in ("blocking=1 important=1 nit=2", "blocking=1 other=1", "blocking=2 security=1"):
            with self.subTest(counts=counts):
                report.write_text(f"VERDICT: findings\nFINDINGS: {counts}\n")
                out = self.cli("review-round", *options, rc=1)
                self.assertIn("needs a blocking class for each finding", out)
                self.assertIn("add the matching CLASS=COUNT entries", out)
                self.assertNotIn("other=", out)
                self.assertIn("; then run orch.py review-round", out)
                self.assertEqual(self.ledger.read_bytes(), original)

    def test_clean_observations_request_followups_and_accepted_risks(self):
        report = self.root / "review.txt"
        report.write_text("VERDICT: clean\nFINDINGS: follow-up=2 accepted-risk=1\n")
        options = ("--repo-dir", str(self.checkout), "--ref", self.ref,
                   "--reviewer", "pool-b:engine-b@high", "--implementer", "engine-a",
                   "--evidence", "checks:green", *self.range)
        for run, flags in (("report", ("--from-report", str(report))),
                           ("flags", ("--result", "clean", "--finding-class", "follow-up=2",
                                      "--finding-class", "accepted-risk=1"))):
            with self.subTest(run=run):
                self.ledger.unlink(missing_ok=True)
                out = self.cli("review-round", *options, "--run-id", run, *flags)
                self.assertIn("group 2 follow-up finding(s) by cause; search topic issue; otherwise file one issue per verifiable cause; add 1 line(s) to Accepted risk", out)

    def test_report_warns_about_mixed_severities_and_classes(self):
        report = self.root / "review.txt"
        report.write_text("VERDICT: findings\nFINDINGS: important=2 follow-up=1\n")
        out = self.cli("review-round", "--repo-dir", str(self.checkout), "--ref", self.ref,
                       "--run-id", "mixed", "--from-report", str(report), "--evidence", "checks:green", *self.range)
        self.assertIn("advisory:", out)
        self.assertIn("important", out)

    def test_clean_accepted_risk_resolves_gate_as_manual_override(self):
        options = ("--repo-dir", str(self.checkout), "--ref", self.ref,
                   "--reviewer", "pool-b:engine-b@high", "--implementer", "engine-a",
                   "--evidence", "checks:green", *self.range)
        self.ledger.unlink(missing_ok=True)
        self.cli("review-round", *options, "--run-id", "blocked", "--result", "findings",
                 "--finding-class", "security")
        self.cli("review-round", *options, "--run-id", "accepted", "--result", "clean",
                 "--finding-class", "accepted-risk")
        rows = [json.loads(line) for line in self.ledger.read_text().splitlines()]
        self.assertTrue(any(row.get("event") == "gate" and row.get("gate") == "review-round"
                            and row.get("reason") == "resolved-override" for row in rows))

    def test_clean_blocking_severity_correction_includes_verdict(self):
        report = self.root / "review.txt"
        report.write_text("VERDICT: clean\nFINDINGS: blocking=1\n")
        out = self.cli("review-round", "--repo-dir", str(self.checkout), "--ref", self.ref,
                       "--run-id", "blocking-clean", "--from-report", str(report), rc=1)
        self.assertIn("VERDICT: findings", out)
        self.assertIn("keep blocking=1 and add the matching CLASS=COUNT entries", out)
        report.write_text("VERDICT: clean\nFINDINGS: blocking=1 security=1\n")
        out = self.cli("review-round", "--repo-dir", str(self.checkout), "--ref", self.ref,
                       "--run-id", "classified-clean", "--from-report", str(report), rc=1)
        self.assertIn("correct the report to VERDICT: findings", out)
        self.assertIn("FINDINGS: security=1", out)

    def test_unscoped_forge_followups_hold_with_scope_and_origin(self):
        for ref in ("current-task", "fix-login-flow"):
            with self.subTest(ref=ref):
                assets = self.write_legacy_policy(followup_ref=ref)
                assets.write_text("followups: " + json.dumps([{
                    "kind": "preferred-review", "ref": ref, "needs": "!family-a/T4",
                    "thread": "review-7", "recorded_at": "2026-12-04T10:00:00Z",
                }]))
                for result in (self.prepare(rc=3), self.land(rc=3)):
                    self.assertIn(f"followups --done {ref}", result)
                    self.assertIn("thread review-7, recorded at 2026-12-04T10:00:00Z", result)
                self.assertFalse(self.receipt.exists())
        self.write_legacy_policy(followup_ref="current-task")
        self.cli("followups", "--done", "current-task")
        self.prepare()

    def test_short_followup_number_is_ambiguous_for_non_numeric_forge_item(self):
        self.ref = "forge.example/team/example#change-abc"
        self.set_forge(target=self.ref)
        self.scope()
        self.review("new-item", "pool-b", "engine-b")
        self.write_legacy_policy(followup_ref="#7")
        self.assertIn("followups --done '#7'", self.prepare(rc=3))

    def test_delta_chain_resolves_all_predecessors_and_holds_for_late_findings(self):
        self.review_limit(8)
        evidence = ("--repo-dir", str(self.checkout), "--ref", self.ref, "--base", self.base,
                    "--reviewer", "pool-b:engine-b@high", "--implementer", "engine-a", "--evidence", "tests:green")

        def record(run, head, *options):
            return self.cli("review-round", *evidence, "--run-id", run, "--head", head, *options)

        def fix(text):
            (self.checkout / "index.txt").write_text(text)
            self.git("commit", "-am", text)
            return self.git("rev-parse", "HEAD")

        first = self.head
        record("first", first, "--finding-class", "regression-vs-base")
        second = fix("first fix")
        record("second", second, "--delta-from", first, "--finding-class", "security")
        self.head = fix("second fix")
        self.range = ["--base", self.base, "--head", self.head]
        self.scope()
        self.set_forge(head=self.head)
        clean = ("--result", "clean", "--delta-from", second)
        record("verified", self.head, *clean, "--resolves", "second")
        self.assertIn("--resolves first", self.prepare(rc=3))
        record("verified", self.head, *clean, "--resolves", "first")
        self.prepare()
        record("late", first, "--finding-class", "security")
        held = self.prepare(rc=3)
        self.assertIn("--resolves late", self.land(rc=3))
        command = shlex.split(held.split("record with ")[-1])
        self.assertEqual(command[:2], ["orch.py", "review-round"])
        self.assertNotIn("--result", command)
        self.assertEqual({command[i + 1] for i, flag in enumerate(command) if flag == "--resolves"},
                         {"first", "second", "late"})
        report = self.root / "review.txt"
        report.write_text("VERDICT: clean\n", encoding="utf-8")
        values = {"$REVIEW_RUN_ID": "late-fix", "$REVIEW_EVIDENCE": "tests:green",
                  "$REVIEWER": "pool-b:engine-b@high", "$IMPLEMENTER": "engine-a", "$REVIEW_REPORT_FILE": str(report)}
        self.cli(*(values.get(arg, arg) for arg in command[1:]))
        self.prepare()

    def test_stale_fetched_tip_suggests_fetch_and_historical_labels_still_work(self):
        self.git("update-ref", "refs/remotes/origin/main", self.base)
        self.git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        historical = self.ref.replace("/", "-")
        rows = [dict(json.loads(line), ref=historical) for line in self.ledger.read_text().splitlines()]
        self.ledger.write_text("".join(json.dumps(row) + "\n" for row in rows))
        self.assertIn("action: land now", self.land())
        self.assertIn("action: land now", self.cli("land-check", "--repo", str(self.checkout),
                                                  "--ref", self.ref, "--risk", "high"))
        previous = self.head
        self.git("commit", "--allow-empty", "-m", "Advance beyond recorded base")
        self.base = previous
        self.head = self.git("rev-parse", "HEAD")
        self.range = ["--base", self.base, "--head", self.head]
        fetched = self.git("rev-parse", "origin/main")
        self.git("update-ref", "refs/remotes/origin/main", previous)
        self.review("newer-base", "pool-b", "engine-b")
        self.git("update-ref", "refs/remotes/origin/main", fetched)
        result = self.cli("land-check", "--repo", str(self.checkout), "--ref", self.ref, "--risk", "high", rc=3)
        self.assertIn("git fetch origin", result)

    def test_report_regression_without_counts_and_self_are_handled(self):
        report = self.root / "regression.txt"
        report.write_text("VERDICT: regression\n")
        flags = ("--ref", self.ref, "--run-id", "report", "--from-report", str(report))
        self.assertIn("--from-report", self.cli("review-round", *flags, "--self", rc=1))
        self.cli("review-round", "--repo-dir", str(self.checkout), *flags)
        rows = map(json.loads, reversed(self.ledger.read_text().splitlines()))
        latest_round = next(row for row in rows if row.get("event") == "review-round")
        self.assertEqual(latest_round["result"], "regression")

    def test_second_unscoped_followup_offers_rekey_instead_of_another_association(self):
        self.write_legacy_policy({self.ref: {"repo": "example", "ref": "PR-7"}}, followup_ref="release-candidate")
        hold = self.prepare(rc=3)
        self.assertNotIn("preferences.review.legacy_item_refs", hold)
        self.assertIn(f"followups --rekey release-candidate --ref '{self.ref}'", hold)

    def test_landing_hold_prints_one_command_to_clear_and_complete_preflight(self):
        assets = self.write_legacy_policy(followup_ref="current-task")
        flags = ("--repo", str(self.checkout), "--ref", self.ref, "--risk", "high", "--adapter",
                 str(self.adapter), "--target", self.ref, "--write-receipt", str(self.receipt))
        hold = self.cli("land-check", *flags, rc=3)
        command = next(line.removeprefix("if stale, clear and retry: ") for line in hold.splitlines()
                       if line.startswith("if stale, clear and retry: "))
        self.assertIn("current-task", assets.read_text())
        self.cli("land-check", *flags, "--clear-followup", "other", rc=3)
        self.assertIn("current-task", assets.read_text())
        self.assertFalse(self.receipt.exists())
        retried = self.cli(*shlex.split(command)[1:])
        self.assertEqual(retried.count("review receipt:"), 1)
        self.assertNotIn("current-task", assets.read_text())
        self.assertTrue(self.receipt.exists())
        self.execute("merge", "--clear-followup", "current-task", rc=3)
        self.assertNotIn("merge", self.operations())
        self.write_legacy_policy(followup_ref="current-task")
        held = self.land(rc=3)
        retry = next(line.split(": ", 1)[1] for line in held.splitlines() if line.startswith("if stale, clear and retry: "))
        self.assertIn("action: land now", self.cli(*shlex.split(retry)[1:]))

    def test_rekey_and_done_keep_followup_fields_and_comments(self):
        assets = Path(self.env["AGENT_ORCHESTRATION_ASSETS"])
        assets.write_text(
            "followups: # block note\n  # entry note\n  - kind: preferred-review # kind note\n"
            "    ref: current-task\n    needs: '!family-a/T4'\n    after: 2026-12-04T10:00:00Z # after note\n"
            "# preferences note\npreferences: {}\n"
        )
        choices = self.cli("followups", "--done", "current-task", "--entry", "missing", rc=1)
        old_selector = choices.split(" --entry ", 1)[1].splitlines()[0]
        output = self.cli("followups", "--rekey", "current-task", "--ref", self.ref, "--entry", old_selector)
        line, action = output.splitlines()
        advice, command = line.split("; if complete, clear it with ")
        new_selector = advice.rsplit("; entry ", 1)[1]
        self.assertNotEqual(old_selector, new_selector)
        self.assertEqual(command, f"orch.py followups --done '{self.ref}' --entry {new_selector}")
        self.assertEqual(action, f"action: re-keyed 1 follow-up(s) from current-task to {self.ref}")
        changed = assets.read_text()
        self.assertIn("preferred-review # kind note", changed)
        self.assertIn("2026-12-04T10:00:00Z # after note", changed)
        for text in (self.ref, "preferred-review", "!family-a/T4", "2026-12-04T10:00:00Z"):
            self.assertIn(text, changed)
        self.assertNotIn("current-task", changed)
        self.cli(*shlex.split(command)[1:])
        cleared = assets.read_text()
        for note in ("block", "entry", "preferences"):
            self.assertIn(f"# {note} note", cleared)
        for note in ("kind", "after"):
            self.assertNotIn(f"# {note} note", cleared)
        self.assertIn("# preferences note\npreferences:", cleared)
        assets.write_text("followups: [{kind: preferred-review, ref: current-task}] # inline note\n")
        self.cli("followups", "--done", "current-task")
        self.assertIn("# inline note", assets.read_text())
        assets.write_text("followups: [\n  {kind: preferred-review, ref: current-task}\n]\n")
        result = self.cli("followups", "--done", "current-task", rc=1)
        self.assertIn("multi-line flow list", result)

    def test_rekey_reports_disambiguated_selector_at_destination(self):
        from tests._orch_test_support import orch

        assets = Path(self.env["AGENT_ORCHESTRATION_ASSETS"])
        destination = {"kind": "preferred-review", "ref": self.ref, "needs": "existing"}
        source = {"kind": "preferred-review", "ref": "current-task", "needs": "moving"}
        assets.write_text("followups: " + json.dumps([destination, source]) + "\n")
        fingerprint = "a" * 64
        output = io.StringIO()
        with patch.object(orch, "_landing_fingerprint", return_value=fingerprint), redirect_stdout(output):
            self.assertEqual(orch.main(["followups", "--assets", str(assets), "--catalog", str(self.catalog),
                                        "--ledger", str(self.ledger), "--rekey", "current-task", "--ref", self.ref,
                                        "--entry", fingerprint[:16]]), 0)
            line, action = output.getvalue().splitlines()
            advice, command = line.split("; if complete, clear it with ")
            selector = f"{fingerprint[:16]}-2-of-2"
            self.assertTrue(advice.endswith(f"; entry {selector}"))
            self.assertEqual(shlex.split(command), [
                "orch.py", "followups", "--done", self.ref, "--assets", str(assets),
                "--ledger", str(self.ledger), "--entry", selector,
            ])
            self.assertEqual(action, f"action: re-keyed 1 follow-up(s) from current-task to {self.ref}")
            self.assertEqual(orch.main(shlex.split(command)[1:]), 0)
        self.assertIn("existing", assets.read_text())
        self.assertNotIn("moving", assets.read_text())

    def test_delta_does_not_require_resolving_capped_nonblocking_findings(self):
        self.policy.write_text('- Repo-name: example\n'
                               '- Review-options: {"cross_family_high_risk": true, "max_rounds": 1}\n')
        self.set_base_policy(self.policy.read_text())
        self.git("restore", "--", ".agents/orchestration.md")
        self.adopt_policy_tip(review=False)
        self.ledger.unlink()
        evidence = ("--repo-dir", str(self.checkout), "--ref", self.ref, "--base", self.base,
                    "--reviewer", "pool-b:engine-b@high", "--implementer", "engine-a", "--evidence", "tests:green")
        prior = self.head
        self.cli("review-round", *evidence, "--head", prior, "--run-id", "defer", "--finding-class", "follow-up")
        (self.checkout / "index.txt").write_text("updated\n")
        self.git("commit", "-am", "Update reviewed change")
        self.head = self.git("rev-parse", "HEAD")
        self.range = ["--base", self.base, "--head", self.head]
        self.set_forge(head=self.head)
        self.scope()
        # The second receipt predates cap enforcement.
        rounds = [row for row in map(json.loads, self.ledger.read_text().splitlines()) if row.get("event") == "review-round"]
        receipt = dict(rounds[-1], head=self.head, checkout_head=self.head, result="clean", run_id="clean", delta_from=prior)
        del receipt["finding_classes"]
        with self.ledger.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(receipt) + "\n")
        self.prepare()

    def test_select_prompts_to_scope_new_generic_followup_once(self):
        assets = Path(self.env["AGENT_ORCHESTRATION_ASSETS"])
        pools = self.catalog.with_name("pools.yaml").read_text()
        assets.write_text(pools.rsplit("status: ok", 1)[0] +
                          "status: exhausted\n    exhausted_until: 2026-11-22T10:00:00Z\n")
        args = ("select", "--ui", "--prefer-family", "family-b", "--complexity", "hard", "--risk", "medium",
                "--available", "pool-a:engine-a,pool-b:engine-b", "--now", "2026-11-20T21:00:00Z",
                "--catalog", str(self.catalog))
        original = assets.read_text()
        exploratory = run_cli(SKILL / "scripts/orch.py", *args, cwd=self.checkout, env=self.env,
                              capture_output=True, text=True)
        self.assertEqual(exploratory.returncode, 0, exploratory.stdout + exploratory.stderr)
        self.assertNotIn("followup recorded:", exploratory.stdout)
        self.assertEqual(assets.read_text(), original)
        for ref in ((), ("--ref", self.ref)):
            with self.subTest(ref=ref):
                result = run_cli(SKILL / "scripts/orch.py", *args, "--run-id", "auto", *ref, cwd=self.checkout, env=self.env,
                                 capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn(f"] {self.ref if ref else 'current-task'} (needs ", result.stdout)
                self.assertEqual(result.stdout.count("pass --ref ITEM once the item exists"), 0 if ref else 1)

    def test_unscoped_commands_select_one_followup_and_leave_other_item_held(self):
        assets = Path(self.env["AGENT_ORCHESTRATION_ASSETS"])
        assets.write_text("followups: " + json.dumps([
            {"kind": "preferred-review", "ref": "current-task", "needs": "!family-a/T4",
             "thread": f"thread-{tag}", "recorded_at": f"2026-12-04T1{index}:00:00Z"}
            for index, tag in enumerate(("A", "B"))
        ]) + "\n")
        original = assets.read_text()
        hold = self.prepare(rc=3)
        for output in (hold,
                       self.cli("followups", "--done", "current-task", rc=1),
                       self.cli("followups", "--rekey", "current-task", "--ref", self.ref, rc=1),
                       self.prepare("--clear-followup", "current-task", rc=3)):
            self.assertIn("thread thread-A, recorded at 2026-12-04T10:00:00Z", output)
            self.assertIn("thread thread-B, recorded at 2026-12-04T11:00:00Z", output)
        self.assertNotIn("clear and retry:", hold)
        self.assertEqual(assets.read_text(), original)
        self.assertFalse(self.receipt.exists())

        first = next(line for line in hold.splitlines() if line.startswith("followup:") and "thread-A" in line)
        command = shlex.split(first.split("if complete, clear it with ", 1)[1])
        selector = command[command.index("--entry") + 1]
        self.prepare("--clear-followup", "current-task", "--entry", selector, rc=3)
        self.assertNotIn("thread-A", assets.read_text())
        self.assertIn("thread-B", assets.read_text())
        self.assertFalse(self.receipt.exists())
        self.cli(*command[1:], rc=1)

        self.ref = "forge.example/team/example#8"
        self.set_forge(target=self.ref)
        self.scope()
        self.review("other-item", "pool-b", "engine-b")
        later = self.prepare(rc=3)
        self.assertIn("thread-B", later)
        self.assertNotIn("thread-A", later)

        assets.write_text(original)
        rekey = self.cli("followups", "--rekey", "current-task", "--ref", self.ref, rc=1)
        second = next(line for line in rekey.splitlines() if line.startswith("followup:") and "thread-B" in line)
        self.cli(*shlex.split(second.split("; ", 1)[1])[1:])
        remaining = self.prepare(rc=3)
        self.assertIn("thread-A", remaining)
        self.assertNotIn("thread-B", remaining)
        self.assertIn(self.ref, assets.read_text())

    def test_identical_followups_require_distinct_current_selectors(self):
        assets = Path(self.env["AGENT_ORCHESTRATION_ASSETS"])
        row = {"kind": "preferred-review", "ref": "current-task", "needs": "!family-a/T4"}
        assets.write_text("followups: " + json.dumps([row, row]) + "\n")
        choices = self.cli("followups", "--done", "current-task", rc=1)
        commands = [shlex.split(line.split("; ", 1)[1])[1:] for line in choices.splitlines()
                    if line.startswith("followup:")]
        self.assertEqual(len(commands), 2)
        self.assertNotEqual(*commands)
        self.cli(*commands[0])
        self.cli(*commands[0], rc=1)
        self.assertEqual(assets.read_text().count("current-task"), 1)
        self.cli("followups", "--rekey", "current-task", "--ref", "bad ref", rc=1)
        self.assertIn("current-task", assets.read_text())
