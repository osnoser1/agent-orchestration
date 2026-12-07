import json
import stat
import unittest

from tests._isolation import isolate_module
from tests.test_gate_telemetry import END, START, GateTelemetryFixture

setUpModule = isolate_module


class TestGateState(GateTelemetryFixture, unittest.TestCase):
    def test_changed_inputs_append_a_new_hold_row(self):
        self.assets.write_text("preferences: {new_conversations: ask}\n")
        command = ("surface", "--phases", "9")
        self.cli(*command, rc=3)
        self.cli(*command, now=END, rc=3)
        self.cli(*command, "--stacked", now=END, rc=3)

        self.assertEqual(self.gate_reasons("surface"), ["conversation-approval"] * 2)

    def test_gate_index_is_private_and_rejects_bad_followup_digests(self):
        command = ("prod-check", "--target", "prod.example")
        self.cli(*command, rc=3)
        self.assertEqual(stat.S_IMODE(self.index.stat().st_mode), 0o600)
        index = json.loads(self.index.read_text())
        entry, = index.values()
        entry["followups"] = ["short"]
        self.index.write_text(json.dumps(index))

        self.assertIn("note: invalid gate index entries ignored", self.cli(*command, now=END, rc=3))

    def test_history_since_includes_a_hold_at_the_boundary(self):
        command = ("prod-check", "--target", "prod.example")
        self.cli(*command, rc=3)
        self.cli(*command, "--landed", now=END)

        history = self.cli("history", "--gates", "--since", START, now=END)
        self.assertIn("prod-check: holds 1, auto-resolved 1", history)
        self.assertEqual(history, self.cli("history", "--gates", now=END))
