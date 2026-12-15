import json
import os
import shlex
import subprocess
import unittest
from unittest import mock

from tests._isolation import isolate_module, run_cli
from tests._orch_test_support import CLI_NOW, ORCH, REPO_ROOT, _hours_ago, _OrchCliFixture, orch

from tests.test_orch_retro import filing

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

    def test_auto_activating_class_raises_only_live_paths(self):
        args = self.policy({"default": "direct", ".husky/admin": "owner-decision"})
        policy = self.root / "AGENTS.md"
        policy.write_text(policy.read_text() + "- High risk: class:auto-activating\n")
        for path, lane in ((".github/workflows/ci-test.yml", "reviewed-pr"), (".husky/test_hook", "reviewed-pr"),
                           (".claude/hooks/test_guard.py", "reviewed-pr"), ("lefthook-test.yml", "reviewed-pr"),
                           (".codex/docs/usage.md", "direct"), (".pi/tests/helper.ts", "direct"),
                           (".husky/admin", "owner-decision")):
            with self.subTest(path=path):
                self.assertIn(f"lane {lane}", self.cli(*args, "--paths", path))

    def test_glob_matching_is_case_sensitive(self):
        args = self.policy({"default": "owner-decision", "src/**": "direct"})
        self.assertIn("lane direct", self.cli(*args, "--paths", "src/file.py"))
        self.assertIn("lane owner-decision", self.cli(*args, "--paths", "Src/file.py"))

    def test_most_restrictive_match_wins(self):
        args = self.policy({"src/**": "direct", "src/api.py": "reviewed-pr", "security/**": "owner-decision"})
        reviewed = self.cli(*args, "--paths", "src/api.py")
        self.assertIn("lane reviewed-pr; obtain a clean cross-family review", reviewed)
        for paths in (("security/rules.json", "src/api.py"), ("src/api.py", "security/rules.json")):
            with self.subTest(paths=paths):
                held = self.cli(*args, "--paths", *paths)
                self.assertIn("action: hold #21", held)
                self.assertIn("lane owner-decision; obtain the owner's decision", held)

    def test_unmatched_path_keeps_its_default_in_a_mixed_dispatch(self):
        args = self.policy({"default": "owner-decision", "docs/**": "direct"})
        self.assertIn("lane direct", self.cli(*args, "--paths", "docs/a.md"))
        self.assertIn("lane owner-decision", self.cli(*args, "--paths", "src/auth/token.py"))
        self.assertIn("lane owner-decision", self.cli(*args, "--paths", "docs/a.md", "src/auth/token.py"))

    def test_regular_files_do_not_match_descendant_globs(self):
        for path, glob, rule, default in (
            ("scripts/deploy.sh", "**/*.md", "direct", "owner-decision"),
            ("src/auth/token.py", "src/**/*.md", "direct", "owner-decision"),
            ("deploy.sh", "*/README.md", "direct", "owner-decision"),
            ("README.md", "**/*.sql", "owner-decision", "direct"),
        ):
            with self.subTest(path=path, glob=glob):
                file = self.root / path
                file.parent.mkdir(parents=True, exist_ok=True)
                file.touch()
                args = self.policy({"default": default, glob: rule})
                self.assertIn(f"lane {default}", self.cli(*args, "--paths", path))

    def test_directory_expansion_only_raises_its_lane(self):
        (self.root / "src").mkdir()
        args = self.policy({"default": "owner-decision", "src/**/*.md": "direct"})
        self.assertIn("lane owner-decision", self.cli(*args, "--paths", "src"))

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
            "groups: 0 retro group(s) counted toward the dispatch cap for demo-app in the last 24 h (cap 3)\n"
            "action: dispatch #21 (1/3 for demo-app in 24 h) through Steps 2-5 with its lane (references/improvement.md)\n",
        )

    def test_malformed_retro_policy_is_actionable(self):
        for rules, verifier, invalid_key in (
            ({"src/**": ["direct"]}, "make verify", "Retro lanes"),
            ({"[z-a]": "direct"}, "make verify", "Retro lanes"),
            ({"../other/**": "direct"}, "make verify", "Retro lanes"),
            ({"/etc/**": "direct"}, "make verify", "Retro lanes"),
            ('{"**": "owner-decision", "**": "direct"}', "make verify", "Retro lanes"),
            ({"default": "unreviewed"}, "make verify", "Retro lanes"),
            ({}, "`make 'unterminated`", "Retro land"),
            ({}, "Run `make verify` on the PR head", "Retro land"),
            ({}, "`make verify` on the PR head", "Retro land"),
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

    def test_malformed_preference_requires_edit_even_when_policy_overrides(self):
        for invalid in ("[direct]", "null"):
            with self.subTest(invalid=invalid):
                self.write_assets(f"  retro: {{default_lane: {invalid}}}\n")
                for lanes in ({}, {"default": "reviewed-pr"}):
                    out = self.rejected_dispatch(*self.policy(lanes))
                    self.assertIn("action: fix preferences.retro.default_lane in", out)
                    self.assertIn("and run orch.py check", out)
                self.assertIn("fix preferences.retro.default_lane in",
                              self.cli("check", want=1, flags=("--assets", str(self.assets), "--now", CLI_NOW)))

    def test_malformed_retro_preference_namespace(self):
        self.write_assets("  retro: []\n")
        out = self.rejected_dispatch(*self.policy({}))
        self.assertIn("action: write preferences.retro as a map", out)
        self.assertIn("and run orch.py check", out)

    def test_legacy_verifier_text_and_layout_remain_valid(self):
        policy = self.root / "AGENTS.md"
        policy.write_text(
            "## Orchestration\nRetro land: see the legacy instructions\n"
            "- Repo-name: demo-app\n- Retro land: Run `make retro-verify` on the PR head\n"
            "  Retro land: include the resulting lane in the report\n", encoding="utf-8",
        )
        self.assertIn("Run `make retro-verify` on the PR head Retro land:", self.cli(
            "policy", "--check", "--full", flags=("--assets", str(self.assets)),
        ))
        self.assertIn("Steps 2-5", self.cli("retro-check", "--repo", "demo-app", "--dispatch", "#21"))
        self.assertIn("apply the repository workflow", self.cli(
            "prod-check", "--target", "local/demo", flags=("--assets", str(self.assets), "--now", CLI_NOW),
        ))
        self.git("init", "-q")
        base = self.commit_policy()
        self.git("update-ref", "refs/remotes/origin/main", base)
        self.git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        self.assertIn("action: land now", self.cli("land-check", "--ref", "PR-21", "--risk", "low"))

    def test_high_risk_paths_raise_the_lane_floor(self):
        args = self.policy({"default": "direct", ".github/**": "direct"})
        with (self.root / "AGENTS.md").open("a", encoding="utf-8") as policy:
            policy.write("- High risk: migrations/**; .github/workflows/**; source:scripts/auth.ts\n")
        (self.root / "scripts").mkdir()
        for path in ("migrations/001.sql", ".github/workflows/ci.yml", "scripts/auth.ts", "scripts"):
            with self.subTest(path=path):
                self.assertIn("lane reviewed-pr", self.cli(*args, "--paths", path))
        self.assertIn("lane direct", self.cli(*args, "--paths", "src/orders.py"))

    def test_invalid_high_risk_policy_refuses_dispatch(self):
        for declaration in ("- High risk: /absolute/**", "- High risk: [z-a]", "+ High risk: migrations/**",
                            "  High risk: migrations/**", "  - High risk: migrations/**", "High risk: migrations/**"):
            with self.subTest(declaration=declaration):
                args = self.policy({"default": "direct"})
                with (self.root / "AGENTS.md").open("a", encoding="utf-8") as policy:
                    policy.write(declaration + "\n")
                out = self.rejected_dispatch(*args, "--paths", "src/orders.py")
                self.assertIn("error: invalid retro policy in AGENTS.md (High risk)", out)

    def test_ambiguous_files_require_explicit_paths_without_counting(self):
        args = self.policy({"default": "direct", "tools/pinned-rules.json": "owner-decision"})
        body = self.root / "issue.md"
        for malformed in (
            "- tools/pinned-rules.json — relax a rule",
            "- `docs/a.md`, `.github/workflows/ci.yml`",
            "- Update `tools/pinned-rules.json`",
            '- "tools/pinned-rules.json"',
            "- (tools/pinned-rules.json)",
            "## Evidence\n- logs\n## Files\n- tools/pinned-rules.json",
            "- **tools/pinned-rules.json**",
            "- __tools/pinned-rules.json__",
            "- [rules](tools/pinned-rules.json)",
            "```text\ntools/pinned-rules.json\n```",
            "    tools/pinned-rules.json",
        ):
            with self.subTest(malformed=malformed):
                body.write_text(f"## Files\n- docs/a.md\n{malformed}\n", encoding="utf-8")
                out = self.rejected_dispatch(*args, "--issue-body", str(body))
                self.assertIn("error: ambiguous Files", out)
                self.assertIn("--paths <path...>", out)

    def test_html_comments_do_not_shadow_files(self):
        args = self.policy({"default": "direct", "tools/pinned-rules.json": "owner-decision"})
        body = self.root / "issue.md"
        body.write_text("<!--\n## Files\n- docs/a.md\n-->\n## Summary\n"
                        "## Files ##\n<!-- Describe files. -->\n- tools/pinned-rules.json\n", encoding="utf-8")
        self.assertIn("lane owner-decision", self.cli(*args, "--issue-body", str(body)))

    def test_comment_marker_in_inline_code_preserves_following_bullets(self):
        args = self.policy({"default": "direct", "tools/pinned-rules.json": "owner-decision"})
        body = self.root / "issue.md"
        for sample in ("Keep `<!--` literal.\n", "```<!--```\n", "```text\n<!--\n```\n"):
            with self.subTest(sample=sample):
                body.write_text(f"## Summary\n{sample}## Files\n- docs/a.md\n"
                                "- tools/pinned-rules.json\n", encoding="utf-8")
                self.assertIn("lane owner-decision", self.cli(*args, "--issue-body", str(body)))

    def test_multiline_inline_comment_cannot_consume_following_bullets(self):
        args = self.policy({"default": "direct", "tools/pinned-rules.json": "owner-decision"})
        body = self.root / "issue.md"
        body.write_text("## Files\n- `docs/a.md` — sample <!--\n- tools/pinned-rules.json\n-->\n",
                        encoding="utf-8")
        self.assertIn("error: ambiguous Files", self.rejected_dispatch(*args, "--issue-body", str(body)))

    def test_long_whitespace_in_code_bullet_respects_a_time_bound(self):
        args = self.policy({"default": "direct"})
        body = self.root / "issue.md"
        body.write_text("## Files\n- `docs/a.md` —" + " " * 65_536 + "extra `code`\n", encoding="utf-8")
        result = run_cli(ORCH, *args, "--issue-body", str(body), "--assets", str(self.assets),
                         "--ledger", str(self.ledger), "--now", CLI_NOW,
                         cwd=self.root, capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("error: ambiguous Files", result.stdout)

    def test_long_whitespace_in_headings_respects_a_time_bound(self):
        args = self.policy({"default": "direct", "tools/pinned-rules.json": "owner-decision"})
        body = self.root / "issue.md"
        body.write_text("## Summary" + " " * 4096 + "x\n## Files\n- tools/pinned-rules.json\n", encoding="utf-8")
        result = run_cli(ORCH, *args, "--issue-body", str(body), "--assets", str(self.assets),
                         "--ledger", str(self.ledger), "--now", CLI_NOW,
                         cwd=self.root, capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("lane owner-decision", result.stdout)

    def test_directory_paths_cover_descendant_rules(self):
        args = self.policy({"default": "direct", ".github/workflows/**": "owner-decision",
                            "tools/pinned-rules.json": "reviewed-pr"})
        (self.root / ".github/workflows").mkdir(parents=True)
        (self.root / "tools").mkdir()
        for path, lane in ((".github/workflows", "owner-decision"), (".github/workflows/", "owner-decision"),
                           ("tools/", "reviewed-pr"), ("tools", "reviewed-pr")):
            with self.subTest(path=path):
                self.assertIn(f"lane {lane}", self.cli(*args, "--paths", path))

    def test_directory_retains_default_for_uncovered_descendants(self):
        (self.root / "src").mkdir()
        args = self.policy({"default": "owner-decision", "*": "direct"})
        self.assertIn("lane owner-decision", self.cli(*args, "--paths", "src"))

    def test_directory_retains_default_with_a_single_level_glob(self):
        args = self.policy({"default": "owner-decision", "src/*": "direct"})
        self.assertIn("lane owner-decision", self.cli(*args, "--paths", "src/"))

    def test_fully_covered_directory_can_use_a_laxer_rule(self):
        self.git("init", "-q")
        (self.root / "src/nested").mkdir(parents=True)
        for glob in ("src", "src/", "src/**", "*/**", "**"):
            with self.subTest(glob=glob):
                args = self.policy({"default": "owner-decision", glob: "direct"})
                self.assertIn("lane direct", self.cli(*args, "--paths", "src/nested/"))

    def test_gitlink_dispatch_preserves_the_entry_lane(self):
        args = self.policy({"default": "owner-decision", "vendor/**": "direct"})
        self.git("init", "-q")
        base = self.commit_policy()
        self.git("update-index", "--add", "--cacheinfo", f"160000,{base},vendor")
        (self.root / "vendor").mkdir()
        for path in ("vendor", "vendor/"):
            with self.subTest(path=path):
                out = self.cli(*args, "--paths", path)
                self.assertIn("action: hold #21", out)
                self.assertIn("lane owner-decision", out)

    def test_trailing_slash_preserves_the_entry_lane_for_non_directories(self):
        args = self.policy({"default": "owner-decision", "vendor*/**": "direct"})
        (self.root / "target").mkdir()
        (self.root / "vendor-link").symlink_to("target", target_is_directory=True)
        (self.root / "vendor-file").touch()
        for path in ("vendor-link/", "vendor-file/", "vendor-absent/"):
            with self.subTest(path=path):
                out = self.cli(*args, "--paths", path)
                self.assertIn("action: hold #21", out)
                self.assertIn("lane owner-decision", out)

    def test_directory_below_a_symlink_preserves_the_entry_lane(self):
        self.git("init", "-q")
        (self.root / "real" / "nested" / "inner").mkdir(parents=True)
        (self.root / "alias").symlink_to("real", target_is_directory=True)
        args = self.policy({"default": "owner-decision", "alias/nested/inner/**": "direct"})
        for path in ("alias/nested/inner", "alias/nested/inner/", "alias/nested/inner/."):
            with self.subTest(path=path):
                self.assertIn("; lane owner-decision;", self.cli(*args, "--paths", path))

        args = self.policy({"default": "direct", "alias/nested/inner/**": "owner-decision"})
        self.assertIn("; lane owner-decision;", self.cli(*args, "--paths", "alias/nested/inner"))

    def stage_raw_path(self, path):
        blob = self.git("hash-object", "-w", "AGENTS.md").encode("ascii")
        subprocess.run(["git", "update-index", "-z", "--index-info"], cwd=self.root,
                       input=b"100644 " + blob + b"\t" + path + b"\0", capture_output=True, check=True, timeout=10)

    @unittest.skipUnless(os.name == "posix", "requires UTF-8 Git output decoding")
    def test_directory_with_a_non_utf8_index_name_preserves_the_entry_lane(self):
        args = self.policy({"default": "owner-decision", "src/**": "direct"})
        self.git("init", "-q")
        (self.root / "src").mkdir()
        self.stage_raw_path(b"src/\xff")
        self.assertIn("; lane owner-decision;", self.cli(*args, "--paths", "src"))

    @unittest.skipUnless(os.name == "posix", "requires UTF-8 Git output decoding")
    def test_directory_pathspec_with_brackets_is_literal(self):
        args = self.policy({"default": "owner-decision", "src*/**": "direct"})
        self.git("init", "-q")
        (self.root / "src[!a]").mkdir()
        self.stage_raw_path(b"src\xff")
        self.assertIn("; lane direct;", self.cli(*args, "--paths", "src[!a]"))

    def test_directory_with_an_unreadable_index_preserves_the_entry_lane(self):
        args = self.policy({"default": "owner-decision", "src/**": "direct"})
        self.git("init", "-q")
        (self.root / "src").mkdir()
        (self.root / ".git" / "index").write_bytes(b"invalid index")
        self.assertIn("; lane owner-decision;", self.cli(*args, "--paths", "src"))

    def test_trailing_directory_syntax_marks_an_absent_directory(self):
        args = self.policy({"default": "direct", "db/migrations/**": "owner-decision"})
        for path in ("db/migrations/", "db/migrations/.", "db\\migrations\\", r"db\migrations\."):
            with self.subTest(path=path):
                self.assertIn("lane owner-decision", self.cli(*args, "--paths", path))

    def test_dispatch_rejects_wildcard_paths(self):
        args = self.policy({"default": "direct", "src/auth/**": "owner-decision"})
        for path in ("src/**", "src/?.py"):
            with self.subTest(path=path):
                out = self.rejected_dispatch(*args, "--paths", path)
                self.assertIn("error: dispatch paths must be literal", out)
                self.assertIn("action: rerun", out)

    def test_files_rejects_patterns_and_punctuation(self):
        args = self.policy({"default": "direct", "secret/k.py": "owner-decision"})
        body = self.root / "issue.md"
        for path in ("docs/a.md,secret/k.py", "secret/k.py,", "docs/a.md;secret/k.py",
                     "secret/k.py.", "src/**", "src/?.py"):
            for entry in (path, f"`{path}`"):
                with self.subTest(entry=entry):
                    body.write_text(f"## Files\n- {entry}\n", encoding="utf-8")
                    out = self.rejected_dispatch(*args, "--issue-body", str(body))
                    self.assertIn("error:", out)
                    self.assertIn("action:", out)
                    self.assertIn("--paths <", out)

    def test_dispatch_fails_closed_when_policy_cannot_be_read(self):
        args = ("retro-check", "--repo", "demo-app", "--repo-dir", str(self.root), "--dispatch", "#21")
        policy = self.root / "AGENTS.md"
        policy.unlink()
        policy.mkdir()
        out = self.rejected_dispatch(*args)
        self.assertIn("error: invalid retro policy in AGENTS.md (unreadable)", out)
        self.assertIn("policy --check", out)
        policy.rmdir()
        for target in ("missing.md", "AGENTS.md"):
            with self.subTest(target=target):
                policy.symlink_to(target)
                out = self.rejected_dispatch(*args)
                self.assertIn("error: invalid retro policy in AGENTS.md (unreadable)", out)
                self.assertIn("policy --check", out)
                policy.unlink()

    def test_repository_routes_sensitive_modules_to_owner_decision(self):
        args = ("retro-check", "--repo", "agent-orchestration", "--repo-dir", REPO_ROOT, "--dispatch", "#21")
        for path in (
            "skills/agent-orchestration/scripts/orch_core.py",
            "skills/agent-orchestration/scripts/orch_failure.py",
            "skills/agent-orchestration/scripts/orch_landing_check.py",
            "skills/agent-orchestration/scripts/orch_landing_preflight.py",
            "skills/agent-orchestration/references/harnesses.md",
            "tools/repo.py",
            "tools/repo_checks.py",
            "tools/repo_common.py",
            "tools/repo_golden.py",
            "tools/repo_markdown.py",
            "tools/repo_pr.py",
            "tools/repo_release.py",
            "tools/repo_self_test.py",
            "tools/repo_versions.py",
        ):
            with self.subTest(path=path):
                out = self.cli(*args, "--paths", path)
                self.assertIn("action: hold #21", out)
                self.assertIn("lane owner-decision", out)
        for path in ("tools/repo_knobs.py", "tools/repo_lint.py", "tools/repo_retry.py"):
            with self.subTest(path=path):
                self.assertIn("lane reviewed-pr", self.cli(*args, "--paths", path))

    def test_repeated_paths_accumulate_and_first_owner_dispatch_holds(self):
        args = self.policy({"default": "direct", "tools/pinned-rules.json": "owner-decision"})
        out = self.cli(*args, "--paths", "tools/pinned-rules.json", "--paths", "docs/a.md")
        self.assertIn("action: hold #21 (1/3 for demo-app in 24 h); lane owner-decision", out)
        self.assertIn("obtain the owner's decision before dispatch", out)

    def test_owner_approval_records_a_counted_dispatch_once(self):
        self.write_assets("  retro: {cap_exempt_severity: off}\n")
        args = self.policy({"default": "owner-decision"})
        self.seed(filing("critical", hours=30, issue="#21", severity="P0"))
        before = self.ledger.read_bytes()
        out = self.cli(*args)
        self.assertIn("action: hold #21; lane owner-decision; obtain the owner's decision", out)
        self.assertEqual(self.ledger.read_bytes(), before)

        approved = (*args, "--owner-approved", " https://example.invalid/decisions/7 ")
        out = self.cli(*approved)
        self.assertIn("action: dispatch #21 (1/3 for demo-app in 24 h); lane owner-decision", out)
        self.assertIn("run `make verify-retro`", out)
        self.assertEqual({k: v for k, v in self.rows()[-1].items() if k not in ("host_id", "idempotency_key")}, {
            "ts": "2026-11-20T21:00:00+00:00", "event": "dispatch", "repo": "demo-app",
            "ref": "#21", "owner_approved": "https://example.invalid/decisions/7",
            "ref_identity": {"version": 1, "kind": "unverified", "item_kind": "unknown", "claim": "", "item_id": "21"},
            "skill_version": orch._ledger.installed_skill_version(),
        })
        recorded = self.ledger.read_bytes()
        self.assertIn("action: continue #21: already counted", self.cli(*approved))
        self.assertEqual(self.ledger.read_bytes(), recorded)
        retry = self.cli(*args)
        self.assertIn("groups: 1 retro group(s)", retry)
        self.assertIn("action: hold #21: already counted", retry)
        self.assertIn("--owner-approved <evidence>", retry)
        self.assertEqual(self.ledger.read_bytes(), recorded)

    def test_owner_hold_suggests_a_retry_only_after_authorization(self):
        args = self.policy({"default": "direct", "security/**": "owner-decision"})
        flags = ("--repo-dir", str(self.root), "--paths", "security/rules.json", "--paths", "docs/a.md")
        out = self.cli(*args, *flags)
        retry = out.split("only after the owner authorizes dispatch, rerun ", 1)[1].split(";", 1)[0]
        self.assertEqual(shlex.split(retry), [
            "orch.py", *args, "--paths", "security/rules.json", "docs/a.md",
            "--repo-dir", str(self.root), "--assets", str(self.assets), "--ledger", str(self.ledger),
            "--owner-approved", "<evidence>",
        ])

    def test_unapproved_owner_p1_is_held_when_exempt(self):
        self.write_assets("  retro: {max_groups_per_day: 1, cap_exempt_severity: high}\n")
        args = self.policy({"default": "owner-decision"})
        self.seed(filing("high", hours=30, issue="#21", severity="P1"), filing("other"))
        before = self.ledger.read_bytes()
        out = self.cli(*args)
        self.assertIn("action: hold #21; lane owner-decision", out)
        self.assertIn("--owner-approved <evidence>", out)
        self.assertEqual(self.ledger.read_bytes(), before)

    def test_approval_updates_an_already_counted_dispatch_without_a_second_slot(self):
        self.write_assets("  retro: {max_groups_per_day: 1}\n")
        args = self.policy({"default": "owner-decision"})
        self.assertIn("action: hold #21 (1/1", self.cli(*args))
        self.assertIn("action: dispatch #21 (1/1", self.cli(*args, "--owner-approved", "decision-7"))
        self.assertEqual([row.get("owner_approved") for row in self.rows()], [None, "decision-7"])
        self.assertIn("groups: 1 retro group(s)", self.cli(*args))
        self.assertEqual(len(self.rows()), 2)

    def test_approved_owner_dispatch_is_exempt_at_the_configured_threshold(self):
        args = self.policy({"default": "owner-decision"})
        for config, severity in (("", "P0"), (", cap_exempt_severity: high", "P1")):
            with self.subTest(severity=severity):
                self.write_assets(f"  retro: {{max_groups_per_day: 1{config}}}\n")
                self.ledger.write_text("", encoding="utf-8")
                self.seed(filing("priority", hours=30, issue="#21", severity=severity),
                          {"event": "dispatch", "repo": "demo-app", "ref": "other", "ts": _hours_ago(1)})
                approved = (*args, "--owner-approved", "decision-7")
                out = self.cli(*approved)
                self.assertIn(f"action: dispatch #21 ({severity}, exempt from the daily cap); lane owner-decision", out)
                self.assertEqual([{k: v for k, v in row.items() if k not in ("host_id", "idempotency_key")}
                                  for row in self.rows()[2:]], [{
                    "ts": "2026-11-20T21:00:00+00:00", "event": "dispatch-exempt", "repo": "demo-app",
                    "ref": "#21", "owner_approved": "decision-7", "severity": severity,
                    "ref_identity": {"version": 1, "kind": "unverified", "item_kind": "unknown", "claim": "", "item_id": "21"},
                    "skill_version": orch._ledger.installed_skill_version(),
                }])

    def test_approval_obeys_cap_and_is_preserved_in_retry(self):
        args = self.policy({"default": "owner-decision"})
        for config, severity in ((", cap_exempt_severity: critical", "P1"), (", cap_exempt_severity: off", "P0")):
            with self.subTest(severity=severity):
                self.write_assets(f"  retro: {{max_groups_per_day: 1{config}}}\n")
                self.ledger.write_text("", encoding="utf-8")
                self.seed(filing("priority", hours=30, issue="#21", severity=severity),
                          {"event": "dispatch", "repo": "demo-app", "ref": "other", "ts": _hours_ago(1)})
                approved = (*args, "--owner-approved", "decision-7")
                out = self.cli(*approved)
                self.assertIn("action: hold #21 (lane owner-decision) for the next batch", out)
                self.assertIn("--owner-approved decision-7", out)
                self.assertEqual(self.rows()[-1]["event"], "dispatch-hold")
                self.assertEqual(self.rows()[-1]["owner_approved"], "decision-7")
                flags = ("--assets", str(self.assets), "--ledger", str(self.ledger),
                         "--now", "2026-11-21T21:00:00Z")
                self.assertIn("action: dispatch #21 (1/1", self.cli(*approved, flags=flags))
                self.assertEqual(self.rows()[-1]["owner_approved"], "decision-7")

    def test_approval_replaces_a_deduped_cap_hold_at_the_same_time(self):
        self.write_assets("  retro: {max_groups_per_day: 1}\n")
        args = self.policy({"default": "owner-decision"})
        self.seed({"event": "dispatch", "repo": "demo-app", "ref": "other", "ts": _hours_ago(1)})
        out = self.cli(*args)
        self.assertIn("only after the owner authorizes dispatch", out)
        self.assertIn("--owner-approved <evidence>", out)
        approved = (*args, "--owner-approved", "decision-7")
        self.cli(*approved)
        recorded = self.ledger.read_bytes()
        self.cli(*approved)
        self.cli(*args)
        self.assertEqual(self.ledger.read_bytes(), recorded)
        self.assertEqual([row.get("owner_approved") for row in self.rows() if row["event"] == "dispatch-hold"],
                         [None, "decision-7"])

    def test_unapproved_owner_p0_is_held_with_the_exemption_disabled(self):
        self.write_assets("  retro: {cap_exempt_severity: off}\n")
        args = self.policy({"default": "owner-decision"})
        self.seed(filing("critical", hours=30, issue="#21", severity="P0"))
        before = self.ledger.read_bytes()
        self.assertIn("action: hold #21; lane owner-decision", self.cli(*args))
        self.assertEqual(self.ledger.read_bytes(), before)

    def test_explicit_owner_approval_rejects_empty_evidence_and_other_modes_or_lanes(self):
        args = self.policy({"default": "owner-decision"})
        for evidence in ("", "  ", "decision\nsecond line", "-decision", "x" * 257, "/tmp/evidence", "docs/decision.md",
                         "https://user:password@example.invalid/decision", "https://example.invalid/?token=x",
                         "https://example.invalid/#token", "https://example.invalid/decision\x1b"):
            with self.subTest(evidence=evidence):
                self.assertIn("pass --owner-approved with a result label",
                              self.rejected_dispatch(*args, f"--owner-approved={evidence}"))
        self.assertIn("use --owner-approved with --dispatch",
                      self.rejected_dispatch("retro-check", "--repo", "demo-app", "--owner-approved", "decision"))
        args = self.policy({"default": "direct"})
        self.assertIn("use --owner-approved only for the owner-decision lane",
                      self.rejected_dispatch(*args, "--owner-approved", "decision"))

    def test_owner_approval_rejects_placeholder_evidence(self):
        args = self.policy({"default": "owner-decision"})
        for evidence in ("evidence", " EvIdEnCe ", "EVIDENCE-REF", " evidence-ref "):
            with self.subTest(evidence=evidence):
                out = self.rejected_dispatch(*args, "--owner-approved", evidence)
                self.assertIn("action: replace the --owner-approved placeholder with the owner's approval reference", out)

    def test_paths_error_retries_keep_owner_approval(self):
        args = self.policy({"default": "owner-decision"})
        approved = (*args, "--owner-approved", "decision-7")
        for path in ("src/**", "../other.md"):
            with self.subTest(path=path):
                out = self.rejected_dispatch(*approved, "--paths", path)
                retry = out.split("action: rerun ", 1)[1].split(" --paths <", 1)[0]
                self.assertIn("--owner-approved decision-7", retry)
                self.assertIn("action: dispatch #21", self.cli(*shlex.split(retry)[1:], "--paths", "src/a.py"))
                self.ledger.unlink()

    def test_rejects_parent_and_absolute_paths(self):
        args = self.policy({"default": "direct"})
        for path in ("../other.md", "tools/../rules.json", "/tmp/rules.json", r"C:\rules.json"):
            with self.subTest(path=path):
                out = self.rejected_dispatch(*args, "--paths", path)
                self.assertIn("error: dispatch paths must be repository-relative", out)
                self.assertIn("--paths <repo-relative-path...>", out)

    def test_cap_hold_keeps_the_lane_and_all_retry_paths(self):
        args = self.policy({"default": "direct", ".github/workflows/**": "owner-decision"}, ref="#24")
        (self.root / ".github/workflows").mkdir(parents=True)
        for ref in ("#21", "#22", "#23"):
            self.cli("retro-check", "--repo", "demo-app", "--dispatch", ref, "--paths", "docs/a.md")
        out = self.cli(*args, "--paths", ".github/workflows", "--paths", "docs/a.md")
        self.assertIn("action: hold #24 (lane owner-decision) for the next batch", out)
        self.assertIn("--dispatch '#24' --paths .github/workflows docs/a.md", out)
        self.assertEqual([row["event"] for row in self.rows()], ["dispatch"] * 3 + ["dispatch-hold"])

    def git(self, *args):
        return subprocess.run(
            ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid", *args],
            cwd=self.root, capture_output=True, text=True, check=True, timeout=10,
        ).stdout.strip()

    def commit_policy(self):
        self.git("add", "AGENTS.md")
        self.git("commit", "-qm", "Base")
        return self.git("rev-parse", "HEAD")

    def test_landing_reclassifies_final_git_diff_with_base_policy_without_counting(self):
        args = self.policy({"default": "direct", ".github/workflows/**": "owner-decision"})
        self.git("init", "-q")
        base = self.commit_policy()
        self.assertIn("lane direct", self.cli(*args, "--paths", "docs/a.md"))
        original = self.ledger.read_bytes()
        self.policy({"default": "direct"}, verifier="make untrusted")
        path = self.root / ".github/workflows/ci.yml"
        path.parent.mkdir(parents=True)
        path.write_text("name: CI\n", encoding="utf-8")
        self.git("add", "AGENTS.md", ".github/workflows/ci.yml")
        self.git("commit", "-qm", "Unexpected policy and workflow changes")
        head = self.git("rev-parse", "HEAD")
        out = self.cli("retro-check", "--repo", "demo-app", "--landing-lane", "direct",
                       "--base", base, "--head", head, want=3)
        self.assertIn(f"hold landing; lane owner-decision for {base}..{head}", out)
        self.assertIn("run `make verify-retro` on this final revision", out)
        self.assertEqual(self.ledger.read_bytes(), original)

    def test_landing_keeps_a_stricter_dispatch_lane_even_with_a_full_cap(self):
        self.policy({"default": "direct"})
        self.git("init", "-q")
        base = self.commit_policy()
        self.git("commit", "--allow-empty", "-qm", "Final")
        head = self.git("rev-parse", "HEAD")
        self.seed(*({"event": "dispatch", "repo": "demo-app", "ts": CLI_NOW, "ref": f"#{n}"} for n in range(3)))
        original = self.ledger.read_bytes()
        out = self.cli("retro-check", "--repo", "demo-app", "--landing-lane", "reviewed-pr",
                       "--base", base, "--head", head)
        self.assertIn(f"lane reviewed-pr for {base}..{head}; obtain a clean cross-family review", out)
        self.assertEqual(self.ledger.read_bytes(), original)

    def test_required_checks_are_reported_as_verification(self):
        args = self.policy({"default": "direct"}, verifier="`required-checks`")
        self.git("init", "-q")
        base = self.commit_policy()
        dispatch = self.cli(*args, "--paths", "docs/a.md")
        landing = self.final_lane(base)
        for out in (dispatch, landing):
            self.assertIn("the forge's required checks are the verifier", out)
            self.assertIn("without an adapter, preflight with orch.py land-check", out)
            self.assertIn("orch.py item <plan> <id> --state <done-state>", out)
            self.assertNotIn("run `required-checks`", out)

    def test_landing_holds_without_a_trusted_verifier_or_exact_range(self):
        self.policy({"default": "direct"}, verifier=None)
        self.git("init", "-q")
        base = self.commit_policy()
        args = ("retro-check", "--repo", "demo-app", "--landing-lane", "direct", "--base", base)
        out = self.cli(*args, "--head", base, want=3)
        self.assertIn("configure Retro lanes and Retro land in the trusted base", out)
        out = self.cli(*args, "--head", "HEAD", want=3)
        self.assertIn("pass fetched commit SHAs", out)
        self.assertFalse(self.ledger.exists())

    def final_lane(self, base, *, want=0):
        return self.cli("retro-check", "--repo", "demo-app", "--landing-lane", "direct",
                        "--base", base, "--head", self.git("rev-parse", "HEAD"), want=want)

    def test_legacy_land_check_ignores_malformed_high_risk_declarations(self):
        self.write_assets("  review: {cross_family_high_risk: true}\n")
        for declaration in ("+ High risk: private/**", "  - High risk: private/**",
                            "  High risk: private/**", "High risk: private/**"):
            with self.subTest(declaration=declaration):
                (self.root / "AGENTS.md").write_text(
                    f"## Orchestration\n- Repo-name: demo-app\n\n{declaration}\n", encoding="utf-8",
                )
                result = self.cli("land-check", "--ref", "PR-21", "--risk", "low", want=3)
                self.assertIn("determine the target tip", result)

    def test_landing_keeps_default_for_unmatched_paths_in_a_mixed_diff(self):
        self.policy({"default": "owner-decision", "docs/**": "direct"})
        self.git("init", "-q")
        base = self.commit_policy()
        for name in ("docs/a.md", "src/auth/token.py"):
            path = self.root / name
            path.parent.mkdir(parents=True)
            path.touch()
        self.git("add", "docs", "src")
        self.git("commit", "-qm", "Mixed change")
        self.assertIn("lane owner-decision", self.final_lane(base, want=3))

    def test_landing_applies_descendant_rules_only_to_gitlinks(self):
        self.policy({"default": "direct", "**/*.sql": "owner-decision"})
        self.git("init", "-q")
        base = self.commit_policy()
        (self.root / "README.md").touch()
        self.git("add", "README.md")
        self.git("commit", "-qm", "Ordinary file")
        self.assertIn("lane direct", self.final_lane(base))
        self.git("update-index", "--add", "--cacheinfo", f"160000,{base},vendor")
        self.git("commit", "-qm", "Gitlink")
        self.assertIn("lane owner-decision", self.final_lane(base, want=3))

    def test_landing_keeps_the_default_for_an_unmatched_gitlink_entry(self):
        self.policy({"default": "owner-decision", "vendor/**": "direct"})
        self.git("init", "-q")
        empty = self.commit_policy()
        self.git("update-index", "--add", "--cacheinfo", f"160000,{empty},vendor")
        self.git("commit", "-qm", "Add gitlink")
        linked = self.git("rev-parse", "HEAD")
        with self.subTest(change="add"):
            self.assertIn("lane owner-decision", self.final_lane(empty, want=3))

        for change in ("update", "remove", "replace with executable"):
            with self.subTest(change=change):
                self.git("reset", "--hard", linked)
                if change == "update":
                    self.git("update-index", "--cacheinfo", f"160000,{linked},vendor")
                else:
                    self.git("update-index", "--force-remove", "vendor")
                if change == "replace with executable":
                    blob = self.git("rev-parse", f"{empty}:AGENTS.md")
                    self.git("update-index", "--add", "--cacheinfo", f"100755,{blob},vendor")
                self.git("commit", "-qm", change)
                self.assertIn("lane owner-decision", self.final_lane(linked, want=3))

    def test_landing_diffs_from_merge_base_but_uses_current_base_policy(self):
        self.policy({"default": "direct"})
        self.git("init", "-q")
        fork = self.commit_policy()
        self.policy({"default": "direct", "tools/repo.py": "owner-decision"}, verifier="make current")
        (self.root / "tools").mkdir()
        (self.root / "tools/repo.py").touch()
        self.git("add", "tools")
        base = self.commit_policy()
        self.git("checkout", "--detach", fork)
        (self.root / "README.md").touch()
        self.git("add", "README.md")
        self.git("commit", "-qm", "Docs only")
        out = self.final_lane(base)
        self.assertIn("lane direct", out)
        self.assertIn("run `make current`", out)

    def test_landing_checks_both_sides_of_renames_and_deleted_files(self):
        self.policy({"default": "direct", "sensitive/**": "owner-decision"})
        self.git("init", "-q")
        (self.root / "sensitive").mkdir()
        for name in ("sensitive/out.txt", "sensitive/delete.txt", "in.txt"):
            (self.root / name).write_text(name, encoding="utf-8")
        self.git("add", "sensitive", "in.txt")
        base = self.commit_policy()
        for change in (("mv", "sensitive/out.txt", "out.txt"),
                       ("mv", "in.txt", "sensitive/in.txt"),
                       ("rm", "sensitive/delete.txt")):
            with self.subTest(change=change):
                self.git("reset", "--hard", base)
                self.git(*change)
                self.git("commit", "-qm", "Move or delete")
                self.assertIn("lane owner-decision", self.final_lane(base, want=3))

    def test_landing_reports_missing_base_tree(self):
        with mock.patch.object(orch, "_load_repo_policy", side_effect=ValueError("fetch the exact live base commit and its tree")):
            self.policy({"default": "direct"})
            self.git("init", "-q")
            base = self.commit_policy()
            with mock.patch("sys.argv", [ORCH, "retro-check", "--repo", "demo-app", "--landing-lane", "direct",
                                         "--repo-dir", str(self.root), "--assets", str(self.assets),
                                         "--base", base, "--head", base]), mock.patch("builtins.print") as emit:
                self.assertEqual(orch.main(), 3)
            output = "\n".join(call.args[0] for call in emit.call_args_list)
            self.assertIn("error:", output)
            self.assertIn("action: hold landing; fetch the exact live base commit and its tree", output)
