"""Seeded source and discovery oracle. The expected item comes from the fixture, never a parser."""

from argparse import Namespace
import itertools
import random
import unittest

from tests._orch_test_support import orch

c = orch._sibling_module("orch_gate_contract")
sources = orch._sibling_module("orch_gate_identity_sources")
SEED = 91008
REPO = "forge.example/test/checkout"
AXES = (("checkout", "other", "wt-abc"), ("input", "stored", "legacy"), ("41", "42", "041", "0", "0"*5000+"41", "EX-7"),
        ("web", "route", "local", "hash", "scp", "ssh", "git", "flat", "lost", "encoded"),
        (REPO, "else.example/group/sub/name", "forge.example:99999/test/checkout", "forge.example/test/./checkout"),
        (False, True))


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


def derive(raw, project="checkout", stored="input", remotes=()):
    row = {"repo": project, "ref": orch._clean_ref(raw)}
    if stored != "legacy":
        row["ref_identity"] = orch._refs.resolve_ref(orch, raw, project, remotes)
    return orch._refs.source_row(orch, row, raw=raw if stored == "input" else None, position=4)


def sample(values):
    project, source, number, shape, repo, fetched = values
    item = {"041": "41", "0"*5000+"41": "41"}.get(number, number)
    if shape == "encoded":
        number = number.replace("4", "%34")
    raw = {
        "web": f"https://{repo}/pull/{number}", "route": f"{repo}/pull/{number}",
        "local": number, "hash": f"{repo}#{number}", "scp": f"git@{repo.replace('/', ':', 1)}#{number}",
        "ssh": f"ssh://git@{repo}#{number}", "git": f"git+ssh://{repo}/pull/{number}",
        "flat": f"https:-test-checkout-pull-{number}", "lost": f"https://bad/path/./checkout/pull/{number}",
        "encoded": f"https://{repo}/issues/{number}",
    }[shape]
    row = derive(raw, project, source, {repo} if fetched else ())
    cut = source != "input" and len(orch._clean_ref(raw)) == 64
    has_full_token = source == "stored" and shape in ("hash", "local", "scp", "route")
    loss = (cut and not has_full_token) or (source != "input" and shape == "encoded" and "%" in raw)
    qualified = repo in (REPO, "else.example/group/sub/name") and fetched and source != "legacy"
    complete = ((qualified and shape == "web" and number in ("41", "42"))
                or (source != "legacy" and shape == "local" and number == "EX-7"))
    return row, None if loss else item, complete


def failure(values):
    row, item, complete = sample(values)
    if complete != row.derivation.complete:
        return "proof", complete, row.derivation
    if item and "item:"+item not in row.keys:
        return "lost", item, row.keys
    for number in ("41", "42", "EX-7"):
        peer = derive(f"https://{REPO}/pull/{number}", remotes={REPO})
        if item and (("item:"+number in row.keys) != (item == number)):
            return "number", item, row.keys
        for a, b in ((row, peer), (peer, row)):
            if not complete and sources.compare_sources(c, a, b) == c.SameItem.DISTINCT:
                return "partial", a, b


class SourceProperties(unittest.TestCase):
    def test_generated_peers(self):
        rng = random.Random(SEED)
        cells = list(itertools.product(*AXES))
        rng.shuffle(cells)
        for left, right in zip(cells[::2], cells[1::2]):
            a, _, complete_a = sample(left)
            b, _, complete_b = sample(right)
            if not (complete_a and complete_b):
                for pair in ((a, b), (b, a)):
                    self.assertEqual(sources.compare_sources(c, *pair), c.SameItem.UNRESOLVED, (left, right))

    def test_complete_requires_each_component(self):
        fail = c.DerivationFailure
        url = f"https://{REPO}/pull/41"
        gh = "github.com/team/example"
        fact = orch._refs.resolve_ref(orch, url, "checkout", {REPO})
        opposite = dict(repo="checkout", ref=orch._clean_ref(url.replace("pull", "issues")), ref_identity=fact)
        peer = derive(f"https://{REPO}/pull/42", remotes={REPO})
        for row, field, reason in (
            (derive(f"https://user:tok@{REPO}/pull/41", remotes={REPO}), "item", fail.MALFORMED),
            (derive(gh+"#EX-7", remotes={gh}), "item", fail.UNVERIFIED),
            (derive(gh+"#0", remotes={gh}), "item", fail.UNVERIFIED),
            (orch._refs.source_row(orch, opposite), "kind", fail.CONTRADICTORY),
            (derive(url, project=None, remotes={REPO}), "project", fail.MISSING),
            (orch._refs.source_row(orch, dict(opposite, ref="#41", ref_identity=dict(fact, version=2))), "item", fail.MALFORMED),
            (orch._refs.source_row(orch, dict(opposite, ref="x"*64, ref_identity={})), "item", fail.MALFORMED),
            (derive("x"*64, stored="legacy"), "item", fail.TRUNCATED),
            (orch._refs.source_row(orch, {"repo": "checkout"}), "item", fail.MISSING),
        ):
            self.assertEqual(getattr(row.derivation, field).code, reason)
            self.assertFalse(row.derivation.complete)
            for pair in ((row, peer), (peer, row)):
                self.assertEqual(sources.compare_sources(c, *pair), c.SameItem.UNRESOLVED)

    def test_component_validation_at_decoder_boundary(self):
        for domain, repo, field in (("pr", "bad..host/team/repo", "authority"),
                                    ("pr", "forge.example/../repo", "path"),
                                    ("unknown", REPO, "kind")):
            row = sources.derive(c, {"repo": "checkout", "ref": "#41"},
                                 lambda domain=domain, repo=repo: (domain, repo, "41"), orch._clean_ref)
            self.assertEqual(getattr(row.derivation, field).code, c.DerivationFailure.UNVERIFIED)
            self.assertFalse(row.derivation.complete)
        legacy = sources.derive(c, {"repo": "checkout", "ref": "#41"}, lambda: ("pr", REPO, "41"), orch._clean_ref)
        self.assertEqual(legacy.derivation.kind.value, "pr")

    def test_failed_shapes_and_keys(self):
        fail = c.DerivationFailure
        for text in (f"git+ssh://{REPO}/pull/41", f"https://{REPO}/pull//41",
                     "https://forge.example/./checkout/pull/41", f"git://{REPO}#41"):
            row = derive(text, remotes={REPO})
            self.assertEqual(row.keys, ("item:41",))
            self.assertEqual(row.derivation.item.code, fail.MALFORMED)
        for text in ("a-pull-41", f"https://{REPO}/pull/%34%31"):
            self.assertEqual(derive(text).derivation.item.code, fail.MALFORMED)
        self.assertEqual(derive("name#EX-7").derivation.item.code, fail.UNVERIFIED)
        self.assertEqual(derive("./EX-7").derivation.item.value, "EX-7")
        self.assertEqual(derive("../x/041").keys, ("item:41", "spelling:041"))
        self.assertEqual(derive("https://example/a/pull/41/issues/41").derivation.item.code, fail.CONTRADICTORY)
        self.assertEqual(derive("https://example/a/pull/41/issues/41").derivation.route.code, fail.AMBIGUOUS)
        for text in ("https://example/a/pull/41/issues/41", "https://example/a/pull/41?\t"):
            self.assertEqual(sources.spelling(text)[0], "candidate")
        self.assertEqual(derive("name#41?private").keys, ("item:41",))
        self.assertEqual(derive("git://host/team/repo#41").keys, ("item:41",))

    def test_clean_collision_and_navigation(self):
        a, b = derive("feature/login"), derive("feature-login", stored="stored")
        self.assertTrue(a.derivation.complete and b.derivation.complete)
        for pair in ((a, b), (b, a)):
            self.assertEqual(sources.compare_sources(c, *pair), c.SameItem.UNRESOLVED)
        for tail in ("files", "commits", "commits/abcdef", "changes", "diffs", "checks", "overview"):
            for source in ("input", "stored"):
                row = derive(f"https://{REPO}/pull/41/{tail}", stored=source, remotes={REPO})
                self.assertEqual(row.derivation.item.value, "41", tail)
                self.assertEqual(row.derivation.route.value, "pull")
                self.assertEqual([k for k in row.keys if k.startswith("item:")], ["item:41"])
                self.assertTrue(row.derivation.complete)

    def test_large_invalid_flat_tail(self):
        from time import process_time

        raw = "-pull-"*21845 + "/"
        start = process_time()
        self.assertEqual(sources.spelling(raw)[0], "local")
        row = derive(raw)
        self.assertFalse(any(k.startswith("item:pull-") for k in row.keys))
        self.assertLess(process_time()-start, 1)

    def test_generated_pairs(self):
        rng = random.Random(SEED)
        values = list(itertools.product(*AXES))
        rng.shuffle(values)
        for cell in values:
            if failure(cell):
                reduced = shrink(cell, failure)
                self.fail((SEED, reduced, failure(reduced)))

    def test_independent_complete_controls(self):
        first = derive(f"https://{REPO}/pull/41", remotes={REPO})
        self.assertTrue(first.derivation.complete)
        for repo, number in ((REPO, "42"), ("independent.example/test/checkout", "41")):
            other = derive(f"https://{repo}/pull/{number}", stored="stored", remotes={repo})
            self.assertEqual(sources.compare_sources(c, first, other), c.SameItem.DISTINCT)
        self.assertEqual(derive("feature/login").derivation.item.value, "feature/login")
        self.assertIn("spelling:feature-login", derive("feature/login").keys)
        self.assertNotIn("item:7", derive("./EX-7").keys)
        self.assertIn("item:EX-7", derive("./EX-7").keys)

    def test_cut_and_corrupt_version(self):
        label = ("x"*61)+"#04"
        for fact in (None, {"version": 2, "kind": "unverified", "item_id": "00041"}):
            row = orch._refs.source_row(orch, dict(repo="checkout", ref=label, ref_identity=fact), position=8)
            self.assertNotIn("item:4", row.keys)
            self.assertFalse(row.derivation.complete)
            if fact:
                self.assertIn("item:41", row.keys)
                self.assertEqual(row.derivation.item.source.position, 8)
                self.assertTrue(row.derivation.item.source.digest)
                fact.clear()
                self.assertEqual(row.derivation.item.safe_hint, "41")

    def test_tail_validation_and_redaction(self):
        for route in ("pull", "pulls", "pull-requests", "-/merge_requests", "issues"):
            raw = f"https://{REPO}/{route}/41/files?token=private#issuecomment-77"
            row = derive(raw, remotes={REPO})
            self.assertIn("item:41", row.keys)
            self.assertNotIn("item:77", row.keys)
            self.assertIn("spelling:"+orch._clean_ref(raw.partition("?")[0]), row.keys)
            self.assertNotIn("private", repr(row))
        for raw in ("https://[bad/path/pull/41", "https://bad\n.example/test/checkout/pull/41",
                    f"https://{REPO}/pull/41/garbage", f"ssh://private@{REPO}/pull/41",
                    f"https://{REPO}/pull/41/issues/42", f"https://{REPO}/pull//41"):
            row = derive(raw, remotes={REPO})
            self.assertIn("item:41", row.keys)
            self.assertFalse(row.derivation.complete)
            self.assertNotIn("private", repr(row))
        self.assertIn("item:42", derive(f"https://{REPO}/pull/41/issues/42").keys)

    def test_short_claims_never_become_namespace_proof(self):
        for raw in ("PR-41", "pr 41", "#41", "41", "checkout#41"):
            row = derive(raw)
            self.assertIn("item:41", row.keys, raw)
            self.assertFalse(row.derivation.complete, raw)
            self.assertNotIn("item:PR-41", row.keys)
            if raw in ("PR-41", "pr 41"):
                self.assertEqual(row.derivation.kind.safe_hint, "pr")
        self.assertNotIn("item:41", derive("!41").keys)
        self.assertNotIn("item:7", derive("ex-7").keys)
        self.assertNotIn("item:EX-7", derive("ex-7").keys)

    def test_source_separation_and_malformed_proofs(self):
        raw = f"https://{REPO}/pull/41"
        fact = orch._refs.resolve_ref(orch, raw, "checkout", {REPO})
        for changes in ({"version": True}, {"version": 2}, {"kind": "unknown"},
                        {"proof": {"fetch": "else.example/g/r"}}, {"item_id": "42"}):
            stored = dict(repo="checkout", ref=orch._clean_ref(raw), ref_identity={**fact, **changes})
            row = orch._refs.source_row(orch, stored)
            self.assertIn("item:41", row.keys)
            self.assertFalse(row.derivation.complete)
        long_url = f"https://{REPO}/{'a'*80}/pull/41"
        prefix = derive(long_url, stored="legacy")
        self.assertTrue(set(prefix.keys).intersection(derive(long_url).keys))
        self.assertFalse(set(prefix.keys).intersection(derive(long_url.replace("/aaa", "/bbb")).keys))
        self.assertFalse(prefix.derivation.complete)
        for field in ("claim", "local_id"):
            stored = dict(repo="checkout", ref="item", ref_identity={
                "version": 1, "kind": "unverified", field: "ssh:-example-team-repo#00041"})
            self.assertIn("item:41", orch._refs.source_row(orch, stored).keys)

    def test_shrink_preserves_minimal_trigger(self):
        trigger = tuple(axis[-1] for axis in AXES)
        reduced = shrink(trigger, lambda cell: cell[2] == "EX-7")
        self.assertEqual(reduced, tuple("EX-7" if i == 2 else axis[0] for i, axis in enumerate(AXES)))

    def test_shadow_has_no_authority(self):
        args = Namespace(cmd="select", repo="checkout", ref=REPO+"#41")
        with orch._refs.change_input(orch, args):
            change = orch._refs.current_change()
            change.remotes, change.corrections = set(), {}
            for admitted in (False, True):
                row = {"repo": "checkout", "ref": "https:-bad-.-checkout-pull-41"}
                self.assertIs(orch._refs.shadow_match(row, admitted, "cap", "checkout"), admitted)
            self.assertIn(("cap", "unresolved", True), change.source_observations)
