import os
import sys
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from tests._isolation import isolate_module
from tests._orch_test_support import CATALOG_PATH, _Args, _RepoPolicyFixture, _git, orch, _run_orch

setUpModule = isolate_module


class TestRepoPolicy(_RepoPolicyFixture, unittest.TestCase):
    def test_no_policy_returns_ok_defaults(self):
        self.put("AGENTS.md", "# AGENTS\n\n- Keep changes small.\n")
        rc, out = self.run_policy(check=True)
        self.assertEqual(rc, 0)
        self.assertEqual(out.strip(), "ok: no policy found (defaults apply)")

    def test_locates_dot_agents_file_before_agents_md(self):
        self.put(".agents/orchestration.md", "# Orchestration\n- Land: `bun run land <pr>`\n")
        self.put("AGENTS.md", "# AGENTS\n\n## Orchestration\n- Land: `make land`\n")
        rc, out = self.run_policy()
        self.assertEqual(rc, 0)
        self.assertIn("policy: .agents/orchestration.md", out)
        self.assertIn("Land: `bun run land <pr>`", out)
        self.assertIn("ok: policy valid (1 field)", out)

    def test_unknown_and_duplicate_keys_error(self):
        self.put(
            "AGENTS.md",
            "# AGENTS\n\n## Orchestration\n"
            "- Implement: build-it\n"
            "- Implement: build-it-again\n"
            "- Mystery: something\n",
        )
        rc, out = self.run_policy()
        self.assertEqual(rc, 1)
        self.assertIn("duplicate policy key 'Implement'", out)
        self.assertIn("unknown policy key 'Mystery'", out)
        self.assertTrue(out.strip().splitlines()[-1].startswith("error: 2 problem(s); action: "))

    def test_models_typed_parsing_and_validation(self):
        self.put("docs/ui-guide.md", "# UI\n")
        self.put(
            "AGENTS.md",
            "## Orchestration\n"
            "- **Models**: UI/UX work → family:anthropic (project standard; follows [UI guide](docs/ui-guide.md)); "
            "SQL migrations → family:openai\n",
        )
        rc, out = self.run_policy(check=True)
        self.assertEqual(rc, 0, out)
        self.assertIn("family:anthropic", out)
        self.assertIn("family:openai", out)

        self.put("AGENTS.md", "## Orchestration\n- Models: UI/UX work → family:unknown-vendor\n")
        rc, out = self.run_policy()
        self.assertEqual(rc, 1)
        self.assertIn("unknown family 'unknown-vendor'", out)
        self.assertIn("Models: ui → family:anthropic", out)

        self.put("AGENTS.md", "## Orchestration\n- Models: UI/UX work → family:anthropic trailing prose\n")
        rc, out = self.run_policy()
        self.assertEqual(rc, 1)
        self.assertIn("unexpected trailing text", out)

    def test_high_risk_typed_parsing_and_source_existence(self):
        self.put("policy/risky-paths.txt", "auth/**\n")
        self.put(
            "AGENTS.md",
            "## Orchestration\n"
            "- `High risk`: db/migrations/**; src/[ab]/*.py; source:policy/risky-paths.txt; class:auth and payments\n",
        )
        rc, out = self.run_policy(check=True)
        self.assertEqual(rc, 0, out)
        self.assertIn("glob: db/migrations/**", out)
        self.assertIn("glob: src/[ab]/*.py", out)
        self.assertIn("source: policy/risky-paths.txt", out)
        self.assertIn("class: auth and payments", out)

        self.put("AGENTS.md", "## Orchestration\n- High risk: source:policy/missing.txt; /abs/path/**; bad***glob; empty[]glob\n")
        rc, out = self.run_policy(check=True)
        self.assertEqual(rc, 1)
        self.assertIn("source file does not exist: policy/missing.txt", out)
        self.assertIn("glob must be repo-relative", out)
        self.assertIn("invalid glob '***'", out)
        self.assertIn("High risk: db/migrations/**; source:<path>; class:<phrase>", out)

    def test_auto_activating_near_miss_has_exact_policy_edit(self):
        for value in ("Auto-activating", "auto-activate"):
            with self.subTest(value=value):
                self.put(".agents/orchestration.md", f"- High risk: class:{value}; class:auth\n")
                rc, out = self.run_policy(check=True)
                self.assertEqual(rc, 0, out)
                self.assertIn(f"warn: High risk: in .agents/orchestration.md, replace "
                              f"'class:{value}' with 'class:auto-activating'", out)

        self.put(".agents/orchestration.md", "- High risk: class:auth; class:auto-activating\n")
        rc, out = self.run_policy(check=True)
        self.assertEqual(rc, 0, out)
        self.assertNotIn("warn:", out)

    def test_unsafe_path_globs_are_rejected_with_repair(self):
        import json
        from tests._isolation import run_cli
        from tests._orch_test_support import ORCH

        for glob in ("src/[!x]/**", "src/[^x]/**", "src/[^/]*.sql", "src/[!/]", "a[!a/]b", "[/[!x]]", "src//**", "././x", "!src/**", "./"):
            for field in ("High risk", "Review-skip", "Retro lanes"):
                with self.subTest(glob=glob, field=field):
                    value = {"High risk": glob, "Review-skip": "pool-a -> " + glob,
                             "Retro lanes": json.dumps({"default": "direct", glob: "owner-decision"})}[field]
                    self.put("AGENTS.md", "## Orchestration\n- " + field + ": " + value + "\n")
                    rc, out = self.run_policy(check=True)
                    self.assertEqual(rc, 1, out)
                    self.assertIn("error:", out)
                    self.assertIn("action:", out)
                    if "[!" in glob or "[^" in glob:
                        self.assertIn("list the allowed characters", out)
                    result = run_cli(ORCH, "check", "--assets", self.assets, cwd=self.repo,
                                     capture_output=True, text=True)
                    self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                    self.assertIn("error:", result.stdout)
                    self.assertIn("action:", result.stdout)
                    if "[!" in glob or "[^" in glob:
                        self.assertIn("list the allowed characters", result.stdout)

    def test_check_ignores_free_text_high_risk_while_policy_rejects_it(self):
        from tests._isolation import run_cli
        from tests._orch_test_support import ORCH

        for value in ("see https://wiki.example.com/x", "Auth changes ([runbook](https://example.com/auth))"):
            with self.subTest(value=value):
                self.put("AGENTS.md", "## Orchestration\n- High risk: " + value + "\n")
                rc, out = self.run_policy(check=True)
                self.assertEqual(rc, 1, out)
                self.assertIn("free-text format", out)
                result = run_cli(ORCH, "check", "--assets", self.assets, cwd=self.repo,
                                 capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_policy_rejects_ambiguous_high_risk_and_prod_patterns(self):
        from tests._isolation import run_cli
        from tests._orch_test_support import ORCH

        for field, pattern in (("High risk", "./src/**"), ("Prod", "prod-[!d]*.example.com"),
                               ("Prod", "prod-[^d]*.example.com")):
            with self.subTest(field=field, pattern=pattern):
                self.put("AGENTS.md", f"## Orchestration\n- {field}: {pattern}\n")
                for command in ("policy", "check"):
                    args = ("policy", "--check") if command == "policy" else ("check",)
                    result = run_cli(ORCH, *args, "--assets", self.assets, cwd=self.repo,
                                     capture_output=True, text=True)
                    self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                    self.assertIn(pattern, result.stdout)
                    self.assertIn("action:", result.stdout)
                    if field == "High risk":
                        self.assertIn("src/**", result.stdout)
                    else:
                        self.assertIn("list the allowed characters", result.stdout)

    def test_high_risk_prefix_repairs_only_glob_candidates(self):
        for item in ("./a:b", "./deploy script runs prod"):
            with self.subTest(item=item):
                self.put("AGENTS.md", f"## Orchestration\n- High risk: ./src/**; {item}\n")
                _, out = self.run_policy(check=True)
                self.assertNotIn(f"replace High risk {item!r}", out)
                self.assertNotIn(f"{item!r}: leading ./ is ambiguous", out)
        self.put("AGENTS.md", "## Orchestration\n- High risk: ./a/[!x]\n")
        _, out = self.run_policy(check=True)
        self.assertNotIn("leading ./ is ambiguous", out)
        self.assertEqual(out.count("error: High risk: './a/[!x]'"), 1)

    def test_high_risk_prefix_repair_removes_all_prefixes_or_entry(self):
        for item, expected in (("././x/**", "replace High risk '././x/**' with 'x/**'"),
                               ("./", "remove High risk entry './'")):
            with self.subTest(item=item):
                self.put("AGENTS.md", f"## Orchestration\n- High risk: {item}\n")
                rc, out = self.run_policy(check=True)
                self.assertEqual(rc, 1, out)
                self.assertIn("action: in AGENTS.md, " + expected, out)

    def test_host_patterns_and_positive_bracket_class_are_accepted(self):
        from tests._isolation import run_cli
        from tests._orch_test_support import ORCH

        self.put("AGENTS.md", "## Orchestration\n- Prod: prod-[ab]*.example.com\n"
                 "- High risk: src/[ab]/**; a/[[!x]]\n")
        rc, out = self.run_policy(check=True)
        self.assertEqual(rc, 0, out)
        result = run_cli(ORCH, "check", "--assets", self.assets, cwd=self.repo,
                         capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_check_retains_notes_and_caps_policy_glob_errors(self):
        import json
        from tests._isolation import run_cli
        from tests._orch_test_support import ORCH

        self.put("config.toml", 'service_tier = "priority"\n')
        self.write_assets("providers:\n  - id: pool-a\n    probe: {kind: codex, codex_home: " + self.repo + "}\n"
                          "  - id: pool-b\n")
        lock = self.put("lock.json", json.dumps({"skills": {"agent-orchestration": {"updatedAt": "2026-11-01T00:00:00Z"}}}))
        patterns = "; ".join(f"bad{i:02}/[!x]" for i in range(30))
        self.put(".agents/orchestration.md", "- High risk: " + patterns + "\n")
        result = run_cli(ORCH, "check", "--assets", self.assets, "--catalog", CATALOG_PATH,
                         "--now", "2026-11-20T21:00:00Z", "--lockfile", lock,
                         "--available", "pool-a:gpt-6-2-sol", cwd=self.repo, capture_output=True, text=True)
        out = result.stdout
        self.assertEqual(result.returncode, 1, out + result.stderr)
        self.assertIn("pool-b", out)
        self.assertIn("npx skills update agent-orchestration", out)
        self.assertIn("restore", out)
        self.assertIn(".agents/orchestration.md", out)
        self.assertIn("more (rerun with --full)", out)
        self.assertNotIn("bad29", out)
        self.assertIn("action:", out.splitlines()[-1])
        self.write_assets("preferences: {approved_fast: [pool-a]}\nproviders:\n"
                          "  - id: pool-a\n    probe: {kind: codex, codex_home: " + self.repo + "}\n"
                          "  - id: pool-b\n")
        approved = run_cli(ORCH, "check", "--assets", self.assets, "--catalog", CATALOG_PATH,
                           "--now", "2026-11-20T21:00:00Z", "--lockfile", lock,
                           "--available", "pool-a:gpt-6-2-sol", "--full", cwd=self.repo,
                           capture_output=True, text=True)
        self.assertEqual(approved.returncode, 1, approved.stdout + approved.stderr)
        self.assertIn("sets priority globally", approved.stdout)
        self.assertIn("bad29", approved.stdout)
        self.assertIn(".agents/orchestration.md", approved.stdout.splitlines()[-1])

    def test_brace_globs_are_not_treated_as_free_text(self):
        self.put("AGENTS.md", "## Orchestration\n- High risk: apps/{web,api}/**\n")
        rc, out = self.run_policy()
        self.assertEqual(rc, 1)
        self.assertIn("brace expansion unsupported", out)
        self.assertIn("list each glob with ';'", out)
        self.assertNotIn("free-text format", out)

    def test_indented_continuations_and_non_bullet_errors(self):
        self.put(
            "AGENTS.md",
            "## Orchestration\n\n"
            "Repository policy for the agent-orchestration skill; it overrides the skill's defaults here.\n\n"
            "- High risk: db/**;\n"
            "  auth/**; billing/**\n",
        )
        rc, out = self.run_policy()
        self.assertEqual(rc, 0, out)
        self.assertIn("glob: db/**", out)
        self.assertIn("glob: auth/**", out)
        self.assertIn("glob: billing/**", out)

        for bad in (
            "## Orchestration\n- High risk: db/**;\nauth/**\n",
            "## Orchestration\n+ Land: make land PR=<n>\n",
            "## Orchestration\n- High risk: db/**\n  - nested\n",
            "## Orchestration\n- Implement: x\nstray prose line between bullets\n- Land: `make land`\n",
        ):
            self.put("AGENTS.md", bad)
            rc, _ = self.run_policy()
            self.assertEqual(rc, 1, bad)

    def test_dual_location_warns_only_when_agents_md_has_bullets(self):
        self.put(".agents/orchestration.md", "# Orchestration\n- Land: `bun run land <pr>`\n")
        self.put("AGENTS.md", "# AGENTS\n\n## Orchestration\nSee [.agents/orchestration.md](.agents/orchestration.md).\n")
        rc, out = self.run_policy()
        self.assertEqual(rc, 0, out)
        self.assertNotIn("warn:", out)

        self.put("AGENTS.md", "# AGENTS\n\n## Orchestration\n- Land: `make land`\n")
        rc, out = self.run_policy()
        self.assertEqual(rc, 0, out)
        self.assertIn("warn: both .agents/orchestration.md and AGENTS.md ## Orchestration exist", out)

    def test_default_repo_resolves_git_toplevel(self):
        _git(self.repo, "init", "-q", "-b", "main")
        self.put(".agents/orchestration.md", "- Known failures: /pod evicted/ => rerun\n")
        sub = os.path.join(self.repo, "packages", "core")
        os.makedirs(sub)
        prev = os.getcwd()
        try:
            os.chdir(sub)
            rc, out = _run_orch(orch.policy_cmd, _Args(repo=None, check=False, full=True, assets=self.assets, catalog=CATALOG_PATH))
            self.assertEqual(rc, 0, out)
            self.assertIn("policy: .agents/orchestration.md", out)
            rc, out = _run_orch(
                orch.failure_cmd,
                _Args(
                    message="pod evicted",
                    role="implementer",
                    ref="PR-1",
                    known=None,
                    repo=None,
                    ledger=os.path.join(self.tmp.name, "ledger.jsonl"),
                    assets=self.assets,
                    now="2026-11-20T21:00:00Z",
                    full=True,
                ),
            )
            self.assertEqual(rc, 0, out)
            self.assertIn("known: pod evicted", out)
        finally:
            os.chdir(prev)

    def test_known_failures_typed_parsing_escapes_flags_and_arrow(self):
        self.put(
            "AGENTS.md",
            "## Orchestration\n"
            "- Known failures: /forge (?:502|503)|runner lost/ => rerun; "
            "/lockfile;corrupt/ => `rm -rf node_modules && npm ci`; /tls\\/reset/ => rerun; /a => b/ => rerun\n",
        )
        rc, out = self.run_policy()
        self.assertEqual(rc, 0, out)
        self.assertIn("/forge (?:502|503)|runner lost/ => rerun", out)
        self.assertIn("/lockfile;corrupt/ => `rm -rf node_modules && npm ci`", out)
        self.assertIn("/tls\\/reset/ => rerun", out)
        self.assertIn("/a => b/ => rerun", out)

        self.put("AGENTS.md", "## Orchestration\n- Known failures: /(unclosed/ => rerun; /ok/ => restart it; /err/i => rerun\n")
        rc, out = self.run_policy()
        self.assertEqual(rc, 1)
        self.assertIn("invalid regex", out)
        self.assertIn("must be 'rerun' or a backticked command", out)
        self.assertIn("flags unsupported; matching is case-insensitive", out)
        self.assertIn("Known failures: /ETIMEDOUT/ => rerun", out)

    def test_source_realpath_must_stay_inside_repo(self):
        outside = os.path.join(self.tmp.name, "outside.txt")
        with open(outside, "w", encoding="utf-8") as fh:
            fh.write("secret\n")
        os.makedirs(os.path.join(self.repo, "policy"), exist_ok=True)
        os.symlink(outside, os.path.join(self.repo, "policy", "link.txt"))
        self.put("AGENTS.md", "## Orchestration\n- High risk: source:policy/link.txt\n")
        rc, out = self.run_policy(check=True)
        self.assertEqual(rc, 1)
        self.assertIn("outside", out)

    def test_check_verifies_relative_links_and_skill_md(self):
        self.put(".agents/skills/build-plan/SKILL.md", "---\nname: build-plan\n---\n")
        self.put("docs/guide.md", "# Guide\n")
        self.put(
            "AGENTS.md",
            "## Orchestration\n"
            "- Implement: [build-plan](.agents/skills/build-plan/SKILL.md) per [guide](docs/guide.md#guide).\n"
            "- Review: [missing](docs/missing.md) and [bad-skill](.agents/skills/nope/SKILL.md).\n",
        )
        rc, out = self.run_policy(check=True)
        self.assertEqual(rc, 1)
        self.assertNotIn("build-plan", [l for l in out.splitlines() if l.startswith("error:")])
        self.assertIn("docs/missing.md", out)
        self.assertIn("SKILL.md", out)

    def test_free_text_format_rejected_and_action_does_not_tell_agent_to_edit(self):
        self.put("policy/risky.txt", "auth/**\n")
        self.put(
            "AGENTS.md",
            "## Orchestration\n"
            "- Models: UI/UX work → Anthropic (team preference).\n"
            "- High risk: database schemas, CI workflows, auth and secrets (see [risk policy](policy/risky.txt)).\n"
            "- Known failures: registry 502 or lost runner → rerun once before investigating\n",
        )
        rc, out = self.run_policy()
        self.assertEqual(rc, 1)
        self.assertIn("Models: free-text format is not supported", out)
        self.assertIn("High risk: free-text format is not supported", out)
        self.assertIn("Known failures: free-text format is not supported", out)
        self.assertNotIn("compat", out)
        self.assertEqual(
            out.strip().splitlines()[-1],
            "error: 3 problem(s); action: proceed with skill defaults for the invalid field(s) and tell the user once (converting is their call; references/repo-policy.md)",
        )

        # A leftover compat flag in assets.yaml no longer enables free text
        self.write_assets("version: 1\ncompat:\n  legacy_orchestration_policy: true\n")
        rc, out = self.run_policy(check=True)
        self.assertEqual(rc, 1)
        self.assertNotIn("warn: legacy", out)

        # failure_cmd ignores free-text Known failures and points at orch.py policy
        rc, out = _run_orch(
            orch.failure_cmd,
            _Args(
                message="registry 502",
                role="implementer",
                ref="PR-7",
                known=None,
                repo=self.repo,
                ledger=os.path.join(self.tmp.name, "ledger.jsonl"),
                assets=self.assets,
                now="2026-11-20T21:00:00Z",
                full=True,
            ),
        )
        self.assertEqual(rc, 0, out)
        self.assertIn("note: repo Known failures has 1 invalid entry; run orch.py policy", out)
        self.assertNotIn("known: registry 502", out)

    def test_neutral_agents_section_layout(self):
        for sk in ("implement-feature", "code-review", "open-pr"):
            self.put(f".agents/skills/{sk}/SKILL.md", f"---\nname: {sk}\n---\n")
        self.put("docs/release.md", "# Release\n")
        self.put("docs/ui-guide.md", "# UI\n")
        self.put("policy/risky-paths.txt", "auth/**\n")
        self.put(
            "AGENTS.md",
            "## Orchestration\n"
            "- Implement: [implement-feature](.agents/skills/implement-feature/SKILL.md).\n"
            "- Review: [code-review](.agents/skills/code-review/SKILL.md).\n"
            "- PR: [open-pr](.agents/skills/open-pr/SKILL.md).\n"
            "- Land: `make land PR=<n>` per [release guide](docs/release.md#land).\n"
            "- High risk: source:policy/risky-paths.txt; class:payments; class:auth\n"
            "- Models: UI/UX work → family:anthropic (follows [UI guide](docs/ui-guide.md))\n"
            "- Evidence: UI changes → screenshots; API changes → integration tests.\n"
            "- Checkpoints: new screens and public CLI flags.\n",
        )
        rc, out = self.run_policy(check=True)
        self.assertEqual(rc, 0, out)
        self.assertIn("ok: policy valid (8 fields)", out)

    def test_neutral_dot_agents_file_with_pointer_layout(self):
        for sk in ("implement-feature", "code-review", "open-pr"):
            self.put(f".agents/skills/{sk}/SKILL.md", f"---\nname: {sk}\n---\n")
        self.put("docs/release.md", "# Release\n")
        self.put("policy/risky-paths.txt", "deploy/**\n")
        self.put("AGENTS.md", "# AGENTS\n\nRepo policy lives in [.agents/orchestration.md](.agents/orchestration.md).\n")
        self.put(
            ".agents/orchestration.md",
            "# Orchestration\n\n"
            "- Implement: [implement-feature](.agents/skills/implement-feature/SKILL.md).\n"
            "- Review: [code-review](.agents/skills/code-review/SKILL.md).\n"
            "- PR: [open-pr](.agents/skills/open-pr/SKILL.md).\n"
            "- Land: `bun run land <pr>` per [release guide](docs/release.md).\n"
            "- High risk: source:policy/risky-paths.txt; deploy/**; config/**; class:payments; class:auth\n"
            "- Models: UI/UX work → family:anthropic; SQL migrations → family:openai\n"
            "- Known failures: /forge (?:502|503)|lost runner/ => rerun; /lockfile corrupt/ => `npm ci`\n",
        )
        rc, out = self.run_policy(check=True)
        self.assertEqual(rc, 0, out)
        self.assertIn("policy: .agents/orchestration.md", out)
        self.assertIn("ok: policy valid (7 fields)", out)

    def test_retro_land_field_is_a_known_descriptive_key(self):
        self.put(".agents/orchestration.md", "- Land: `bun run land <pr>`\n"
                 "- Retro land: `bun run retro:verify --check-land --dry-run --lane <lane>` on the final HEAD\n")
        rc, out = self.run_policy(check=True)
        self.assertEqual(rc, 0, out)
        self.assertIn("Retro land: `bun run retro:verify --check-land --dry-run --lane <lane>`", out)
        self.assertIn("ok: policy valid (2 fields)", out)


if __name__ == "__main__":
    unittest.main()
