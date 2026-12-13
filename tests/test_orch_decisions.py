import json
import shlex

from tests._isolation import isolate_module
from tests._orch_test_support import CLI_NOW, _hours_ago, _OrchCliFixture

setUpModule = isolate_module

TABLE = "| ID | Item | State | Needs owner | PR / issue | Decisions |\n|---|---|---|---|---|---|\n"


class TestDecisionCli(_OrchCliFixture):
    SELECT = ("select", "--complexity", "standard", "--risk", "low", "--available", "codex:gpt-6-2-sol")

    def plan(self, name, *rows, owner="owner-a", closed=False):
        head = "## Current state\n" + (f"- Owner thread: {owner}\n" if owner else "")
        if closed:
            head += "<!-- orch:closed 2026-11-01 -->\n"
        path = self.plans / f"{name}.md"
        path.write_text(head + TABLE + "".join(rows), encoding="utf-8")
        return path

    @staticmethod
    def row(ident="task", needs="yes: When?", decisions="", state="pending"):
        return f"| {ident} | Task | {state} | {needs} | acme/app#12 | {decisions} |\n"

    @staticmethod
    def answer(text="Tomorrow", question="When?"):
        return json.dumps([{"at": _hours_ago(1), "text": text, "source": None, "question": question}])

    def board_cli(self, *args, **kw):
        return self.cli(*args, flags=("--assets", str(self.assets), "--plans-dir", str(self.plans), "--now", CLI_NOW), **kw)

    def select(self, plan=True):
        ref = ("--plan", "sample", "--ref", "task") if plan else ("--ref", "acme/app#12")
        return self.board_cli(*self.SELECT, *ref)

    def test_ack_report_has_no_board_hint(self):
        self.write_assets("  report_acks: true\n")
        out = self.cli("report", "--event", "e1", "--kind", "ack")
        self.assertIn("report once in", out)
        self.assertNotIn("board --mine", out)

    def test_duplicate_item_ids_never_answer(self):
        self.plan("sample", self.row())
        self.plan("other", self.row(needs="no", decisions=self.answer()), self.row(needs="no"))
        self.assertNotIn("owner answer:", self.select())

    def test_an_open_question_lists_itself_once(self):
        self.plan("sample", self.row())
        item = json.loads(self.board_cli("board", "--json"))["data"]["plans"][0]["items"][0]
        self.assertEqual([(entry["plan"], entry["item"]) for entry in item["decision_plans"]], [("sample", "task")])

    def test_answer_to_another_question_is_only_a_note(self):
        self.plan("sample", self.row())
        self.plan("other", self.row(needs="no", decisions=self.answer(question="Merge?")))
        out = self.select()
        self.assertNotIn("owner answer:", out)
        self.assertIn("note: earlier decision", out)

    def test_answer_on_another_item_id_is_not_reused(self):
        self.plan("sample", self.row())
        self.plan("other", self.row("copy", needs="no", decisions=self.answer()))
        self.assertNotIn("owner answer:", self.select())

    def test_conflicting_latest_answers_are_not_reused(self):
        self.plan("sample", self.row())
        self.plan("one", self.row(needs="no", decisions=self.answer("Yes")))
        self.plan("two", self.row(needs="no", decisions=self.answer("No")))
        self.assertNotIn("owner answer:", self.select())

    def test_closed_plans_do_not_make_a_ref_ambiguous(self):
        self.plan("sample", self.row())
        self.plan("answered", self.row(needs="no", decisions=self.answer()))
        self.plan("old", self.row(), closed=True)
        self.assertIn("owner answer: Tomorrow", self.select(plan=False))

    def test_a_ref_open_in_two_plans_is_not_guessed(self):
        self.plan("sample", self.row())
        self.plan("second", self.row())
        self.plan("answered", self.row(needs="no", decisions=self.answer()))
        self.assertNotIn("owner answer:", self.select(plan=False))

    def suggested(self):
        self.plan("sample", self.row())
        self.plan("other", self.row(needs="no", decisions=self.answer()))
        line = next(ln for ln in self.board_cli(*self.SELECT, "--plan", "sample", "--ref", "task", "--full").splitlines()
                    if ln.startswith("apply: "))
        argv = shlex.split(line)
        return argv[argv.index("--reuse") + 1]

    def test_missing_current_state_names_the_required_plan_edit(self):
        path = self.plan("sample", self.row())
        before = path.read_text(encoding="utf-8").replace("## Current state", "## Background")
        path.write_text(before, encoding="utf-8")
        for decision in ("Yes", "--reject"):
            with self.subTest(decision=decision):
                out = self.decide("sample", "task", decision, want=1)
                self.assertEqual(out.splitlines(), [
                    "error: plan sample.md has no Current state section",
                    "action: add a ## Current state section with the Items table to sample.md and rerun decide",
                ])
        self.assertEqual(path.read_text(encoding="utf-8"), before)

    def test_reuse_requires_the_suggested_key(self):
        self.suggested()
        out = self.decide("sample", "task", "Tomorrow", "--reuse", "0" * 64, want=1)
        self.assertEqual(out.splitlines()[-1], "action: review the current owner question; the suggested answer is no longer current")

    def test_reuse_requires_the_suggested_text(self):
        key = self.suggested()
        out = self.decide("sample", "task", "Never", "--reuse", key, want=1)
        self.assertEqual(out.splitlines()[-1], "action: review the current owner question; the suggested answer is no longer current")

    def decide(self, *args, **kw):
        return self.board_cli("decide", *args, **kw)

    def gate_reasons(self):
        path = self.assets.with_name("ledger.jsonl")
        return [json.loads(ln)["reason"] for ln in path.read_text(encoding="utf-8").splitlines()]

    def test_gate_hold_names_the_missing_owner(self):
        self.plan("sample", self.row(), owner=None)
        self.decide("sample", "task", "Yes")
        self.assertEqual(self.gate_reasons(), ["decision-owner"])

    def test_unsaved_decision_is_still_sent_to_its_own_source(self):
        self.plan("sample", self.row())
        out = self.decide("sample", "nope", "Yes", "--source", "owner-a", want=1)
        self.assertIn("send the message above to owner-a", out)

    def test_second_reject_keeps_the_first(self):
        self.plan("sample", self.row())
        other = self.plan("other", self.row(needs="no", decisions=self.answer("Yes")))
        self.decide("sample", "task", "--reject")
        other.write_text(other.read_text(encoding="utf-8").replace('"Yes"', '"No"'), encoding="utf-8")
        self.decide("sample", "task", "--reject")
        other.write_text(other.read_text(encoding="utf-8").replace('"No"', '"Yes"'), encoding="utf-8")
        self.assertNotIn("owner answer:", self.select())

    def test_closed_plan_is_not_rewritten(self):
        path = self.plan("sample", self.row(), closed=True)
        before = path.read_text(encoding="utf-8")
        self.assertIn("use an open plan", self.decide("sample", "task", "Yes", want=1))
        self.assertEqual(path.read_text(encoding="utf-8"), before)

    def test_reject_needs_an_open_question(self):
        self.plan("sample", self.row(needs="no"))
        out = self.decide("sample", "task", "--reject", want=1)
        self.assertIn("reject advice on an item with an open owner question", out)
