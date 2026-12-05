from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import shlex
import subprocess
import tempfile
import unittest

from tests.test_orch import orch
from tools.behaviour import fixture_checkout, fixture_env


class ReviewBriefTests(unittest.TestCase):
    def render(self, rows=(), paths=(), base="a" * 40):
        return "\n".join(orch._review_brief_scope(base, "c" * 40, rows, paths, rows[-1] if rows else None))

    def test_new_item(self):
        self.assertIn("Full review", self.render())

    def test_delta_with_prior_report(self):
        previous = dict(base="a" * 40, head="b" * 40, run_id="round-1",
                        result="findings", report="https://example.org/findings")
        brief = self.render([previous])
        self.assertIn(previous["head"] + ".." + "c" * 40, brief)
        self.assertIn("Verify fixed", brief)
        self.assertIn(previous["report"], brief)

    def test_rebase(self):
        previous = dict(base="a" * 40, head="b" * 40, run_id="round-1", result="findings")
        brief = self.render([previous], base="d" * 40)
        self.assertIn(f"git range-diff {previous['base']}..{previous['head']} " + "d" * 40 + ".." + "c" * 40, brief)

    def test_legacy_ledger_fields_are_sanitized_and_summary_is_bounded(self):
        row = dict(run_id="bad\nid", result="findings", report="not a URL",
                   evidence=[23, "invalid pointer", "unit:failed"],
                   findings_summary="P2 file:1\x1b\n" + "é" * 4096 + "past limit")
        brief = "\n".join(orch._review_brief_scope("a" * 40, "b" * 40, [row], []))
        self.assertIn("Verify fixed (run unknown)", brief)
        self.assertIn("Evidence: unit:failed", brief)
        for invalid in ("\x1b", "bad", "invalid pointer", "not a URL", "past limit"):
            self.assertNotIn(invalid, brief)
        self.assertLessEqual(len(orch._review_findings_summary(row["findings_summary"]).encode()), 4096)

    def test_high_risk(self):
        rules = [{"kind": "glob", "value": "db/**"}, {"kind": "source", "value": "untouched.py"}]
        regular = {"README.md": ":100644 100644"}
        risky = {**regular, "db/schema.sql": ":100644 100644"}
        self.assertNotIn("High risk", self.render(paths=orch._review_risky_paths(regular, rules)))
        self.assertIn("High risk paths touched: db/schema.sql",
                      self.render(paths=orch._review_risky_paths(risky, rules)))


class ReviewBriefCommandTests(unittest.TestCase):
    def test_record_and_render_forge_brief(self):
        with tempfile.TemporaryDirectory(prefix="review brief ") as folder:
            root = Path(folder)
            checkout = root / "target clone"
            checkout.mkdir()
            env = fixture_env(root)
            base, old = fixture_checkout(checkout, env)

            def git(*args):
                return subprocess.check_output(["git", "-C", str(checkout), *args],
                                               text=True, env=env).strip()

            git("remote", "add", "origin", "https://github.com/example/target.git")
            (checkout / "changed file").write_text("updated\n")
            git("add", "changed file")
            git("commit", "-m", "follow-up")
            head = git("rev-parse", "HEAD")
            assets, ledger, state, findings = (root / name for name in
                                              ("assets.yaml", "ledger.jsonl", "forge.json", "findings.md"))
            assets.write_text("{}\n")
            findings.write_text("P2 changed file:1 — preserve the prior value.\x1b\n")
            ref = "github.com/example/target#12"
            def forge(tip, current):
                state.write_text(json.dumps(dict(repo="github.com/example/target", target=ref,
                                                 base=tip, base_ref="main", head=current)))

            forge(base, head)
            common = ["--assets", str(assets), "--ledger", str(ledger), "--ref", ref,
                      "--repo-dir", str(checkout)]

            def run(*argv, expected=0):
                args = orch.build_parser().parse_args([*argv, *common])
                output = io.StringIO()
                with redirect_stdout(output):
                    rc = (orch.review_round_cmd if argv[0] == "review-round" else orch.review_brief_cmd)(args)
                self.assertEqual(rc, expected, output.getvalue())
                return output.getvalue()

            run("review-round", "--run-id", "first", "--result", "findings", "--base", base,
                "--head", old, "--evidence", "unit:failed", "--findings-file", str(findings))
            brief = run("review-brief", "--forge-state", str(state), "--scratch", str(root))
            self.assertIn(f"Review exactly head {head} against merge base {base}", brief)
            self.assertIn(shlex.quote(str(checkout)), brief)
            self.assertIn("+pull/12/head:refs/heads/review-12-" + head[:12], brief)
            self.assertIn("worktree remove", brief)
            self.assertIn("branch -D", brief)
            self.assertIn("gh pr view 12", brief)
            self.assertIn(shlex.quote("--paths=changed file"), brief)
            self.assertIn(f"--delta-from {old}", brief)
            self.assertIn("P2 changed file:1 — preserve the prior value.", brief)
            self.assertNotIn("\x1b", brief)
            self.assertNotIn("Generality", brief)
            generic = run("review-brief", "--forge-state", str(state), "--adapter", "custom")
            self.assertNotIn("gh pr view", generic)
            self.assertIn(f"Read forge item {ref}", generic)

            missing = "f" * 40
            forge(base, missing)
            retry = run("review-brief", "--forge-state", str(state), expected=1)
            self.assertIn(f"run git -C {shlex.quote(str(checkout))} fetch -- origin main "
                          f"+pull/12/head:refs/heads/review-12-{missing[:12]}", retry)

            git("checkout", "-b", "updated-main", base)
            (checkout / "AGENTS.md").write_text("## Orchestration\n- Review: Check input compatibility.\n")
            git("add", "AGENTS.md")
            git("commit", "-m", "advance base")
            tip = git("rev-parse", "HEAD")
            git("cherry-pick", old)
            rebased = git("rev-parse", "HEAD")
            forge(tip, rebased)
            brief = run("review-brief", "--forge-state", str(state))
            self.assertIn(f"git range-diff {base}..{old} {tip}..{rebased}", brief)
            self.assertIn("Review policy: Check input compatibility.", brief)
            self.assertNotIn("--delta-from", brief)

            git("checkout", "--detach", head)
            git("merge", "--no-edit", tip)
            merged = git("rev-parse", "HEAD")
            forge(tip, merged)
            brief = run("review-brief", "--forge-state", str(state))
            self.assertIn(f"Delta review: {old}..{merged}", brief)
            self.assertNotIn("git range-diff", brief)
            self.assertNotIn(" --delta-from " + old, brief)
