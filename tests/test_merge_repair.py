"""A merge-only repair consumes one immutable attempt after the cap."""

from concurrent.futures import ThreadPoolExecutor
from itertools import product
import json
from pathlib import Path
import shlex
import subprocess
import unittest

from tests._isolation import isolate_module
from tests import test_cap_update
from tests.test_land_receipts import ReceiptFixture

setUpModule = isolate_module


class MergeRepair(ReceiptFixture, unittest.TestCase):
    merge_update = test_cap_update.CapUpdate.merge_update
    pin_review = test_cap_update.CapUpdate.pin_review
    prepare_update = test_cap_update.CapUpdate.prepare_update
    bind_update = test_cap_update.CapUpdate.bind_update

    def track_policy(self, target="", feature="", *, replace=None):
        self.git("checkout", "--detach", self.base)
        self.policy.write_text(self.policy.read_text() + target)
        self.git("add", ".agents/orchestration.md")
        self.git("commit", "-qm", "target policy")
        self.base = self.git("rev-parse", "HEAD")
        self.git("update-ref", "refs/remotes/origin/main", self.base)
        self.git("checkout", self.head, "--", "index.txt")
        policy = self.policy.read_text() + feature
        self.policy.write_text(policy.replace(*replace) if replace else policy)
        self.git("commit", "-qam", "feature")
        self.head = self.git("rev-parse", "HEAD")
        self.range = ["--base", self.base, "--head", self.head]

    def moved_tip(self):
        head = self.git("rev-parse", "HEAD")
        self.git("checkout", "--detach", "refs/remotes/origin/main")
        (self.checkout / "later.txt").write_text("unrelated\n")
        self.git("add", "later.txt")
        self.git("commit", "-qm", "advance target")
        self.git("update-ref", "refs/remotes/origin/main", self.git("rev-parse", "HEAD"))
        self.git("checkout", "--detach", head)

    def appended(self, before):
        return [{k: v for k, v in json.loads(line).items() if k not in ("ts", "cycle", "idempotency_key")}
                for line in self.ledger.read_text()[len(before):].splitlines()]

    def recover_update(self, check=False, queue=False):
        before = self.ledger.read_text()
        self.moved_tip()
        out = self.land(rc=3)
        if check:
            self.assertIn("merged-result: exit 1", out)
        self.assertIn("target moved", out)
        self.assertNotIn("--close-and-redesign", out)
        self.git("merge", "-q", "--no-ff", "-m", "update", "refs/remotes/origin/main")
        self.range = ["--base", self.git("rev-parse", "refs/remotes/origin/main"), "--head", self.git("rev-parse", "HEAD")]
        action = self.land(rc=3).splitlines()[-1]
        self.assertIn("(full)", action)
        review, land = self.bind_update(run="update-review")
        self.cli(*review)
        result = self.cli(*land).splitlines()[-1]
        self.assertIn("use the queue commands above" if queue else "land now", result)
        return action, result, self.appended(before)

    def full_verdict(self):
        self.cli("dispatch-check", "--final-review", "--repo-dir", str(self.checkout), "--ref", self.ref,
                 "--role", "reviewer", "--expected", "pool-b:engine-b@high", "--worker-run", "full")
        self.record("full", self.range[3], base=self.range[1])

    def test_feature_only_queue(self):
        self.track_policy(feature="- Merge-queue: on\n")
        self.last_round_source()
        self.merge_update(True)
        self.assertIn("select --final-review", self.regular_route(0, trigger="conflict:1"))
        self.full_verdict()
        self.recover_update()

    def paired_failure(self, queue):
        self.track_policy(("- Merge-queue: on\n" if queue else "") +
                          '- Merged-result check: ["python3", "-c", "from pathlib import Path; '
                          "raise SystemExit(int(Path('later.txt').exists()))\"]\n")
        self.last_round_source()
        _, tip, head = self.merge_update(True)
        before = self.ledger.read_text()
        self.cli("review-round", "--cap", "--repo-dir", str(self.checkout), "--ref", self.ref, *self.range)
        self.full_verdict()
        control = self.recover_update(check=True, queue=queue)
        self.git("checkout", "--detach", head)
        self.git("update-ref", "refs/remotes/origin/main", tip)
        self.range = ["--base", tip, "--head", head]
        self.ledger.write_text(before)
        self.assertIn("repair files", self.reserve(trigger="conflict:1"))
        review, _ = self.bind_update()
        self.cli(*review)
        self.assertEqual(control, self.recover_update(check=True, queue=queue))

    def test_next_tip_fails_check(self):
        self.paired_failure(False)

    def test_next_tip_fails_check_with_queue(self):
        self.paired_failure(True)

    def same_family_landing(self, repair, offers):
        """Review with only the author's family offered, then land with the given offers."""
        same = "pool-c:engine-z"
        if repair:
            self.assertIn("repair files", self.reserve(trigger="conflict:1"))
            action = self.land("--available", same, rc=3).splitlines()[-1]
            select, dispatch, review, _ = [shlex.split(part.removeprefix("run orch.py ")) for part in action.split("; ")
                                           if part.startswith("run orch.py ")]
            self.assertIn("dispatch reviewer pool-c", self.cli(*select))
            observation = dict(run="repair", provider="pool-c", model="engine-z", effort="high", service_tier="default")
            (self.root / dispatch[dispatch.index("--observed") + 1]).write_text(json.dumps(observation))
            self.cli(*dispatch)
            (self.root / review[review.index("--from-report") + 1]).write_text("VERDICT: clean\n")
            self.cli(*review)
        else:
            self.cli("review-round", "--cap", "--repo-dir", str(self.checkout), "--ref", self.ref, *self.range)
            self.cli("dispatch-check", "--final-review", "--repo-dir", str(self.checkout), "--ref", self.ref,
                     "--role", "reviewer", "--expected", same + "@high", "--worker-run", "full")
            self.record("full", self.range[3], base=self.range[1], reviewer=same + "@high")
        return [self.land("--available", available, rc=rc).splitlines()[-1] for available, rc in offers]

    def eligibility_change(self, target, feature):
        """A reviewer eligible at selection stays open at landing when the offers or checkout policy change."""
        self.policy.write_text(self.policy.read_text().replace("- High risk: index.txt\n", ""))
        self.track_policy(target, feature)
        self.last_round_source()
        _, tip, head = self.merge_update(True)
        before = self.ledger.read_text()
        offers = (("pool-c:engine-z", 0), ("pool-a:engine-a,pool-b:engine-b,pool-c:engine-z", 3))
        plain = self.same_family_landing(False, offers)
        self.assertIn("cross-family review at " + head, plain[1])
        self.ledger.write_text(before)
        self.git("update-ref", "refs/remotes/origin/main", tip)
        self.assertEqual(self.same_family_landing(True, offers), plain)

    def test_offer_change_keeps_repair_open(self):
        self.eligibility_change("- High risk: index.txt\n- Merge-queue: on\n", "")

    def test_checkout_high_risk_keeps_repair_open(self):
        self.eligibility_change("- Merge-queue: on\n", "- High risk: index.txt\n")

    def test_pending_repair_ignores_partial_range(self):
        """Like a pending final review, a pending repair prints its pinned review for any supplied range."""
        self.track_policy("- Merge-queue: on\n")
        self.last_round_source()
        _, tip, head = self.merge_update(True)
        self.assertIn("repair files", self.reserve(trigger="conflict:1"))
        pending = self.cli("review-round", "--cap", "--repo-dir", str(self.checkout), "--ref", self.ref)
        self.moved_tip()
        self.git("merge", "-q", "--no-ff", "-m", "update", "refs/remotes/origin/main")
        updated = self.git("rev-parse", "HEAD")
        for span in (["--head", updated], ["--base", tip, "--head", updated]):
            with self.subTest(span=span):
                out = self.cli("review-round", "--cap", "--repo-dir", str(self.checkout), "--ref", self.ref, *span)
                self.assertEqual(out, pending)
        self.range = ["--base", self.git("rev-parse", "refs/remotes/origin/main"), "--head", updated]
        self.assertEqual(self.land(rc=3).splitlines()[-1], "action: hold landing; " + pending.splitlines()[-1][8:])

    def reserve(self, rc=0, trigger="queue:123"):
        return self.cli("review-round", "--cap", "--merge-repair", "--repo-dir", str(self.checkout),
                        "--ref", self.ref, *self.range, "--evidence", trigger, "--evidence", "adapt test", rc=rc)

    def last_round_source(self):
        self.scope()
        self.review_limit(1)
        self.record("initial", self.head, "--finding-class", "follow-up", result="findings")

    def regular_route(self, rc, trigger="queue:123"):
        """An unavailable repair prints its reason, writes nothing and ends like plain --cap."""
        before = self.ledger.read_text()
        plain = self.cli("review-round", "--cap", "--repo-dir", str(self.checkout), "--ref", self.ref, *self.range, rc=rc)

        expected = self.appended(before)
        self.ledger.write_text(before)
        out = self.reserve(rc=rc, trigger=trigger)
        self.assertEqual(self.appended(before), expected)
        self.assertIn("merge-repair unavailable", out)
        self.assertEqual(out.splitlines()[-1], plain.splitlines()[-1])
        self.assertNotIn('"merge-repair"', self.ledger.read_text())
        return out

    def test_binding_survives_checkout_and_return(self):
        self.pin_review()
        _, base, head = self.merge_update(False, evil=True)
        out = self.reserve()
        self.assertIn("review-check.txt", out)
        self.assertNotIn("upstream-", out)
        first, review, land = self.prepare_update("first")
        second, _, _ = self.prepare_update("second")
        self.cli(*first)
        self.git("checkout", "--detach", base)
        waiting = self.cli("land-check", "--repo", str(self.checkout), "--ref", self.ref, "--risk", "low", rc=3)
        self.assertIn("--head " + head, waiting)
        self.assertNotIn("--close-and-redesign", waiting)
        self.git("checkout", "--detach", self.head)
        self.assertIn("--selection", self.cli("review-round", "--cap", "--repo-dir", str(self.checkout),
                                               "--ref", self.ref))
        self.git("checkout", "--detach", head)
        self.assertIn(first[first.index("--selection") + 1], self.cli(*second, rc=3))
        self.assertIn("review-check.txt", self.land(rc=3))
        self.assertIn("--cap", self.record("second", head, base=base, rc=1))
        observation = self.root / first[first.index("--observed") + 1]
        observation.write_text(json.dumps(dict(json.loads(observation.read_text()), run="replacement")))
        self.assertNotIn("dispatch verified", self.cli(*first, rc=1))
        (self.root / review[review.index("--from-report") + 1]).write_text("VERDICT: clean\n")
        self.cli(*review)
        self.assertIn("land now", self.cli(*land))
        self.merge_update(True, old_head=head, old_base=base)
        self.assertIn("--close-and-redesign", self.reserve(rc=3))

    def test_nonblocking_last_round_and_policy(self):
        self.policy.write_text('- Repo-name: example\n- Review-options: {"merge_repair": "once"}\n')
        self.track_policy("- Merge-queue: on\n", replace=("once", "never"))
        self.last_round_source()
        self.merge_update(True)
        assets = Path(self.env["AGENT_ORCHESTRATION_ASSETS"])
        assets.write_text("preferences: {review: {max_rounds: 1, merge_repair: never}}\n")
        self.reserve()
        review, land = self.bind_update()
        self.cli(*review)
        self.assertIn("use the queue commands above", self.cli(*land))

    def test_reject_unmerged_or_wrong_base_and_red_source(self):
        self.pin_review()
        self.assertIn("land-check", self.reserve())
        self.merge_update(True)
        self.git("update-ref", "refs/remotes/origin/main", self.base)
        plain = self.cli("review-round", "--cap", "--repo-dir", str(self.checkout), "--ref", self.ref, *self.range, rc=3)
        self.assertEqual(self.reserve(rc=3).splitlines()[-1], plain.splitlines()[-1])
        self.git("update-ref", "refs/remotes/origin/main", self.range[1])
        rows = [json.loads(line) for line in self.ledger.read_text().splitlines()]
        source = next(row for row in rows if row.get("cap_decision"))
        for field, value in (("red_ci", True), ("patch_id", "stale"), ("cap_decision", "close-and-redesign")):
            with self.subTest(field=field):
                self.ledger.write_text("".join(json.dumps({**row, field: value} if row is source else row) + "\n"
                                               for row in rows))
                if field == "cap_decision":
                    self.assertIn("close or park", self.reserve())
                else:
                    self.assertIn("--close-and-redesign", self.reserve(rc=3))

    def advance_main(self, queue=True):
        policy = self.policy.read_text() + ("- Merge-queue: on\n" if queue else "")
        head = self.git("rev-parse", "HEAD")
        self.policy.unlink()
        self.git("checkout", "-q", "--detach", "refs/remotes/origin/main")
        (self.checkout / "later.txt").write_text("unrelated\n")
        self.policy.parent.mkdir(exist_ok=True)
        self.policy.write_text(policy)
        self.git("add", "later.txt", ".agents/orchestration.md")
        self.git("commit", "-qm", "unrelated main commit")
        self.git("update-ref", "refs/remotes/origin/main", self.git("rev-parse", "HEAD"))
        self.git("checkout", "-q", "--detach", head)
        self.policy.parent.mkdir(exist_ok=True)
        self.policy.write_text(policy)

    def reviewed_repair(self):
        self.merge_update(True)
        self.reserve(trigger="conflict:1")
        review, land = self.bind_update()
        self.cli(*review)
        return land

    def test_clean_repair_survives_moved_main(self):
        self.pin_review()
        land = self.reviewed_repair()
        self.advance_main()
        self.assertIn("use the queue commands above", self.cli(*land))

    def test_last_round_repair_survives_moved_main(self):
        self.track_policy("- Merge-queue: on\n")
        self.last_round_source()
        land = self.reviewed_repair()
        self.moved_tip()
        self.assertIn("use the queue commands above", self.cli(*land))

    def strict_last_round_lands(self, policy):
        """Without a queue, a non-blocking last round keeps the full review that survives a moved target."""
        self.policy.write_text(policy)
        self.track_policy()
        self.last_round_source()
        self.merge_update(True)
        out = self.regular_route(0, trigger="conflict:1")
        self.assertIn("select --final-review", out)
        self.full_verdict()
        self.recover_update()
        return out

    def test_strict_last_round_keeps_base_route(self):
        out = self.strict_last_round_lands(self.policy.read_text())
        self.assertIn("Merge-queue: on or a Merged-result check", out)

    def test_strict_last_round_never_keeps_base_route(self):
        self.strict_last_round_lands(self.policy.read_text().replace('true}', 'true, "merge_repair": "never"}', 1))

    def test_unavailable_repair_names_the_correction(self):
        self.pin_review()
        self.git("checkout", "-q", "--detach", self.head)
        (self.checkout / "fix.txt").write_text("fixed before the merge\n")
        self.git("add", "fix.txt")
        self.git("commit", "-qm", "fix before the merge")
        _, tip, head = self.merge_update(False, old_head=self.git("rev-parse", "HEAD"))
        redo = f"To repair, merge {tip} directly into {self.head}"
        self.assertIn("not one merge of the fetched tip followed by fixes. " + redo, self.regular_route(3))
        self.range = ["--base", self.base, "--head", head]
        self.assertIn("--base is not the fetched default tip. " + redo, self.regular_route(3))
        Path(self.env["AGENT_ORCHESTRATION_ASSETS"]).write_text("preferences: {review: {merge_repair: never}}\n")
        self.assertIn("merge-repair unavailable: merge_repair is never.", self.regular_route(3))

    def test_strict_target_does_not_rebase_repair(self):
        self.pin_review()
        land = self.reviewed_repair()
        self.advance_main(queue=False)
        out = self.cli(*land, rc=3)
        self.assertIn("merge --no-ff --no-edit", out)
        self.assertNotIn("--close-and-redesign", out)
        self.assertNotIn("rebase --onto", out)

    def test_conflict_trigger_requires_a_conflict(self):
        self.pin_review()
        self.merge_update(False, evil=True)
        before = self.ledger.read_bytes()
        self.assertIn("no conflict", self.reserve(rc=3, trigger="conflict:1"))
        self.assertEqual(before, self.ledger.read_bytes())
        self.assertIn("repair files", self.reserve(trigger="merge-group:1"))

    def test_empty_delta_keeps_updated_range_review(self):
        self.pin_review()
        self.merge_update(False)
        self.assertIn("select --role reviewer --final-review", self.reserve(rc=3))

    def test_never_keeps_last_round_route(self):
        self.last_round_source()
        self.merge_update(True)
        self.policy.write_text('- Repo-name: example\n- Review-options: {"merge_repair": "never"}\n')
        self.assertIn("select --final-review", self.reserve())
        self.assertNotIn('"merge-repair"', self.ledger.read_text())

    def test_followup_only_repair_verdict(self):
        self.pin_review()
        self.merge_update(True)
        self.reserve()
        review, land = self.bind_update()
        (self.root / review[review.index("--from-report") + 1]).write_text("VERDICT: findings\nFINDINGS: follow-up=1\n")
        self.assertIn("land-check", self.cli(*review))
        self.assertIn("land now", self.cli(*land))

    def test_remote_reviewer_recreates_merge_tree(self):
        self.pin_review()
        self.merge_update(True, evil=True)
        (self.checkout / "fix.txt").write_text("later fix\n")
        self.git("add", "fix.txt")
        self.git("commit", "-qm", "linear fix")
        self.range[-1] = self.git("rev-parse", "HEAD")
        out = self.reserve()
        clone = self.root / "reviewer"
        self.git("clone", "--no-local", "--quiet", str(self.checkout), str(clone))
        command = out.partition("Review only the mechanical repair with ")[2].partition(". Block")[0]
        self.assertNotIn(str(self.checkout), command)
        result = subprocess.run(["sh", "-ec", command], cwd=clone, env=self.env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("index.txt", result.stdout)
        self.assertIn("fix.txt", result.stdout)
        self.assertIn("checked during merge", result.stdout)

    def policy_matrix(self, queue, check):
        target = f"- Merge-queue: {queue}\n" if queue else ""
        if check:
            target += '- Merged-result check: ["python3", "-c", "raise SystemExit(1)"]\n'
        feature = "" if queue else "- Merge-queue: on\n"
        self.track_policy(target, feature)
        self.last_round_source()
        self.merge_update(True)
        before = self.ledger.read_text()
        for preference, mode in product(("auto", "off", "required"), ("once", "never")):
            with self.subTest(preference=preference, mode=mode):
                self.ledger.write_text(before)
                Path(self.env["AGENT_ORCHESTRATION_ASSETS"]).write_text(
                    f"preferences: {{review: {{max_rounds: 1, merge_repair: {mode}}}, landing: {{merge_queue: {preference}}}}}\n")
                if mode == "once" and (check or queue == "on" or not queue and preference == "required"):
                    self.assertIn("repair files", self.reserve())
                else:
                    self.regular_route(0)

    def test_queue_matrix(self):
        self.policy_matrix("on", False)

    def test_queue_check_matrix(self):
        self.policy_matrix("on", True)

    def test_off_matrix(self):
        self.policy_matrix("off", False)

    def test_off_check_matrix(self):
        self.policy_matrix("off", True)

    def test_undeclared_matrix(self):
        self.policy_matrix(None, False)

    def test_undeclared_check_matrix(self):
        self.policy_matrix(None, True)

    def test_concurrent_reservations(self):
        self.pin_review()
        self.merge_update(True)
        with ThreadPoolExecutor(8) as pool:
            list(pool.map(lambda _: self.reserve(), range(8)))
        rows = map(json.loads, self.ledger.read_text().splitlines())
        self.assertEqual(sum(row.get("decision") == "merge-repair" for row in rows), 1)

    def test_target_disables_checkout_repair(self):
        self.policy.write_text('- Repo-name: example\n- Review-options: {"merge_repair": "never"}\n')
        self.track_policy("- Merge-queue: on\n", replace=("never", "once"))
        self.last_round_source()
        self.merge_update(True)
        self.assertIn("merge_repair is never", self.regular_route(0))

    def test_second_merge_refused(self):
        self.pin_review()
        _, tip, head = self.merge_update(True)
        self.merge_update(False, old_head=head, old_base=tip, evil=True)
        self.regular_route(3)

    def test_stale_tip_refused(self):
        self.pin_review()
        self.merge_update(True)
        self.moved_tip()
        self.regular_route(3)

    def test_reversed_parents_and_rebase_refused(self):
        self.pin_review()
        _, tip, _ = self.merge_update(False)
        for reverse in (True, False):
            with self.subTest(reverse=reverse):
                self.git("checkout", "--detach", tip if reverse else self.head)
                if reverse:
                    self.git("merge", "--no-ff", "-m", "reverse", self.head)
                else:
                    self.git("rebase", "--onto", tip, self.base)
                (self.checkout / "fix.txt").write_text("fix\n")
                self.git("add", "fix.txt")
                self.git("commit", "-qm", "fix")
                self.range[-1] = self.git("rev-parse", "HEAD")
                self.regular_route(3)

    def test_rewind_and_extra_commit_do_not_land(self):
        self.pin_review()
        self.reviewed_repair()
        self.git("update-ref", "refs/remotes/origin/main", self.base)
        self.assertNotIn("land now", self.land(rc=3))
        self.git("update-ref", "refs/remotes/origin/main", self.range[1])
        (self.checkout / "index.txt").write_text("unreviewed\n")
        self.git("commit", "-qam", "extra change")
        self.range[-1] = self.git("rev-parse", "HEAD")
        self.assertIn("--close-and-redesign", self.land(rc=3))

    def test_blocking_repair_verdicts(self):
        self.pin_review()
        self.merge_update(True)
        self.reserve()
        review, land = self.bind_update()
        before = self.ledger.read_text()
        for verdict in ("design-gap\nFINDINGS: follow-up=1", "findings\nFINDINGS: false-pass=1"):
            with self.subTest(verdict=verdict):
                self.ledger.write_text(before)
                (self.root / review[review.index("--from-report") + 1]).write_text(f"VERDICT: {verdict}\n")
                self.assertIn("close or park", self.cli(*review))
                self.assertIn("--close-and-redesign", self.cli(*land, rc=3))
