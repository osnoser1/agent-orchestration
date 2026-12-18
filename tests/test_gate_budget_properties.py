"""Finite identity oracle. Keep the first reduced CLI counterexamples in gate-budget/stories.json."""
from argparse import Namespace
import itertools
import os
from pathlib import Path
import random
import sys
import unittest
from unittest.mock import Mock, patch

from tests._orch_test_support import orch

with patch.object(sys, "path", [str(Path(__file__).resolve().parents[1] / "skills/agent-orchestration/scripts"), *sys.path]):
    import orch_gate_contract as c
    import orch_gate_identity_scope as scope

SEED = 91008
LAYOUTS = ("P", "M", "Fk", "D", "Pp", "Dp", "Mp")


AXES = (("checkout", "other", "wt-abc"), ("none", "verified", "unrelated"),
        ("rebased", "both", "base", "unrelated", "unavailable"), LAYOUTS,
        ("raw", "clean", "typed", "short", "host", "path", "unqualified"), ("checkout", "wt-abc"))
REPO = "forge.example/test/checkout"


def mutations():
    """Equivalent spellings of REPO that #908 cannot qualify, or qualifies under another authority.

    One mutation per component: separators, case, Unicode confusables, port and suffixes.
    """
    host, path = REPO.split("/", 1)
    hosts = (host.upper(), host + ".", host + ":443", "\uff46\uff4f\uff52\uff47\uff45.example",
             host.replace("a", "\u0430"), host.replace("e", "\u0131", 1))
    paths = (path + "/", path.replace("/", "//"), "./" + path, path + ".git/", path.upper(),
             path.replace("c", "\u0441", 1), path.replace("k", "\u212a"), path.replace("t", "\u00df", 1),
             path.upper().replace("T", "\u1e9e", 1))
    return (*(f"{h}/{path}" for h in hosts), *(f"{host}/{p}" for p in paths),
            f"git@{host}:{path}", path, f"https://{host}./{path}/pull/41", f"https://{host}:8443/{path}/pull/41")


def samples():
    if os.getenv("AO_CONCURRENCY_TIER", "pr") in ("nightly", "weekly"):
        yield from itertools.product(*AXES)
        return
    rng = random.Random(SEED)
    for _ in range(32):
        yield tuple(rng.choice(axis) for axis in AXES)
    for layout, spelling in (("P", "clean"), ("Pp", "raw"), ("D", "short"), ("Dp", "host"),
                             ("D", "path"), ("M", "typed"), ("Fk", "raw"), ("D", "unqualified"),
                             ("Fk", "unqualified"), ("M", "unqualified"), ("Dp", "unqualified")):
        for label, alias in (("other", "none"), ("wt-abc", "unrelated"), ("other", "verified")):
            yield label, alias, "rebased", layout, spelling, "wt-abc" if layout.endswith("p") else "checkout"


def shrink(values, fails):
    """Reduce to a fixed point, keeping only deviations needed to reproduce the failure."""
    while True:
        for i, axis in enumerate(AXES):
            simpler = (*values[:i], axis[0], *values[i+1:])
            if simpler != values and fails(simpler):
                values = simpler
                break
        else:
            return values


def classify(values):
    label, alias, lineage, layout, spelling, directory = values
    local = layout.startswith("P")
    mapping = {"checkout": label} if alias == "verified" and label != "checkout" else (
        {"zzz": label} if alias == "unrelated" else {})
    aliases = orch._repo_aliases({"preferences": {"ledger": {"repo_aliases": mapping}}})
    remotes = {"M": {REPO}, "Fk": {"forge.example/fork/checkout"}}.get(layout.rstrip("p"), set())
    different = label != "checkout" and alias != "verified"
    a, b, tip = ("a"*40, "b"*40, "c"*40)

    def request(raw):
        change = orch._refs.Change(orch, Namespace(cmd="select", repo_dir=directory, repo=label, ref=raw))
        change.remotes, change.corrections = remotes, {}
        return scope.Scope(change, label, aliases)

    def commit(root, ref):
        return None if lineage == "unavailable" else tip if ref == "HEAD" else ref

    def git(root, *args):
        return (0 if lineage == "both" or (lineage == "base" and args[-1] == b) else 1), ""

    with patch.object(orch, "_project_options", lambda root: {}), patch.object(orch, "_review_commit", commit), patch.object(orch, "_git", git):
        row = dict(event="review-round", ref="EX-7", repo="checkout", base=a, head=b)
        if local:
            current = request("./EX-7" if spelling == "clean" else "EX-7")
            for ns, item in itertools.product(("checkout", "separate"), ("EX-7", "EX-8")):
                fact = orch._refs.resolve_ref(orch, item, ns, ())
                expected = ("distinct" if item != "EX-7" else "conflict" if different else
                            "same" if ns == "checkout" else "distinct")
                yield current, dict(row, ref=item, ref_identity=fact), expected
            return
        if spelling == "unqualified":
            yield from unqualified(request, row, different, layout.startswith("M"), remotes)
            return
        current = request({"clean": orch._clean_ref(REPO+"#41"), "typed": f"https://{REPO}/pull/41",
                           "short": "#41", "host": "Forge.Example/test/checkout#41",
                           "path": "forge.example/test/Checkout#41"}.get(spelling, REPO+"#41"))
        proven = layout.startswith("M") and spelling in ("raw", "host", "typed")
        for host, path, proof, fact in claims():
            name = host + "/" + path if path else host
            equal = name == REPO and spelling in ("raw", "host", "typed")
            short_pair = spelling == "short" and not name
            if different and (equal or lineage == "both" or not (short_pair or proven and proof)):
                expected = "conflict"
            elif different or (proven and proof and not equal):
                expected = "distinct"
            elif proof and spelling == "typed" and proven:
                expected = "same"
            else:
                expected = "unresolved"
            yield current, dict(row, ref=orch._clean_ref(name+"#41"), ref_identity=fact), expected


def claims():
    for host, path, proof in itertools.product(("forge.example", "else.org", ""),
                                               ("test/checkout", "fork/repo", ""), (False, True)):
        proof = proof and bool(host and path)
        name = host + "/" + path if path else host
        yield host, path, proof, (orch._refs.resolve_ref(orch, f"https://{name}/pull/41", "checkout", {name}) if proof else
                                  dict(version=1, kind="unverified", claim=name, item_id="41"))


def unqualified(request, row, different, fetched, remotes):
    """Only verified paths can distinguish two repositories sharing the item key."""
    def allowed(verified):
        return {"conflict" if different else "unresolved", *(("distinct",) if verified else ())}

    canonical = request(REPO + "#41")
    for spelt in mutations():
        raw = spelt if "://" in spelt else spelt + "#41"
        current = request(raw)
        for host, path, proof, fact in claims():
            name = host + "/" + path if path else host
            verified_difference = fetched and spelt in ("FORGE.EXAMPLE/test/checkout", "test/checkout") and proof and name != REPO
            yield current, dict(row, ref=orch._clean_ref(name+"#41"), ref_identity=fact), allowed(verified_difference)
        recorded = dict(row, ref=orch._clean_ref(raw))
        yield canonical, dict(recorded, ref_identity=orch._refs.resolve_ref(orch, raw, "checkout", remotes)), allowed(False)
        if "://" not in spelt:
            # A cleaned URL keeps no item key, so only other spellings are candidates without a fact.
            yield canonical, recorded, allowed(False)
            yield canonical, dict(recorded, ref_identity=dict(version=1, kind="unverified", claim=spelt, item_id="41")), allowed(False)


def item_mutations():
    for part in ("./checkout", "/checkout", "%63heckout"):
        yield f"https://forge.example/test/{part}/pull/41"
        yield f"forge.example/test/{part}#41"
    for host in ("forge.ex\u0430mple", "forge.example:99999", "git@forge.example:test"):
        yield f"{host}/test/checkout#41"
    for value in ("041", "41".zfill(32), "41".zfill(36), "9"*80, "EX-7", "%34%31", "./41", "/41", ""):
        yield f"{REPO}#{value}"
        yield f"https://{REPO}/pull/{value}"


def project(raw, label, stored, verified):
    change = orch._refs.Change(orch, Namespace(cmd="select", repo=label, ref=raw))
    change.remotes = {REPO, "else.org/fork/repo"} if verified else set()
    fact = change.identity(label)
    return scope._row(change, orch._clean_ref(raw) if stored else raw, label, fact, change.target(label)[0])


class DerivationTests(unittest.TestCase):
    def test_partial_keys_never_distinguish_items(self):
        controls = (REPO+"#41", REPO+"#42", "https://else.org/fork/repo/pull/41")
        variants = tuple(item_mutations())
        for label, fetched, proven in itertools.product(("checkout", "other"), (False, True), (False, True)):
            requests = [project(raw, label, False, fetched) for raw in variants + controls]
            history = [project(raw, "checkout", True, proven) for raw in variants + controls]
            for i, left in enumerate(requests):
                for j, right in enumerate(history):
                    if min(i, j) < len(variants):
                        result = scope.same_item(c.Request(left), c.Candidate(right))
                        self.assertEqual(result.relation, c.SameItem.UNRESOLVED, (left, right))

    def test_lost_route_id_preserves_only_legacy_count(self):
        change = orch._refs.Change(orch, Namespace(cmd="select", repo="checkout", ref=REPO+"#41"))
        change.remotes, change.corrections = set(), {}
        current = scope.Scope(change, "checkout", {})
        row = dict(repo="checkout", ref="https:-forge.example-test-.-checkout-pull-41",
                   ref_identity=dict(version=1, kind="unverified", claim="", item_id="", item_kind="unknown"))
        identity = current.compare(row)
        self.assertEqual(identity, scope.UNKNOWN)
        for legacy in (False, True):
            self.assertEqual(scope.counts(identity, legacy), legacy)
            self.assertFalse(scope.authorizes(identity))
            entry = dict(row, event="review-round", run_id="old", result="clean")
            current = scope.Scope(change, "checkout", {})
            with patch.object(orch._refs, "_observe"):
                rounds = list(current.collect([(0, entry)], lambda _, legacy=legacy: legacy))
            self.assertEqual(rounds, [(0, entry)] if legacy else [])
            current.evaluate([r for _, r in rounds], None, {"max_rounds": 1}, orch._sibling_module("orch_review_cap"))
            self.assertTrue(current.restricted)
            self.assertEqual(current.uncertain, [scope.UNKNOWN])
            self.assertFalse(current.match(entry, legacy, "selected-review"))


class IdentityProperties(unittest.TestCase):
    def test_cross_product(self):
        cells = set()

        def failure(values):
            for current, row, expected in classify(values):
                identity = current.compare(row)
                actual = "conflict" if isinstance(identity.reason, c.LabelConflict) else identity.relation.value
                if actual not in ({expected} if isinstance(expected, str) else expected):
                    return current.change.raw, row, expected, actual
                expected = actual
                for legacy in (False, True):
                    count = expected == "same" or (expected in ("conflict", "unresolved") and legacy)
                    for axis, want, got in (("count", count, scope.counts(identity, legacy)),
                                            ("authorize", expected == "same", scope.authorizes(identity)),
                                            ("reader", count and expected != "conflict", current.match(row, legacy, "author"))):
                        if want != got:
                            return row, axis, want, got
                        cells.add((identity.relation, axis))

        for values in samples():
            if failure(values):
                minimal = shrink(values, failure)
                self.fail((SEED, minimal, failure(minimal)))
        self.assertEqual(cells, set(itertools.product(c.SameItem, ("count", "authorize", "reader"))))

    def test_shrink_preserves_minimal_trigger(self):
        values = ("other", "unrelated", "base", "Dp", "short", "wt-abc")
        self.assertEqual(shrink(values, lambda v: v[0] == "other" and v[4] == "short"),
                         ("other", "none", "rebased", "P", "short", "checkout"))

    def test_verified_path_case_depends_on_forge(self):
        for host, expected in (("github.com", scope.SAME), ("forge.example", scope.DISTINCT)):
            repo = host + "/test/checkout"
            raw = f"https://{repo}/pull/41"
            change = orch._refs.Change(orch, Namespace(cmd="select", repo="checkout", ref=raw))
            change.remotes, change.corrections = {repo}, {}
            current = scope.Scope(change, "checkout", {})
            prior = repo.replace("checkout", "Checkout")
            label = f"https://{prior}/pull/41"
            fact = orch._refs.resolve_ref(orch, label, "checkout", {prior})
            self.assertEqual(current.compare(dict(repo="checkout", ref=label, ref_identity=fact)), expected)

    def test_linked_issue_reader_counts_only_this_project(self):
        change = orch._refs.Change(orch, Namespace(cmd="land-check", repo="checkout", ref=REPO+"#41"))
        change.remotes, change.corrections = set(), {}
        linked = scope.Scope(change, "checkout", {}, REPO+"#7")
        row = dict(event="implementation", ref=orch._clean_ref(REPO+"#7"),
                   ref_identity=dict(version=1, kind="unverified", claim=REPO, item_id="7"))
        self.assertEqual(linked.compare(row).reason, c.Reason.MISSING_PROJECT)
        self.assertFalse(linked.match(row, True, "linked-issue"))
        self.assertTrue(linked.match(dict(row, repo="checkout"), True, "linked-issue"))

    def test_legacy_short_item_key(self):
        change = orch._refs.Change(orch, Namespace(cmd="select", repo="checkout", ref=REPO+"#41"))
        change.remotes, change.corrections = set(), {}
        current = scope.Scope(change, "checkout", {})
        self.assertEqual(current.compare(dict(ref="#41", repo="checkout")), scope.UNKNOWN)

    def test_scoped_reader_uses_normalized_candidate(self):
        args = Namespace(cmd="select", repo="checkout", ref="EX-7")
        row = dict(event="review-round", ref="EX-7", repo=" checkout ", run_id="first", result="clean")
        with orch._refs.change_input(orch, args), patch.object(orch._repo_identity, "matches_row", side_effect=AssertionError):
            snapshot = orch._sibling_module("orch_review_cap").history(orch, "unused", "checkout", args.ref, {}, [(0, row)])
            self.assertEqual(snapshot[0], [row])

    def recovery(self, **changes):
        cap = orch._sibling_module("orch_review_cap")
        row = dict(ref="EX-7", run_id="last", result="clean", dirty=False, base="B", head="H")
        row.update(changes)
        current = Namespace(problem=None, restricted=True, project="checkout", uncertain=[], limit_run=None)
        policy = Namespace(ledger_path="unused", repo="checkout", ref="EX-7", assets={}, options={"max_rounds": 1})
        preflight = Namespace(repo_dir=".", gate=Mock())
        with (patch.object(cap, "history", return_value=([row], {}, {})),
              patch.object(cap, "evaluate_scope", return_value=(1, current)),
              patch.object(cap, "cap_action", return_value="cap"),
              patch.object(orch, "_review_commit", lambda root, rev: rev)):
            result = cap.landing_recovery(orch, Namespace(base="B", head="H"), preflight, policy, ())
        return result[0], current

    def test_limit_requires_clean(self):
        self.assertIsNone(self.recovery()[0])
        self.assertIsNotNone(self.recovery(result="findings")[0])

    def test_limit_requires_range(self):
        self.assertIsNone(self.recovery()[0])
        self.assertIsNotNone(self.recovery(head="OLD")[0])

    def test_limit_requires_run(self):
        landing = orch._sibling_module("orch_landing_check")
        stopped, current = self.recovery()
        self.assertIsNone(stopped)
        old, last = dict(run_id="older"), dict(run_id="last")
        with (patch.object(orch._refs, "active_scope", return_value=current),
              patch.object(orch._review_ranges, "ready_reviews", lambda rows, accepted: rows)):
            with self.assertRaisesRegex(ValueError, "cap"):
                landing._budget_ready(orch, [old], (), "cap")
            self.assertEqual(landing._budget_ready(orch, [old, last], (), "cap"), [last])

    def test_lookup_mutant_and_alias_permutations(self):

        cap = orch._sibling_module("orch_review_cap")
        options = {"max_rounds": 2}
        before = dict(event="review-round", ref="EX-7", repo="checkout", run_id="first", result="findings")
        foreign = dict(before, repo="other", run_id="late", result="clean")
        renamed = dict(before, repo="wt-abc")
        bound = dict(renamed, event="select-receipt", run_id="third")

        def evaluate(cmd, directory, project, rows, aliases=None, mutant=False):
            args = Namespace(cmd=cmd, repo_dir=directory, repo=project, ref="EX-7")
            assets = {"preferences": {"ledger": {"repo_aliases": aliases or {}}}}
            entries = [(i, r) for i, r in enumerate(rows) if not mutant or r["repo"] == project]
            with orch._refs.change_input(orch, args), patch.object(orch, "_project_options", return_value={}):
                snapshot = cap.history(orch, "unused", project, args.ref, assets, entries)
                count, current = cap.evaluate_scope(orch, snapshot, options)
                return count, current.conflict(), [r["run_id"] for r in snapshot[0]]

        for case, cmd in (("rnF0", "select"), ("rnF1", "review-round"), ("rnF2", "land-check")):
            for rows in ((before,), (before, bound), (bound, before)):
                observed = evaluate(cmd, "wt-abc", "wt-abc", rows)
                self.assertIn("map wt-abc to checkout", observed[1], (SEED, case))
                self.assertIsNone(evaluate(cmd, "wt-abc", "wt-abc", rows, mutant=True)[1])
            for rows in itertools.permutations((before, renamed, foreign)):
                results = [evaluate(cmd, directory, "checkout", rows, {"wt-abc": "checkout"})
                           for directory in ("checkout", "wt-abc")]
                self.assertEqual(results[0], results[1], (SEED, case, rows))
                count, action, runs = results[0]
                self.assertEqual((count, runs), (1, ["first"]), (SEED, case, rows))
                self.assertIn("map checkout to other", action)
                without_foreign = tuple(row for row in rows if row is not foreign)
                self.assertEqual(evaluate(cmd, "wt-abc", "checkout", without_foreign, {"wt-abc": "checkout"}),
                                 (1, None, ["first"]))

    def test_quoted_verified_candidates(self):
        from contextlib import redirect_stdout
        import io

        current = object.__new__(scope.Scope)
        current.verified = {"Example Project", "O'Brien"}
        current.directory = "wt-abc"
        current.change = Namespace(raw="EX-7", core=Namespace(_refs=Namespace(strip_url_credentials=str)))
        for plan in (False, True):
            with redirect_stdout(io.StringIO()) as data:
                action = current.missing(Namespace(plan=plan, risk="low", available=None))
            self.assertEqual(data.getvalue(), """verified projects: 'Example Project', 'O'"'"'Brien'\n""")
            self.assertIn('--repo-name "$CANONICAL_PROJECT"', action)
            self.assertNotIn("Example Project", action)

    def test_registry_projection_and_roles(self):

        for label in ("unknown", " unknown ", "", None):
            self.assertIsNone(scope.project_label(orch, label))
        for label in (".", "..", "bad\tlabel", "bad\nlabel", "bad\u2028label", "bad\ud800label"):
            self.assertIsInstance(scope.project_label(orch, label), c.Problem)
        for label in (" Example Project ", "folder/Example Project", "dir\\Example Project/"):
            self.assertEqual(scope.project_label(orch, label), "Example Project")
        row = c.Row("Example Project", ("EX-7",))
        with self.assertRaises(TypeError):
            scope.same_item(c.Candidate(row), c.Request(row))

    def test_snapshot_normalizes_both_projects_and_holds_invalid_labels(self):

        args = Namespace(cmd="select", repo="checkout", ref="EX-7")
        with orch._refs.change_input(orch, args):
            current = scope.Scope(orch._refs.current_change(), "  dir/checkout  ", {})
            self.assertEqual(current.request.project, "checkout")
            for project in (" checkout ", "dir/checkout"):
                match = current.compare(dict(ref="EX-7", repo=project))
                self.assertEqual(match, scope.SAME)
            self.assertEqual(current.compare(dict(ref="EX-7", repo="unknown")).reason, c.Reason.MISSING_PROJECT)
            for label in (".", "..", "bad\tlabel"):
                bad = scope.Scope(orch._refs.current_change(), label, {})
                self.assertIsInstance(bad.problem, c.Problem)
                self.assertIsNone(bad.request.project)
                self.assertEqual(current.compare(dict(ref="EX-7", repo=label)).relation, c.SameItem.UNRESOLVED)
                self.assertIsInstance(current.problem, c.Problem)
                self.assertIn("single-line project basename", current.conflict())
