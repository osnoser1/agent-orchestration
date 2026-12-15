"""Repository identity alias resolution."""

from pathlib import Path
import unittest

from tests._isolation import isolate_module
from tests._orch_test_support import orch

setUpModule = isolate_module


class RepoIdentityTests(unittest.TestCase):
    def test_aliases_resolve_transitively(self):
        assets = {"preferences": {"ledger": {"repo_aliases": {
            "legacy": "old-app", "old-app": "new-app"}}}}
        aliases = orch._repo_aliases(assets)
        self.assertEqual(aliases["legacy"], "new-app")
        self.assertEqual(aliases["old-app"], "new-app")

    def test_review_ref_forms_share_one_key(self):
        normalize = orch._forge.canonical_review_ref
        expected = "github.com/team/example-app#7"
        for ref in ("github.com/team/example-app#7", "GITHUB.COM:0443/Team/Example-App.GIT#7",
                    "GITHUB.COM:0443-Team-Example-App.GIT#7", "github.com-team-example-app#7",
                    "team-example-app#7", "Team/Example-App.git#7"):
            with self.subTest(ref=ref):
                self.assertEqual(normalize(orch, ref, "github.com/team/example-app"), expected)
        self.assertEqual(normalize(orch, "FORGE.EXAMPLE:443/Team/Example.git#7"), "forge.example/Team/Example#7")
        self.assertEqual(normalize(orch, "FORGE.EXAMPLE:443-Team-Example.git#7", "forge.example/Team/Example"),
                         "forge.example/Team/Example#7")

    def test_review_ref_keys_preserve_distinct_repositories(self):
        normalize = orch._forge.canonical_review_ref
        repo = "github.com/team-a/example"
        refs = ["github.com/team-a/example#7", "github.com/team/a-example#7",
                "github.com/other/example#7", "github.com:8443/team-a/example#7",
                "forge.example/team-a/example#7", "forge.example/team-a/Example#7"]
        self.assertEqual(len({normalize(orch, ref, repo) for ref in refs}), len(refs))


from tests.test_retro_stack import NOW, RetroWorkspace  # noqa: E402


class IdentityLandingTests(RetroWorkspace):
    def review_checkout(self):
        checkout = self.root / "example"
        checkout.mkdir()
        self.git("init", "-q", cwd=checkout)
        return checkout

    def review_commit(self, checkout, text):
        (checkout / "file.txt").write_text(text, encoding="utf-8")
        self.git("add", "file.txt", cwd=checkout)
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "-c", "commit.gpgsign=false",
                 "-c", "core.hooksPath=/dev/null", "commit", "--date", NOW, "-m", text, cwd=checkout)
        return self.git("rev-parse", "HEAD", cwd=checkout)

    def test_review_and_scope_reuse_legacy_qualified_refs(self):
        import json

        checkout = self.review_checkout()
        self.git("remote", "add", "origin", "https://GitHub.com:443/Team/Example.git", cwd=checkout)
        base = self.review_commit(checkout, "base")
        head = self.review_commit(checkout, "change")
        self.git("update-ref", "refs/remotes/origin/main", base, cwd=checkout)
        self.git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main", cwd=checkout)
        common = ("--base", base, "--head", head)
        review = ("review-round", "--repo-dir", checkout, "--run-id", "clean", "--result", "clean",
                  "--evidence", "tests:passed", *common)
        catalog = Path(__file__).parent / "fixtures/behaviour/inputs/catalog.yaml"
        scope = ("scope", "--repo", checkout, "--author", "pool-a:engine-a@high", "--author-role", "implementer",
                 "--catalog", catalog, *common)
        ref = "github.com/team/example#7"
        self.assertEqual(self.orch(*review, "--ref", "Team/Example#7")[0], 0)
        rc, out = self.orch(*scope, "--ref", "github.com-team-example#7")
        self.assertEqual(rc, 0, out)
        self.assertIn(f"implementation receipt: {ref}", out)
        rows = self.rows()
        self.assertEqual([row["ref"] for row in rows if row["event"] in ("review-round", "implementation")], [ref, ref])
        for row in rows:
            if row["event"] == "review-round":
                row["ref"] = "team-example#7"
            elif row["event"] == "implementation":
                row["ref"] = "github.com-team-example#7"
                repeat = {**row, "ref": "Team/Example#7", "ts": "2026-11-20T21:00:01+00:00"}
        rows.append(repeat)
        self.ledger.write_text("".join(json.dumps(row) + "\n" for row in rows))
        rc, out = self.orch(*review, "--ref", ref)
        self.assertEqual(rc, 0, out)
        self.assertIn("round: 1/3", out)
        self.assertEqual(self.orch(*scope, "--ref", ref)[0], 0)
        self.assertEqual(sum(row["event"] == "review-round" for row in self.rows()), 1)
        self.assertEqual(sum(row["event"] == "implementation" for row in self.rows()), 2)
        rc, out = self.orch("land-check", "--repo", checkout, "--ref", ref, "--risk", "low", *common)
        self.assertEqual(rc, 0, out)
        self.assertIn("action: land now", out)

    def test_landing_requires_a_readable_ledger_for_ranges_and_signals(self):
        self.ledger.write_bytes(b"\xff")
        args = ("land-check", "--ref", "PR-7", "--risk", "low")
        rc, out = self.orch(*args)
        self.assertEqual(rc, 3, out)
        self.assertIn("determine the target tip", out)
        for signal in (False, True):
            with self.subTest(signal=signal):
                if signal:
                    self.assets.write_text("preferences: {review: {signal: 'status:cross-review'}}\n")
                flags = () if signal else ("--base", "a" * 40)
                rc, out = self.orch(*args, *flags)
                self.assertEqual(rc, 3, out)
                self.assertIn("restore access to the review ledger", out)

    def test_short_repo_findings_are_anchored_to_checkout(self):
        checkout = self.review_checkout()
        (checkout / "AGENTS.md").write_text("## Orchestration\n- Repo-name: example-app\n")
        base = self.review_commit(checkout, "base")
        head = self.review_commit(checkout, "change")
        rc, out = self.orch("review-round", "--repo-dir", checkout, "--repo", "short", "--ref", "PR-77",
                            "--run-id", "review-77", "--result", "findings", "--finding-class", "security",
                            "--base", base, "--head", head, "--evidence", "unit:passed")
        self.assertEqual(rc, 0, out)
        rc, out = self.orch("land-check", "--repo", checkout, "--ref", "PR-77", "--risk", "low")
        self.assertEqual(rc, 3, out)

    def test_rangeless_review_records_checkout_anchor(self):
        checkout = self.review_checkout()
        (checkout / "AGENTS.md").write_text("## Orchestration\n- Repo-name: example-app\n")
        head = self.review_commit(checkout, "base")
        rc, out = self.orch("review-round", "--repo-dir", checkout, "--repo", "short", "--ref", "PR-78",
                            "--run-id", "review-78", "--result", "findings", "--finding-class", "security")
        self.assertEqual(rc, 0, out)
        rows = [row for row in self.rows() if row["event"] == "review-round"]
        self.assertEqual(rows[0]["checkout_head"], head)
        rc, out = self.orch("land-check", "--repo", checkout, "--ref", "PR-78", "--risk", "low")
        self.assertEqual(rc, 3, out)

    def test_unrelated_checkout_with_same_ref_stays_isolated(self):
        first = self.review_checkout()
        base = self.review_commit(first, "first")
        self.git("update-ref", "refs/remotes/origin/main", base, cwd=first)
        self.git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main", cwd=first)
        second = self.root / "second"
        second.mkdir()
        self.git("init", "-q", cwd=second)
        self.review_commit(second, "second")
        rc, out = self.orch("review-round", "--repo-dir", second, "--ref", "PR-79", "--run-id", "other",
                            "--result", "findings", "--finding-class", "security")
        self.assertEqual(rc, 0, out)
        rc, out = self.orch("land-check", "--repo", first, "--ref", "PR-79", "--risk", "low")
        self.assertEqual(rc, 0, out)

    def test_review_round_isolates_inferred_directory_and_remote_collisions(self):
        for variant in ("directory", "remote"):
            with self.subTest(variant=variant):
                root = self.root / variant
                first = root / "a" / ("web" if variant == "directory" else "alpha-checkout")
                second = root / "b" / "web"
                first.mkdir(parents=True)
                second.mkdir(parents=True)
                for checkout in (first, second):
                    self.git("init", "-q", cwd=checkout)
                (first / "AGENTS.md").write_text("## Orchestration\n- Repo-name: alpha\n")
                remote_name = "different" if variant == "directory" else "web"
                self.git("remote", "add", "origin", f"https://example.invalid/org1/{remote_name}.git", cwd=first)
                self.git("remote", "add", "origin", "https://example.invalid/org2/web.git", cwd=second)
                base = self.review_commit(first, variant + " base")
                self.git("update-ref", "refs/remotes/origin/main", base, cwd=first)
                self.git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main", cwd=first)
                head = self.review_commit(first, variant + " head")
                self.review_commit(second, variant + " unrelated")
                ref = "PR-" + variant
                for number in range(3):
                    rc, out = self.orch("review-round", "--repo-dir", second, "--ref", ref,
                                        "--run-id", f"other-{number}", "--result", "findings",
                                        "--finding-class", "security")
                    self.assertEqual(rc, 0, out)
                rc, out = self.orch("review-round", "--repo-dir", first, "--ref", ref, "--run-id", "ours",
                                    "--result", "clean", "--base", base, "--head", head,
                                    "--evidence", "unit:passed")
                self.assertEqual(rc, 0, out)
                self.assertIn("round: 1/3", out)
                rc, out = self.orch("land-check", "--repo", first, "--ref", ref, "--risk", "low", "--base", base)
                self.assertEqual(rc, 0, out)

    def test_review_round_ignores_legacy_inferred_name_collision(self):
        import json

        checkout = self.root / "a" / "web"
        checkout.mkdir(parents=True)
        self.git("init", "-q", cwd=checkout)
        (checkout / "AGENTS.md").write_text("## Orchestration\n- Repo-name: alpha\n")
        self.git("add", "AGENTS.md", cwd=checkout)
        self.git("remote", "add", "origin", "https://example.invalid/org1/different.git", cwd=checkout)
        base = self.review_commit(checkout, "base")
        head = self.review_commit(checkout, "head")
        legacy = {"event": "review-round", "repo": "web", "ref": "PR-legacy-collision",
                  "result": "findings", "role": "reviewer", "finding_classes": ["security"]}
        self.ledger.write_text("".join(json.dumps(legacy) + "\n" for _ in range(3)))
        rc, out = self.orch("review-round", "--repo-dir", checkout, "--ref", "PR-legacy-collision",
                            "--run-id", "ours", "--result", "findings", "--finding-class", "regression-vs-base",
                            "--base", base, "--head", head, "--evidence", "unit:passed")
        self.assertEqual(rc, 0, out)
        self.assertIn("round: 1/3", out)
        self.assertNotIn("stop-and-redesign", out)

    def test_inferred_name_holds_when_recorded_checkout_head_is_unreachable(self):
        checkout = self.root / "web"
        checkout.mkdir()
        self.git("init", "-q", cwd=checkout)
        policy = checkout / "AGENTS.md"
        policy.write_text("## Orchestration\n- Repo-name: alpha\n")
        self.git("add", "AGENTS.md", cwd=checkout)
        self.review_commit(checkout, "main")
        self.git("checkout", "-b", "feat", cwd=checkout)
        policy.write_text("## Orchestration\n")
        self.git("add", "AGENTS.md", cwd=checkout)
        old_head = self.review_commit(checkout, "before amend")
        rc, out = self.orch("review-round", "--repo-dir", checkout, "--ref", "PR-removed-name",
                            "--run-id", "old", "--result", "findings", "--finding-class", "security")
        self.assertEqual(rc, 0, out)
        row = next(row for row in self.rows() if row.get("event") == "review-round")
        self.assertEqual(row["checkout_head"], old_head)
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "-c", "commit.gpgsign=false",
                 "-c", "core.hooksPath=/dev/null", "commit", "--amend", "-m", "amended", cwd=checkout)
        clone = self.root / "fresh" / "web"
        clone.parent.mkdir()
        self.git("clone", "-q", "--no-local", str(checkout), str(clone), cwd=self.root)
        self.git("symbolic-ref", "--delete", "refs/remotes/origin/HEAD", cwd=clone)
        self.git("remote", "set-url", "origin", "https://example.invalid/org/web.git", cwd=clone)
        rc, _ = orch._git(clone, "cat-file", "-e", old_head)
        self.assertNotEqual(rc, 0)
        for risk in ("low", "high"):
            with self.subTest(risk=risk):
                rc, out = self.orch("land-check", "--repo", clone, "--ref", "PR-removed-name", "--risk", risk)
                self.assertEqual(rc, 3, out)
                self.assertIn("review findings: old", out)

    def test_added_name_preserves_unranged_findings_after_force_push(self):
        for mode in ("branch", "main"):
            with self.subTest(mode=mode):
                root = self.root / mode
                root.mkdir()
                checkout = root / "web"
                checkout.mkdir()
                self.git("init", "-q", "-b", "main", cwd=checkout)
                self.review_commit(checkout, "initial")
                self.git("checkout", "-b", "feature", cwd=checkout)
                self.review_commit(checkout, "feature")
                ref = "PR-" + mode
                rc, out = self.orch("review-round", "--repo-dir", checkout, "--ref", ref,
                                    "--run-id", mode, "--result", "findings", "--finding-class", "security")
                self.assertEqual(rc, 0, out)
                old = self.git("rev-parse", "HEAD", cwd=checkout)
                remote = root / "remote.git"
                self.git("init", "-q", "--bare", str(remote))
                self.git("remote", "add", "origin", str(remote), cwd=checkout)
                self.git("push", "origin", "feature", cwd=checkout)
                if mode == "main":
                    self.git("checkout", "main", cwd=checkout)
                policy = checkout / "AGENTS.md"
                policy.write_text("## Orchestration\n- Repo-name: alpha\n")
                self.git("add", "AGENTS.md", cwd=checkout)
                if mode == "main":
                    self.git("-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                             "-c", "commit.gpgsign=false", "commit", "-m", "add name", cwd=checkout)
                    self.git("checkout", "feature", cwd=checkout)
                    self.git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "rebase", "main", cwd=checkout)
                self.git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "-c", "commit.gpgsign=false",
                         "commit", "--amend", "-m", "amended", cwd=checkout)
                self.git("push", "--force", "origin", "feature", cwd=checkout)
                clone = root / "fresh" / "web"
                clone.parent.mkdir()
                self.git("clone", "-q", "--no-local", "-b", "feature", str(remote), str(clone))
                self.git("remote", "set-url", "origin", "https://example.invalid/org/web.git", cwd=clone)
                self.assertNotEqual(orch._git(clone, "cat-file", "-e", old)[0], 0)
                for risk in ("low", "medium", "high"):
                    rc, out = self.orch("land-check", "--repo", clone, "--ref", ref, "--risk", risk)
                    self.assertEqual(rc, 3, out)
                    self.assertIn("review findings: " + mode, out)

    def test_unrelated_inferred_clean_cannot_clear_findings(self):
        for variant in ("declared", "remote_preferred"):
            with self.subTest(variant=variant):
                root = self.root / variant
                first = root / "a" / "web"
                second = root / "b" / "web"
                first.mkdir(parents=True)
                second.mkdir(parents=True)
                for checkout in (first, second):
                    self.git("init", "-q", cwd=checkout)
                self.review_commit(first, "unnamed")
                if variant == "declared":
                    (first / "AGENTS.md").write_text("## Orchestration\n- Repo-name: alpha\n")
                    self.git("add", "AGENTS.md", cwd=first)
                    self.review_commit(first, "named")
                remote = "web" if variant == "declared" else "shop"
                self.git("remote", "add", "origin", f"https://example.invalid/org1/{remote}.git", cwd=first)
                self.review_commit(second, "unrelated")
                if variant == "declared":
                    self.git("remote", "add", "origin", "https://example.invalid/org2/web.git", cwd=second)
                ref = "PR-" + variant
                rc, out = self.orch("review-round", "--repo-dir", first, "--ref", ref, "--run-id", "ours",
                                    "--result", "findings", "--finding-class", "security")
                self.assertEqual(rc, 0, out)
                rc, out = self.orch("review-round", "--repo-dir", second, "--ref", ref, "--run-id", "theirs",
                                    "--result", "clean")
                self.assertEqual(rc, 0, out)
                for risk in ("low", "medium", "high"):
                    rc, out = self.orch("land-check", "--repo", first, "--ref", ref, "--risk", risk)
                    self.assertEqual(rc, 3, out)
                    self.assertIn("review findings: ours", out)

    def test_declared_from_first_commit_ignores_inferred_collisions(self):
        import json

        for variant in ("directory", "remote"):
            for anchored in (False, True):
                with self.subTest(variant=variant, anchored=anchored):
                    root = self.root / (variant + str(anchored))
                    first = root / "a" / ("web" if variant == "directory" else "alpha-checkout")
                    second = root / "b" / "web"
                    first.mkdir(parents=True)
                    second.mkdir(parents=True)
                    for checkout in (first, second):
                        self.git("init", "-q", cwd=checkout)
                    (first / "AGENTS.md").write_text("## Orchestration\n- Repo-name: alpha\n")
                    self.git("add", "AGENTS.md", cwd=first)
                    base = self.review_commit(first, "first")
                    head = self.review_commit(first, "second")
                    other = self.review_commit(second, "unrelated")
                    remote = "web" if variant == "remote" else "different"
                    self.git("remote", "add", "origin", f"https://example.invalid/org1/{remote}.git", cwd=first)
                    self.git("update-ref", "refs/remotes/origin/main", base, cwd=first)
                    self.git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main", cwd=first)
                    ref = "PR-collision"
                    row = {"event": "review-round", "repo": "web", "ref": ref, "run_id": "other",
                           "result": "findings", "role": "reviewer", "finding_classes": ["security"]}
                    if anchored:
                        row["checkout_head"] = other
                    self.ledger.write_text(json.dumps(row) + "\n")
                    rc, out = self.orch("land-check", "--repo", first, "--ref", ref, "--risk", "low")
                    self.assertEqual(rc, 0, out)
                    rc, out = self.orch("review-round", "--repo-dir", first, "--ref", ref, "--run-id", "ours",
                                        "--result", "clean", "--base", base, "--head", head, "--evidence", "unit:passed")
                    self.assertEqual(rc, 0, out)
                    self.assertIn("round: 1/3", out)

    def test_policy_history_preserves_unanchored_legacy_findings(self):
        import json

        checkout = self.review_checkout()
        policy = checkout / "AGENTS.md"
        policy.write_text("## Orchestration\n- Repo-name: old-app\n")
        self.git("add", "AGENTS.md", cwd=checkout)
        self.review_commit(checkout, "before rename")
        rc, out = self.orch("review-round", "--repo-dir", checkout, "--ref", "PR-80", "--run-id", "old",
                            "--result", "findings", "--finding-class", "security")
        self.assertEqual(rc, 0, out)
        rows = [row for row in self.rows() if row["event"] == "review-round"]
        rows[0].pop("checkout_head")
        self.ledger.write_text("".join(json.dumps(row) + "\n" for row in rows))
        policy.write_text("## Orchestration\n- Repo-name: new-app\n")
        self.git("add", "AGENTS.md", cwd=checkout)
        self.review_commit(checkout, "after rename")
        rc, out = self.orch("land-check", "--repo", checkout, "--ref", "PR-80", "--risk", "low")
        self.assertEqual(rc, 3, out)

    def test_cycle_warns_and_resolves_to_one_name(self):
        self.assets.write_text("preferences: {ledger: {repo_aliases: {a: b, b: a}}}\n")
        rc, out = self.orch("check")
        self.assertEqual(rc, 0, out)
        self.assertIn("warning: repo alias cycle", out)
        self.assertIn("preferences.ledger.repo_aliases", out)
        aliases = orch._repo_aliases({"preferences": {"ledger": {"repo_aliases": {"a": "b", "b": "a"}}}})
        self.assertEqual(aliases["a"], aliases["b"])

    def test_cycle_warning_normalizes_alias_paths(self):
        self.assets.write_text("preferences: {ledger: {repo_aliases: {path/a: b, path/b: a}}}\n")
        rc, out = self.orch("check")
        self.assertEqual(rc, 0, out)
        self.assertIn("warning: repo alias cycle; point a", out)

    def test_delta_resolves_findings_recorded_before_rename(self):
        checkout = self.review_checkout()
        policy = checkout / "AGENTS.md"
        policy.write_text("## Orchestration\n- Repo-name: old-app\n")
        self.git("add", "AGENTS.md", cwd=checkout)
        base = self.review_commit(checkout, "base")
        first = self.review_commit(checkout, "first")
        common = ("review-round", "--repo-dir", checkout, "--ref", "PR-81", "--base", base,
                  "--evidence", "checks:green")
        rc, out = self.orch(*common, "--head", first, "--run-id", "finding", "--result", "findings",
                            "--finding-class", "security")
        self.assertEqual(rc, 0, out)
        policy.write_text("## Orchestration\n- Repo-name: new-app\n")
        self.git("add", "AGENTS.md", cwd=checkout)
        fixed = self.review_commit(checkout, "fix")
        rc, out = self.orch(*common, "--head", fixed, "--run-id", "fix-review", "--result", "clean",
                            "--delta-from", first, "--resolves", "finding")
        self.assertEqual(rc, 0, out)
        self.git("update-ref", "refs/remotes/origin/main", base, cwd=checkout)
        self.git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main", cwd=checkout)
        rc, out = self.orch("land-check", "--repo", checkout, "--ref", "PR-81", "--risk", "low", "--base", base)
        self.assertEqual(rc, 0, out)

    def test_transitive_aliases_hold_findings_for_each_requested_name(self):
        checkout = self.review_checkout()
        (checkout / "AGENTS.md").write_text("## Orchestration\n- Repo-name: new-app\n")
        base = self.review_commit(checkout, "base")
        self.git("update-ref", "refs/remotes/origin/main", base, cwd=checkout)
        self.git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main", cwd=checkout)
        head = self.review_commit(checkout, "change")
        self.assets.write_text("preferences: {ledger: {repo_aliases: {legacy: old-app, old-app: new-app}}}\n")
        rc, out = self.orch("review-round", "--repo-dir", checkout, "--repo", "legacy", "--ref", "PR-82",
                            "--run-id", "finding", "--result", "findings", "--finding-class", "security")
        self.assertEqual(rc, 0, out)
        for name in (None, "legacy", "old-app", "new-app"):
            with self.subTest(name=name):
                args = ("--repo-name", name) if name else ()
                rc, out = self.orch("land-check", "--repo", checkout, "--ref", "PR-82", "--risk", "low", *args)
                self.assertEqual(rc, 3, out)
        rc, out = self.orch("review-round", "--repo-dir", checkout, "--ref", "PR-82", "--run-id", "clean",
                            "--result", "clean", "--base", base, "--head", head, "--evidence", "unit:passed")
        self.assertEqual(rc, 0, out)
        for name in (None, "legacy", "old-app", "new-app"):
            args = ("--repo-name", name) if name else ()
            rc, out = self.orch("land-check", "--repo", checkout, "--ref", "PR-82", "--risk", "low", *args)
            self.assertEqual(rc, 0, out)

    def test_suspicious_worktree_finds_anchored_review(self):
        checkout = self.review_checkout()
        self.review_commit(checkout, "base")
        worktree = self.root / "t3-abcdef12"
        self.git("worktree", "add", "--detach", str(worktree), cwd=checkout)
        rc, out = self.orch("review-round", "--repo-dir", checkout, "--repo", "short", "--ref", "PR-83",
                            "--run-id", "finding", "--result", "findings", "--finding-class", "security")
        self.assertEqual(rc, 0, out)
        rc, out = self.orch("land-check", "--repo", worktree, "--ref", "PR-83", "--risk", "low")
        self.assertEqual(rc, 3, out)
        self.assertIn("review findings: finding", out)

    def test_identity_action_is_replayable_without_hiding_findings(self):
        from tests.hold_actions import assert_hold_action

        checkout = self.review_checkout()
        (checkout / "AGENTS.md").write_text("## Orchestration\n- Repo-name: example-app\n")
        self.review_commit(checkout, "base")
        rc, out = self.orch("review-round", "--repo-dir", checkout, "--ref", "PR-84", "--run-id", "finding",
                            "--result", "findings", "--finding-class", "security")
        self.assertEqual(rc, 0, out)
        land = ("land-check", "--repo", checkout, "--ref", "PR-84", "--risk", "low", "--repo-name", "other")
        rc, out = self.orch(*land)
        self.assertEqual(rc, 3, out)
        assert_hold_action(out, orch.build_parser())
        self.assertIn("map other to example-app", out)
        self.assertNotIn("pass --repo-name", out)
        self.assets.write_text("preferences: {ledger: {repo_aliases: {other: example-app}}}\n")
        rc, out = self.orch(*land)
        self.assertEqual(rc, 3, out)
        self.assertIn("review findings: finding", out)

    def test_nameless_checkout_keeps_anchored_findings_for_all_risks_and_ranges(self):
        checkout = self.root / "t3-abcdef12"
        checkout.mkdir()
        self.git("init", "-q", cwd=checkout)
        base = self.review_commit(checkout, "base")
        self.review_commit(checkout, "head")
        self.git("remote", "add", "origin", "https://example.invalid/team/t3-abcdef12.git", cwd=checkout)
        self.git("update-ref", "refs/remotes/origin/main", base, cwd=checkout)
        self.git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main", cwd=checkout)
        rc, out = self.orch("review-round", "--repo-dir", checkout, "--repo", "short", "--ref", "PR-85",
                            "--run-id", "finding", "--result", "findings", "--finding-class", "security")
        self.assertEqual(rc, 0, out)
        for risk in ("low", "medium", "high"):
            for name in (None, "other"):
                for ranged in (False, True):
                    with self.subTest(risk=risk, name=name, ranged=ranged):
                        options = (("--repo-name", name) if name else ()) + (("--base", base) if ranged else ())
                        rc, out = self.orch("land-check", "--repo", checkout, "--ref", "PR-85", "--risk", risk, *options)
                        self.assertEqual(rc, 3, out)
                        self.assertNotIn("land now", out)
                        rc, out = self.orch("land-check", "--repo", checkout, "--ref", "PR-empty", "--risk", risk, *options)
                        self.assertEqual(rc, 3 if ranged else 0, out)

    def test_fork_recording_is_seen_after_fetching_shared_commits(self):
        checkout = self.review_checkout()
        self.review_commit(checkout, "base")
        fork = self.root / "fork"
        self.git("clone", "-q", str(checkout), str(fork), cwd=self.root)
        self.git("remote", "set-url", "origin", "https://example.invalid/fork/fork.git", cwd=fork)
        rc, out = self.orch("review-round", "--repo-dir", fork, "--ref", "PR-86", "--run-id", "finding",
                            "--result", "findings", "--finding-class", "security")
        self.assertEqual(rc, 0, out)
        rc, out = self.orch("land-check", "--repo", checkout, "--ref", "PR-86", "--risk", "low")
        self.assertEqual(rc, 3, out)
        self.assertIn("review findings: finding", out)

    def test_updating_a_legacy_review_adds_checkout_head(self):
        import json

        checkout = self.review_checkout()
        head = self.review_commit(checkout, "base")
        legacy = {"event": "review-round", "repo": "example", "ref": "PR-87", "run_id": "old",
                  "result": "findings", "role": "reviewer", "finding_classes": None}
        self.ledger.write_text(json.dumps(legacy) + "\n")
        rc, out = self.orch("review-round", "--repo-dir", checkout, "--ref", "PR-87", "--run-id", "old",
                            "--result", "findings", "--finding-class", "security")
        self.assertEqual(rc, 0, out)
        rows = [row for row in self.rows() if row["event"] == "review-round"]
        self.assertEqual(rows[-1]["checkout_head"], head)
