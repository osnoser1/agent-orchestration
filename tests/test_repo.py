import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)
from tests._isolation import UserStateAccess, isolate_module, protect_paths, run_cli  # noqa: E402

setUpModule = isolate_module

_spec = importlib.util.spec_from_file_location("repo_tool", os.path.join(REPO_ROOT, "tools", "repo.py"))
repo = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(repo)


class TestStateIsolation(unittest.TestCase):
    def test_discovery_uses_the_canonical_isolation_module(self):
        self.assertEqual(setUpModule.__module__, "tests._isolation")
        self.assertNotIn("_isolation", sys.modules)

    def test_guard_expands_home_relative_assets_paths(self):
        with contextlib.ExitStack() as stack:
            home = Path(stack.enter_context(tempfile.TemporaryDirectory()))
            profile = home / "profile"
            profile.mkdir()
            ledger = profile / "ledger.jsonl"
            ledger.write_text("original\n", encoding="utf-8")
            stack.enter_context(patch.dict(os.environ, HOME=str(home), USERPROFILE=str(home),
                                           AGENT_ORCHESTRATION_ASSETS="~/profile/assets.yaml"))
            with patch.object(unittest, "addModuleCleanup", side_effect=stack.callback):
                setUpModule()
            with self.assertRaisesRegex(UserStateAccess, "user orchestration state"):
                ledger.read_text(encoding="utf-8")

    def test_guard_blocks_user_state_in_process_and_in_the_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "user-config"
            state.mkdir()
            ledger = state / "ledger.jsonl"
            ledger.write_text("original\n", encoding="utf-8")
            script = Path(REPO_ROOT) / "skills/agent-orchestration/scripts/orch.py"
            args = ("failure", "test failure", "--ref", "item-1", "--ledger", str(ledger))
            with protect_paths(state):
                with self.assertRaisesRegex(UserStateAccess, "user orchestration state"):
                    ledger.read_text(encoding="utf-8")
                with self.assertRaisesRegex(UserStateAccess, "use run_cli"):
                    subprocess.run([sys.executable, "-I", str(script), *args], cwd=tmp, capture_output=True)
                with self.assertRaisesRegex(AssertionError, "user orchestration state"):
                    run_cli(script, *args, cwd=tmp, capture_output=True)
            self.assertEqual(ledger.read_text(encoding="utf-8"), "original\n")
            self.assertEqual(list(state.iterdir()), [ledger])

    @unittest.skipIf(os.name == "nt", "symlinks can require elevated privileges on Windows")
    def test_guard_protects_a_config_path_that_points_outside_its_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = root / "user-config"
            state.mkdir()
            ledger = root / "separate-ledger.jsonl"
            ledger.write_text("original\n", encoding="utf-8")
            alias = state / "ledger.jsonl"
            alias.symlink_to(ledger)
            with protect_paths(state):
                with self.assertRaisesRegex(UserStateAccess, "user orchestration state"):
                    alias.read_text(encoding="utf-8")
            with protect_paths(alias):
                with self.assertRaisesRegex(UserStateAccess, "user orchestration state"):
                    ledger.read_text(encoding="utf-8")


def fixture_dir(test):
    tmp = tempfile.mkdtemp(prefix="test-repo-")
    test.addCleanup(shutil.rmtree, tmp, True)
    terms = patch.dict(os.environ, {"AO_PRIVATE_TERMS": os.path.join(tmp, "missing-terms.txt")})
    terms.start()
    test.addCleanup(terms.stop)
    repo.write_fixture(tmp)
    return tmp


def read(root, rel):
    with open(os.path.join(root, rel), encoding="utf-8", newline="") as fh:
        return fh.read()


class TestRealRepo(unittest.TestCase):
    def test_check_passes_on_this_tree(self):
        self.assertEqual(repo.run_checks(REPO_ROOT).errors, [])

    def test_repo_orchestration_policy_stays_valid(self):
        script = Path(REPO_ROOT, repo.ORCH_ENTRY)
        result = run_cli(script, "policy", "--repo", REPO_ROOT, "--check", cwd=REPO_ROOT,
                         capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("ok: policy valid", result.stdout)

    def test_one_time_backfill_accepts_only_the_reviewed_changelog(self):
        text = read(REPO_ROOT, repo.CHANGELOG_PATH)
        updated = text.split("\n## ", 1)[0].rstrip() + "\n\n" + text[text.index("## 0.63.0\n"):]
        original = re.sub(r"(?ms)^## 0\.62\.0\n.*?(?=^## 0\.60\.0\n)", "", updated)
        self.assertTrue(repo.is_changelog_backfill(original, updated))
        self.assertFalse(repo.is_changelog_backfill(updated, updated))
        self.assertFalse(repo.is_changelog_backfill(original, updated + "\n## 0.58.0\n\n- Extra note.\n"))
        self.assertFalse(repo.is_changelog_backfill(original, updated.replace("quota resets", "quota changes")))

    def test_self_test_fires_every_rule(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = repo.main(["check", "--self-test", "--full"])
        self.assertEqual(rc, 0, buf.getvalue())
        for rule in ("version", "fragment", "harness", "links", "budget", "leak", "private-terms", "model", "pinned", "skills"):
            self.assertIn("%s fired" % rule, buf.getvalue())

    def test_harness_registry_is_alphabetical(self):
        with open(os.path.join(REPO_ROOT, "tools", "harnesses.json"), encoding="utf-8") as fh:
            names = json.load(fh)
        self.assertEqual(names, sorted(names, key=str.casefold))


class TestCheckRules(unittest.TestCase):
    def test_fixture_is_clean(self):
        self.assertEqual(repo.run_checks(fixture_dir(self)).errors, [])

    def test_word_budget_counts_exactly_the_body(self):
        report = repo.run_checks(fixture_dir(self))
        notes = [t for k, t in report.lines if k == "note" and " body:" in t]
        self.assertEqual(notes, ["skills/agent-orchestration/SKILL.md body: 13/%d words" % repo.SKILL_WORD_BUDGET])

    def test_anchor_resolves_against_github_slugs(self):
        slugs = repo.heading_slugs("# A `b` c\n## Dup\n## Dup\n```\n# not a heading\n```\n")
        self.assertEqual(slugs, {"a-b-c", "dup", "dup-1"})


class TestPointers(unittest.TestCase):
    REF = "skills/agent-orchestration/references/harnesses.md"

    def errors_for(self, rel, extra):
        root = fixture_dir(self)
        write(root, self.REF, read(root, self.REF) + "\n## Requested model (after dispatch)\n\n## Quota: switch\n")
        write(root, rel, (read(root, rel) if os.path.exists(os.path.join(root, rel)) else "") + extra)
        return [e for e in repo.run_checks(root).errors if e.startswith("pointers")]

    def test_emphasis_and_angle_bracket_links(self):
        root = fixture_dir(self)
        write(root, self.REF, read(root, self.REF) + "\n## _Emphasized_ Heading\n")
        write(root, "README.md", read(root, "README.md") + "\n(`references/harnesses.md`, **Emphasized Heading**)\n")
        self.assertEqual([e for e in repo.run_checks(root).errors if e.startswith("pointers")], [])

    def test_dangling_bold_pointer_is_one_error_line(self):
        self.assertEqual(self.errors_for("README.md", "\n(`references/harnesses.md`, **No Such Section**)\n"),
                         ["pointers: README.md:11: pointer to references/harnesses.md **No Such Section** has no such heading"])

    def test_matching_ignores_case_backticks_qualifiers_and_step_tails(self):
        ok = ("(`references/harnesses.md`, **requested MODEL**, step 1) (references/harnesses.md, **`Quota`**) "
              "(`references/harnesses.md`, **Harnesses**) see references/harnesses.md#harnesses.\n")
        self.assertEqual(self.errors_for("skills/agent-orchestration/references/other.md", ok), [])

    def test_anchor_and_missing_file(self):
        errs = self.errors_for("AGENTS.md", "\nSee `references/harnesses.md#nope` and (`references/gone.md`, **X**) and "
                                            "(`skills/agent-orchestration/references/gone.md`, **Y**).\n")
        self.assertEqual(len(errs), 3, errs)
        self.assertIn("pointer to references/harnesses.md #nope has no such heading", errs[0])
        self.assertIn("pointer to references/gone.md **X**: no such file", errs[1])
        self.assertIn("pointer to skills/agent-orchestration/references/gone.md **Y**: no such file", errs[2])

    def test_fenced_pointers_and_markdown_links_are_skipped(self):
        text = "\n```\n(`references/harnesses.md`, **Nope**)\n```\n[x](references/harnesses.md#harnesses)\n"
        self.assertEqual(self.errors_for("skills/agent-orchestration/SKILL.md", text), [])

    def test_a_qualifier_is_not_a_prefix_match(self):
        self.assertEqual(len(self.errors_for("README.md", "\n(`references/harnesses.md`, **Requested**)\n")), 1)


def snapshot(cases):
    return "".join("=== %s\nrc: %s\nnote: %s\naction: %s\n" % c for c in cases)


class TestGoldenDiff(unittest.TestCase):
    OLD = {"select": snapshot([("a", 0, "x", "dispatch codex/gpt @ medium now; tail"), ("b", 3, "x", "ask the user"),
                               ("c", 0, "x", "same"), ("gone", 0, "x", "z")]),
           "classify": snapshot([("k", 0, "x", "k")])}
    NEW = {"select": snapshot([("a", 0, "x", "dispatch agy/gemini @ medium now; tail"), ("b", 0, "x", "dispatch y (see z)"),
                               ("c", 0, "y", "same"), ("new", 0, "x", "z")]),
           "classify": snapshot([("k", 0, "x", "k")])}

    def test_compact_lines_stay_within_the_output_contract(self):
        old = {"select": snapshot([("a", 0, "x", "dispatch " + "o" * 190 + " now")])}
        new = {"select": snapshot([("a", 0, "x", "ask " + "n" * 190 + " once")])}
        lines, _, _ = repo.golden_diff_lines(new, old)
        self.assertTrue(all(len(l) <= 350 for l in lines), [len(l) for l in lines])
        self.assertTrue(any("…" in l for l in lines))
        full, _, _ = repo.golden_diff_lines(new, old, True)
        self.assertTrue(any(len(l) > 350 for l in full))

    def test_groups_counts_and_decision_changes(self):
        lines, total, groups = repo.golden_diff_lines(self.NEW, self.OLD)
        self.assertEqual(lines, [
            "select: 3 changed case(s), 1 added, 1 removed",
            "select: [dispatch codex/gpt @ medium now -> dispatch agy/gemini @ medium now]; tail: 1",
            "select: ask the user -> dispatch y: 1",
            "select: rc 3 -> rc 0: 1",
            "select: same rc and action, other output changed: 1",
        ])
        self.assertEqual((total, groups), (5, 1))

    def test_decision_lists_are_capped(self):
        old = {"g": snapshot([("c%02d" % i, 0, "x", "old %d" % i) for i in range(15)])}
        new = {"g": snapshot([("c%02d" % i, 0, "x", "new %d" % i) for i in range(15)])}
        lines, _, _ = repo.golden_diff_lines(new, old)
        self.assertEqual(len(lines), 12)
        self.assertEqual(lines[-1], "… 5 more (rerun with --full)")
        self.assertEqual(len(repo.golden_diff_lines(new, old, full=True)[0]), 16)

    def test_decision_change_keeps_shared_segments_once(self):
        self.assertEqual(repo.decision_change("a; b; c", "a; d; c"), "a; [b -> d]; c")
        self.assertEqual(repo.decision_change("a; b", "a; b; e"), "a; b; [(none) -> e]")
        self.assertEqual(repo.decision_change("x", "y"), "x -> y")

    def test_against_a_git_ref(self):
        root = fixture_dir(self)
        write(root, repo.GOLDEN_DIR + "/select.txt", self.OLD["select"])
        repo._git_repo(root)
        out = []
        self.assertEqual(repo.cmd_golden_diff(root, "HEAD", out=out.append), 0)
        self.assertEqual(out, ["ok: no golden changes"])
        write(root, repo.GOLDEN_DIR + "/select.txt", self.NEW["select"])
        write(root, repo.GOLDEN_DIR + "/history.txt", snapshot([("h", 0, "x", "h")]))
        out = []
        self.assertEqual(repo.cmd_golden_diff(root, "HEAD", out=out.append), 0)
        self.assertEqual(out[0], "history: 0 changed case(s), 1 added, 0 removed")
        self.assertEqual(out[-1], "ok: 6 case(s) changed across 2 group(s)")

    def test_unknown_base_is_an_error(self):
        root = git_fixture(self)
        out = []
        self.assertEqual(repo.cmd_golden_diff(root, "no-such-ref", out=out.append), 1)
        self.assertTrue(out[0].startswith("error: golden-diff: cannot read tests/fixtures/golden at no-such-ref"), out)
        self.assertTrue(out[-1].startswith("error: 1 problem(s); action: "), out)


class TestRelease(unittest.TestCase):
    def prepare(self, mode=None, fragments=(), tagged=True):
        root = fixture_dir(self)
        for path, text in fragments:
            write(root, path, text)
        if mode is not None:
            cfg = json.loads(read(root, repo.VERSIONS_PATH))
            cfg["release"] = {"mode": mode}
            write(root, repo.VERSIONS_PATH, json.dumps(cfg))
        repo._git_repo(root, ("-b", "trunk"))
        git(root, "config", "user.name", "fixture")
        git(root, "config", "user.email", "fixture@example.com")
        git(root, "config", "commit.gpgsign", "false")
        remote = tempfile.mkdtemp(prefix="test-release-origin-")
        self.addCleanup(shutil.rmtree, remote, True)
        git(remote, "init", "--bare", "-q", "-b", "trunk")
        git(root, "remote", "add", "origin", remote)
        git(root, "push", "-q", "origin", "trunk")
        if tagged:
            git(root, "tag", "-a", "v1.0.0", "-m", "Existing release")
            git(root, "push", "-q", "origin", "refs/tags/v1.0.0")
        return root, remote

    def run_release(self, root, publish, fail_pr=False, fail_release=False, overrides=None,
                    check_fn=repo.run_checks, before_branch_push=None):
        calls, lines = [], []

        def run(argv, cwd):
            calls.append(tuple(argv))
            if overrides and tuple(argv) in overrides:
                return overrides[tuple(argv)]
            if argv == ["git", "remote", "get-url", "origin"]:
                return 0, "https://github.com/acme/widgets.git\n"
            if argv[:3] == ["env", "GOLDEN_UPDATE=1", sys.executable]:
                return 0, ""
            if argv[:3] == ["gh", "pr", "list"]:
                return 0, ""
            if argv[:3] == ["gh", "pr", "create"]:
                return (1, "HTTP 502") if fail_pr else (0, "https://github.com/acme/widgets/pull/1\n")
            if argv[:3] == ["gh", "release", "view"]:
                return 1, "release not found"
            if argv[:3] == ["gh", "release", "create"]:
                return (1, "HTTP 502") if fail_release else (0, "")
            if before_branch_push and argv[:2] == ["git", "push"] and argv[-1].endswith(":refs/heads/trunk"):
                before_branch_push()
            return repo.sh(argv, cwd)

        with patch.object(repo, "release_notice_lines", return_value=[]):
            rc = repo.cmd_release(root, publish, run, check_fn, out=lines.append)
        return rc, lines, calls

    def test_missing_or_invalid_fragments_block_publish(self):
        cases = (
            ((), "action: merge a valid changes/<branch-slug>.md"),
            ((("changes/invalid.md", "---\nbump: minor\n---\n"),), "write changelog bullets"),
        )
        for fragments, expected in cases:
            with self.subTest(fragments=fragments):
                root, remote = self.prepare(fragments=fragments)
                rc, lines, calls = self.run_release(root, publish=True)
                self.assertEqual(rc, 1, lines)
                self.assertIn(expected, "\n".join(lines))
                self.assertFalse(any(call[:2] in (("git", "commit"), ("git", "push"), ("git", "tag")) for call in calls))
                self.assertEqual(git(remote, "tag", "--list").splitlines(), ["v1.0.0"])

    def test_untagged_current_version_blocks_the_next_release(self):
        root, _ = self.prepare(fragments=((repo.FIX_FRAGMENT_PATH, repo.FIX_FRAGMENT),), tagged=False)
        git(root, "tag", "v1.0.0")  # a tag that only exists locally is insufficient
        rc, lines, calls = self.run_release(root, publish=True)
        self.assertEqual(rc, 1, lines)
        self.assertIn("action: tag the release commit for v1.0.0 first", lines[-1])
        self.assertFalse(any(call[:2] in (("git", "commit"), ("git", "push"), ("git", "tag")) for call in calls))

    def test_release_uses_highest_bump_and_builds_one_deterministic_entry(self):
        cases = (("patch", "1.0.1"), ("minor", "1.1.0"), ("major", "2.0.0"))
        for level, want in cases:
            with self.subTest(level=level):
                root, _ = self.prepare(fragments=(
                    ("changes/z-quiet.md", repo.FIX_FRAGMENT),
                    ("changes/b-second.md", f"---\nbump: {level}\n---\n\n- Second.\n"),
                    ("changes/a-first.md", "---\nbump: patch\n---\n\n- First.\n- Second.\n"),
                ))
                version, files, fragments = repo.release_plan(root, "HEAD")
                self.assertEqual(version, want)
                self.assertEqual(fragments, ["changes/a-first.md", "changes/b-second.md", "changes/z-quiet.md"])
                self.assertIn(f"## {want}\n\n- First.\n- Second.\n\n## 1.0.0", files[repo.CHANGELOG_PATH])
                self.assertNotIn(repo.NO_ORCHESTRATOR_CHANGES, files[repo.CHANGELOG_PATH])
                self.assertEqual(files[".claude-plugin/plugin.json"], read(root, ".claude-plugin/plugin.json").replace("1.0.0", want))
                self.assertEqual(files[repo.SKILL_PATH + "SKILL.md"], repo.FIX_SKILL.replace("1.0.0", want))

    def test_default_pr_mode_dry_run_retry_and_post_merge_tag(self):
        root, remote = self.prepare(fragments=((repo.FIX_FRAGMENT_PATH, repo.FIX_FRAGMENT),))
        original = git(root, "rev-parse", "HEAD")
        git(root, "config", "push.followTags", "true")
        git(root, "tag", "-a", "local-only", "-m", "Unrelated local tag")
        rc, lines, calls = self.run_release(root, publish=False)
        self.assertEqual(rc, 0, lines)
        self.assertIn("open a release PR into trunk", "\n".join(lines))
        self.assertIn("standing authorization", lines[-1])
        self.assertFalse(any(call[:2] in (("git", "commit"), ("git", "push")) for call in calls))
        rc, lines, _ = self.run_release(root, publish=True, fail_pr=True)
        self.assertEqual(rc, 1, lines)
        self.assertIn("HTTP 502", "\n".join(lines))
        release_sha = git(remote, "rev-parse", "refs/heads/release/v1.0.1")
        rc, lines, calls = self.run_release(root, publish=True)
        self.assertEqual(rc, 0, lines)
        self.assertIn("ok: release PR https://github.com/acme/widgets/pull/1", lines[-1])
        self.assertFalse(any(call[:2] in (("git", "commit"), ("git", "push")) for call in calls))
        self.assertEqual(git(remote, "rev-parse", "refs/heads/trunk"), original)
        self.assertEqual(git(remote, "tag", "--list").splitlines(), ["v1.0.0"])
        git(root, "fetch", "origin", "refs/heads/release/v1.0.1")
        write(root, "changes/next.md", repo.FIX_FRAGMENT.replace("bump: patch", "bump: minor"))
        git(root, "add", "-A")
        git(root, "commit", "-qm", "another fragment lands first")
        git(root, "merge", "--squash", release_sha.strip())
        git(root, "commit", "-qm", "squash merge the release")
        squashed = git(root, "rev-parse", "HEAD")
        repo._append(root, "README.md", "\nLater work.\n")
        git(root, "commit", "-qam", "subsequent change")
        git(root, "push", "-q", "--no-follow-tags", "origin", "trunk")
        rc, lines, _ = self.run_release(root, publish=True)
        self.assertEqual(rc, 0, lines)
        self.assertEqual(git(remote, "rev-parse", "refs/tags/v1.0.1^{commit}"), squashed)
        self.assertNotEqual(squashed, release_sha)
        self.assertTrue(Path(root, "changes/next.md").is_file())
        self.assertEqual(git(remote, "tag", "--list").splitlines(), ["v1.0.0", "v1.0.1"])
        view = ("gh", "release", "view", "v1.0.1", "--repo", "acme/widgets")
        rc, lines, _ = self.run_release(root, publish=False, overrides={view: (0, "already published")})
        self.assertEqual(rc, 0, lines)
        self.assertIn("dry run v1.1.0", lines[-1])

    def test_commit_mode_pushes_and_resumes_at_release_creation(self):
        root, remote = self.prepare("commit", ((repo.FIX_FRAGMENT_PATH, repo.FIX_FRAGMENT),))
        rc, lines, calls = self.run_release(root, publish=True, fail_release=True)
        self.assertEqual(rc, 1, lines)
        self.assertIn("rerun release --publish", lines[-1])
        tag = git(remote, "rev-parse", "refs/tags/v1.0.1^{commit}")
        self.assertEqual(git(remote, "rev-parse", "refs/heads/trunk"), tag)
        self.assertTrue(any(call[:2] == ("env", "GOLDEN_UPDATE=1") for call in calls))
        self.assertFalse(any(call[:2] == ("gh", "pr") for call in calls))
        self.assertEqual(git(root, "status", "--porcelain"), "")
        git(root, "pull", "--ff-only", "origin", "trunk")
        self.assertFalse(Path(root, repo.FIX_FRAGMENT_PATH).exists())
        self.assertIn("## 1.0.1\n\n- No orchestrator-facing changes.", read(root, repo.CHANGELOG_PATH))
        rc, lines, calls = self.run_release(root, publish=True)
        self.assertEqual(rc, 0, lines)
        self.assertFalse(any(call[:2] in (("git", "commit"), ("git", "push"), ("git", "tag")) for call in calls))
        self.assertTrue(any(call[:3] == ("gh", "release", "create") for call in calls))

    def test_release_blocks_dirty_checkout_and_diverged_head(self):
        root, _ = self.prepare(fragments=((repo.FIX_FRAGMENT_PATH, repo.FIX_FRAGMENT),))
        repo._append(root, "README.md", "\nChanged.\n")
        rc, lines, _ = self.run_release(root, publish=True)
        self.assertEqual(rc, 1, lines)
        self.assertIn("working tree is not clean", "\n".join(lines))
        git(root, "commit", "-qam", "local")
        rc, lines, _ = self.run_release(root, publish=True)
        self.assertEqual(rc, 1, lines)
        self.assertIn("HEAD is not origin/trunk", "\n".join(lines))

    def test_release_tag_guards_check_commit_and_release_status(self):
        head, other = "a" * 40, "b" * 40
        tag = "v1.0.1"
        ref = f"refs/tags/{tag}"
        local = ("git", "rev-parse", "--verify", "--quiet", ref + "^{commit}")
        remote = ("git", "ls-remote", "--tags", "origin", ref, ref + "^{}")
        view = ("gh", "release", "view", tag, "--repo", "acme/widgets")
        annotated = f"{other}\t{ref}\n{head}\t{ref}^{{}}\n"
        defaults = {local: (1, ""), remote: (0, ""), view: (1, "release not found")}

        def responses(overrides):
            answers = {**defaults, **overrides}
            return lambda argv, _: answers[tuple(argv)]

        cases = (
            ({local: (0, other)}, "exists locally"),
            ({remote: (0, f"{other}\t{ref}")}, "exists on origin"),
            ({remote: (0, annotated), view: (0, "exists")}, "already exists"),
            ({remote: (0, annotated), view: (1, "HTTP 503")}, "cannot query GitHub releases"),
            ({remote: (0, annotated), view: (1, "repository not found")}, "cannot query GitHub releases"),
            ({remote: (1, "not reachable")}, "not reachable"),
        )
        state = {"repo": "acme/widgets", "tag": tag}
        for overrides, expected in cases:
            with self.subTest(expected=expected), self.assertRaisesRegex(ValueError, expected):
                repo.release_tag_steps(".", responses(overrides), state, head)

        steps = repo.release_tag_steps(".", responses({remote: (0, annotated)}), state, head)
        self.assertEqual([step[1:3] for step in steps], [["tag", "-a"], ["release", "create"]])
        steps = repo.release_tag_steps(".", responses({local: (0, head)}), state, head)
        self.assertEqual([step[1:3] for step in steps], [["push", "--no-follow-tags"], ["release", "create"]])

    def test_release_preconditions_block_publish_before_writes(self):
        root, _ = self.prepare(fragments=((repo.FIX_FRAGMENT_PATH, repo.FIX_FRAGMENT),))
        failing_report = repo.Report()
        failing_report.error("links", "missing file")
        cases = (
            ({("git", "ls-remote", "--symref", "origin", "HEAD"): (1, "origin unreachable")}, repo.run_checks, "origin unreachable"),
            ({("git", "ls-remote", "--symref", "origin", "HEAD"): (0, "")}, repo.run_checks, "cannot discover the default branch"),
            ({("git", "remote", "get-url", "origin"): (0, "/tmp/remote")}, repo.run_checks, "cannot derive owner/repo"),
            ({}, lambda _: failing_report, "check has 1 error(s)"),
        )
        for overrides, check_fn, expected in cases:
            with self.subTest(expected=expected):
                rc, lines, calls = self.run_release(root, publish=True, overrides=overrides, check_fn=check_fn)
                self.assertEqual(rc, 1, lines)
                self.assertIn(expected, "\n".join(lines))
                self.assertFalse(any(call[:2] in (("git", "commit"), ("git", "push"), ("git", "tag")) for call in calls))

    def test_release_rejects_invalid_mode_and_version_disagreement(self):
        root, _ = self.prepare("invalid", ((repo.FIX_FRAGMENT_PATH, repo.FIX_FRAGMENT),))
        repo._edit(root, ".claude-plugin/plugin.json", "1.0.0", "1.1.0")
        git(root, "commit", "-qam", "configure invalid release")
        git(root, "push", "-q", "origin", "trunk")
        rc, lines, _ = self.run_release(root, publish=True)
        self.assertEqual(rc, 1, lines)
        output = "\n".join(lines)
        self.assertIn("set release.mode to pr or commit in tools/versions.json", output)
        self.assertIn("versions are not in sync", output)

    def test_commit_mode_push_failure_leaves_the_remote_untouched(self):
        root, remote = self.prepare("commit", ((repo.FIX_FRAGMENT_PATH, repo.FIX_FRAGMENT),))
        competitor = tempfile.mkdtemp(prefix="test-release-competing-")
        self.addCleanup(shutil.rmtree, competitor, True)
        git(competitor, "clone", "-q", remote, ".")
        repo._append(competitor, "README.md", "\nCompeting change.\n")
        git(competitor, "commit", "-qam", "advance trunk")

        def advance():
            git(competitor, "push", "-q", "origin", "trunk")

        rc, lines, calls = self.run_release(root, publish=True, before_branch_push=advance)
        self.assertEqual(rc, 1, lines)
        self.assertIn("git push --no-follow-tags origin", "\n".join(lines))
        self.assertEqual(git(remote, "rev-parse", "trunk"), git(competitor, "rev-parse", "HEAD"))
        self.assertEqual(git(remote, "tag", "--list").splitlines(), ["v1.0.0"])
        self.assertFalse(any(call[:2] == ("git", "tag") or call[:2] == ("gh", "release") for call in calls))

    def test_release_lists_only_in_progress_owners_by_default(self):
        root = Path(fixture_dir(self))
        assets, plans = root / "assets.yaml", root / "plans"
        plans.mkdir()
        template = ("## Current state\n- Owner thread: {owner}\n"
                    "| ID | Item | State | Needs owner |\n|---|---|---|---|\n"
                    "| work | Rollout | {state} | no |\n")
        for owner, state in (("active", "in progress"), ("idle", "pending"), ("finished", "done")):
            (plans / (owner + ".md")).write_text(template.format(owner=owner, state=state))
        for mode, expected in (("active-only", {"active"}), ("all", {"active", "idle", "finished"}), ("none", set())):
            assets.write_text("preferences:\n  release: {notify: " + mode + "}\nproviders: []\n")
            with patch.dict(os.environ, {"AGENT_ORCHESTRATION_ASSETS": str(assets)}):
                lines = repo.release_notice_lines(root, False)
            self.assertEqual({line.removeprefix("release notice: ") for line in lines}, expected)


def git_fixture(test, init_args=()):
    root = fixture_dir(test)
    repo._git_repo(root, init_args)
    return root


def git(root, *args):
    rc, out = repo.sh(["git"] + repo.GIT_FIXTURE_CFG + list(args), root)
    assert rc == 0, out
    return out


def write(root, rel, text):
    path = os.path.join(root, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as fh:
        fh.write(text)


class TestFileDiscovery(unittest.TestCase):
    def test_ignored_files_are_skipped_when_git_is_a_file(self):
        # a worktree or submodule keeps `.git` as a file, not a directory
        gitdir = tempfile.mkdtemp(prefix="test-gitdir-")
        self.addCleanup(shutil.rmtree, gitdir, True)
        root = fixture_dir(self)
        write(root, ".gitignore", "__pycache__/\n")
        repo._git_repo(root, ["--separate-git-dir", os.path.join(gitdir, "g")])
        self.assertTrue(os.path.isfile(os.path.join(root, ".git")))
        write(root, "__pycache__/n.md", "see /home/bob/x\n")
        write(root, "docs/new.md", "ok\n")
        self.assertEqual(repo.run_checks(root).errors, [])
        self.assertIn("docs/new.md", repo.list_md(root))  # untracked but not ignored
        self.assertNotIn("__pycache__/n.md", repo.list_md(root))

    def test_untracked_unignored_file_is_still_linted(self):
        root = git_fixture(self)
        write(root, "docs/new.md", "see /home/bob/x\n")
        self.assertTrue(any(e.startswith("leak:") for e in repo.run_checks(root).errors))

    def test_walk_fallback_when_git_fails(self):
        root = fixture_dir(self)  # not a repository
        write(root, "docs/new.md", "see /home/bob/x\n")
        self.assertTrue(any(e.startswith("leak:") for e in repo.run_checks(root).errors))


class TestBaseGuard(unittest.TestCase):
    COMPLETE_BODY = "## Generality\nAny provider.\n## Configurability\nFixed format.\n## Determinism\nCompare fragments.\n## Verification\nOffline checks passed.\n## Not verified\nNo gaps.\n"

    def guards(self, root, body=COMPLETE_BODY):
        errors = repo.run_checks(root, base="HEAD").errors
        git(root, "add", "-A")
        git(root, "commit", "-qm", "change")
        write(root, "body.md", body)
        lines = []
        rc = repo.cmd_check_pr(root, "HEAD~1", os.path.join(root, "body.md"), out=lines.append)
        return errors, rc, lines

    def test_pr_requires_verification_and_not_verified(self):
        body = self.COMPLETE_BODY
        self.assertEqual(list(repo.pr_body_errors(body)), [])
        for section, content in (("Verification", "Offline checks passed."), ("Not verified", "No gaps.")):
            with self.subTest(section=section):
                self.assertEqual(
                    list(repo.pr_body_errors(body.replace(f"## {section}\n{content}\n", ""))),
                    [f"expected one ## {section} section"],
                )
                self.assertEqual(
                    list(repo.pr_body_errors(body.replace(content, "<!-- Template guidance -->"))),
                    [f"fill in ## {section}"],
                )

    def test_comment_only_gate_edit_needs_no_friction(self):
        for friction in ("", "## Friction\n- none: no gate behaviour change\n"):
            with self.subTest(friction=friction):
                root = git_fixture(self)
                write(root, "tests/fixtures/happy-paths.json",
                      '{"workflows": [{"steps": {"dispatch": [{}]}}]}')
                write(root, "tools/happy-path-budgets.json", '{"default": 1, "overrides": {}}')
                write(root, repo.ORCH_CORE, "# Gate comnent.\n")
                git(root, "add", "-A")
                git(root, "commit", "-qm", "baseline for friction")
                write(root, repo.ORCH_CORE, "# Gate comment.\n")
                write(root, repo.FIX_FRAGMENT_PATH, repo.FIX_FRAGMENT)
                _, rc, lines = self.guards(root, self.COMPLETE_BODY + friction)
                self.assertEqual(rc, 0, lines)

    def test_budget_only_increase_needs_a_reason(self):
        root = git_fixture(self)
        write(root, "tests/fixtures/happy-paths.json", '{"workflows": [{"steps": {"decide": [{}]}}]}')
        budgets = "tools/happy-path-budgets.json"
        write(root, budgets, '{"default": 1, "overrides": {}}')
        git(root, "add", "-A")
        git(root, "commit", "-qm", "baseline budget")
        write(root, budgets, '{"default": 2, "overrides": {}}')
        _, rc, lines = self.guards(root, "## Friction\n- decide: 1 -> 1\n")
        self.assertEqual(rc, 1, lines)
        self.assertIn("state a reason in ## Friction for raising the decide budget from 1 to 2", "\n".join(lines))
        body = os.path.join(root, "body.md")
        Path(body).write_text("## Friction\n- decide: 1 -> 1 | Reserve a call for a receipt migration.\n")
        self.assertEqual(repo.cmd_check_pr(root, "HEAD~1", body, out=lines.append), 0, lines)

    def test_legacy_gate_paths_are_ignored_and_new_scenario_above_default_requires_reason(self):
        root = git_fixture(self)
        fixtures = "tests/fixtures/happy-paths.json"
        budgets = "tools/happy-path-budgets.json"
        write(root, fixtures, '{"workflows": [{"steps": {"decide": [{}]}}]}')
        write(root, budgets, '{"default": 1, "overrides": {}, "gate_paths": "unused"}')
        git(root, "add", "-A")
        git(root, "commit", "-qm", "baseline with custom gate path")
        write(root, "gate.py", "# updated gate")
        _, rc, lines = self.guards(root, "")
        self.assertEqual(rc, 0, lines)
        self.assertIn("ok: PR does not change the published skill", lines)
        write(root, fixtures, '{"workflows": [{"steps": {"decide": [{}], "new-step": [{}, {}]}}]}')
        write(root, budgets, '{"default": 1, "overrides": {"new-step": 2}}')
        _, rc, lines = self.guards(root, "## Friction\n- new-step: 0 -> 2\n")
        self.assertEqual(rc, 1, lines)
        self.assertIn("- new-step: 0 -> 2 | <reason>", lines)
        body = os.path.join(root, "body.md")
        Path(body).write_text("## Friction\n- new-step: 0 -> 2 | The second call records the receipt.\n")
        self.assertEqual(repo.cmd_check_pr(root, "HEAD~1", body, out=lines.append), 0, lines)

    def test_flag_and_retirement_require_only_affected_friction_rows(self):
        root = git_fixture(self)
        fixtures = "tests/fixtures/happy-paths.json"
        write(root, fixtures,
              '{"workflows": [{"steps": {"kept": [{}], "retired": [{}, {}], "flagged": [{"orch": ["land-check"]}]}}]}')
        write(root, "tools/happy-path-budgets.json", '{"default": 1, "overrides": {"retired": 2}}')
        git(root, "add", "-A")
        git(root, "commit", "-qm", "baseline with a scenario to retire")
        write(root, fixtures,
              '{"workflows": [{"steps": {"kept": [{"orch": ["check"]}], '
              '"flagged": [{"orch": ["land-check", "--receipt=run.json"]}]}}]}')
        write(root, "tools/happy-path-budgets.json", '{"default": 1, "overrides": {}}')
        _, rc, lines = self.guards(root, "")
        self.assertEqual(rc, 1, lines)
        self.assertEqual([line for line in lines if line.startswith("- ")],
                         ["- flagged: 1 -> 1 | <reason>", "- retired: 2 -> 0 | <reason>"])
        body = os.path.join(root, "body.md")
        rows = "## Friction\n- none: no gate behaviour change\n- flagged: 1 -> 1 | The gate needs the receipt.\n"
        Path(body).write_text(rows + "- retired: 2 -> 0\n")
        lines.clear()
        self.assertEqual(repo.cmd_check_pr(root, "HEAD~1", body, out=lines.append), 1, lines)
        self.assertIn("error: check-pr: state a reason in ## Friction for retiring retired", lines)
        self.assertIn("- retired: 2 -> 0 | <reason>", lines)
        self.assertNotIn("unknown or duplicate Friction scenario: none", "\n".join(lines))
        Path(body).write_text(rows + "- retired: 2 -> 0 | The gate was removed.\n")
        self.assertEqual(repo.cmd_check_pr(root, "HEAD~1", body, out=lines.append), 0, lines)

    def test_behaviour_ends_with_the_stale_override_edit(self):
        behaviour = repo.load_behaviour()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            write(root, behaviour.HAPPY_PATHS, '{"workflows": [{"steps": {"current": [{}]}}]}')
            write(root, behaviour.BUDGETS, '{"default": 1, "overrides": {"retired": 1}}')
            args = repo.build_parser().parse_args(["behaviour", "--root", directory])
            lines = []
            with patch.object(repo, "load_behaviour", return_value=behaviour), patch.object(
                behaviour, "replay", return_value=[]
            ):
                self.assertEqual(repo.cmd_behaviour(args, out=lines.append), 1)
        self.assertEqual(lines, [
            f"error: 1 problem(s); action: remove overrides for unknown scenarios from {behaviour.BUDGETS}: retired",
        ])

    def test_behaviour_reports_overage_slack_and_response_corrections(self):
        behaviour = repo.load_behaviour()
        args = repo.build_parser().parse_args(["behaviour"])
        lines = []
        outcomes = [
            ("over", 2, 1, "exceeds budget", False),
            ("slack", 1, 2, "below budget; unexpected response", True),
        ]
        with patch.object(repo, "load_behaviour", return_value=behaviour), patch.object(
            behaviour, "replay", return_value=[]
        ), patch.object(behaviour, "replay_happy_paths", return_value=outcomes):
            self.assertEqual(repo.cmd_behaviour(args, out=lines.append), 1)
        self.assertIn("shorten the path", lines[-1])
        self.assertIn("lower each unused budget", lines[-1])
        self.assertIn("restore the replay contract or update the fixtures", lines[-1])

    def test_checks_require_exactly_one_new_valid_fragment(self):
        cases = (
            ((), "found 0"),
            (((repo.FIX_FRAGMENT_PATH, repo.FIX_FRAGMENT),), None),
            (((repo.FIX_FRAGMENT_PATH, repo.FIX_FRAGMENT), ("changes/other.md", repo.FIX_FRAGMENT)), "found 2"),
            (((repo.FIX_FRAGMENT_PATH, repo.FIX_FRAGMENT.replace("patch", "tiny")),), "exactly one bump"),
            (((repo.FIX_FRAGMENT_PATH, repo.FIX_FRAGMENT.replace(repo.NO_ORCHESTRATOR_CHANGES, "- TODO")),), "changelog bullets"),
            ((("changes/nested/wrong.md", repo.FIX_FRAGMENT),), "branch-slug"),
        )
        for fragments, finding in cases:
            with self.subTest(fragments=fragments):
                root = git_fixture(self)
                repo._append(root, repo.SKILL_PATH + "SKILL.md", "\nSkill update.\n")
                for path, text in fragments:
                    write(root, path, text)
                errors, rc, lines = self.guards(root)
                if finding is None:
                    self.assertEqual(errors, [])
                    self.assertEqual(rc, 0, lines)
                else:
                    self.assertTrue(any(error.startswith("fragment:") and finding in error for error in errors), errors)
                    self.assertEqual(rc, 1, lines)
                    self.assertIn(finding, "\n".join(lines))

    def test_changelog_pointer_headings_in_committed_fragments(self):
        for section, valid in (("Harnesses", True), ("Missing heading", False)):
            with self.subTest(section=section):
                root = git_fixture(self)
                write(root, repo.FIX_FRAGMENT_PATH,
                      f"---\nbump: patch\n---\n\n- Dispatch: see harnesses.md under {section}.\n")
                errors, rc, lines = self.guards(root)
                if valid:
                    self.assertEqual(errors, [])
                    self.assertEqual(rc, 0, lines)
                else:
                    self.assertTrue(any("has no heading 'Missing heading'" in error for error in errors), errors)
                    self.assertEqual(rc, 1, lines)
                    self.assertIn("has no heading 'Missing heading'", "\n".join(lines))
                    self.assertIn("--body-file <file>", lines[-1])

    def test_existing_fragments_cannot_be_edited_or_removed(self):
        for remove in (True, False):
            with self.subTest(remove=remove):
                root = fixture_dir(self)
                write(root, repo.FIX_FRAGMENT_PATH, repo.FIX_FRAGMENT)
                repo._git_repo(root)
                if remove:
                    Path(root, repo.FIX_FRAGMENT_PATH).unlink()
                else:
                    repo._append(root, repo.FIX_FRAGMENT_PATH, "- Another note.\n")
                errors, rc, lines = self.guards(root)
                self.assertTrue(any("preserve existing fragments" in error for error in errors), errors)
                self.assertEqual(rc, 1, lines)

    def test_direct_version_and_changelog_edits_are_rejected_even_with_fragment(self):
        root = git_fixture(self)
        write(root, repo.FIX_FRAGMENT_PATH, repo.FIX_FRAGMENT)
        for path in (".claude-plugin/plugin.json", repo.SKILL_PATH + "SKILL.md"):
            repo._edit(root, path, "1.0.0", "1.0.1")
        repo._append(root, repo.CHANGELOG_PATH, "\n## 1.0.1\n\n- Hand-edited.\n")
        errors, rc, lines = self.guards(root)
        self.assertEqual(len(errors), 3, errors)
        self.assertEqual(rc, 1, lines)
        self.assertEqual(sum("updated by release" in line for line in lines), 3, lines)

    def test_exact_mechanical_release_skips_pr_body_but_tampering_fails(self):
        for tamper in (None, "extra-file", "version-file", "changelog", "fragment"):
            with self.subTest(tamper=tamper):
                root = fixture_dir(self)
                write(root, repo.FIX_FRAGMENT_PATH, repo.FIX_FRAGMENT)
                repo._git_repo(root)
                _, files, removed = repo.release_plan(root, "HEAD")
                for path, content in files.items():
                    write(root, path, content)
                for path in removed:
                    Path(root, path).unlink()
                if tamper == "extra-file":
                    write(root, "other.txt", "unexpected")
                elif tamper == "version-file":
                    repo._append(root, repo.SKILL_PATH + "SKILL.md", "\nUnexpected.\n")
                elif tamper == "changelog":
                    repo._append(root, repo.CHANGELOG_PATH, "\n- Unexpected.\n")
                elif tamper == "fragment":
                    write(root, repo.FIX_FRAGMENT_PATH, repo.FIX_FRAGMENT)
                errors, rc, lines = self.guards(root, body="")
                if tamper is None:
                    self.assertEqual(errors, [])
                    self.assertEqual(rc, 0, lines)
                    self.assertEqual(lines[-1], "ok: mechanical release matches the pending fragments")
                else:
                    self.assertTrue(errors)
                    self.assertEqual(rc, 1, lines)

    def test_renaming_a_guarded_file_still_needs_a_fragment(self):
        root = git_fixture(self)
        git(root, "mv", repo.SKILL_PATH + "references/harnesses.md", "moved.md")
        errors = repo.run_checks(root, base="HEAD").errors
        self.assertTrue(any(error.startswith("fragment:") and "exactly one" in error for error in errors), errors)

    def test_mechanical_pr_must_use_the_current_base(self):
        root = fixture_dir(self)
        write(root, repo.FIX_FRAGMENT_PATH, repo.FIX_FRAGMENT)
        repo._git_repo(root)
        git(root, "branch", "base")
        _, files, fragments = repo.release_plan(root, "HEAD")
        for path, content in files.items():
            write(root, path, content)
        for path in fragments:
            Path(root, path).unlink()
        git(root, "add", "-A")
        git(root, "commit", "-qm", "release")
        git(root, "branch", "release")
        git(root, "switch", "-q", "base")
        write(root, "changes/new.md", repo.FIX_FRAGMENT)
        git(root, "add", "-A")
        git(root, "commit", "-qm", "new pending fragment")
        git(root, "switch", "-q", "release")
        lines = []
        self.assertEqual(repo.cmd_check_pr(root, "base", "unused.md", out=lines.append), 1, lines)
        self.assertIn("the base advanced", "\n".join(lines))

    def test_git_failures_are_errors(self):
        root = git_fixture(self)
        for command in ("ls-files", "diff", "merge-base"):
            with self.subTest(command=command):
                def run(argv, cwd):
                    return (128, "fatal: boom") if argv[:2] == ["git", command] else repo.sh(argv, cwd)

                report = repo.run_checks(root, base="HEAD", run=run)
                self.assertTrue(any(error.startswith("version-git:") and "boom" in error for error in report.errors), report.errors)
                self.assertIn("run: git fetch", report.closing())


class TestPrivateTerms(unittest.TestCase):
    def test_check_reports_tracked_locations_without_repeating_the_terms(self):
        root = git_fixture(self)
        term = "example-private.account"
        terms_file = os.path.join(root, "synthetic-terms.txt")
        write(root, "synthetic-terms.txt", f"\n# ignored comment\n{term}\n")
        write(root, "skills/agent-orchestration/assets.txt", f"prefix\n{term.upper()}\n")
        write(root, "tools/data.txt", f"{term}\n")
        extra = (".agents/note.txt", ".claude-plugin/manifest.json", ".github/workflows/settings.txt",
                 "tests/test_guard.py", "tools/test_rule.py")
        for rel in extra:
            write(root, rel, f"{term}\n")
        rc, out = repo.sh(["git", "add", "skills/agent-orchestration/assets.txt", "tools/data.txt", *extra], root)
        self.assertEqual(rc, 0, out)
        repo._append(root, "tools/repo.py", f"\n# {term}\n")
        write(root, "skills/agent-orchestration/untracked.txt", term)
        repo._append(root, "AGENTS.md", f"\nA note about {term}.\n")
        repo._append(root, "README.md", "\nThis ignored comment stays.\n")
        with patch.dict(os.environ, {"AO_PRIVATE_TERMS": terms_file}):
            lines = []
            self.assertEqual(repo.cmd_check(root, None, out=lines.append), 1)
        self.assertEqual([line for line in lines if line.startswith("error: private-terms:")], [
            "error: private-terms: .agents/note.txt:1: private term",
            "error: private-terms: .claude-plugin/manifest.json:1: private term",
            "error: private-terms: .github/workflows/settings.txt:1: private term",
            "error: private-terms: AGENTS.md:5: private term",
            "error: private-terms: skills/agent-orchestration/assets.txt:2: private term",
            "error: private-terms: tests/test_guard.py:1: private term",
            "error: private-terms: tools/data.txt:1: private term",
            "error: private-terms: tools/test_rule.py:1: private term",
        ])
        self.assertNotIn(term, "\n".join(lines).casefold())
        self.assertIn("action:", lines[-1])

    def test_missing_file_prints_one_note_and_a_success_decision(self):
        root = git_fixture(self)
        for full in (False, True):
            with self.subTest(full=full):
                lines = []
                self.assertEqual(repo.cmd_check(root, None, out=lines.append, full=full), 0)
                self.assertEqual(sum(line.startswith("note: private-terms:") for line in lines), 1)
                self.assertTrue(lines[-1].startswith("ok: "), lines)


class TestMarkdownRules(unittest.TestCase):
    def errors_for(self, readme_tail, allowlist=None):
        root = fixture_dir(self)
        with open(os.path.join(root, "README.md"), "a", encoding="utf-8") as fh:
            fh.write(readme_tail)
        if allowlist is not None:
            write(root, "tools/model-id-allowlist.json", json.dumps(allowlist))
        return repo.run_checks(root).errors

    def test_fence_closes_only_on_a_bare_fence(self):
        text = "\n```\n```python\n[x](docs/missing.md)\n```\n\n[y](docs/also-missing.md)\n"
        errors = self.errors_for(text)
        self.assertEqual(len(errors), 1, errors)  # only the link after the real close is checked
        self.assertIn("also-missing", errors[0])

    def test_footnote_definitions_are_not_links(self):
        self.assertEqual(self.errors_for("\nText[^1].\n\n[^1]: A footnote about things.\n"), [])

    def test_reference_definitions_are_still_checked(self):
        self.assertTrue(any("nope.md" in e for e in self.errors_for("\n[ref]: docs/nope.md\n")))

    def test_emphasis_markers_do_not_reach_the_slug(self):
        text = "\n## The _leading_ **word**\n## snake_case\n\n[a](#the-leading-word) [b](#snake_case)\n"
        self.assertEqual(self.errors_for(text), [])
        self.assertEqual(repo.heading_slugs("## A_b and _c_\n"), {"a_b-and-c"})

    def test_html_anchor_tags_are_link_targets(self):
        text = '\n<a id="Custom-Anchor"></a>\n<a name=\'old\'></a>\n\n[a](#custom-anchor) [b](#old)\n'
        self.assertEqual(self.errors_for(text), [])

    def test_ssh_remote_is_not_an_email_leak(self):
        self.assertEqual(self.errors_for("\nclone git@github.com:acme/widgets.git\n"), [])
        self.assertTrue(any(e.startswith("leak:") for e in self.errors_for("\nmail alice@corp.com\n")))

    def test_wildcard_model_prefix_needs_an_exact_allowlist_token(self):
        # `claude-opus-*` reads as the token `claude-opus`; the allowlist has no globbing
        self.assertTrue(any(e.startswith("model:") and "claude-opus " in e for e in self.errors_for("\nUse claude-opus-* models.\n")))
        self.assertEqual(self.errors_for("\nUse claude-opus-* models.\n", allowlist=["claude-opus"]), [])
        self.assertTrue(self.errors_for("\nUse claude-opus-9-9.\n", allowlist=["claude-opus"]))


class TestCliRule(unittest.TestCase):
    def test_mentions_come_from_code_only_with_flags_per_mention(self):
        text = (
            "Prose orch.py nope is ignored. Run `orch.py check --full` then `repo.py release --root X`.\n"
            "```bash\n"
            "python3 scripts/orch.py select --a 1 \\\n  --b 2   # orch.py log --c\n"
            "```\n"
            "~~~\nfenced orch.py status ok\n~~~\n"
        )
        self.assertEqual(repo.cli_mentions(text), [
            (1, "orch", "check", ["--full"]),
            (1, "repo", "release", ["--root"]),
            (3, "orch", "select", ["--a", "--b"]),
            (7, "orch", "status", []),
        ])

    def test_unfinished_continuation_does_not_leak_into_the_next_fence(self):
        text = "```\nfoo \\\n```\n\n```\norch.py check\n--bogus\n```\n"
        self.assertEqual(repo.cli_mentions(text), [(6, "orch", "check", [])])

    def test_flags_stop_at_a_shell_operator(self):
        for op in ("&&", "||", "|", ";"):
            text = "`orch.py check --full %s grep --pattern`\n" % op
            self.assertEqual(repo.cli_mentions(text), [(1, "orch", "check", ["--full"])], op)

    def test_one_span_with_two_mentions_splits_the_flags(self):
        self.assertEqual(repo.cli_mentions("`orch.py check --x; orch.py select --y`\n"),
                         [(1, "orch", "check", ["--x"]), (1, "orch", "select", ["--y"])])

    def test_real_parsers_load_and_know_history(self):
        report = repo.Report()
        parsers = repo.load_cli_parsers(repo.REPO_ROOT, report)
        self.assertEqual(report.errors, [])
        self.assertIn("--last", parsers["orch"]["history"])
        self.assertIn("--self-test", parsers["repo"]["check"])
        self.assertIn("--help", parsers["repo"]["release"])

    def test_missing_script_is_an_error(self):
        root = fixture_dir(self)
        os.remove(os.path.join(root, "tools/repo.py"))
        self.assertTrue(any(e.startswith("cli: tools/repo.py is missing") for e in repo.run_checks(root).errors))

    def test_error_messages_name_the_file_line_and_fix(self):
        root = fixture_dir(self)
        write(root, "AGENTS.md", "# A\n\nRun `orch.py check --bogus`.\n")
        errors = repo.run_checks(root).errors
        self.assertEqual(errors, ["cli: AGENTS.md:3: orch.py check has no flag --bogus"])


class TestDoneWhenRule(unittest.TestCase):
    def errors_for(self, rel, text, exempt=None):
        root = fixture_dir(self)
        write(root, rel, text)
        if exempt is not None:
            write(root, "tools/done-when-exempt.json", json.dumps(exempt))
        return [e for e in repo.run_checks(root).errors if e.startswith("done-when")]  # the overwritten fixture may trip other rules

    SKILL = "---\nname: agent-orchestration\nmetadata:\n  version: \"1.0.0\"\n---\n\n# T\n\n## 1. Step\nDo.\n\n%s\n## References\n- x\n"
    REF = "skills/agent-orchestration/references/harnesses.md"

    def test_skill_step_needs_a_done_when_before_the_next_heading(self):
        skill = "skills/agent-orchestration/SKILL.md"
        self.assertEqual(self.errors_for(skill, self.SKILL % "*Done when*: done."), [])
        self.assertEqual(self.errors_for(skill, self.SKILL % ""), ["done-when: %s: section '1. Step' has no `*Done when*` line" % skill])
        # a Done when inside the next section does not count; unnumbered sections are not steps
        self.assertEqual(len(self.errors_for(skill, self.SKILL % "" + "*Done when*: later.\n")), 1)

    def test_reference_section_with_an_ordered_list_needs_one(self):
        self.assertEqual(len(self.errors_for(self.REF, "## S\n1. a\n2. b\n")), 1)
        self.assertEqual(self.errors_for(self.REF, "## S\n1. a\n2. b\n\n*Done when*: ok.\n"), [])

    def test_single_item_nested_and_bullet_lists_are_not_procedures(self):
        for body in ("1. only\n", "- a\n  1. x\n  2. y\n", "- a\n- b\n"):
            self.assertEqual(self.errors_for(self.REF, "## S\n" + body), [], body)

    def test_ordered_list_inside_a_fence_is_ignored(self):
        self.assertEqual(self.errors_for(self.REF, "## S\n```\n1. a\n2. b\n```\n"), [])

    def test_exemption_covers_a_lookup_and_a_stale_one_errors(self):
        self.assertEqual(self.errors_for(self.REF, "## Rank\n1. a\n2. b\n", exempt={self.REF: ["Rank"]}), [])
        stale = self.errors_for(self.REF, "## Rank\n- a\n", exempt={self.REF: ["Gone"]})
        self.assertEqual(stale, ["done-when: tools/done-when-exempt.json: %s has no section 'Gone'" % self.REF])

    def test_exemption_for_a_missing_file_or_a_non_list_is_an_error(self):
        gone = self.errors_for(self.REF, "## S\n- a\n", exempt={"skills/agent-orchestration/references/nope.md": ["S"]})
        self.assertEqual(gone, ["done-when: tools/done-when-exempt.json: skills/agent-orchestration/references/nope.md has no section 'S'"])
        bad = self.errors_for(self.REF, "## S\n- a\n", exempt={self.REF: "S"})
        self.assertEqual(bad, ["done-when: tools/done-when-exempt.json must map a file to a list of section titles"])

    def test_real_exemptions_name_real_sections(self):
        self.assertEqual([e for e in repo.run_checks(repo.REPO_ROOT).errors if e.startswith("done-when")], [])


if __name__ == "__main__":
    unittest.main()
