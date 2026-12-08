import json
import os
import tempfile
import unittest
from unittest import mock

from tests._isolation import isolate_module, run_cli
from tests._orch_test_support import CATALOG_PATH, ORCH, _probe, _run, _write, orch

setUpModule = isolate_module


class TestProbeInputs(unittest.TestCase):
    def _probe_codex_windows(self, *, timestamp=None, preceding_lines=(), lockout=None, **windows):
        now = "2026-12-07T12:00:00Z"
        with tempfile.TemporaryDirectory() as tmp:
            assets = os.path.join(tmp, "assets.yaml")
            fields = lockout or {"status": "low"}
            provider = "".join(f"    {key}: {json.dumps(value)}\n" for key, value in fields.items())
            _write(assets, "providers:\n  - id: codex\n" + provider
                   + f"    probe: {{kind: codex, codex_home: '{tmp}'}}\n")
            session = os.path.join(tmp, "sessions", "2026", "12", "07")
            os.makedirs(session)
            event = {
                "timestamp": timestamp if timestamp is not None else now,
                "payload": {"type": "token_count", "rate_limits": windows},
            }
            _write(os.path.join(session, "rollout-test.jsonl"), "\n".join([*preceding_lines, json.dumps(event), ""]))

            result = run_cli(ORCH, "probe", "--full", "--now", now, "--assets", assets,
                             "--catalog", CATALOG_PATH, cwd=tmp, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout, orch.load_file(assets)["providers"][0]

    def test_codex_keeps_expired_primary_when_secondary_reset_raises(self):
        output, pool = self._probe_codex_windows(
            primary={"used_percent": 90, "resets_at": 1000},
            secondary={"used_percent": 90, "resets_at": 1800000000000000000},
        )
        self.assertIn("codex: ok (0% of reset)", output)
        self.assertEqual(pool["status"], "ok")

    def test_codex_ignores_out_of_range_reset_and_keeps_expired_window(self):
        for reset in (1e12, 1e30, 1800000000000000000):
            with self.subTest(reset=reset):
                output, pool = self._probe_codex_windows(
                    primary={"used_percent": 90, "resets_at": 1000},
                    secondary={"used_percent": 100, "resets_at": reset},
                )
                self.assertIn("codex: ok (0% of reset)", output)
                self.assertEqual((pool["used_percent"], pool["window"]), (0, "reset"))

                output, pool = self._probe_codex_windows(
                    primary={"used_percent": 100, "resets_at": reset},
                    secondary={"used_percent": 12, "window_minutes": 300, "resets_at": 1796688000},
                )
                self.assertIn("codex: ok (12% of 5h", output)
                self.assertEqual((pool["used_percent"], pool["window"]), (12, "5h"))

    def test_codex_ignores_reset_string_outside_utc_range(self):
        output, pool = self._probe_codex_windows(
            primary={"used_percent": 100, "resets_at": "9999-12-31T23:59:59-12:00"},
            secondary={"used_percent": 12, "window_minutes": 300},
        )
        self.assertIn("codex: ok (12% of 5h)", output)
        self.assertEqual((pool["used_percent"], pool["window"]), (12, "5h"))

    def test_codex_ignores_invalid_window_numbers(self):
        for fields in ({"window_minutes": float("inf")}, {"window_minutes": "invalid"}, {"window_minutes": []},
                       {"used_percent": "invalid"}, {"used_percent": float("nan")}):
            with self.subTest(fields=fields):
                output, pool = self._probe_codex_windows(
                    primary={"used_percent": 100, **fields},
                    secondary={"used_percent": 12, "window_minutes": 300},
                )
                self.assertIn("codex: ok (12% of 5h)", output)
                self.assertEqual((pool["used_percent"], pool["window"]), (12, "5h"))

    def test_codex_probe_reports_expired_window_as_reset(self):
        output, pool = self._probe_codex_windows(
            primary={"used_percent": 100, "window_minutes": 300, "resets_at": 1000},
        )
        self.assertIn("codex: ok (0% of reset)", output)
        self.assertEqual((pool["status"], pool["used_percent"], pool["window"]), ("ok", 0, "reset"))

    def test_codex_skips_expired_windows_without_usage(self):
        lockout = {
            "status": "exhausted",
            "exhausted_until": "2026-12-07T13:00:00+00:00",
            "status_note": "HTTP 429",
        }
        for primary in ({"resets_at": 1000}, {"resets_at": 1000, "used_percent": None}):
            with self.subTest(primary=primary):
                output, _ = self._probe_codex_windows(primary=primary)
                self.assertIn("unverified", output)
            with self.subTest(primary=primary, lockout=True):
                _, pool = self._probe_codex_windows(primary=primary, lockout=lockout)
                self.assertEqual({key: pool.get(key) for key in lockout}, lockout)

    def test_codex_expiry_takes_precedence_over_unreadable_window_fields(self):
        for fields in ({"used_percent": "invalid"}, {"window_minutes": []}):
            with self.subTest(fields=fields):
                output, pool = self._probe_codex_windows(
                    primary={"used_percent": 100, "resets_at": 1000, **fields},
                )
                self.assertIn("codex: ok (0% of reset)", output)
                self.assertEqual((pool["status"], pool["used_percent"], pool["window"]), ("ok", 0, "reset"))

    def test_codex_skips_non_object_log_line(self):
        output, pool = self._probe_codex_windows(
            preceding_lines=[json.dumps(["token_count", "rate_limits"])],
            primary={"used_percent": 12, "window_minutes": 300},
        )
        self.assertIn("codex: ok (12% of 5h)", output)
        self.assertEqual(pool["used_percent"], 12)

    def test_codex_skips_event_timestamp_outside_utc_range(self):
        output, _ = self._probe_codex_windows(
            timestamp="9999-12-31T23:59:59-12:00",
            primary={"used_percent": 12, "window_minutes": 300},
        )
        self.assertIn("unverified (no active rate-limit window", output)
        self.assertIn("action: ", output)

    def test_invalid_configured_group_is_reported_by_probe_and_check(self):
        cases = [
            ("used_percent", value, "used_percent must be a finite number")
            for value in ("invalid", "[1]", "[]", ".inf", "1" + "0" * 400)
        ] + [
            ("models", "[1]", "models must contain only strings"),
            ("name", "5", "name must be a string"),
        ]
        for field, value, message in cases:
            with self.subTest(field=field, value=value), tempfile.TemporaryDirectory() as tmp:
                assets = os.path.join(tmp, "assets.yaml")
                name = value if field == "name" else "Unobserved"
                extra = "" if field == "name" else f"        {field}: {value}\n"
                original = f"""providers:
  - id: antigravity
    probe: {{kind: antigravity, group: Sampled}}
    groups:
      - name: {name}
        status: low
{extra}"""
                _write(assets, original)
                sample = {"groups": [{
                    "name": "Sampled", "models": ["gemini-4-neon"], "used_percent": 20, "window": "5h",
                }]}
                with self.subTest(command="check"):
                    result = run_cli(ORCH, "check", "--assets", assets, "--catalog", CATALOG_PATH,
                                     cwd=tmp, capture_output=True, text=True)
                    self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                    self.assertIn(f"antigravity group {name}: {message}", result.stdout)
                with self.subTest(command="probe"):
                    with mock.patch.object(orch, "probe_antigravity", return_value=(sample, None)):
                        rc, output = _run(orch.probe, _probe(assets, provider="antigravity"))
                    self.assertEqual(rc, 1, output)
                    self.assertIn(f"antigravity group {name}: {message}", output)
                    self.assertIn("error:", output)
                    self.assertIn("action:", output)
                    with open(assets, encoding="utf-8") as fh:
                        self.assertEqual(fh.read(), original)
