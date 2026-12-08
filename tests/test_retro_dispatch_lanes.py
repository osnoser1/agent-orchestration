import json

from tests._isolation import isolate_module, run_cli
from tests._orch_test_support import CLI_NOW, ORCH, _OrchCliFixture

setUpModule = isolate_module


class TestRetroDispatchLanes(_OrchCliFixture):
    def policy(self, rules, verifier="make verify-retro", ref="#21"):
        declaration = json.dumps(rules) if not isinstance(rules, str) else rules
        text = f"## Orchestration\n- Repo-name: demo-app\n- Retro lanes: {declaration}\n"
        if verifier is not None:
            text += f"- Retro land: {verifier}\n"
        (self.root / "AGENTS.md").write_text(text, encoding="utf-8")
        return ("retro-check", "--repo", "demo-app", "--dispatch", ref)

    def rejected_dispatch(self, *args):
        result = run_cli(ORCH, *args, "--assets", str(self.assets), "--ledger", str(self.ledger),
                         "--now", CLI_NOW, cwd=self.root, capture_output=True, text=True)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertNotIn("Traceback", result.stdout + result.stderr)
        self.assertEqual(self.rows(), [])
        return result.stdout

    def test_glob_matching(self):
        args = self.policy({"src/*.py": "direct", "docs/**/guide.md": "direct"})
        for path, lane in (
            (r".\src\change.py", "direct"),
            ("./src//./change.py", "direct"),
            ("src/nested/change.py", "reviewed-pr"),
            ("docs/guide.md", "direct"),
            ("docs/nested/guide.md", "direct"),
        ):
            with self.subTest(path=path):
                self.assertIn(f"lane {lane}", self.cli(*args, "--paths", path))
        self.assertIn("run `make verify-retro` on the final revision", self.cli(*args, "--paths", "docs/guide.md"))

    def test_most_restrictive_match_wins(self):
        args = self.policy({"src/**": "direct", "src/api.py": "reviewed-pr", "security/**": "owner-decision"})
        reviewed = self.cli(*args, "--paths", "src/api.py")
        self.assertIn("lane reviewed-pr; obtain a clean cross-family review", reviewed)
        for paths in (("security/rules.json", "src/api.py"), ("src/api.py", "security/rules.json")):
            with self.subTest(paths=paths):
                held = self.cli(*args, "--paths", *paths)
                self.assertIn("action: hold #21", held)
                self.assertIn("lane owner-decision; obtain the owner's decision", held)

    def test_builtin_default_lane(self):
        self.assertIn("lane reviewed-pr", self.cli(*self.policy({})))

    def test_preference_sets_default_lane(self):
        self.write_assets("  retro: {default_lane: direct}\n")
        self.assertIn("lane direct", self.cli(*self.policy({})))

    def test_repository_default_overrides_preference(self):
        self.write_assets("  retro: {default_lane: direct}\n")
        self.assertIn("lane owner-decision", self.cli(*self.policy({"default": "owner-decision"})))

    def test_no_policy_preserves_base_output(self):
        (self.root / "AGENTS.md").unlink()
        self.write_assets("  retro: {default_lane: direct}\n")
        args = ("retro-check", "--repo", "demo-app", "--dispatch", "#21")
        self.assertEqual(
            self.cli(*args),
            "groups: 0 retro group(s) filed or dispatched for demo-app in the last 24 h (cap 3)\n"
            "action: dispatch #21 (1/3 for demo-app in 24 h) through Steps 2-5 with its lane (references/improvement.md)\n",
        )

    def test_malformed_retro_policy_is_actionable(self):
        for rules, verifier, invalid_key in (
            ({"src/**": ["direct"]}, "make verify", "Retro lanes"),
            ({"[z-a]": "direct"}, "make verify", "Retro lanes"),
            ('{"**": "owner-decision", "**": "direct"}', "make verify", "Retro lanes"),
            ({"default": "unreviewed"}, "make verify", "Retro lanes"),
            ({}, "`make 'unterminated`", "Retro land"),
        ):
            with self.subTest(rules=rules, verifier=verifier):
                args = self.policy(rules, verifier)
                policy = self.cli("policy", "--check", want=1, flags=("--assets", str(self.assets)))
                self.assertIn(f"error: {invalid_key}: invalid value", policy)
                out = self.rejected_dispatch(*args, "--paths", "src/main.py")
                self.assertIn(f"error: invalid retro policy in AGENTS.md ({invalid_key})", out)
                self.assertIn("action: fix the retro policy and run orch.py policy --check --repo", out)

    def test_malformed_retro_declaration_is_actionable(self):
        args = self.policy({})
        policy = self.root / "AGENTS.md"
        policy.write_text(policy.read_text(encoding="utf-8").replace("- Retro lanes:", "+ Retro lanes:"), encoding="utf-8")
        out = self.rejected_dispatch(*args)
        self.assertIn("error: invalid retro policy in AGENTS.md (Retro lanes)", out)
        self.assertIn("action: fix the retro policy and run orch.py policy --check --repo", out)

    def test_uses_issue_files_only_as_fallback(self):
        args = self.policy({"deploy/**": "owner-decision", "docs/**": "direct"})
        body = self.root / "issue.md"
        body.write_text("# Finding\n## Files\n- `docs/setup guide.md` — update instructions\n"
                        "```markdown\n- deploy/example.yml\n```\n"
                        "## Evidence\n- deploy/production.yml\n", encoding="utf-8")
        self.assertIn("lane direct", self.cli(*args, "--issue-body", str(body)))
        self.assertIn("lane owner-decision", self.cli(*args, "--issue-body", str(body), "--paths", "deploy/prod.yml"))

    def test_unknown_paths_prompt_for_scope_when_rules_need_it(self):
        args = self.policy({"deploy/**": "owner-decision"})
        out = self.cli(*args, want=1)
        self.assertIn("action: identify the finding's paths and rerun", out)
        self.assertIn("--paths <path...>", out)
        self.assertEqual(self.rows(), [])
        self.assertIn("lane reviewed-pr", self.cli(*args, "--paths"))

    def test_missing_verifier_requires_policy_edit_before_landing(self):
        args = self.policy({"default": "direct"}, verifier=None)
        self.assertIn("lane direct; add Retro land to the repo policy and run orch.py policy --check", self.cli(*args))

    def test_malformed_preference_requires_edit_unless_policy_overrides(self):
        for invalid in ("[direct]", "null"):
            with self.subTest(invalid=invalid):
                self.write_assets(f"  retro: {{default_lane: {invalid}}}\n")
                out = self.rejected_dispatch(*self.policy({}))
                self.assertIn("error: invalid preferences.retro.default_lane", out)
                self.assertIn("action: fix preferences.retro.default_lane and run orch.py check", out)
                self.assertIn("preferences.retro.default_lane: expected",
                              self.cli("check", want=1, flags=("--assets", str(self.assets), "--now", CLI_NOW)))
                self.assertIn("lane reviewed-pr", self.cli(*self.policy({"default": "reviewed-pr"}, ref=f"retro-{invalid}")))
                self.ledger.unlink()

    def test_malformed_retro_preference_namespace(self):
        self.write_assets("  retro: []\n")
        out = self.rejected_dispatch(*self.policy({}))
        self.assertIn("error: invalid preferences.retro.default_lane", out)
        self.assertIn("action: fix preferences.retro.default_lane and run orch.py check", out)
