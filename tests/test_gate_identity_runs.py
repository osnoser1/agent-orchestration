"""Run spelling, historical projections and the final review claim."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from itertools import product
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tests._isolation import isolate_module, run_cli, run_orch
from tests._orch_test_support import orch
from tests.test_land_receipts import ReceiptFixture, SKILL

setUpModule = isolate_module
runs = orch._runs


class RunIdentity(unittest.TestCase):
    def test_key_is_injective_over_escape_spellings_and_depths(self):
        parts = ("x", "9", ":", "%3A", "%3a", "%253A", "%25253A", "/", "%2F", "%2f", "%252F", "%78")
        seen = {}
        for length in range(1, 5):
            for tokens in product(parts, repeat=length):
                raw = "".join(tokens)
                turn = runs.parse(raw)
                self.assertEqual(turn.raw, raw)
                self.assertEqual(runs.key(raw), turn.key)
                self.assertEqual(seen.setdefault(turn.key, raw), raw)

    def test_invalid_runs_never_match(self):
        for bad in (None, {}, 1, "", "%", "%G1", "%00", "%20", "%FF", "%C0%BA", "%252525253A", "x" * 201):
            with self.subTest(bad=bad):
                self.assertIsNone(runs.key(bad))
                self.assertFalse(runs.same(bad, bad))
                with self.assertRaises(ValueError):
                    runs.parse(bad)

    def test_legacy_projection_never_guesses_or_mutates(self):
        first = {"worker_run": "x:y"}
        rows = [(1, first), (2, {"run_id": "x%3Ay", "resolves": ["x:y"]})]
        view = runs.historical(rows)
        self.assertEqual(view[0][1]["worker_run"], "x%3Ay")
        self.assertEqual(view[1][1]["resolves"], ["x%3Ay"])
        self.assertEqual(first, {"worker_run": "x:y"})
        for extra in ({"run_id": "x%253Ay"}, {"run_id": "x:y", "exact_run": True}):
            ambiguous = [*rows, (3, extra)]
            self.assertEqual(runs.historical(ambiguous), ambiguous)

    def test_observed_hint_needs_the_full_decode_and_no_exact_twin(self):
        observed = "a%253Ab"
        self.assertTrue(runs.observed_hint("a:b", observed, []))
        for partial in ("a%3Ab", "a%3ab", observed, "a:b:"):
            with self.subTest(hint=partial):
                self.assertFalse(runs.observed_hint(partial, observed, []))
        for row, accepted in ((dict(run_id="a:b"), True), (dict(run_id="a:b", exact_run=True), False),
                              (dict(worker_run="a%3Ab"), False), (dict(run_id=observed, exact_run=True), True)):
            with self.subTest(row=row):
                self.assertEqual(runs.observed_hint("a:b", observed, [(0, row)]), accepted)

    def test_only_a_legacy_binding_replays_its_unique_observed_spelling(self):
        legacy = {"worker_run": "a:b"}
        self.assertTrue(runs.replays(legacy, "worker_run", "a%253Ab", []))
        self.assertTrue(runs.replays({"worker_run": "a%3Ab", "exact_run": True}, "worker_run", "a%3Ab", []))
        self.assertFalse(runs.replays({**legacy, "exact_run": True}, "worker_run", "a%253Ab", []))
        self.assertFalse(runs.replays(legacy, "worker_run", "a%253Ab", [(0, {"run_id": "a%3Ab", "exact_run": True})]))
        self.assertFalse(runs.replays(legacy, "worker_run", "c%3Ad", []))
        self.assertFalse(runs.replays({}, "worker_run", "a%253Ab", []))

    def test_findings_coalesce_only_unambiguous_historical_runs(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "ledger.jsonl"
            row = dict(event="review-round", repo="app", ref="PR-7", implementer="author", finding_classes={"security": 1})
            for ids, expected in [(("x:y", "x%3Ay"), 1), (("x:y", "x%3Ay", "x%253Ay"), 3)]:
                path.write_text("".join(json.dumps(dict(row, run_id=value)) + "\n" for value in ids))
                self.assertEqual(orch._review_rounds._finding_total(orch, str(path), "app", "PR-7", "author", {}), expected)

    def test_conflicting_alias_does_not_reduce_escalation_count(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "ledger.jsonl"
            row = dict(event="review-round", repo="app", ref="PR-7", implementer="author")
            entries = [dict(row, run_id="x:y", result="findings", finding_classes={"security": 1}),
                       dict(row, run_id="x%3Ay", result="clean", exact_run=True)]
            path.write_text("".join(json.dumps(entry) + "\n" for entry in entries))
            self.assertEqual(orch._review_rounds._finding_total(orch, str(path), "app", "PR-7", "author", {}), 1)

    def test_alias_projection_compares_the_latest_classification(self):
        row = dict(event="review-round", run_id="x:y", result="findings")
        classified = dict(row, finding_classes={"security": 1})
        encoded = dict(row, run_id="x%3Ay", exact_run=True)
        rows = [(1, row), (2, classified), (3, encoded)]
        self.assertEqual(runs.historical(rows, evidence=orch._review_rounds._round_evidence), rows)

    def test_cap_history_matches_legacy_only_when_unambiguous(self):
        decision = {"event": "review-cap", "worker_run": "x:y", "repo": "app", "ref": "PR-7"}
        final = {"event": "review-round", "run_id": "x%3Ay", "repo": "app", "ref": "PR-7", "cap_decision": "land"}
        cap = orch._sibling_module("orch_review_cap")
        rows = [(1, decision), (2, final)]
        self.assertEqual(cap.history(orch, None, "app", "PR-7", {}, entries=rows)[2], final)
        rows.append((3, {**final, "run_id": "x%253Ay"}))
        self.assertFalse(cap.history(orch, None, "app", "PR-7", {}, entries=rows)[2])

    def test_legacy_tier_selection_uses_exact_usage_key(self):
        usage = orch._usage_module()
        tiers = orch._sibling_module("orch_usage_tiers")
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "ledger.jsonl"
            ids = ["a/b", "a%2Fb", "a%252Fb"]
            rows = [dict(event="select", ts="2026-11-20T20:59:59Z", worker_run=value) for value in ids]
            path.write_text("".join(json.dumps(row) + "\n" for row in rows))
            lookup = tiers._tier_selection_lookup(orch, usage, str(path), {}, None, None, None)
            for value in ids:
                match = lookup({"run_key": usage._run_key("t3", value)}, None)
                self.assertEqual(match["worker_run"], value)

    def test_worker_and_selection_are_both_excluded_from_review(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "ledger.jsonl"
            row = dict(event="select", role="implementer", repo="app", ref="PR-7", run_id="pick", worker_run="turn%3A1")
            path.write_text(json.dumps(row) + "\n")
            authors = orch._review_author_runs(str(path), "PR-7", {"app"}, {}, strict=True)
            self.assertEqual(authors, {"turn%3A1", "pick"})

    def test_exact_run_marker_does_not_change_attestation_digest(self):
        policy = orch._sibling_module("orch_landing_policy")
        row = {"run_id": "turn", "result": "clean"}
        self.assertEqual(policy.status_digest(orch, row), policy.status_digest(orch, dict(row, exact_run=True)))

    def test_failed_paired_write_does_not_claim_cap(self):
        receipts = orch._sibling_module("orch_selection_receipts")
        receipt = {"run_id": "pick", "rung": "pool-b:engine-b@high"}
        check = ("off", [], [], None, {"binding": {"run": "w", "worker": None, "executed": None}})
        decision = {"base": "base", "head": "head", "ts": "start", "event": "review-cap"}
        claim = runs.claim(decision, "pick", "w", None, None, "now")
        with patch.object(orch, "_append_ledger", side_effect=OSError) as append:
            with self.assertRaises(OSError):
                receipts.bind(orch, "ledger", receipt, "PR-7", orch.get_now(None), check, companion=claim)
        append.assert_called_once()
        self.assertEqual(append.call_args.kwargs["companion"], claim)
        self.assertEqual(append.call_args.args[1]["worker_run"], "w")
        self.assertNotIn("worker_run", decision)


class ReviewAttempts(ReceiptFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.scope()
        self.review_limit(1)
        self.record("initial", self.head, result="findings")
        self.args = ("--repo-dir", str(self.checkout), "--ref", self.ref)
        self.cli("review-round", "--cap", *self.args, *self.range)
        self.run_id = "run:thread:mcp%3Alaunch%3Aabc:ordinal:1"
        self.obs = self.root / "obs.json"
        self.obs.write_text(json.dumps(dict(run=self.run_id, provider="pool-b", model="engine-b",
                                            effort="high", service_tier="default")))

    def claims(self):
        return [json.loads(line) for line in self.ledger.read_text().splitlines() if "worker_run" in line
                and json.loads(line).get("event") in ("select", "review-cap")]

    def test_replay_claim_and_refuse_selection_or_run_substitution(self):
        for pick in ("one", "two"):
            self.cli("select", "--final-review", "--role", "reviewer", *self.args, "--run-id", pick,
                     "--implementer", "engine-a", "--complexity", "hard", "--risk", "high", "--available", "pool-b:engine-b")
        args = ("dispatch-check", "--final-review", *self.args, "--observed", str(self.obs), "--selection")
        self.cli(*args, "one")
        claimed = self.claims()
        self.assertEqual([row["event"] for row in claimed], ["select", "review-cap"])
        decision = claimed[-1]
        self.assertEqual((decision["base"], decision["head"], decision["selection"], decision["worker_run"]),
                         (self.base, self.head, "one", self.run_id))
        self.assertTrue(decision["cycle"])
        self.cli(*args, "one")
        conflict = self.cli(*args, "two", rc=1)
        self.assertIn("--selection=one", conflict)
        self.assertIn("--worker-run=" + self.run_id, conflict)
        self.cli(*args, "one", "--worker-run", "another", rc=1)
        self.assertEqual(self.claims(), claimed)

    def test_pinned_legacy_binding_replays_encoded_observation(self):
        self.cli("select", "--final-review", "--role", "reviewer", *self.args, "--run-id", "one",
                 "--implementer", "engine-a", "--complexity", "hard", "--risk", "high", "--available", "pool-b:engine-b")
        args = ("dispatch-check", "--final-review", *self.args, "--observed", str(self.obs), "--selection", "one")
        self.cli(*args)
        decoded = self.run_id.replace("%3A", ":")
        entries = [json.loads(line) for line in self.ledger.read_text().splitlines()]
        for row in entries:
            row.pop("exact_run", None)
            if row.get("worker_run"):
                row["worker_run"] = decoded
        self.ledger.write_text("".join(json.dumps(row) + "\n" for row in entries))
        before = self.claims()
        original = self.obs.read_text()
        self.obs.write_text(original.replace("%3A", ":"))
        self.cli(*args)
        audit = [json.loads(line) for line in self.ledger.read_text().splitlines()
                 if json.loads(line).get("event") == "dispatch-check"][-1]
        self.assertEqual(audit["run_id"], decoded)
        self.assertFalse(audit.get("exact_run"))
        self.obs.write_text(original)
        for hint in ((), ("--worker-run", decoded), ("--worker-run", self.run_id)):
            self.cli(*args, *hint)
        self.assertEqual(self.claims(), before)

    def test_recorded_turn_cannot_claim_the_final_review(self):
        out = self.cli("dispatch-check", "--final-review", *self.args, "--role", "reviewer",
                       "--expected", "pool-b:engine-b@high", "--worker-run", "initial", rc=3)
        self.assertIn("fresh reviewer", out)
        self.assertFalse(self.claims())

    def test_dispatch_failure_leaves_neither_half_of_the_binding(self):
        self.cli("select", "--final-review", "--role", "reviewer", *self.args, "--run-id", "pick",
                 "--implementer", "engine-a", "--complexity", "hard", "--risk", "high", "--available", "pool-b:engine-b")
        append = orch._append_ledger
        writes = []

        def fail_claim(path, row, *args, **kwargs):
            if row["event"] == "review-cap" or kwargs.get("companion"):
                writes.append((row["event"], (kwargs.get("companion") or {}).get("event")))
                raise OSError("claim write failed")
            return append(path, row, *args, **kwargs)

        args = ["dispatch-check", "--final-review", *self.args, "--observed", str(self.obs), "--selection", "pick",
                "--catalog", str(self.catalog)]
        with patch.object(orch, "_append_ledger", side_effect=fail_claim):
            rc, out = run_orch(orch, str(SKILL / "scripts/orch.py"), args, self.root, self.env)
        self.assertEqual(rc, 1, out)
        self.assertEqual(writes, [("select", "review-cap")])
        self.assertFalse(self.claims())

    def test_racing_dispatches_leave_one_consistent_pair(self):
        def dispatch(pick):
            return run_cli(SKILL / "scripts/orch.py", "dispatch-check", "--final-review", *self.args,
                           "--worker-run", "turn-" + pick, "--selection", pick, "--catalog", str(self.catalog),
                           cwd=self.root, env=self.env, capture_output=True, text=True)

        for pick in ("a", "b"):
            self.cli("select", "--final-review", "--role", "reviewer", *self.args, "--run-id", pick,
                     "--implementer", "engine-a", "--complexity", "hard", "--risk", "high", "--available", "pool-b:engine-b")
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(dispatch, ("a", "b")))
        self.assertEqual(sorted(p.returncode for p in results), [0, 3], results)
        selection, decision = self.claims()
        self.assertEqual(selection["run_id"], decision["selection"])
        self.assertEqual(selection["worker_run"], decision["worker_run"])
        self.assertEqual(decision["worker_run"], "turn-" + decision["selection"])

    def test_claim_is_checked_and_written_under_the_review_lock(self):
        """Deterministic half of the race above: the binding read and its paired write share one lock."""
        self.cli("select", "--final-review", "--role", "reviewer", *self.args, "--run-id", "pick",
                 "--implementer", "engine-a", "--complexity", "hard", "--risk", "high", "--available", "pool-b:engine-b")
        cap = orch._sibling_module("orch_review_cap")
        real_lock, real_history, append = orch._file_lock, cap.history, orch._append_ledger
        held, seen = [], []

        @contextmanager
        def lock(path, *args, **kwargs):
            with real_lock(path, *args, **kwargs):
                held.append(path)
                try:
                    yield
                finally:
                    held.remove(path)

        def note(step):
            seen.append((step, any(path.endswith(".reviews.lock") for path in held)))

        def history(*args, **kwargs):
            note("read")
            return real_history(*args, **kwargs)

        def write(path, row, *args, **kwargs):
            note((row["event"], (kwargs.get("companion") or {}).get("event")))
            return append(path, row, *args, **kwargs)

        args = ["dispatch-check", "--final-review", *self.args, "--observed", str(self.obs), "--selection", "pick",
                "--catalog", str(self.catalog)]
        with patch.object(orch, "_file_lock", lock), patch.object(cap, "history", history), \
                patch.object(orch, "_append_ledger", write):
            rc, out = run_orch(orch, str(SKILL / "scripts/orch.py"), args, self.root, self.env)
        self.assertEqual(rc, 0, out)
        claim = seen.index((("select", "review-cap"), True))
        self.assertEqual(seen[claim - 1], ("read", True))
        self.assertEqual(self.claims()[-1]["worker_run"], self.run_id)

    def test_observed_run_without_receipt(self):
        args = ("dispatch-check", "--final-review", *self.args, "--role", "reviewer",
                "--expected", "pool-b:engine-b@high", "--observed", str(self.obs))
        self.cli(*args, "--worker-run", "wrong", rc=1)
        self.cli(*args, "--base", self.head, "--head", self.base, rc=1)
        self.assertFalse(self.claims())
        self.cli(*args)
        self.assertEqual(self.claims()[0]["worker_run"], self.run_id)

    def test_observed_run_with_verification_off(self):
        Path(self.env["AGENT_ORCHESTRATION_ASSETS"]).write_text(
            "preferences: {review: {max_rounds: 1}, dispatch: {verify: off}}\n")
        self.cli("dispatch-check", "--final-review", *self.args, "--role", "reviewer",
                 "--expected", "pool-b:engine-b@high", "--observed", str(self.obs))
        self.assertEqual(self.claims()[0]["worker_run"], self.run_id)


class HistoricalReviews(ReceiptFixture, unittest.TestCase):
    def test_contradictory_aliases_keep_the_legacy_finding_visible(self):
        self.scope()
        self.record("a:b", self.head, "--finding-class", "security", result="findings")
        self.record("a%3Ab", self.head)
        entries = [json.loads(line) for line in self.ledger.read_text().splitlines()]
        rounds = [row for row in entries if row["event"] == "review-round"]
        self.assertTrue(all(row.get("exact_run") for row in rounds))
        self.assertEqual(len(orch._review_rows(str(self.ledger), "example", self.ref)), 2)
        rounds[0].pop("exact_run")
        self.ledger.write_text("".join(json.dumps(row) + "\n" for row in entries))
        before = self.ledger.read_bytes()
        self.assertEqual(len(orch._review_rows(str(self.ledger), "example", self.ref)), 2)
        self.assertIn("action: hold landing", self.land(rc=3))
        self.assertTrue(self.ledger.read_bytes().startswith(before))

    def mark_legacy(self):
        rows = [json.loads(line) for line in self.ledger.read_text().splitlines()]
        for row in rows:
            row.pop("exact_run", None)
        self.ledger.write_text("".join(json.dumps(row) + "\n" for row in rows))

    def legacy_finding(self):
        self.scope()
        self.record("a:b", self.head, "--finding-class", "security", result="findings")
        self.mark_legacy()

    def reject_alias(self):
        before = self.ledger.read_bytes()
        out = self.record("a%3Ab", self.head, rc=1)
        self.assertIn("dispatch a fresh reviewer turn", out)
        self.assertEqual(self.ledger.read_bytes(), before)

    def test_same_head_alias_cannot_hide_finding(self):
        self.legacy_finding()
        self.reject_alias()
        self.assertIn("action: hold landing", self.land(rc=3))
        self.record("other", self.head)
        self.assertIn("action: hold landing", self.land(rc=3))

    def test_equivalent_ref_alias_cannot_hide_finding(self):
        self.ref = "PR-7"
        self.legacy_finding()
        self.ref = "example#7"
        self.reject_alias()

    def test_alias_cannot_free_a_round_before_the_cap(self):
        self.legacy_finding()
        self.record("middle", self.advance("middle"), "--finding-class", "security", result="findings")
        self.advance("third")
        self.reject_alias()
        self.assertIn("3/3", self.record("third", self.head))
        self.assertIn("review-round --cap", self.record("fourth", self.advance("fourth"), rc=1))
        self.assertIn("action: hold landing", self.land(rc=3))

    def test_legacy_alias_replays_only_unchanged_evidence(self):
        self.legacy_finding()
        before = self.ledger.read_bytes()
        for finding in ("data-loss", "follow-up"):
            out = self.record("a%3Ab", self.head, "--finding-class", finding, result="findings", rc=1)
            self.assertIn("dispatch a fresh reviewer turn", out)
        self.assertEqual(self.ledger.read_bytes(), before)
        self.record("a%3Ab", self.head, "--finding-class", "security", result="findings")
        self.assertEqual(len(orch._review_rows(str(self.ledger), "example", self.ref)), 1)
        self.assertIn("action: hold landing", self.land(rc=3))

    def test_ambiguous_candidate_does_not_replace_a_legacy_round(self):
        self.scope()
        self.record("a:b", self.head, "--finding-class", "security", result="findings")
        self.record("a%3Ab", self.head)
        self.mark_legacy()
        self.record("a%253Ab", self.head)
        self.assertEqual(len(orch._review_rows(str(self.ledger), "example", self.ref)), 3)
        self.assertIn("action: hold landing", self.land(rc=3))

    def test_classify_after_equivalent_ref_replay(self):
        for ref in ("PR-7", "example#7"):
            self.ref = ref
            self.scope()
            self.record("rev", self.head, result="findings")
        for ref in ("PR-7", "example#7"):
            self.ref = ref
            self.record("rev", self.head, "--finding-class", "security", result="findings")
            rows = orch._review_rows(str(self.ledger), "example", ref)
            self.assertEqual([row["finding_classes"] for row in rows], [{"security": 1}])
        self.ref = "team-example#7"
        before = self.ledger.read_bytes()
        self.record("rev", self.head, "--finding-class", "follow-up", result="findings", rc=1)
        self.assertEqual(self.ledger.read_bytes(), before)

    def test_classify_without_equivalent_ref_replay(self):
        self.ref = "PR-7"
        self.scope()
        self.record("rev", self.head, result="findings")
        self.record("rev", self.head, "--finding-class", "security", result="findings")
        self.assertEqual(orch._review_rows(str(self.ledger), "example", self.ref)[0]["finding_classes"], {"security": 1})

    def test_unclassified_alias_points_to_stored_spelling(self):
        self.scope()
        self.record("a:b", self.head, result="findings")
        self.mark_legacy()
        before = self.ledger.read_bytes()
        out = self.record("a%3Ab", self.head, "--finding-class", "follow-up", result="findings", rc=1)
        self.assertIn(f"already recorded as a:b for example EX-7 at head {self.head}", out)
        self.assertIn("classify it with --run-id a:b", out)
        self.assertEqual(self.ledger.read_bytes(), before)
        self.record("a:b", self.head, "--finding-class", "follow-up", result="findings")

    def test_older_install_cannot_free_an_encoded_round(self):
        self.scope()
        self.record("a%3Ab", self.head, "--finding-class", "security", result="findings")
        self.record("middle", self.advance("middle"), "--finding-class", "security", result="findings")
        self.record("a:b", self.advance("third"))
        rows = [json.loads(line) for line in self.ledger.read_text().splitlines()]
        third = [row for row in rows if row["event"] == "review-round"][-1]
        third.pop("exact_run")
        self.ledger.write_text("".join(json.dumps(row) + "\n" for row in rows))
        self.assertIn("review-round --cap", self.record("fourth", self.advance("fourth"), rc=1))
        self.assertIn("review-round --cap", self.land(rc=3))
