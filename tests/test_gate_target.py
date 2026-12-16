"""Target projection and consumer contracts for #991 amendment 8."""

import argparse
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import shlex
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from tools import gate_diff
from tests._isolation import cli_shim, isolate_module, run_cli
from tests._orch_test_support import orch

setUpModule = isolate_module
gate = orch._sibling_module("orch_gate_target")


def facts(remote="origin", branch="main", *, tip="tip", base=True, head=False, named=False, policy=None, error="",
          local="tip", authority=None):
    policy = {"High risk": [{"kind": "glob", "value": "index.txt"}]} if policy is None else policy
    return gate.Facts(remote, branch, named, tip, "B", base, head, True, json.dumps(policy), error, local, authority)


def project(*args, **kwargs):
    return gate.project_target(facts(*args, **kwargs), "H", "a checkout")


def choose(names, pref=None, matches=(), known=None):
    return gate.project_remote(names, pref, matches, known or {}, "H", "a checkout", "forge/team/repo")


def printed_steps(lines):
    """Return the (setup, retry) of a land-check hold, printed on their own lines or inside its action."""
    setup = next((line.removeprefix("setup: ") for line in lines if line.startswith("setup: ")), "")
    retry = next((line.removeprefix("retry: ") for line in lines if line.startswith("retry: ")), None)
    if retry is None:
        action = next(line.removeprefix("action: ") for line in lines if line.startswith("action: "))
        retry = action.split("; ")[-1].split("run ", 1)[1]
    return setup, retry


class TargetProjection(unittest.TestCase):
    def test_known_target_that_contains_the_base_is_fresh(self):
        target = project()
        self.assertTrue(target.fresh)
        self.assertEqual((target.tip, target.branch, target.base), ("tip", "main", "B"))
        self.assertEqual(target.policy["High risk"][0]["value"], "index.txt")
        target.policy.clear()
        self.assertTrue(target.policy)
        self.assertEqual(target.warnings, ())

    def test_unknown_default_is_never_inferred(self):
        target = project(branch=None, tip=None)
        self.assertEqual((target.kind, target.tip, target.fresh), ("default", None, False))
        fix = "git -C 'a checkout' fetch origin && git -C 'a checkout' remote set-head origin --auto"
        self.assertEqual(target.fix, fix)
        self.assertEqual(target.setup, "cd 'a checkout' && git fetch origin && git remote set-head origin --auto")
        self.assertIn(fix, target.warnings[0])

    def test_unfetched_branch(self):
        target = project(branch="release", tip=None, named=True)
        self.assertEqual((target.kind, target.fix), ("fetch", "git -C 'a checkout' fetch origin release"))

    def test_tip_containing_the_head_is_unknown(self):
        named = project(head=True, named=True)
        self.assertEqual((named.kind, named.tip, named.fresh, named.fix, named.adapter), ("head", None, False, "", True))
        self.assertIn("head already in target main", named.reason)
        self.assertIn("--adapter github", named.warnings[0])
        default = project(head=True)
        self.assertIn("remote set-head origin --auto", default.fix)
        self.assertIn("or rerun with --adapter github", default.warnings[0])
        self.assertEqual(default.effective, "{}")
        moved = project(head=True, named=True, local="old", authority="tip")
        self.assertEqual((moved.fix, moved.adapter), ("git -C 'a checkout' fetch origin main", False))

    def test_authoritative_sha_overrides_the_local_ref(self):
        sha = "a" * 40
        for local, reason in (("b" * 40, "local origin/main differs from the target tip aaaaaaaaaaaa"),
                              (None, "target origin/main is not fetched")):
            with self.subTest(local=local):
                target = project(tip=sha, local=local, authority=sha)
                self.assertEqual((target.kind, target.fresh, target.moved, target.tip), ("moved", True, True, sha))
                self.assertEqual(target.reason, reason)
                self.assertEqual(target.fix, "git -C 'a checkout' fetch origin main")
                self.assertIn(target.fix, target.warnings[-1])
        same = project(tip=sha, local=sha.upper(), authority=sha)
        self.assertEqual((same.kind, same.moved, same.warnings), ("", False, ()))

    def test_stale_target_keeps_its_tip_for_promotion_only(self):
        target = project(base=False)
        self.assertEqual((target.kind, target.tip, target.fresh), ("stale", "tip", False))
        self.assertEqual(target.fix, "git -C 'a checkout' fetch origin main")
        self.assertIn(target.fix, target.warnings[0])
        # The sweep of #1012 review r1: a base outside both histories no longer drops the target silently.
        unrelated = gate.project_target(facts(base=False)._replace(base_on_head=False), "H", ".")
        self.assertEqual(unrelated.warnings, ("target origin/main does not contain the review base, which is not an "
                                              "ancestor of --head either, so the checkout policy applies",))

    def test_invalid_policy_is_reported(self):
        target = project(error="repair Review-options in repo policy")
        self.assertTrue(target.fresh)
        self.assertEqual(target.warnings, ("repair Review-options in repo policy",))


class RemoteChoice(unittest.TestCase):
    def test_remote_order(self):
        for names, pref, matches, expected in (
            ([], None, (), None),
            (["alice", "origin"], None, (), "origin"),
            (["origin", "upstream"], "upstream", ("origin",), "origin"),
            (["origin", "upstream"], None, ("upstream",), "upstream"),
            (["upstream"], None, (), "upstream"),
            (["alice", "upstream"], None, (), None),
        ):
            with self.subTest(names=names, pref=pref, matches=matches):
                self.assertEqual(gate.remote_choice(names, pref, matches)[0], expected)

    def test_missing_and_ambiguous_remotes(self):
        none = choose([])
        self.assertEqual(none.kind, "no-remote")
        self.assertIn("https://forge/team/repo.git", none.setup)
        self.assertIn("checkout has no remote, so the checkout policy applies", none.warnings[-1])
        ambiguous = choose(["x", "y"])
        self.assertEqual(ambiguous.kind, "remote")
        self.assertIn("preferences.prod_remote", ambiguous.warnings[-1])
        self.assertEqual(choose(["x", "y"], "y", ("x", "y")), "y")
        self.assertEqual(choose(["x", "y"], "y", ("x",)), "x")
        absent = choose(["origin"], "missing", known={"origin": facts()})
        self.assertIn("preferences.prod_remote missing", absent.warnings[0])
        self.assertTrue(absent.fresh)

    def test_redirect_requires_the_second_policy_to_confirm(self):
        redirect = facts(policy={"Prod-remote": "upstream"})
        self.assertEqual(choose(["origin", "upstream"], known={"origin": redirect}), "upstream")
        absent = choose(["origin"], known={"origin": redirect})
        self.assertIn("Prod-remote upstream is absent", absent.warnings[0])
        self.assertEqual(absent.remote, "origin")
        confirmed = facts("upstream", policy={"Prod-remote": "upstream"})
        self.assertEqual(choose(["origin", "upstream"], known={"origin": redirect, "upstream": confirmed}).remote,
                         "upstream")
        for other in (facts("upstream", policy={}), facts("upstream", policy={"Prod-remote": "origin"})):
            with self.subTest(other=other):
                result = choose(["origin", "upstream"], known={"origin": redirect, "upstream": other})
                self.assertEqual(result.kind, "remote")
                self.assertIn("preferences.prod_remote", result.reason)
        unknown = facts("upstream", branch=None, tip=None)
        self.assertEqual(choose(["origin", "upstream"], known={"origin": redirect, "upstream": unknown}).kind, "default")

    def test_redirect_keeps_what_the_anchor_established(self):
        names, sha = ["origin", "upstream"], "a" * 40
        confirmed = facts("upstream", policy={"Prod-remote": "upstream"})
        moved = facts(tip="b" * 40, local="b" * 40, authority=sha, policy={"Prod-remote": "upstream"})
        result = choose(names, known={"origin": moved, "upstream": confirmed})
        self.assertEqual((result.remote, result.fresh, result.moved, result.kind), ("upstream", True, True, "moved"))
        self.assertEqual(result.fix, "git -C 'a checkout' fetch origin main")
        self.assertIn("its Prod-remote chose upstream", result.reason)
        self.assertIn("local origin/main differs from the target tip aaaaaaaaaaaa", result.warnings[0])
        for other in (facts("upstream", policy={}), facts("upstream", branch=None, tip=None)):
            with self.subTest(other=other):
                held = choose(names, known={"origin": moved, "upstream": other})
                self.assertEqual((held.fresh, held.kind, held.fix), (False, "moved", result.fix))
                self.assertEqual(len(held.warnings), 2)
        stale = facts(base=False, policy={"Prod-remote": "upstream"})
        held = choose(names, known={"origin": stale, "upstream": confirmed})
        self.assertEqual((held.remote, held.fresh, held.kind), ("upstream", True, "moved"))
        self.assertIn("does not contain the review base", held.warnings[0])
        invalid = facts(policy={"Prod-remote": "upstream"}, error="repair Review-options in repo policy")
        strict = choose(names, known={"origin": invalid, "upstream": confirmed})
        self.assertEqual((strict.remote, strict.fresh, strict.moved), ("upstream", True, False))
        self.assertEqual(strict.error, "repair Review-options in repo policy at origin/main")
        self.assertEqual(strict.warnings, (strict.error,))
        plain = choose(names, known={"origin": facts(policy={"Prod-remote": "upstream"}), "upstream": confirmed})
        self.assertEqual((plain.kind, plain.moved, plain.error, plain.warnings), ("", False, "", ()))

    def test_a_tip_containing_the_head_cannot_redirect(self):
        own = facts(head=True, policy={"Prod-remote": "upstream"})
        self.assertEqual(choose(["origin", "upstream"], known={"origin": own}).kind, "head")


class Core:
    """The orchestration core, with chosen attributes and sibling modules replaced."""

    def __init__(self, siblings=(), **attributes):
        self.siblings, self.attributes = dict(siblings), attributes

    def __getattr__(self, name):
        return self.attributes[name] if name in self.attributes else getattr(orch, name)

    def _sibling_module(self, name):
        return self.siblings.get(name) or orch._sibling_module(name)


class Totality(unittest.TestCase):
    """Clarification 11: select and review-round get a warning and a conservative result, never an error."""

    def test_unresolved_head_keeps_the_checkout_policy_and_names_a_fix(self):
        tree, absent = "a" * 40, "f" * 40
        target = gate.project_remote(["origin"], None, (), {}, None, "/repo", None, (tree, "tree"))
        self.assertEqual((target.kind, target.fresh, target.tip, target.remote), ("unresolved", False, None, "origin"))
        self.assertEqual(target.warnings, (f"target unknown: --head {tree} is a tree, not a commit, "
                                           "so the checkout policy applies",))
        # A tree asks for its commit: HEAD qualifies only when its tree is the reviewed tree.
        self.assertEqual((target.ask, target.setup, target.fix), ("commit that tree", "", ""))
        self.assertEqual(target.resolve, "REVIEW_HEAD=$(commit=$(git -C /repo rev-parse --verify 'HEAD^{commit}') && "
                                         f'test "$(git -C /repo rev-parse --verify "$commit^{{tree}}")" = {tree} && '
                                         'echo "$commit")')
        fetch = gate.project_head("origin", "/repo", absent, "absent")
        self.assertEqual((fetch.fix, fetch.resolve), (f"git -C /repo fetch origin {absent}", ""))
        other = gate.project_head("origin", "/repo", "topic", "other")
        self.assertEqual(other.resolve,
                         "REVIEW_HEAD=$(git -C /repo rev-parse --verify --end-of-options 'topic^{commit}')")
        for shape, value, reason in (("blob", "b" * 40, f"--head {'b' * 40} is a blob, not a commit"),
                                     ("empty", "", "--head is empty")):
            asked = gate.project_head("origin", "/repo", value, shape)
            self.assertEqual((asked.reason, asked.resolve, asked.fix, asked.ask),
                             (reason, "", "", "set REVIEW_HEAD to the reviewed commit SHA"))
        self.assertEqual(gate.project_remote([], None, (), {}, None, "/repo", None, (tree, "tree")).kind, "no-remote")

    def test_gather_turns_a_failure_into_an_unknown_target(self):
        a = argparse.Namespace(head="f" * 40, base=None, ref="EX-7", forge_state=None, text_only=False)
        failing = Core(_review_commit=lambda root, value: (_ for _ in ()).throw(TypeError("expected str, not NoneType")))
        target = gate.gather(failing, a, "/nonexistent", {})
        self.assertEqual((target.kind, target.fresh, target.tip, target.remote), ("unreadable", False, None, None))
        self.assertIn("target facts are unreadable (TypeError: expected str, not NoneType)", target.warnings[0])

    def test_promote_counts_an_unclassified_diff_as_high_risk(self):
        paths = orch._sibling_module("orch_risk_paths")
        policy = json.dumps({"High risk": [{"kind": "glob", "value": "index.txt"}]})
        target = gate.Target("origin", "H", "B", tip="T", fresh=True, effective=policy)
        for error in (paths.UndecodablePath("a changed path is not valid UTF-8"), OSError("git is missing")):
            a = argparse.Namespace(risk="low")
            with (self.subTest(error=error), patch.object(paths, "diff_matches", side_effect=error),
                  redirect_stdout(io.StringIO()) as out):
                self.assertTrue(gate.promote(Core({"orch_risk_paths": paths}), a, "/repo", target, "B", "H"))
            self.assertEqual(a.risk, "high")
            self.assertIn("cannot classify the reviewed diff with target High risk rules", out.getvalue())
            self.assertIn(str(error), out.getvalue())
            self.assertNotIn("risk promoted", out.getvalue())

    def test_a_discarded_target_policy_never_promotes(self):
        # #1012 review r1 F16 and F14: an invalid target policy, or a range B..H that Git cannot verify.
        policy = json.dumps({"High risk": [{"kind": "glob", "value": "index.txt"}]})
        target = gate.Target("origin", "H", "B", tip="T", fresh=True, effective=policy)
        matcher = Core({"orch_risk_paths": argparse.Namespace(risk_path_matcher=lambda *args: self.fail("read"))})
        for discarded in (target._replace(error="repair Review-options in repo policy"),
                          target._replace(range_error="--base B and --head H have no unique merge base")):
            a = argparse.Namespace(risk="low")
            with self.subTest(target=discarded), redirect_stdout(io.StringIO()) as out:
                self.assertFalse(gate.promote(matcher, a, "/repo", discarded, "B", "H"))
            self.assertEqual((a.risk, out.getvalue()), ("low", ""))

    def test_a_remote_name_that_is_not_utf8_keeps_the_other_remotes(self):
        # #1012 review r1 F17: Git accepts the name; listing it must not drop origin.
        name = os.fsdecode(b"other\xff")
        self.assertEqual(choose(["origin", name]), "origin")
        target = choose([name])
        self.assertEqual((target.kind, target.remote, target.fresh), ("remote", None, False))
        self.assertEqual(target.fix, "git -C 'a checkout' remote rename \"$(printf 'other\\377')\" other")
        self.assertIn("the name of remote other\\xff is not valid UTF-8", target.warnings[0])
        self.assertIn(target.fix, target.warnings[0])
        self.assertEqual(choose([name, "other"], matches=(name,)).fix.rsplit(" ", 1)[1], "other-2")
        ambiguous = gate.project_remote(["upstream", name], None, (), {}, "H", "/r", None)
        self.assertEqual(ambiguous.reason, "set preferences.prod_remote to one of upstream, other\\xff")
        with tempfile.TemporaryDirectory() as folder:
            subprocess.run(["git", "init", "-q", folder], check=True)
            subprocess.run(["git", "-C", folder, "remote", "add", b"other\xff", "."], check=True)
            a = argparse.Namespace(head=None, base=None, ref="EX-7", forge_state=None, text_only=False)
            fix = gate.gather(orch, a, folder, {}).fix
            subprocess.run(["sh", "-c", fix], check=True, capture_output=True)  # POSIX sh, as dash runs it.
            listed = subprocess.run(["git", "-C", folder, "remote"], capture_output=True, check=True).stdout
            self.assertEqual(listed, b"other\n")

    def test_missing_target_objects_name_a_fetch_that_restores_them(self):
        # #1012 review r1 F19. A plain fetch skips objects the local ref already claims, and a
        # blobless clone reapplies its filter, so the printed fetch refetches without the filter.
        with tempfile.TemporaryDirectory() as folder:
            env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid", GIT_COMMITTER_NAME="t",
                       GIT_COMMITTER_EMAIL="t@example.invalid", GIT_ALLOW_PROTOCOL="file")

            def git(where, *args):
                return subprocess.run(["git", "-C", str(where), *args], env=env, check=True, capture_output=True,
                                      text=True).stdout.strip()

            server = Path(folder, "server")
            git(folder, "init", "-q", "-b", "main", str(server))
            git(server, "config", "uploadpack.allowFilter", "true")
            (server / ".agents").mkdir()
            (server / ".agents/orchestration.md").write_text("- Repo-name: example\n- High risk: index.txt\n")
            (server / "index.txt").write_text("base\n")
            git(server, "add", ".")
            git(server, "commit", "-qm", "B")
            base = git(server, "rev-parse", "HEAD")
            git(server, "switch", "-qc", "topic")
            (server / ".agents/orchestration.md").write_text("- Repo-name: example\n")
            git(server, "commit", "-qam", "H")
            head = git(server, "rev-parse", "HEAD")
            for partial in (False, True):
                with self.subTest(partial=partial):
                    clone = Path(folder, f"clone-{partial}")
                    git(folder, "clone", "-q", *(["--filter=blob:none"] if partial else []), "--branch", "topic",
                        f"file://{server}", str(clone))
                    git(clone, "remote", "set-head", "origin", "main")
                    blob = git(clone, "rev-parse", f"{base}:.agents/orchestration.md")
                    if not partial:  # A damaged full clone: unpack its objects and lose the policy blob.
                        packs = Path(folder, "packs")
                        packs.mkdir()
                        for pack in (clone / ".git/objects/pack").iterdir():
                            pack.rename(packs / pack.name)
                        for pack in packs.glob("*.pack"):
                            with pack.open("rb") as stream:
                                subprocess.run(["git", "-C", str(clone), "unpack-objects", "-q"], stdin=stream,
                                               env=env, check=True)
                        (clone / ".git/objects" / blob[:2] / blob[2:]).unlink()
                    a = argparse.Namespace(head=head, base=base, ref="EX-7", forge_state=None, text_only=False)
                    target = gate.gather(orch, a, str(clone), {})
                    self.assertEqual((target.kind, target.remote, target.branch), ("unreadable", "origin", "main"))
                    self.assertIn("fetch --refetch origin main", target.fix)
                    self.assertIn(target.fix, target.warnings[0])
                    subprocess.run(["sh", "-c", target.fix], env=env, check=True, capture_output=True)
                    self.assertTrue(gate.gather(orch, a, str(clone), {}).fresh)


class PrintedRetries(unittest.TestCase):
    """#1012 review r1, F13: run a hold's printed steps as an agent would."""

    def test_a_failed_resolution_never_runs_land_check(self):
        root = Path(__file__).resolve().parents[1]
        script = root / gate_diff.SKILL / "scripts/orch.py"

        def replayed(folder, name, count):
            story = json.loads((root / gate_diff.STORIES / f"{name}.json").read_text())
            workspace = Path(folder).resolve() / "workspace"
            workspace.mkdir()
            history = gate_diff.History(root, workspace, story, invoke=run_cli)
            for event in story["events"][:count]:
                history.run(script, event)
            return history

        def hold(history, **event):
            result = history.invoke(script, history.arguments({"event": "land-check", **event}))
            self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
            return history, printed_steps(result.stdout.splitlines())

        def execute(history, command, **extra):
            env = cli_shim(history.cwd.parent, script, dict(history.env, **extra))
            result = subprocess.run(["sh", "-c", command], cwd=history.cwd, env=env, capture_output=True, text=True,
                                    timeout=120)
            return result.returncode, result.stdout + result.stderr

        with tempfile.TemporaryDirectory() as reviewed, tempfile.TemporaryDirectory() as candidate:
            # HEAD is the reviewed head B..H, so a land-check that fell back to HEAD would land it.
            history = replayed(reviewed, "input-head-empty", 2)
            holds = {"blob": hold(history, head_input="blob"), "missing ref": hold(history, head_input="missing-ref"),
                     "unfetched": hold(history, head_input="unfetched")}
            # A review recorded for H's tree; HEAD then moves off a commit of that tree.
            tree = replayed(candidate, "input-head-tree", 3)
            holds["tree"] = hold(tree, harness="t3", head_input="tree")
            tree.git("checkout", "--detach", tree.base)

            def check(name, where, setup, retry):
                # As instructed, the retry runs only if the setup succeeds. Carelessly, it runs anyway.
                runs = {"instructed": f"{setup} && {retry}" if setup else retry, "empty REVIEW_HEAD": retry}
                if setup:
                    runs["careless"] = f"{setup}; {retry}"
                for how, command in runs.items():
                    rc, output = execute(where, command, **({"REVIEW_HEAD": ""} if how == "empty REVIEW_HEAD" else {}))
                    with self.subTest(head=name, run=how):
                        self.assertNotEqual(rc, 0, output)
                        self.assertNotIn("land now", output)
                        if not (name == "unfetched" and how != "instructed"):  # That retry names the reviewed SHA.
                            self.assertNotIn("hold landing", output)  # land-check never ran.

            for name, (where, (setup, retry)) in holds.items():
                check(name, where, setup, retry)
            where, (setup, retry) = hold(history, args=["--head", ""])  # main lands HEAD here.
            check("empty", where, setup, retry)
            # Control: once the agent commits the reviewed tree where it was reviewed, the same steps land it.
            tree.git("checkout", "--detach", tree.head)
            tree.git("commit", "--allow-empty", "-m", "Commit the reviewed tree")
            tree.head = tree.git("rev-parse", "HEAD")
            tree.run(script, {"event": "scope"})
            _, (setup, retry) = holds["tree"]
            rc, output = execute(tree, f"{setup} && {retry}")
            self.assertEqual((rc, output.splitlines()[-1]), (0, "action: land now"), output)


class Consumers(unittest.TestCase):
    def test_recoverable_targets_warn_all_consumers(self):
        root = Path(__file__).resolve().parents[1]
        for name, warning in (("absent-preference", "preferences.prod_remote upstream"),
                              ("maintainer", "Prod-remote upstream"), ("invalid", "Review-options"),
                              ("disagree", "preferences.prod_remote"), ("stale", "fetch origin main")):
            with self.subTest(name=name):
                story = json.loads((root / gate_diff.STORIES / f"target-{name}.json").read_text())
                rows = gate_diff.replay_story(root, root, story, invoke=run_cli)
                for row in rows[1:3]:
                    self.assertEqual(row["rc"], 0, row["output"])
                    self.assertTrue(any(line.startswith("warning:") and warning in line for line in row["output"]),
                                    row["output"])

    def test_printed_land_check_retry_parses(self):
        root, parser = Path(__file__).resolve().parents[1], orch.build_parser()
        rows = {}
        for name in ("already", "redirect-moved"):
            story = json.loads((root / gate_diff.STORIES / f"target-{name}.json").read_text())
            rows[name] = gate_diff.replay_story(root, root, story, invoke=run_cli)
            holds = [row for event, row in zip(story["events"], rows[name], strict=True)
                     if event["event"] == "land-check" and row["rc"] == 3]
            self.assertTrue(holds, name)
            for row in holds:
                # Every `orch.py` segment of the action, as gate-diff's action_commands splits it.
                text = row["text"].replace("<workspace>/checkout", str(root))
                commands = [shlex.split(part.split("orch.py ", 1)[1]) for part in text.split("; ")
                            if "orch.py " in part]
                self.assertTrue(commands, row["text"])
                for args in commands:
                    with self.subTest(name=name, args=args), redirect_stderr(io.StringIO()):
                        self.assertEqual(parser.parse_args(args).cmd, "land-check")
        already = rows["already"][2]
        self.assertIn("alternative: rerun with --adapter github", "\n".join(already["output"]))
        self.assertEqual(gate_diff.action_commands(already["text"])["land-check"][-2:], ["--catalog", "catalog.yaml"])

    def test_failure_input_holds_print_commands_that_parse(self):
        root, parser = Path(__file__).resolve().parents[1], orch.build_parser()
        asked = "${REVIEW_HEAD:?set REVIEW_HEAD to the reviewed commit SHA}"
        heads = {"head-tree": asked, "head-blob": asked, "head-missing-ref": asked, "head-empty": asked,
                 "head-unfetched": "f" * 40, "non-utf8-path": None}
        setups = {"head-tree": "REVIEW_HEAD=$(commit=$(git -C", "head-missing-ref": "REVIEW_HEAD=$(git -C",
                  "head-unfetched": "fetch origin"}
        for name, head in heads.items():
            story = json.loads((root / gate_diff.STORIES / f"input-{name}.json").read_text())
            rows = gate_diff.replay_story(root, root, story, invoke=run_cli)
            row = next(row for event, row in zip(story["events"], rows, strict=True) if event["event"] == "land-check")
            self.assertEqual(row["rc"], 3, name)
            setup, retry = printed_steps([line.replace("<workspace>/checkout", str(root)) for line in row["output"]])
            args = shlex.split(retry[retry.index("orch.py "):])
            args[args.index("--repo") + 1] = str(root)  # The replay passed the checkout relative to its workspace.
            with self.subTest(name=name), redirect_stderr(io.StringIO()):
                parsed = parser.parse_args(args[1:])
                self.assertEqual(parsed.cmd, "land-check")
                if head is None:
                    self.assertEqual(parsed.risk, "high")
                else:
                    self.assertEqual(parsed.head, head)
                if name in setups:
                    self.assertIn(setups[name], setup)
                else:
                    self.assertEqual(setup, "")

    def test_land_check_holds_with_a_recovery_where_main_raised(self):
        # #1012 review r1, F17 and F19. main's land-check raises on these checkouts, so their stories
        # stop at review-round and this test adds the land-check.
        root = Path(__file__).resolve().parents[1]
        for name, fix in (("missing-object", "fetch --refetch origin main"), ("missing-tree", "fetch --refetch origin main"),
                          ("undecodable-sole", "remote rename \"$(printf 'other\\377')\" other")):
            story = json.loads((root / gate_diff.STORIES / f"target-{name}.json").read_text())
            story["events"].append({"event": "land-check", "expect": {"rc": 3}})
            row = gate_diff.replay_story(root, root, story, invoke=run_cli)[-1]
            text = "\n".join(row["output"])
            with self.subTest(name=name):
                self.assertEqual(row["rc"], 3, text)
                self.assertNotIn("land now", text)
                # The recovery comes first and the retry repeats land-check unchanged.
                self.assertLess(text.index(fix), text.index("orch.py land-check"), text)

    def test_invalid_target_requires_cross_family_even_for_low_risk_repairs(self):
        root = Path(__file__).resolve().parents[1]
        story = json.loads((root / gate_diff.STORIES / "target-invalid.json").read_text())
        story["events"][2]["args"] = ["--reviewer", "pool-c:engine-z@high"]
        result = gate_diff.replay_story(root, root, story, invoke=run_cli)[-1]
        self.assertEqual(result["rc"], 3)
        self.assertIn("record a cross-family review", result["text"])
