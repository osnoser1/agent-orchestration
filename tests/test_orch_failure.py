import json
import os
import shlex
import tempfile
import unittest
from pathlib import Path

from tests._isolation import isolate_module, run_cli, run_orch
from tests._orch_test_support import (
    ORCH,
    _Args,
    _hours_ago,
    _OrchCliFixture,
    _RepoPolicyFixture,
    _run,
    _run_orch,
    orch,
)

setUpModule = isolate_module


def _fail(message, ref="item-1", ledger=None, known=None, assets=None, full=True):
    return _Args(
        message=message, ref=ref, ledger=ledger, known=known, assets=assets, role="implementer", now="2026-11-20T21:00:00Z", full=full
    )


def _log_failure(ledger, ref, fclass, outcome="failed"):
    return _Args(
        assets=None, ledger=ledger, now="2026-11-20T21:00:00Z", event="complete", complexity="hard", risk="low",
        ui=False, surface="subagent", provider="codex", model="gpt-6-2-sol", effort="high", reviewer=None,
        outcome=outcome, findings=None, repo="demo", provisional=False, ref=ref, failure_class=fclass,
    )


class TestFailureCommand(unittest.TestCase):
    """`orch.py failure` maps a child's error text to class, retries and one action (references/supervision.md)."""

    def log_hint(self, outcome, cls):
        repo = orch._log_repo(None, {}) or "unknown"
        return (f"--event complete --outcome {outcome} --failure-class {cls} --ref item-1 "
                f"--role implementer --repo {shlex.quote(repo)}")

    def run_failure(self, args):
        rc, out = _run(orch.failure_cmd, args)
        lines = out.rstrip("\n").split("\n")
        self.assertTrue(lines[-1].startswith("action: "), out)
        return rc, {k: v for k, _, v in (ln.partition(": ") for ln in lines)}, out

    def ledger(self, tmp, entries):
        path = os.path.join(tmp, "ledger.jsonl")
        for ref, fclass, *outcome in entries:
            _run(orch.log_cmd, _log_failure(path, ref, fclass, *outcome))
        return path

    def test_quota_parses_reset_and_points_to_exhaust(self):
        rc, f, _ = self.run_failure(_fail("You've hit your weekly limit \u00b7 resets Nov 23, 3am (America/New_York)"))
        self.assertEqual(rc, 0)
        self.assertEqual(f["class"], "quota")
        self.assertEqual(f["resets"], "2026-11-23T03:00:00-05:00")
        self.assertEqual(f["retries"], "0/2")
        self.assertEqual(f["log"], self.log_hint("quota", "quota"))
        self.assertEqual(
            f["action"],
            "quota (resets 2026-11-23T03:00:00-05:00): if the limit is the model provider's, run orch.py exhaust <provider> \"<error text>\" "
            "(add --model or --group per references/quota-errors.md) and follow the quota order in references/harnesses.md; "
            "otherwise treat it as infra: rerun once",
        )

    def test_compact_output_keeps_the_log_flags_and_the_action(self):
        rc, out = _run(orch.failure_cmd, _fail("You've hit your weekly limit \u00b7 resets Nov 23, 3am (America/New_York)", full=False))
        lines = out.rstrip("\n").split("\n")
        self.assertEqual(rc, 0)
        self.assertEqual(len(lines), 2, out)
        self.assertEqual(lines[0], "log: " + self.log_hint("quota", "quota"))
        self.assertTrue(lines[1].startswith("action: quota (resets 2026-11-23T03:00:00-05:00): "), out)

    def test_quota_failure_and_exhaust_share_the_configured_zone(self):
        with tempfile.TemporaryDirectory() as tmp:
            assets = Path(tmp) / "assets.yaml"
            message = "Quota limit reached. Try again at 4:10 PM\nUpgrade for more usage."
            for zone, reset, until in (
                ("Etc/GMT+5", "2026-11-20T16:10:00-05:00", "2026-11-20T16:10:00-05:00"),
                ("Invalid/Zone", "unknown", "2026-11-20T22:00:00+00:00"),
            ):
                with self.subTest(zone=zone):
                    assets.write_text(f"preferences:\n  quota_reset_timezone: {zone}\n"
                                      "providers:\n  - id: pool-a\n  - id: pool-b\n", encoding="utf-8")
                    _, failure, _ = self.run_failure(_fail(message, ledger=str(Path(tmp) / "ledger.jsonl"),
                                                           assets=str(assets)))
                    self.assertEqual(failure["resets"], reset)
                    rc, out = _run(orch.exhaust, _Args(provider="pool-a", message=message, assets=str(assets),
                                                       now="2026-11-20T21:00:00Z"))
                    self.assertEqual(rc, 0, out)
                    pools = orch.load_file(assets)["providers"]
                    self.assertEqual(pools[0]["exhausted_until"], until)
                    self.assertNotIn("exhausted_until", pools[1])

    def test_quota_without_a_reset_time(self):
        _, f, _ = self.run_failure(_fail("429 Too Many Requests: rate limit exceeded"))
        self.assertEqual((f["class"], f["resets"]), ("quota", "unknown"))

    def test_infra_signatures_get_one_rerun(self):
        for text in (
            "fetch failed: ETIMEDOUT 10.0.0.1:443", "read ECONNRESET", "HTTP 502 Bad Gateway", "503 Service Unavailable",
            "504 gateway timeout", "The runner lost communication with the server",
        ):
            _, f, _ = self.run_failure(_fail(text))
            self.assertEqual(f["class"], "infra", text)
            self.assertEqual(
                f["action"],
                "rerun the failed job or command once (references/verification.md); "
                "if it fails again, diagnose it as a real failure",
            )

    def test_context_cap_starts_a_narrower_replacement(self):
        for text in ("prompt is too long: 250001 tokens", "context length exceeded", "Reached maximum context", "stopped: max turns reached"):
            _, f, _ = self.run_failure(_fail(text))
            self.assertEqual(f["class"], "context-cap", text)
        self.assertEqual(f["log"], self.log_hint("failed", "context-cap"))
        self.assertEqual(
            f["action"],
            "confirm the old child stopped (references/supervision.md), then start a replacement with the partial "
            "results (branch, commit, last completed step) and a narrower scope covering only the remaining work",
        )

    def test_tool_error_retries_once_then_switches_model(self):
        for text in ("InputValidationError: missing field", "tool error: Edit failed", "spawn git ENOENT"):
            _, f, _ = self.run_failure(_fail(text))
            self.assertEqual((f["class"], f["action"]), ("tool", "retry once on the same model"), text)
        with tempfile.TemporaryDirectory() as tmp:
            led = self.ledger(tmp, [("item-1", "tool")])
            _, f, _ = self.run_failure(_fail("tool error: boom", ledger=led))
            self.assertEqual(f["retries"], "1/2")
            self.assertEqual(
                f["action"], "rerun select with the failing model removed from --available and dispatch its candidate"
            )

    def test_unknown_retries_once(self):
        _, f, _ = self.run_failure(_fail("something odd happened"))
        self.assertEqual((f["class"], f["retries"], f["action"]), ("unknown", "0/2", "retry once"))
        self.assertEqual(f["log"], self.log_hint("failed", "unknown"))

    def test_two_failed_retries_stop_and_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            led = self.ledger(tmp, [("item-1", "tool"), ("item-1", "unknown")])
            for text, cls in (("weird", "unknown"), ("tool error: x", "tool"), ("context length exceeded", "context-cap")):
                _, f, _ = self.run_failure(_fail(text, ledger=led))
                self.assertEqual((f["class"], f["retries"]), (cls, "2/2"))
                self.assertEqual(
                    f["action"],
                    "stop retrying item-1 and report it to the user with the evidence "
                    "(error text, last messages, ledger lines)",
                )

    def test_only_retry_classes_for_the_same_ref_count(self):
        with tempfile.TemporaryDirectory() as tmp:
            led = self.ledger(
                tmp,
                [("item-1", "quota"), ("item-1", "infra"), ("item-1", None), ("other", "tool"), ("other", "tool"), ("item-1", "unknown")],
            )
            _, f, _ = self.run_failure(_fail("weird", ledger=led))
            self.assertEqual((f["retries"], f["action"]), ("1/2", "retry once"))
            _, f, _ = self.run_failure(_fail("ETIMEDOUT", ledger=led))
            self.assertEqual(f["retries"], "1/2")
            self.assertTrue(f["action"].startswith("rerun the failed job"))

    def test_quota_and_infra_never_stop_at_the_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            led = self.ledger(tmp, [("item-1", "tool"), ("item-1", "tool")])
            _, f, _ = self.run_failure(_fail("rate limit reached, try again in 2h", ledger=led))
            self.assertEqual((f["class"], f["retries"]), ("quota", "2/2"))
            self.assertTrue(f["action"].startswith("quota (resets "))
            self.assertIn("if the limit is the model provider's", f["action"])

    def test_known_failures_win_over_every_class(self):
        known = ["eslint exploded=>run npm ci once, then rerun", "ETIMEDOUT=>never reached"]
        _, f, _ = self.run_failure(_fail("prompt is too long; eslint exploded", known=known))
        self.assertEqual((f["class"], f["known"], f["action"]), ("infra", "eslint exploded", "run npm ci once, then rerun"))
        with tempfile.TemporaryDirectory() as tmp:
            led = self.ledger(tmp, [("item-1", "tool"), ("item-1", "tool")])
            _, f, _ = self.run_failure(_fail("eslint exploded", ledger=led, known=known))
            self.assertEqual(f["action"], "run npm ci once, then rerun")

    def test_bare_numbers_are_not_http_statuses(self):
        for text in ("assert 1 == 2 at line 504", "expected 502 got 200", "AssertionError: 503 != 200"):
            _, f, _ = self.run_failure(_fail(text))
            self.assertEqual(f["class"], "unknown", text)
        for text in ("HTTP 502", "HTTP/1.1 503 upstream", "status: 504", "status code 502", "Bad Gateway", "Service Unavailable"):
            _, f, _ = self.run_failure(_fail(text))
            self.assertEqual(f["class"], "infra", text)

    def test_context_cap_wins_over_infra(self):
        _, f, _ = self.run_failure(_fail("context length exceeded after HTTP 503 retries"))
        self.assertEqual(f["class"], "context-cap")

    def test_third_party_rate_limit_is_quota_with_an_infra_escape(self):
        _, f, _ = self.run_failure(_fail("Rate limited by GitHub API"))
        self.assertEqual(f["class"], "quota")
        self.assertIn("otherwise treat it as infra: rerun once", f["action"])

    def test_tool_switches_model_only_after_a_tool_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            led = self.ledger(tmp, [("item-1", "tool"), ("item-1", "unknown")])
            _, f, _ = self.run_failure(_fail("tool error: boom", ledger=led))
            self.assertEqual((f["retries"], f["action"][:19]), ("2/2", "stop retrying item-"))
        with tempfile.TemporaryDirectory() as tmp:
            led = self.ledger(tmp, [("item-1", "unknown")])
            _, f, _ = self.run_failure(_fail("tool error: boom", ledger=led))
            self.assertEqual((f["retries"], f["action"]), ("1/2", "retry once on the same model"))

    def test_completion_ok_restarts_the_count_for_that_ref(self):
        with tempfile.TemporaryDirectory() as tmp:
            led = self.ledger(tmp, [("item-1", "tool"), ("item-1", "unknown"), ("item-1", None, "ok")])
            _, f, _ = self.run_failure(_fail("weird", ledger=led))
            self.assertEqual((f["retries"], f["action"]), ("0/2", "retry once"))
        with tempfile.TemporaryDirectory() as tmp:  # an infra rerun that passes is not a completion
            led = self.ledger(tmp, [("item-1", "unknown"), ("item-1", "infra", "ok"), ("item-1", "tool")])
            self.assertEqual(self.run_failure(_fail("weird", ledger=led))[1]["retries"], "2/2")

    def test_known_hit_logs_ok_or_failed_like_generic_infra(self):
        _, f, _ = self.run_failure(_fail("eslint exploded", known=["eslint exploded=>run npm ci"]))
        self.assertEqual(f["log"], self.log_hint("<ok|failed>", "infra"))

    def test_ref_is_required(self):
        rc, out = _run(orch.failure_cmd, _fail("x", ref=None))
        self.assertEqual(rc, 1)
        self.assertEqual(out.rstrip("\n").split("\n")[-1], "action: rerun failure with --ref <item>")

    def test_ref_slug_keeps_every_segment_of_a_relative_label_and_basenames_a_path(self):
        self.assertEqual(orch._clean_ref("PR-42/part a"), "PR-42-part-a")
        self.assertEqual(orch._clean_ref("/home/me/private/item-9/"), "item-9")
        self.assertEqual(orch._clean_ref("~/work/item-9"), "item-9")
        self.assertEqual(orch._clean_ref("../x/item-9"), "item-9")

    def test_known_pattern_must_be_regex_arrow_action(self):
        rc, out = _run(orch.failure_cmd, _fail("x", known=["no arrow"]))
        self.assertEqual(rc, 1)
        self.assertTrue(out.rstrip("\n").split("\n")[-1].startswith("action: fix the --known pattern"))
        rc, _ = _run(orch.failure_cmd, _fail("x", known=["(unclosed=>do it"]))
        self.assertEqual(rc, 1)

    def test_log_records_ref_and_class_without_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            led = os.path.join(tmp, "ledger.jsonl")
            rc, _ = _run(orch.log_cmd, _log_failure(led, "/home/me/private/repo/item-9", "tool"))
            self.assertEqual(rc, 0)
            with open(led, encoding="utf-8") as fh:
                entry = json.loads(fh.read())
            self.assertEqual((entry["ref"], entry["failure_class"]), ("item-9", "tool"))
            self.assertNotIn("/home/me", json.dumps(entry))
            rc, out = _run(orch.log_cmd, _log_failure(led, "x", "bogus"))
            self.assertEqual(rc, 1)
            self.assertIn("invalid failure class", out)


class TestFailureLogIdentity(_OrchCliFixture):
    def test_uncapped_reviewer_without_role_must_supply_it(self):
        self.cli("log", "--event", "select", "--repo", "demo-app", "--ref", "#42",
                 "--role", "reviewer", "--provider", "codex", "--model", "gpt-6-2-sol",
                 "--complexity", "hard", "--risk", "low", "--effort", "high", "--surface", "subagent")
        before = self.rows()
        output = self.cli("failure", "unexpected exit", "--ref", "#42", want=1)
        self.assertIn("action: rerun failure with --role", output)
        self.assertNotIn("log: ", output)
        self.assertEqual(self.rows(), before)

        output = self.cli("failure", "unexpected exit", "--ref", "#42", "--role", "reviewer")
        hint = next(line.removeprefix("log: ") for line in output.splitlines() if line.startswith("log: "))
        self.cli("log", *shlex.split(hint, comments=True))
        row = self.rows()[-1]
        self.assertEqual((row["repo"], row["ref"], row["role"]), ("demo-app", "#42", "reviewer"))

    def test_unknown_repo_asks_for_name_before_printing_a_log_hint(self):
        checkout = self.root / "wt-orphan"
        checkout.mkdir()
        output = self.cli("failure", "unexpected exit", "--ref", "#42", "--role", "reviewer",
                          "--repo", str(checkout), want=1)
        self.assertIn("action: set Repo-name", output)
        self.assertNotIn("log: ", output)
        self.assertEqual(self.rows(), [])

    def test_every_failure_log_hint_runs_or_has_an_explicit_outcome_placeholder(self):
        cases = (
            ("unexpected exit", "unknown", "failed", ()),
            ("tool error: Edit failed", "tool", "failed", ()),
            ("context length exceeded", "context-cap", "failed", ()),
            ("You've hit your weekly limit", "quota", "quota", ()),
            ("Too many requests: 40 requests per minute", "rate-limit", "failed", ()),
            ("stop_reason: refusal", "refusal", "failed", ("--provider", "claudeAgent")),
            ("503 Service Unavailable", "infra", "<ok|failed>", ()),
            ("custom fault", "infra", "<ok|failed>", ("--known", "custom fault=>rerun")),
        )
        for index, (message, category, outcome, extra) in enumerate(cases):
            with self.subTest(message=message):
                ref = f"#{index}"
                output = self.cli("failure", message, "--ref", ref, "--role", "reviewer", *extra)
                hints = [line.removeprefix("log: ") for line in output.splitlines() if line.startswith("log: ")]
                self.assertEqual(len(hints), 1, output)
                flags = shlex.split(hints[0], comments=True)
                outcome_index = flags.index("--outcome") + 1
                self.assertEqual(flags[outcome_index], outcome)
                if outcome == "<ok|failed>":
                    before = self.rows()
                    refusal = run_cli(ORCH, "log", *flags, "--assets", str(self.assets), "--ledger", str(self.ledger),
                                      cwd=self.root, capture_output=True, text=True)
                    self.assertEqual(refusal.returncode, 2, refusal.stdout + refusal.stderr)
                    self.assertIn("invalid choice: '<ok|failed>'", refusal.stderr)
                    self.assertEqual(self.rows(), before)
                    flags[outcome_index] = "failed"
                self.cli("log", *flags)
                row = self.rows()[-1]
                self.assertEqual((row["repo"], row["ref"], row["role"], row["failure_class"]),
                                 ("demo-app", ref, "reviewer", category))

    def test_replaying_log_in_another_checkout_keeps_identity_and_stops(self):
        app = self.root / "app"
        coord = self.root / "coord"
        for checkout in (app, coord):
            checkout.mkdir()
            (checkout / "AGENTS.md").write_text(
                f"## Orchestration\n- Repo-name: {checkout.name}\n", encoding="utf-8"
            )

        for failure_cwd, repo_flag, log_cwd in (
            (coord, ["--repo", str(app)], coord),
            (coord, [], app),
            (app, [], coord),
        ):
            with self.subTest(failure_cwd=failure_cwd.name, explicit=bool(repo_flag), log_cwd=log_cwd.name):
                self.ledger.unlink(missing_ok=True)
                common = ["--assets", str(self.assets), "--ledger", str(self.ledger)]
                expected_repo = "app" if repo_flag else failure_cwd.name
                for retries in range(3):
                    rc, output = run_orch(
                        orch, ORCH, ["failure", "unexpected exit", "--ref", "#42", "--role", "reviewer",
                                     "--full", *repo_flag, *common], failure_cwd, dict(os.environ)
                    )
                    self.assertEqual(rc, 0, output)
                    self.assertIn(f"retries: {retries}/2", output)
                    if retries == 2:
                        self.assertIn("action: stop retrying #42", output)
                        break
                    self.assertIn("action: retry once", output)
                    hint = next(line.removeprefix("log: ") for line in output.splitlines() if line.startswith("log: "))
                    rc, output = run_orch(orch, ORCH, ["log", *shlex.split(hint), *common], log_cwd, dict(os.environ))
                    self.assertEqual(rc, 0, output)
                    row = self.rows()[-1]
                    self.assertEqual((row["repo"], row["ref"], row.get("role")), (expected_repo, "#42", "reviewer"))


class TestFailureRepoPolicy(_RepoPolicyFixture, unittest.TestCase):
    def test_failure_partial_known_failures_explicit_repo_note_and_non_utf8(self):
        self.put(
            "AGENTS.md",
            "## Orchestration\n"
            "- Known failures: /pod evicted/ => rerun; /(broken/ => rerun\n",
        )
        rc, out = _run_orch(
            orch.failure_cmd,
            _Args(
                message="pod evicted",
                ref="PR-99",
                known=None,
                repo=self.repo,
                role="implementer",
                ledger=os.path.join(self.tmp.name, "ledger.jsonl"),
                assets=self.assets,
                now="2026-11-20T21:00:00Z",
                full=True,
            ),
        )
        self.assertEqual(rc, 0, out)
        self.assertIn("note: repo Known failures has 1 invalid entry; run orch.py policy", out)
        self.assertIn("known: pod evicted", out)
        policy_rerun_action = out.strip().splitlines()[-1]

        # --known REGEX=>rerun agrees with policy rerun action
        rc, out = _run_orch(
            orch.failure_cmd,
            _Args(
                message="pod evicted",
                ref="PR-99",
                known=["pod evicted=>rerun"],
                repo=self.repo,
                role="implementer",
                ledger=os.path.join(self.tmp.name, "ledger.jsonl"),
                assets=self.assets,
                now="2026-11-20T21:00:00Z",
                full=True,
            ),
        )
        self.assertEqual(rc, 0, out)
        self.assertEqual(out.strip().splitlines()[-1], policy_rerun_action)

        # Explicit --repo with missing policy prints note; implicit missing policy stays silent
        empty_dir = os.path.join(self.tmp.name, "empty")
        os.makedirs(empty_dir)
        rc, out = _run_orch(
            orch.failure_cmd,
            _Args(
                message="weird",
                ref="PR-99",
                known=None,
                repo=empty_dir,
                role="implementer",
                ledger=os.path.join(self.tmp.name, "ledger.jsonl"),
                assets=self.assets,
                now="2026-11-20T21:00:00Z",
                full=True,
            ),
        )
        self.assertEqual(rc, 0, out)
        self.assertIn("note: no repo policy found", out)

        # Non-UTF-8 AGENTS.md does not crash failure or policy
        with open(os.path.join(self.repo, "AGENTS.md"), "wb") as fh:
            fh.write(b"\xff\xfe## Orchestration\n- Known failures: /boom/ => rerun\n")
        rc, out = _run_orch(
            orch.failure_cmd,
            _Args(
                message="boom",
                ref="PR-99",
                known=None,
                repo=self.repo,
                role="implementer",
                ledger=os.path.join(self.tmp.name, "ledger.jsonl"),
                assets=self.assets,
                now="2026-11-20T21:00:00Z",
                full=True,
            ),
        )
        self.assertEqual(rc, 0, out)
        rc, _ = self.run_policy()
        self.assertEqual(rc, 0)

    def test_failure_autoloads_known_failures_from_repo_policy(self):
        self.put(
            "AGENTS.md",
            "## Orchestration\n"
            "- Known failures: /pod evicted/ => rerun; /stale cache/ => `rm -rf .cache && npm test`\n",
        )
        rc, out = _run_orch(
            orch.failure_cmd,
            _Args(
                message="build aborted: pod evicted during step 2",
                ref="PR-99",
                known=None,
                repo=self.repo,
                role="implementer",
                ledger=os.path.join(self.tmp.name, "ledger.jsonl"),
                assets=self.assets,
                now="2026-11-20T21:00:00Z",
                full=True,
            ),
        )
        self.assertEqual(rc, 0, out)
        self.assertIn("class: infra", out)
        self.assertIn("known: pod evicted", out)
        self.assertTrue(out.strip().splitlines()[-1].startswith("action: rerun"))

        rc, out = _run_orch(
            orch.failure_cmd,
            _Args(
                message="stale cache checksum mismatch",
                ref="PR-99",
                known=None,
                repo=self.repo,
                role="implementer",
                ledger=os.path.join(self.tmp.name, "ledger.jsonl"),
                assets=self.assets,
                now="2026-11-20T21:00:00Z",
                full=True,
            ),
        )
        self.assertEqual(rc, 0, out)
        self.assertEqual(out.strip().splitlines()[-1], "action: rm -rf .cache && npm test")

        # Explicit --known overrides repo policy
        rc, out = _run_orch(
            orch.failure_cmd,
            _Args(
                message="pod evicted",
                ref="PR-99",
                known=["pod evicted=>drain node"],
                repo=self.repo,
                role="implementer",
                ledger=os.path.join(self.tmp.name, "ledger.jsonl"),
                assets=self.assets,
                now="2026-11-20T21:00:00Z",
                full=True,
            ),
        )
        self.assertEqual(rc, 0, out)
        self.assertEqual(out.strip().splitlines()[-1], "action: drain node")


def refusal(**kw):
    return {"event": "friction", "category": "refusal", "ts": _hours_ago(2), "repo": "demo-app", "ref": "x", "role": "reviewer",
            "provider": "codex", "provider_given": True, "family": "openai", "run_id": "r0", **kw}


class TestFailureCli(_OrchCliFixture):
    def fail_(self, message, *args, **kw):
        return self.cli("failure", message, "--ref", "x", "--role", "reviewer", *args, **kw)

    def test_reset_time_alone_is_a_quota_failure(self):
        self.assertIn("--failure-class quota", self.fail_("usage window resets in 3 hours"))

    def test_ok_completion_restarts_the_refusal_count(self):
        self.seed(refusal(), {"event": "complete", "outcome": "ok", "repo": "demo-app", "ref": "x", "role": "reviewer"})
        self.assertIn("retry on the same provider instance", self.fail_("stop_reason=content_filter", "--provider", "codex"))

    def test_long_running_switch_asks_for_a_fresh_child(self):
        self.seed(refusal())
        out = self.fail_("stop_reason=content_filter", "--provider", "codex", "--long-running")
        self.assertIn("dispatch the candidate in a fresh child with a short brief", out)

    def test_relative_paths_are_redacted_from_the_excerpt(self):
        self.fail_("boom in src/app/main.py")
        self.assertEqual(self.rows()[-1]["error_excerpt"], "boom in <path>")

    def test_invalid_refusal_provider_writes_nothing(self):
        out = self.fail_("stop_reason=content_filter", "--provider", "bad provider!", want=1)
        self.assertIn("valid --run-id", out)
        self.assertEqual(self.rows(), [])
