"""Contracts for pairwise gate generation, reduction and replayable assertions."""

from itertools import combinations, product
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from tests._isolation import isolate_module, run_cli
from tools import gate_diff, gate_fuzz

ROOT = Path(__file__).resolve().parents[1]
setUpModule = isolate_module


def replace_mutation_anchor(source, anchor, replacement, *, mutation):
    matches = source.count(anchor)
    if matches != 1:
        raise ValueError(f"{mutation} mutation expected one anchor in orch_review_cap.py, found {matches}. "
                         f"Update the mutation to match the current rule. Anchor: {anchor!r}")
    return source.replace(anchor, replacement)


def drop_report_binding(source):
    anchor = ' or not core._runs.same(decision.get("worker_run"), row["run_id"])'
    return replace_mutation_anchor(source, anchor, "", mutation="final review report binding")


def drop_dispatch_binding(source):
    anchor = ('(not decision.get("worker_run") or verifying or (now is not None and core._runs.replays(\n'
              '                        decision, "worker_run", run, core._ledger.backend(path).iter_decisions())))')
    return replace_mutation_anchor(source, anchor, "True", mutation="final review dispatch binding")


class GateFuzzTests(unittest.TestCase):
    def test_pairwise_covers_every_value_pair(self):
        domains = (("short", "url", "linked"), ("raw", "encoded", "reused"),
                   ("first", "late"), (1, 2))
        rows = gate_fuzz.pairwise(domains)
        self.assertLess(len(rows), len(list(product(*domains))))
        self.assertEqual(rows, gate_fuzz.pairwise(domains))
        for i, j in combinations(range(len(domains)), 2):
            self.assertEqual({(row[i], row[j]) for row in rows}, set(product(domains[i], domains[j])))

    def test_run_only_variants_preserve_the_other_inputs(self):
        cases = list(gate_fuzz.variants(ROOT, {gate_fuzz.RUN}))
        reviewer = [story for name, _, story in cases if name == gate_fuzz.REVIEW]
        self.assertEqual(len(reviewer), len(gate_fuzz.RUNS))
        for story, run in zip(reviewer, gate_fuzz.RUNS, strict=True):
            self.assertEqual(story["max_rounds"], 1)
            self.assertEqual([event["event"] for event in story["events"]],
                             ["scope", "report", "cap", "dispatch", "dispatch", "report", "follow"])
            self.assertEqual([story["events"][i]["run"] for i in (3, 5)], [run, run])
        observations = [story for name, _, story in cases if name == gate_fuzz.OBSERVE]
        self.assertEqual([story["events"][0]["observation"]["runId"] for story in observations],
                         [gate_fuzz.RAW_RUN, gate_fuzz.ENCODED_RUN])

    def test_input_variants_give_the_target_seed_each_unresolvable_input(self):
        cases = [(levels, story) for name, levels, story in gate_fuzz.variants(ROOT, {gate_fuzz.INPUT})]
        self.assertEqual([levels for levels, _ in cases], [{gate_fuzz.INPUT: level} for level in gate_fuzz.INPUTS])
        stories = dict(zip(gate_fuzz.INPUTS, (story for _, story in cases), strict=True))
        for shape in ("tree", "blob", "unfetched", "missing-ref"):
            events = stories["head-" + shape]["events"]
            self.assertEqual([event.get("head_input") for event in events], [None, shape, shape, shape])
        self.assertEqual([event.get("base_input") for event in stories["base-unfetched"]["events"]],
                         [None, "unfetched", "unfetched", "unfetched"])
        self.assertEqual(stories["undecodable-remote"]["non_utf8_remote"], ".")
        self.assertTrue(stories["non-utf8-path"]["non_utf8_path"])
        self.assertEqual([event["event"] for event in stories["non-utf8-path"]["events"]],
                         ["select", "report", "land-check"])
        self.assertEqual(stories["no-remote"]["topology"]["remotes"], {})
        self.assertEqual(set(stories["no-remote"]["topology"]["branches"].values()), {None})
        unreadable = stories["unreadable-policy"]
        self.assertTrue(unreadable["unreadable_target_policy"])
        self.assertEqual(unreadable["head_policy"], unreadable["target_policy"])
        for story in stories.values():
            with tempfile.TemporaryDirectory() as folder:
                gate_diff.History(ROOT, Path(folder), story)

    def test_targets_tracked_and_untracked_rule_modules(self):
        scripts = gate_diff.SKILL / "scripts"
        paths = (str(scripts / "orch_scope.py") + "\0" + str(scripts / "orch_board.py") + "\0").encode()
        with patch.object(gate_diff, "git", return_value=paths):
            names = gate_fuzz.changed_modules(ROOT, "base", {scripts / "orch_selection_receipts.py"})
        self.assertEqual(names, ["orch_board", "orch_scope", "orch_selection_receipts"])

    def test_dimension_overrides_name_existing_modules(self):
        present = {path.stem for path in (ROOT / gate_diff.SKILL / "scripts").glob("orch*.py")}
        self.assertLessEqual(gate_fuzz.MODULES.keys() | gate_fuzz.EXTRA_SEEDS.keys(), present)

    def test_unknown_module_warns_and_runs_all_dimensions(self):
        scripts = gate_diff.SKILL / "scripts"
        lines, diagnostics = [], []
        trees = (ROOT / "base", ROOT / "branch", "base", "head", {scripts / "orch_unclassified.py"})
        with (patch.object(gate_diff, "stage_trees", return_value=trees),
              patch.object(gate_diff, "git", return_value=b""),
              patch.object(gate_fuzz, "seed_profiles", return_value=({}, {gate_fuzz.EMPTY_DELTA: {"orch_scope"}})),
              patch.object(gate_fuzz, "replay_prefixes", side_effect=lambda root, tree, story: [{}] * len(story["events"]))):
            self.assertEqual(gate_fuzz.run(ROOT, "HEAD", out=lines.append, diagnostics=diagnostics.append), 0)
        self.assertIn("dimensions input, order, phase, ref, run", lines[0])
        self.assertIn("empty-delta-blocking-resolution", lines[0])
        self.assertIn("seed probes did not reach orch_unclassified", diagnostics[0])

    def test_decision_preferred_across_variants_and_prefixes(self):
        def replay(_root, tree, story, **kwargs):
            if tree.name == "base":
                return [{"rc": 0, "action": "ok", "text": "before"}, {"rc": 3, "action": "hold"}]
            return [{"rc": 0, "action": "ok", "text": "after"},
                    {"rc": 0, "action": "go"} if story.get("decision") else {"rc": 3, "action": "hold"}]

        events = [{"event": "scope"}, {"event": "land-check"}]
        cases = [("field", {}, {"events": events}), ("decision", {}, {"events": events, "decision": True})]
        trees = (ROOT / "base", ROOT / "branch", "base", "head", set())
        with (patch.object(gate_diff, "stage_trees", return_value=trees),
              patch.object(gate_fuzz, "changed_modules", return_value=["orch_scope"]),
              patch.object(gate_fuzz, "seed_profiles", return_value=({}, {gate_fuzz.REVIEW: {"orch_scope"}})),
              patch.object(gate_diff, "replay_story", side_effect=replay),
              patch.object(gate_fuzz, "variants", return_value=cases),
              patch.object(gate_fuzz, "shrink", side_effect=lambda story, result, _: (story, result))):
            _, _, _, _, failure = gate_fuzz.evaluate_variants(ROOT, "HEAD", ROOT, self.fail)
        self.assertEqual(failure[0], "decision")
        self.assertEqual((failure[-1].index, failure[-1].field, failure[-1].values), (1, "rc", (3, 0)))

    def test_additive_variant_does_not_mask_later_ledger_counterexample(self):
        row = {"event": "review-round", "decision": "accept"}
        before = [{"action": "ok", "ledger_delta": [row]}]
        additive = [{"action": "ok", "ledger_delta": [dict(row, ref_shadow=[])]}]
        substantive = [{"action": "ok", "ledger_delta": [dict(row, decision="block", ref_shadow=[])]}]
        events = [{"event": "report"}]
        cases = [("additive", {}, {"events": events}), ("substantive", {}, {"events": events, "changed": True})]
        trees = (ROOT / "base", ROOT / "branch", "base", "head", set())

        def replay(_root, tree, story):
            if tree.name == "base":
                return before
            return substantive if story.get("changed") else additive

        with (patch.object(gate_diff, "stage_trees", return_value=trees),
              patch.object(gate_fuzz, "changed_modules", return_value=["orch_scope"]),
              patch.object(gate_fuzz, "seed_profiles", return_value=({}, {gate_fuzz.REVIEW: {"orch_scope"}})),
              patch.object(gate_fuzz, "replay_prefixes", side_effect=replay),
              patch.object(gate_fuzz, "variants", return_value=cases)):
            _, _, count, _, failure = gate_fuzz.evaluate_variants(ROOT, "HEAD", ROOT, self.fail)
        self.assertEqual(count, 2)
        self.assertEqual(failure[0], "substantive")
        self.assertEqual(failure[-1].field, "ledger_delta")
        self.assertEqual(failure[-1].values, (before[0]["ledger_delta"], substantive[0]["ledger_delta"]))

    def test_seed_profiles_are_reused_and_duplicate_histories_count_once(self):
        old, new = ROOT / "base", ROOT / "branch"
        story = {"events": [{"event": "report"}]}
        before, after = [{"rc": 0, "action": "ok"}], [{"rc": 3, "action": "hold"}]
        profiles = {
            (old, json.dumps(story, sort_keys=True)): before,
            (new, json.dumps(story, sort_keys=True)): after,
        }
        cases = [("seed", {}, story), ("seed", {"ref": "same history"}, story)]
        with (patch.object(gate_diff, "stage_trees", return_value=(old, new, "base", "head", set())),
              patch.object(gate_fuzz, "changed_modules", return_value=["orch_pause"]),
              patch.object(gate_fuzz, "seed_profiles", return_value=(profiles, {"seed": {"orch_pause"}})) as measure,
              patch.object(gate_fuzz, "variants", return_value=cases) as vary,
              patch.object(gate_fuzz, "replay_prefixes", side_effect=AssertionError("seed was already replayed"))):
            _, _, count, _, failure = gate_fuzz.evaluate_variants(ROOT, "HEAD", ROOT, self.fail)
        measure.assert_called_once_with(ROOT, (old, new))
        vary.assert_called_once_with(ROOT, set(gate_fuzz.ALL), ["seed"])
        self.assertEqual(count, 1)
        self.assertEqual(failure[-1].values, (0, 3))

    def test_seed_profiles_keep_coverage_from_both_trees(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        story_dir = root / gate_diff.STORIES
        story_dir.mkdir(parents=True)
        story = {"events": [{"event": "scope"}]}
        (story_dir / "seed.json").write_text(json.dumps(story))
        old, new = root / "base", root / "branch"
        old.mkdir()
        new.mkdir()

        def replay(_root, tree, _story, *, invoke):
            invoke(tree / gate_diff.SKILL / "scripts/orch.py", cwd=tree)
            return [{"action": tree.name}]

        def profile(_tool, script, report, **kwargs):
            self.assertEqual(kwargs["cwd"], Path(script).parents[3])
            Path(report).write_text(f"scripts/orch_{kwargs['cwd'].name}.py\n")

        with (patch.object(gate_fuzz, "replay_prefixes", side_effect=replay),
              patch.object(gate_diff.behaviour, "call_orch", side_effect=profile)):
            cache, reached = gate_fuzz.seed_profiles(root, (old, new))
        key = json.dumps(story, sort_keys=True)
        self.assertEqual(cache, {(old, key): [{"action": "base"}], (new, key): [{"action": "branch"}]})
        self.assertEqual(reached, {"seed": {"orch_base", "orch_branch"}})

    def test_both_failed_variants_never_count_as_completed(self):
        trees = (ROOT / "base", ROOT / "branch", "base", "head", set())
        broken = {"events": [{"event": "dispatch"}, {"event": "report"}]}
        clean = {"events": [{"event": "scope"}]}

        def replay(_root, _tree, story):
            if story == broken:
                return [{gate_fuzz.REPLAY_ERROR: "crashed"}]
            return [{"action": "ok"}]

        for complete in (0, 1):
            with self.subTest(complete=complete):
                cases = [("broken", {"ref": "alias"}, broken)] + [("clean", {}, clean)] * complete
                lines, diagnostics = [], []
                with (patch.object(gate_diff, "stage_trees", return_value=trees),
                      patch.object(gate_fuzz, "changed_modules", return_value=["orch_scope"]),
                      patch.object(gate_fuzz, "seed_profiles", return_value=({}, {gate_fuzz.REVIEW: {"orch_scope"}})),
                      patch.object(gate_fuzz, "variants", return_value=cases),
                      patch.object(gate_fuzz, "replay_prefixes", side_effect=replay)):
                    self.assertEqual(gate_fuzz.run(ROOT, "HEAD", out=lines.append, diagnostics=diagnostics.append), 2)
                self.assertEqual(lines, [])
                self.assertIn("broken {'ref': 'alias'} prefix 1", diagnostics[0])
                self.assertIn(f"{complete} of {len(cases)} variants reached the end", diagnostics[-1])

    def test_shrink_preserves_non_decision_values(self):
        story = {"events": [{"event": "scope"}, {"event": "land-check"}]}
        original = gate_fuzz.Divergence(1, "text", [{}, {"text": "before"}], [{}, {"text": "after"}])
        different = gate_fuzz.Divergence(0, "text", [{"text": "before"}], [{"text": "other"}])
        reduced, result = gate_fuzz.shrink(story, original, lambda _: different)
        self.assertEqual(reduced, story)
        self.assertEqual(result, original)

    def test_reduce_keeps_trigger_and_dependency_and_emits_partial_expectations(self):
        scope = {"event": "scope"}
        bind = {"event": "dispatch", "run": "final"}
        trigger = {"event": "report", "run": "other", "result": "clean"}
        story = {"events": [scope, bind, dict(trigger, run="unrelated"), trigger, {"event": "land-check"}]}

        def compare(candidate):
            events = candidate["events"]
            if not any(event is bind for event in events):
                raise ValueError("unbound")
            index = next(i for i, event in enumerate(events) if event is trigger)
            base = [{"action": "ok"}] * index + [{"rc": 3, "action": "cap"}]
            branch = base[:index] + [{"rc": 0, "action": "ok"}]
            return gate_fuzz.Divergence(index, "rc", base, branch)

        reduced, failure = gate_fuzz.shrink(story, compare(story), compare)
        regression = gate_fuzz.as_regression(reduced, failure)
        self.assertEqual(regression["events"], [
            dict(bind, expect={"action": "ok"}),
            dict(trigger, expect={"action": "cap", "rc": 3}),
        ])

    def test_ledger_only_changes_are_compared_and_noise_is_ignored(self):
        action = "ok"
        row = {"event": "scope", "ref": "EX-7", "author": "seed", "ts": "today", "idempotency_key": "one"}
        left = gate_diff.observe(0, "action: ok", action, [row])
        right = gate_diff.observe(0, "action: ok", action, [dict(row, ts="tomorrow", idempotency_key="two")])
        self.assertEqual(left, right)
        right = gate_diff.observe(0, "action: ok", action, [dict(row, author="other")])
        result = gate_fuzz.first_divergence([left], [right])
        self.assertEqual(result.field, "ledger_delta")
        self.assertEqual(result.values[0], [{"event": "scope", "ref": "EX-7", "author": "seed"}])

    def test_expected_absence_is_replayable(self):
        self.assertFalse(list(gate_diff.mismatches({"rc": gate_diff.MISSING}, {"action": "missing select"})))
        self.assertEqual(list(gate_diff.mismatches({"rc": gate_diff.MISSING}, {"rc": 0})),
                         [("rc", gate_diff.MISSING, 0)])


class GateFuzzIntegration(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.env = gate_diff.behaviour.fixture_env(self.root)
        shutil.copytree(ROOT / gate_diff.SKILL, self.root / gate_diff.SKILL, ignore=shutil.ignore_patterns("__pycache__"))
        inputs = Path(gate_diff.behaviour.FIXTURES) / "inputs"
        shutil.copytree(ROOT / inputs, self.root / inputs)
        (self.root / gate_diff.STORIES).mkdir(parents=True)
        self.seed = gate_fuzz.read_seed(ROOT, gate_fuzz.REVIEW)
        self.git("init", "-q", "--template=")
        self.rule = self.root / gate_diff.SKILL / "scripts/orch_review_cap.py"
        self.original = self.rule.read_text()

    def git(self, *args):
        return gate_diff.behaviour.fixture_git(self.root, self.env, *args)

    def commit_baseline(self):
        self.git("add", str(gate_diff.SKILL))
        self.git("commit", "-qm", "baseline")

    def fuzz(self, events, *, ref=None):
        """Replay a single real candidate, including its seed profile and reduction."""
        story = dict(self.seed, events=events, ref=ref or self.seed["ref"])
        path = self.root / gate_diff.STORIES / f"{gate_fuzz.REVIEW}.json"
        path.write_text(json.dumps(story))
        cases = [(gate_fuzz.REVIEW, {}, story)]
        lines, diagnostics = [], []
        with (patch.object(gate_diff.behaviour, "call_orch", run_cli),
              patch.object(gate_fuzz, "variants", return_value=cases)):
            code = gate_fuzz.run(self.root, "HEAD", out=lines.append, diagnostics=diagnostics.append)
        return code, lines, diagnostics

    def run_counterexample(self, events, *, ref=None):
        code, lines, diagnostics = self.fuzz(events, ref=ref)
        self.assertEqual(code, 1, diagnostics)
        return json.loads(lines[0]), diagnostics

    def interposed_report_events(self):
        generated = gate_fuzz.reviewer_story(self.seed, {gate_fuzz.ORDER: "interposed"})
        return generated["events"][:3] + [generated["events"][5]]

    def test_alias_crash_on_base_produces_a_counterexample(self):
        signature = "def cap_ref_key(core, ref):\n"
        self.rule.write_text(replace_mutation_anchor(self.original, signature, signature +
            '    if ref and ref.startswith("github.com/"):\n        raise RuntimeError("alias ref crash")\n',
            mutation="base alias crash"))
        self.commit_baseline()
        self.rule.write_text(self.original)
        story, diagnostics = self.run_counterexample(self.seed["events"][1:2], ref=gate_fuzz.REFS[1])
        self.assertIn("changed replay_error", diagnostics[-1])
        self.assertIn("alias ref crash", diagnostics[-1])
        self.assertEqual(story["events"][-1]["expect"]["replay_error"], gate_diff.MISSING)
        self.assertIn("action", story["events"][-1]["expect"])

    def test_missing_bound_run_check_is_found_and_shrunk(self):
        self.commit_baseline()
        self.rule.write_text(drop_report_binding(self.original))
        story, diagnostics = self.run_counterexample(self.interposed_report_events())
        self.assertIn("4 -> 3 events", diagnostics[-1])
        self.assertIn("changed rc: 1 -> 0", diagnostics[-1])
        committed = ROOT / gate_diff.STORIES / "interposed-reviewer-report.json"
        self.assertEqual(story, json.loads(committed.read_text()))

    def test_replacement_dispatch_uses_the_bound_run(self):
        self.commit_baseline()
        self.rule.write_text(drop_dispatch_binding(self.original))
        story, diagnostics = self.run_counterexample(self.seed["events"][1:5])
        self.assertIn("changed rc: 3 -> 0", diagnostics[-1])
        self.assertEqual(story["events"][-1]["run"], "replacement")

    def test_shared_history_crash_cannot_pass_the_binding_mutation(self):
        signature = "def history(core, path, repo, ref, assets, entries=None, *, item_scope=None):\n"
        crashing = replace_mutation_anchor(self.original, signature, signature +
            '    raise RuntimeError("shared history crash")\n', mutation="shared history crash")
        self.rule.write_text(crashing)
        self.commit_baseline()
        self.rule.write_text(drop_report_binding(crashing))
        code, lines, diagnostics = self.fuzz(self.interposed_report_events())
        self.assertEqual((code, lines), (2, []), diagnostics)
        self.assertIn("stopped on both trees", diagnostics[0])
        self.assertIn("shared history crash", diagnostics[0])

    def test_seed_profiles_map_pause_module_before_holding_every_ref(self):
        self.commit_baseline()
        rule = self.rule.with_name("orch_pause.py")
        source = rule.read_text()
        signature = "def work_hold(core, a, ap, *, ref=None, thread=None, path=None):\n"
        self.assertEqual(source.count(signature), 1)
        rule.write_text(source.replace(signature, signature + '    return "hold every ref"\n'))
        story, diagnostics = self.run_counterexample(self.seed["events"][3:4])
        self.assertFalse(any("seed probes did not reach orch_pause" in line for line in diagnostics))
        self.assertIn("modules orch_pause", diagnostics[-1])
        self.assertEqual(story["events"][-1]["event"], "dispatch")
