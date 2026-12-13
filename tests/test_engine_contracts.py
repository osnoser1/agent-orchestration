"""Verify shared wire and parity fixtures against the Python reference implementation."""

from argparse import Namespace
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import shlex
from unittest import TestCase
from unittest.mock import patch

from tests._isolation import isolate_module
from tests._orch_test_support import orch


setUpModule = isolate_module
CONTRACTS = Path(__file__).resolve().parents[1] / "engine" / "contracts"


def read_fixture(name):
    return json.loads((CONTRACTS / f"{name}.json").read_text(encoding="utf-8"))


def wire_reference():
    structured = orch._sibling_module("orch_json")
    dispatcher = orch.command_dispatcher()
    page = structured.board_output(Namespace(cmd="board"), {
        "decision": "ok: plans", "notes": ["café"], "plans": [{"plan": "a"}, {"plan": "b", "note": "é" * 8192}],
    })
    cases = [
        {"jsonrpc": "2.0", "id": "severity", "method": "query", "params": {"command": "severity"}},
        {"jsonrpc": "2.0", "id": 1, "method": "query", "params": {"command": "item", "argv": ["a", "b"]}},
        {"jsonrpc": "2.0", "id": None, "method": "mutate", "params": {"command": "log", "argv": False}},
        {"jsonrpc": "2.0", "method": "missing"},
        [],
        [{}, {"jsonrpc": "2.0", "id": 0, "method": "missing"}, {"jsonrpc": "2.0", "method": "missing"}],
    ]
    # Use the real dispatcher and structured result path, with deterministic handlers.
    query = {"jsonrpc": "2.0", "id": "board", "method": "query",
             "params": {"command": "board", "argv": ["--json"]}}

    def run_board(_):
        print(page, end="")
        return 0

    replies = [{"request": request, "response": dispatcher.dispatch(request)} for request in cases]
    with patch.object(dispatcher, "run", side_effect=run_board):
        replies.append({"encoder_only": True, "request": query, "response": dispatcher.dispatch(query)})
    return {"byte_budget": structured.DEFAULT_LIMIT, "page_stdout": page, "rpc": replies}


def event_reference():
    # Proposed domain events use the ledger's Python wire encoder. The
    # fixture version is synthetic so a release does not rewrite the golden.
    examples = {
        "SelectClaimed": dict(ref="#42", run_id="run-1", provider="demo", model="model-a"),
        "RunCompleted": dict(ref="#42", run_id="run-1", outcome="ok"),
        "ReviewRoundRecorded": dict(ref="#42", run_id="run-2", result="clean"),
        "GateEvaluated": dict(ref="demo/app/#42", gate="land-check", reason="checks passed"),
        "PlanItemTransitioned": dict(plan="release", item="review", previous="pending", state="done"),
        "FrictionObserved": dict(ref="#42", category="navigation", severity="P2", note="Revisión"),
        "OwnerDecisionRecorded": dict(plan="release", item="review", text="Continúa"),
        "QuotaSampled": dict(provider="demo", scope="short", state="available"),
    }
    with patch.object(orch._ledger, "installed_skill_version", return_value="1.2.3"):
        return [
            orch._ledger._encode_event(dict(schema=1, event=kind, ts="2026-01-02T03:04:05+00:00", data=data))
            for kind, data in examples.items()
        ]


def parity_reference():
    regex_cases = [
        (r"\A-----BEGIN PRIVATE KEY-----\n[^\n]+\n-----END PRIVATE KEY-----\Z",
         ["-----BEGIN PRIVATE KEY-----\nabc", "-----BEGIN PRIVATE KEY-----\nabc\n",
          "-----BEGIN PRIVATE KEY-----\nabc\n-----END PRIVATE KEY-----",
          "-----BEGIN PRIVATE KEY-----\nabc\n-----END PRIVATE KEY-----\n"]),
        (r"\A(?P<quote>[\"'])(?P<value>[\w-]+)(?P=quote)\Z", ["'ñ-2'", '"a"', '"a\'', "ñ"]),
        (r"\A\b\w+\b\s\d+\Z", ["Éclair\x1c٣", "雪 ۰", "e\u0301 1", "abc ²"]),
        (r"a.$", ["a\rb", "a\r\n", "ab\n", "a\n"]),
        (orch._glob_re(".github/workflows/**").pattern,
         [".github/workflows/ci.yml", ".github/workflows/sub/a.yml", ".github/workflows-extra/ci.yml"]),
        (orch._glob_re("ch[a-z]/[!ab].py").pattern, ["chc/c.py", "cha/a.py", "chc/-.py"]),
        (orch._glob_re('dash-name/"new".md').pattern, ['dash-name/"new".md', 'dash-name/"new".md/sub']),
    ]
    quote_cases = ["", "normal/path", "a'b", "a\r\n\t", "🧪", "# comment"]
    split_cases = ["a '' foo\"bar\" 'two words'", "'a'\"'\"'b'", r'"\$ \" \\ \q" #', "á\u00a0b", "a\\\nb"]
    date_cases = [
        ("2024-02-29", 330), ("2023-02-29", 0), ("0001-01-01", 0), ("1970-01-01T00:00:00Z", 60),
        ("1969-12-31T23:59:59.999999999Z", 0), ("2000-02-29 01:02:03,123456-04:30", 0),
        ("2024-03-01T19:20", -240), ("2024-01-01T25:00Z", 0),
    ]
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)

    def micros(text, offset):
        parsed = orch.parse_time(text, epoch.astimezone(timezone(timedelta(minutes=offset))))
        if parsed is None:
            return None
        delta = parsed - epoch
        return str((delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds)

    numbers = [("2.675", 2), ("1.125", 2), ("1.375", 2), ("-0.0001", 2), ("-0.0", 2), ("1e21", 1),
               ("5e-324", 323), ("150", -2), ("250", -2), ("-250", -2), ("-1.5", 0), ("-2.5", 0)]
    keys = [["10", 1], ["2", 2], ["accent", "café🧪\x7f"], ["small", 1e-7], ["big", 9007199254740993]]
    return {
        "regex": [{"pattern": pattern, "samples": [[text, bool(re.search(pattern, text))] for text in cases]}
                  for pattern, cases in regex_cases],
        "quote": [[text, shlex.quote(text)] for text in quote_cases],
        "split": [[text, shlex.split(text)] for text in split_cases],
        "date": [[text, offset, micros(text, offset)] for text, offset in date_cases],
        "numeric": [[text, digits, repr(round(float(text), digits)),
                     format(float(text), f".{digits}f") if digits >= 0 else None] for text, digits in numbers],
        "json": {"inputs": [[key, str(val) if key == "big" else val] for key, val in keys],
                 "ascii": json.dumps(dict(keys)), "utf8": json.dumps(dict(keys), ensure_ascii=False, separators=(",", ":"))},
    }


class TestEngineContracts(TestCase):
    def test_wire_reference(self):
        self.assertEqual(read_fixture("wire-v1"), wire_reference())

    def test_event_reference(self):
        self.assertEqual(read_fixture("events-v1"), event_reference())

    def test_hazard_reference(self):
        self.assertEqual(read_fixture("parity"), parity_reference())


def write_fixture(name, value):
    (CONTRACTS / f"{name}.json").write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


if __name__ == "__main__":
    isolate_module()
    try:
        write_fixture("wire-v1", wire_reference())
        write_fixture("parity", parity_reference())
        write_fixture("events-v1", event_reference())
    finally:
        import unittest

        unittest.doModuleCleanups()
