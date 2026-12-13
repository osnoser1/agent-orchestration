import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from tests._isolation import isolate_module
from tests._orch_test_support import CATALOG_PATH, _Args, _run, _sel, _write, orch

setUpModule = isolate_module


class MeasuredCostTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.assets = os.path.join(self.tmp.name, "assets.yaml")
        self.ledger = os.path.join(self.tmp.name, "ledger.jsonl")
        _write(self.assets, "providers:\n  - id: first\n    effort_key: reasoning_effort\n  - id: second\n    effort_key: reasoning_effort\n")
        self.available = "first:gpt-6-2-sol,second:gpt-6-2-sol"

    def select(self):
        return _run(orch.select, _sel(self.assets, self.available, complexity="standard", risk="low", now="2026-11-20T21:00:00Z"))

    def history(self, count=5, complexity="standard", timestamp="2026-11-20T20:00:00Z"):
        rows = []
        for provider in ("first", "second"):
            for i in range(count):
                common = {"ts": timestamp, "repo": "example", "ref": f"{provider}-{i}"}
                rows.append({**common, "event": "select", "provider": provider, "model": "gpt-6-2-sol", "effort": "low", "complexity": complexity})
                for j in range(2 if provider == "first" else 1):
                    rows.append({**common, "event": "review-round", "role": "reviewer", "run_id": f"{i}-{j}"})
                rows.append({**common, "event": "complete", "outcome": "ok"})
        with open(self.ledger, "w", encoding="utf-8") as f:
            f.writelines(json.dumps(row) + "\n" for row in rows)

    def test_no_history_preserves_order(self):
        rc, out = self.select()
        self.assertEqual(rc, 0, out)
        self.assertIn("dispatch first/", out)

    def test_enough_history_prefers_fewer_review_rounds(self):
        self.history()
        rc, out = self.select()
        self.assertEqual(rc, 0, out)
        self.assertIn("dispatch second/", out)
        self.assertIn("measured ranking decided by review rounds/item", out)

    def test_insufficient_or_outside_window_or_wrong_complexity_preserves_order(self):
        for count, complexity, timestamp in ((4, "standard", "2026-11-20T20:00:00Z"), (5, "hard", "2026-11-20T20:00:00Z"),
                                             (5, "standard", "2026-10-01T20:00:00Z")):
            with self.subTest(count=count, complexity=complexity, timestamp=timestamp):
                self.history(count, complexity, timestamp)
                self.assertIn("dispatch first/", self.select()[1])

    def test_disabled_restores_order(self):
        self.history()
        _write(self.assets, "providers:\n  - id: first\n  - id: second\npreferences:\n  select:\n    measured_cost:\n      enabled: false\n")
        self.assertIn("dispatch first/", self.select()[1])

    def test_exhausted_and_avoided_candidates_remain_excluded(self):
        self.history()
        for setting in ("status: exhausted", "policy: avoid"):
            with self.subTest(setting=setting):
                _write(self.assets, f"providers:\n  - id: first\n  - id: second\n    {setting}\n")
                self.assertIn("dispatch first/", self.select()[1])

    def test_min_items_and_window_overrides(self):
        self.history(4, timestamp="2026-10-15T20:00:00Z")
        _write(self.assets, "providers:\n  - id: first\n  - id: second\npreferences:\n  select:\n    measured_cost:\n      min_items: 4\n      window_days: 60\n")
        self.assertIn("dispatch second/", self.select()[1])

    def test_rework_breaks_equal_review_round_tie(self):
        self.history()
        with open(self.ledger, encoding="utf-8") as f:
            rows = [json.loads(line) for line in f]
        rows = [row for row in rows if not (row["event"] == "review-round" and row["run_id"].endswith("-1"))]
        for row in rows:
            if row["event"] == "complete" and row["ref"].startswith("first-"):
                row["outcome"] = "rework"
        with open(self.ledger, "w", encoding="utf-8") as f:
            f.writelines(json.dumps(row) + "\n" for row in rows)
        out = self.select()[1]
        self.assertIn("dispatch second/", out)
        self.assertIn("measured ranking decided by rework rate", out)

    def test_escalation_breaks_equal_review_and_rework_tie(self):
        self.history()
        with open(self.ledger, encoding="utf-8") as f:
            rows = [json.loads(line) for line in f]
        rows = [row for row in rows if not (row["event"] == "review-round" and row["run_id"].endswith("-1"))]
        for index, row in enumerate(rows):
            if row["event"] == "complete" and row["ref"] == "first-0":
                rows.insert(index, {**row, "event": "escalate", "from": "first:gpt-6-2-sol@low"})
                break
        with open(self.ledger, "w", encoding="utf-8") as f:
            f.writelines(json.dumps(row) + "\n" for row in rows)
        out = self.select()[1]
        self.assertIn("dispatch second/", out)
        self.assertIn("measured ranking decided by escalations/item", out)

    def read_rows(self):
        with open(self.ledger, encoding="utf-8") as f:
            return [json.loads(line) for line in f]

    def write_rows(self, rows):
        with open(self.ledger, "w", encoding="utf-8") as f:
            f.writelines(json.dumps(row) + "\n" for row in rows)

    def test_malformed_repo_and_review_run_id_are_skipped(self):
        self.history()
        rows = self.read_rows()
        rows.insert(0, {"event": "select", "repo": [], "ref": "broken"})
        rows.insert(2, {"event": "review-round", "repo": "example", "ref": "first-0", "run_id": {}})
        self.write_rows(rows)
        rc, out = self.select()
        self.assertEqual(rc, 0, out)
        self.assertIn("dispatch second/", out)

    def test_unexpected_error_falls_back_with_one_note(self):
        self.history()
        reports = orch._sibling_module("orch_ledger_reports")
        with mock.patch.object(reports, "measured_costs", side_effect=RuntimeError("injected")):
            rc, out = self.select()
        self.assertEqual(rc, 0, out)
        self.assertIn("dispatch first/", out)
        self.assertEqual(out.count("note: measured cost unavailable"), 1)
        self.assertIn("orch.py ledger-check --ledger", out)

    def test_incomplete_handback_keeps_attempt_until_completion(self):
        self.history()
        rows = self.read_rows()
        expanded = []
        for row in rows:
            if row["event"] == "complete" and row["ref"].startswith("second-"):
                expanded.append({**row, "outcome": "incomplete"})
            expanded.append(row)
        self.write_rows(expanded)
        self.assertIn("dispatch second/", self.select()[1])

    def test_effective_rung_overrides_requested_fields(self):
        self.history()
        rows = self.read_rows()
        for row in rows:
            if row["event"] == "select":
                actual = row["provider"]
                row["provider"] = "first" if actual == "second" else "second"
            elif row["event"] == "complete":
                actual = row["ref"].split("-")[0]
                row["effective"] = f"{actual}:gpt-6-2-sol@low"
        self.write_rows(rows)
        self.assertIn("dispatch second/", self.select()[1])

    def test_repo_alias_joins_selection_and_completion(self):
        self.history()
        rows = self.read_rows()
        for row in rows:
            if row["event"] == "select":
                row["repo"] = "old-repo"
            else:
                row["repo"] = "new-repo"
        self.write_rows(rows)
        _write(self.assets, "providers: [{id: first}, {id: second}]\npreferences:\n  ledger:\n    repo_aliases: {old-repo: new-repo}\n")
        self.assertIn("dispatch second/", self.select()[1])

    def test_measured_change_after_first_candidate_is_explained(self):
        self.history()
        rows = self.read_rows()
        for row in list(rows):
            if row["ref"].startswith("second-"):
                copy = dict(row, ref=row["ref"].replace("second-", "third-"))
                if copy["event"] == "select":
                    copy["provider"] = "third"
                if copy["event"] != "review-round":
                    rows.append(copy)
        # The first rung has zero rounds and stays first; third overtakes second.
        rows = [row for row in rows if not (row["event"] == "review-round" and row["ref"].startswith("first-"))]
        self.write_rows(rows)
        _write(self.assets, "providers: [{id: first}, {id: second}, {id: third}]\n")
        self.available += ",third:gpt-6-2-sol"
        out = self.select()[1]
        self.assertIn("dispatch first/", out)
        self.assertIn("measured ranking decided by review rounds/item: third:", out)

    def archive(self, number):
        return Path(f"{self.ledger}.archive-{number:016d}")

    def cache_path(self):
        return Path(self.ledger + ".selection-cache.json")

    def append_rows(self, path, rows):
        with open(path, "a", encoding="utf-8") as stream:
            stream.writelines(json.dumps(row) + "\n" for row in rows)

    def handbacks(self):
        return [
            {"event": "complete", "ts": "2026-11-20T20:00:00Z", "repo": "example", "ref": f"h-{i}",
             "run_id": f"run-{i}", "outcome": "incomplete", "effective": "first:gpt-6-2-sol@low"}
            for i in range(2)
        ]

    def test_cached_and_uncached_selection_match_across_rotation(self):
        self.history()
        rows = self.read_rows()
        # Carry one attempt across both archives and the active tail, including duplicate
        # review IDs, blank review IDs and a completion that changes the effective rung.
        rows[2]["run_id"] = ""
        rows.insert(3, {**rows[1]})
        rows.insert(4, {**rows[2]})
        rows[5].update(effective=None, provider="first", model="gpt-6-2-sol", effort="LOW")
        second_completion = next(i for i, row in enumerate(rows) if row["ref"] == "second-0" and row["event"] == "complete")
        rows.insert(second_completion, {**rows[second_completion], "outcome": "incomplete", "effective": None,
                                        "provider": "second", "model": "gpt-6-2-sol", "effort": "LOW"})
        high_attempt = [{**rows[0], "ref": "high"}, {**rows[5], "ref": "high", "effort": "HIGH"}]
        self.append_rows(self.archive(1), [*high_attempt, *self.handbacks()[:1], *rows[:2]])
        self.append_rows(self.archive(2), rows[2:4])
        self.write_rows([*rows[4:], *self.handbacks()[1:]])
        with self.archive(2).open("ab") as stream:
            stream.write(br'{"event":"us\u0061ge","run_id":"discard"}' + b"\r\n")
            stream.write(br'{"event":"review-\u0072ound","repo":"example","ref":"first-0","run_id":"escaped"}' + b"\r\n")
        history = orch._sibling_module("orch_selection_history")
        def original_rows(core, path, *, strict=False):
            return list(core._ledger.backend(path).iter_entries(strict=strict))

        with mock.patch.object(history, "ranking_rows", side_effect=original_rows):
            original = self.select()
        self.assertIn("demoted first:", original[1])
        self.assertIn("review rounds/item 2.40", original[1])
        with mock.patch.dict(os.environ, AO_LEDGER_CACHE="0"):
            self.assertEqual(self.select(), original)
            self.assertFalse(self.cache_path().exists())
        with mock.patch.dict(os.environ, AO_LEDGER_CACHE="1"):
            with mock.patch.object(history, "_summarize", wraps=history._summarize) as scan:
                self.assertEqual(self.select(), original)
                self.assertEqual(scan.call_count, 3)
                scan.reset_mock()
                self.assertEqual(self.select(), original)
                scan.assert_not_called()
                scan.reset_mock()
                cached = self.cache_path().read_bytes()
                with mock.patch.dict(os.environ, AO_LEDGER_CACHE="0"):
                    self.assertEqual(self.select(), original)
                self.assertEqual(scan.call_count, 3)
                self.assertEqual(self.cache_path().read_bytes(), cached)

        reports = orch._sibling_module("orch_ledger_reports")
        catalog = orch.load_catalog_with_local(CATALOG_PATH, self.assets)
        args = (catalog, "standard", orch.get_now("2026-11-20T21:00:00Z"), 30)
        unfiltered = reports.measured_costs(orch, orch._ledger.backend(self.ledger).iter_entries(), *args)
        self.assertEqual(unfiltered[("first", "gpt-6-2-sol", "high")]["items"], 1)
        self.assertEqual(reports.measured_costs(orch, history.ranking_rows(orch, self.ledger), *args), unfiltered)

    def test_cache_invalidates_new_archives_and_changed_archive_identity(self):
        archive = self.archive(1)
        self.append_rows(archive, self.handbacks()[:1])
        self.assertIn("dispatch first/", self.select()[1])
        self.append_rows(self.archive(2), self.handbacks()[1:])
        self.assertIn("dispatch second/", self.select()[1])

        self.append_rows(archive, [{**self.handbacks()[0], "outcome": "blocked-design"}])
        self.assertIn("dispatch first/", self.select()[1])

        before = archive.stat()
        original = archive.read_bytes()
        replacement = original.replace(b"blocked-design", b"unknown-result")
        archive.write_bytes(replacement)
        os.utime(archive, ns=(before.st_atime_ns, before.st_mtime_ns + 1_000_000_000))
        self.assertEqual(archive.stat().st_size, before.st_size)
        self.assertEqual(archive.stat().st_ino, before.st_ino)
        self.assertIn("dispatch second/", self.select()[1])

        replaced = archive.with_suffix(".replacement")
        replaced.write_bytes(original)
        os.utime(replaced, ns=(before.st_atime_ns, archive.stat().st_mtime_ns))
        os.replace(replaced, archive)
        self.assertIn("dispatch first/", self.select()[1])

    def assert_active_cache_matches_uncached(self):
        history = orch._sibling_module("orch_selection_history")
        with mock.patch.dict(os.environ, AO_LEDGER_CACHE="0"):
            expected = json.dumps(history.ranking_rows(orch, self.ledger)), self.select()
        self.assertEqual((json.dumps(history.ranking_rows(orch, self.ledger)), self.select()), expected)

    def test_usage_append_only_scans_from_the_previous_offset(self):
        history = orch._sibling_module("orch_selection_history")
        self.write_rows(self.handbacks())
        history.ranking_rows(orch, self.ledger)
        before = json.loads(self.cache_path().read_bytes())["active"]
        self.append_rows(self.ledger, [{"event": "usage"}])
        offsets = []

        def scan(core, stream, summary, **kwargs):
            offsets.append(stream.tell())
            return summarize(core, stream, summary, **kwargs)

        summarize = history._summarize
        with mock.patch.object(history, "_summarize", side_effect=scan):
            history.ranking_rows(orch, self.ledger)
        after = json.loads(self.cache_path().read_bytes())["active"]
        self.assertEqual(offsets, [before["offset"]])
        self.assertEqual(after["offset"], Path(self.ledger).stat().st_size)
        self.assertEqual(after["rows"], before["rows"])

    def test_active_cache_recovers_from_truncation_rewrite_migration_and_rotation(self):
        ledger = Path(self.ledger)
        padding = [{"event": "usage", "details": "x" * 5000}]
        self.write_rows([*padding, *self.handbacks(), *padding])
        self.assert_active_cache_matches_uncached()

        # A same-size edit between the anchors must also invalidate the cached summary.
        ledger.write_bytes(ledger.read_bytes().replace(b'"incomplete"', b'"unverified"'))
        self.assert_active_cache_matches_uncached()

        # Changing either anchor invalidates an apparent append even when the inode stays the same.
        for index in (0, -1):
            with self.subTest(anchor=index):
                rows = [*self.handbacks()[:1], *padding, *self.handbacks()[1:]]
                self.write_rows(rows)
                self.assert_active_cache_matches_uncached()
                rows[index]["outcome"] = "unverified"
                self.write_rows([*rows, {"event": "usage"}])
                self.assert_active_cache_matches_uncached()

        self.write_rows(self.handbacks()[:1])
        self.assert_active_cache_matches_uncached()

        reports = orch._sibling_module("orch_ledger_reports")
        self.assertEqual(reports._migrate_ledger(orch, self.ledger, {"example": "owner/example"}), 1)
        self.assert_active_cache_matches_uncached()

        self.assertTrue(orch._ledger._rotate_ledger(self.ledger, 1))
        self.assert_active_cache_matches_uncached()
        self.append_rows(self.ledger, self.handbacks()[1:])
        self.assert_active_cache_matches_uncached()

    def warm_cache_before_middle_edit_and_append(self, history):
        padding = {"event": "usage", "details": "x" * 5000}
        self.write_rows([padding, *self.handbacks(), padding])
        original = history.ranking_rows(orch, self.ledger)
        ledger = Path(self.ledger)
        ledger.write_bytes(ledger.read_bytes().replace(b'"incomplete"', b'"unverified"'))
        self.append_rows(ledger, [{"event": "usage"}])
        return original

    def test_periodic_verification_recovers_from_middle_edit_followed_by_growth(self):
        history = orch._sibling_module("orch_selection_history")
        _, output_before = self.select()
        with mock.patch.object(history, "time_ns", return_value=10**16):
            original = self.warm_cache_before_middle_edit_and_append(history)
            with mock.patch.dict(os.environ, AO_LEDGER_CACHE="0"):
                expected = history.ranking_rows(orch, self.ledger)
            self.assertNotEqual(original, expected)
            for _ in range(history._VERIFY_EVERY_READS - 1):
                self.assertEqual(history.ranking_rows(orch, self.ledger), original)
            self.assertEqual(history.ranking_rows(orch, self.ledger), expected)
            self.assertEqual(self.select()[1], output_before)
            self.assert_active_cache_matches_uncached()

    def test_verification_after_day_or_clock_rollback(self):
        history = orch._sibling_module("orch_selection_history")
        start = 10**16
        day = 24 * 60 * 60 * 10**9
        for trigger in (start + day + 1, start + day - 1):
            with self.subTest(trigger=trigger), mock.patch.object(history, "time_ns", return_value=start) as clock:
                self.cache_path().unlink(missing_ok=True)
                original = self.warm_cache_before_middle_edit_and_append(history)
                clock.return_value = start + day
                self.assertEqual(history.ranking_rows(orch, self.ledger), original)
                clock.return_value = trigger
                self.assertEqual(history.ranking_rows(orch, self.ledger), [])

    def test_append_during_scan_retains_previous_cache_and_resumes_from_its_offset(self):
        history = orch._sibling_module("orch_selection_history")
        self.write_rows(self.handbacks()[:1])
        history.ranking_rows(orch, self.ledger)
        cached = self.cache_path().read_bytes()
        self.append_rows(self.ledger, self.handbacks()[1:])
        summarize = history._summarize

        def concurrent_append(core, stream, summary, **kwargs):
            summarize(core, stream, summary, **kwargs)
            self.append_rows(self.ledger, [{"event": "usage"}])

        with mock.patch.object(history, "_summarize", side_effect=concurrent_append):
            history.ranking_rows(orch, self.ledger)
        self.assertEqual(self.cache_path().read_bytes(), cached)
        with mock.patch.object(history, "_anchor", wraps=history._anchor) as anchor:
            self.assertEqual(len(history.ranking_rows(orch, self.ledger)), 2)
            self.assertEqual(anchor.call_args_list[0].args[1], json.loads(cached)["active"]["offset"])
        self.assert_active_cache_matches_uncached()

    def test_partial_last_line_is_replayed_until_newline(self):
        self.write_rows(self.handbacks()[:1])
        ledger = Path(self.ledger)
        offset = ledger.stat().st_size
        row = json.dumps(self.handbacks()[1]).encode()
        for suffix in (row[:20], row[20:], b"\n"):
            with ledger.open("ab") as stream:
                stream.write(suffix)
            self.assert_active_cache_matches_uncached()
            active = json.loads(self.cache_path().read_bytes())["active"]
            self.assertEqual(active["offset"], ledger.stat().st_size if suffix == b"\n" else offset)
            self.assertEqual(len(active["rows"]), 2 if suffix == b"\n" else 1)

    def test_outcome_rows_preserve_payloads_and_filter_by_timestamp_per_call(self):
        history = orch._sibling_module("orch_selection_history")
        rows = [
            {"event": "select-receipt", "ts": "2026-11-20T20:00:00Z", "role": "reviewer", "run_id": "item"},
            {"event": "dispatch-check", "ts": "2026-11-20T20:01:00Z", "role": "reviewer", "effective": "p:m@low"},
            {"event": "revert", "ts": "2026-11-20T20:02:00Z", "ref": "PR-1", "reason": "regression"},
            {"event": "quota-sample", "ts": "2026-11-20T20:01:00Z", "pools": {"shared": {"headroom": 30}}},
        ]
        self.append_rows(self.archive(1), rows[:1])
        self.write_rows(rows[1:3])
        self.assertEqual(history.ranking_rows(orch, self.ledger), list(enumerate(rows[:3])))
        self.append_rows(self.ledger, rows[3:])
        since = orch.get_now("2026-11-20T20:01:00Z")
        self.assertEqual(history.ranking_rows(orch, self.ledger, since=since), list(enumerate(rows))[1:])
        self.assertEqual(history.ranking_rows(orch, self.ledger), list(enumerate(rows)))
        self.assert_active_cache_matches_uncached()

    def test_cache_version_tracks_summary_rules(self):
        history = orch._sibling_module("orch_selection_history")
        version = history._cache_version(orch)
        variants = (
            mock.patch.object(history, "_SUMMARY_FORMAT", history._SUMMARY_FORMAT + 1),
            mock.patch.dict(history._FIELDS, complete=("ts",)),
            mock.patch.object(orch, "HANDBACK_OUTCOMES", ("incomplete",)),
            mock.patch.object(orch._ledger, "VALID_ROLES", ("implementer",)),
            mock.patch.object(orch._ledger, "MEASURED_FINISH_OUTCOMES", ("ok",)),
        )
        for variant in variants:
            with variant:
                self.assertNotEqual(history._cache_version(orch), version)

    def test_legacy_encoding_fallback_keeps_only_ranking_events(self):
        history = orch._sibling_module("orch_selection_history")
        self.write_rows([{"event": "usage"}, {"event": []}, {"event": "select"}])
        with mock.patch.object(history, "_summarize", side_effect=UnicodeError):
            self.assertEqual(history.ranking_rows(orch, self.ledger), [(2, {"event": "select"})])

    def test_byte_filter_skips_usage_before_json_decoding(self):
        history = orch._sibling_module("orch_selection_history")
        usage = b'{"event":"usage","ref":"item"}'
        complete = b'{"event":"complete","ref":"item"}'
        with mock.patch.object(history.json, "loads", wraps=json.loads) as decode:
            self.assertEqual(list(history._parsed_rows([usage, complete])), [{"event": "complete", "ref": "item"}])
        decode.assert_called_once_with(complete)

    def test_corrupt_cache_is_ignored_and_rebuilt(self):
        self.append_rows(self.archive(1), self.handbacks())
        original = self.select()
        self.assertIn("dispatch second/", original[1])
        expected_cache = self.cache_path().read_bytes()
        version = json.loads(expected_cache)["version"]
        invalid_archives = json.dumps({"version": version, "archives": []}).encode()
        for broken in (b"{\x00", invalid_archives):
            with self.subTest(broken=broken):
                self.cache_path().write_bytes(broken)
                self.assertEqual(self.select(), original)
                self.assertEqual(self.cache_path().read_bytes(), expected_cache)

    def launch(self, *, full=True):
        spec = os.path.join(self.tmp.name, "task.launch.yaml")
        output = os.path.join(self.tmp.name, "payload.json")
        _write(os.path.join(self.tmp.name, "brief.md"), "GOAL: Implement the task.\n")
        _write(spec, "role: implementer\nbrief: brief.md\n"
               "rubric: {size: 1, uncertainty: 1, deps: 0, consequences: 0, verification: 0, coordination: 0}\n"
               "available: [first:gpt-6-2-sol, second:gpt-6-2-sol]\n")
        args = _Args(assets=self.assets, catalog=CATALOG_PATH, now="2026-11-20T21:00:00Z",
                     no_probe=True, out=output, available=None, full=full)
        args.spec = spec
        rc, out = _run(orch.launch_cmd, args)
        self.assertEqual(rc, 0, out)
        with open(output, encoding="utf-8") as f:
            return json.load(f)["modelSelection"]["instanceId"]

    def measured_cost_and_handbacks(self):
        self.history()
        rows = self.read_rows()
        for row in rows:
            if row["event"] == "select":
                row["provider"] = {"first": "second", "second": "first"}[row["provider"]]
        self.write_rows(rows + self.handbacks())

    def test_launch_matches_select_for_measured_cost_and_handbacks(self):
        self.assertIn("dispatch first/", self.select()[1])
        for name, setup, notes in (
            ("measured cost", self.history, ("measured ranking decided by review rounds/item",)),
            ("handback demotion", lambda: self.write_rows(self.handbacks()), ("note: demoted first:",)),
            ("both", self.measured_cost_and_handbacks,
             ("note: demoted first:", "measured first:gpt-6-2-sol@low:", "measured second:gpt-6-2-sol@low:")),
        ):
            with self.subTest(history=name):
                setup()
                rc, out = self.select()
                self.assertEqual(rc, 0, out)
                for note in notes:
                    self.assertIn(note, out)
                self.assertIn("dispatch second/gpt-6-2-sol @ low", out)
                for full in (False, True):
                    self.assertEqual(self.launch(full=full), "second")
