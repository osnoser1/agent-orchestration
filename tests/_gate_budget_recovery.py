"""Additional #908 CLI chains for continuity, locality and route recovery."""

from argparse import Namespace
import json
from pathlib import Path
import re
import shutil
import tempfile
from unittest.mock import patch

from tests._isolation import run_orch
from tests._orch_test_support import ORCH
from tests.test_gate_budget_stories import AV, E, FIX, INPUT, PATH, SELECT, Replay, b, moves, orch

LAND = "land-check --repo checkout --repo-name checkout "+AV
SELECT_HERE = SELECT+" --repo checkout --repo-dir checkout"
REVIEW = "review-round --repo-dir checkout --repo-name checkout "+E
SCOPE = "scope --repo checkout --author pool-a:engine-a@high --author-role orchestrator"


def transfers(r, old, new, mode):
    policy = r.ws / "pools.yaml"
    config = (INPUT / "pools.yaml").read_text()
    mapping = {old: new}
    if mode == "reverse":
        mapping = {new: old}
    if mode == "chain":
        mapping[new] = new+"-next"
    if mode == "authority":
        mapping[old] = "else.example/team/alpha"
    review = {"repo_transfers": mapping}
    if mode == "fork":
        review = {}
    if mode == "override":
        config += "harnesses: "+json.dumps({"alternate": {"preferences": {"review": review}}})+"\n"
        review = {}
    policy.write_text(config+"preferences: "+json.dumps({"review": dict(review, max_rounds=2)})+"\n")
    r.env["AGENT_ORCHESTRATION_HARNESS"] = "alternate"


def after_move(r, name, old, new, writer, request):
    r.git("remote", "set-url", "origin", "https://"+old+".git")
    if name == "unspent":
        r.final = r.head
        r.call(writer, f"{SCOPE} --base {r.base} --head {r.head}")
        r.call(writer, f"{REVIEW} --base {r.base} --head {r.head} --run-id first --result clean")
    else:
        r.histories([writer])
        if name in ("diff", "samelabel", "owner", "fork"):
            r.final_review(writer)
    if name == "concurrent":
        r.git("remote", "add", "upstream", "https://"+new+".git")
        r.git("update-ref", "refs/remotes/upstream/main", r.base)
        r.git("symbolic-ref", "refs/remotes/upstream/HEAD", "refs/remotes/upstream/main")
    else:
        r.git("remote", "set-url", "origin", "https://"+new+".git")
    bounds = f"--base {r.base} --head {r.final}"
    prefix = r.ledger.read_bytes()
    ready = name in ("diff", "samelabel", "owner", "fork", "unspent")
    retry = f"{LAND} {bounds}" if ready else SELECT_HERE
    r.call(request, retry, name+"Before")
    r.restore(prefix)
    transfers(r, old, new, name)
    r.call(request, retry, name+"Retry")
    if ready or name in ("authority", "chain", "override"):
        return
    r.restore(prefix)
    r.call(request, f"review-round --cap --repo-dir checkout --repo-name checkout {bounds}", name+"Cap")
    r.call(request, SELECT_HERE.replace("r3", "final")+" --final-review", name+"Select")
    r.call(request, "dispatch-check --repo-dir checkout --repo-name checkout --final-review --role reviewer "
           "--expected pool-b:engine-b@high --worker-run final", name+"Bind")
    r.call(request, f"{REVIEW} {bounds} --run-id final --result clean", name+"Record")
    r.call(request, f"{LAND} {bounds}", name+"Land")
    finals = [row for row in map(json.loads, r.ledger.read_bytes().splitlines())
              if row.get("event") == "review-round" and row.get("cap_decision") == "land"
              and row.get("result") == "clean" and (row.get("base"), row.get("head")) == (r.base, r.final)]
    r.results["M_"+name+"Land"].append(len(finals))


def replay_transfers():
    rows = {}
    cases = {name: args for name, *args in moves()}
    for name in ("basename", "basename_url", "gh_basename", "gl_group", "concurrent", "diff", "samelabel",
                 "unspent", "authority", "chain", "override", "owner", "fork", "reverse"):
        with tempfile.TemporaryDirectory() as tmp:
            r = Replay(Path(tmp).resolve(), "M", fixed_label=True)
            after_move(r, name, *cases.get(name, cases["samelabel" if name in ("owner", "fork") else "basename"]))
            rows.update(r.results)
    return rows


def history_only(r, declared):
    r.histories(["EX-7"])
    original = r.root
    r.root = r.ws / "other"
    shutil.copytree(INPUT / "checkout", r.root)
    policy = r.root / ".agents/orchestration.md"
    with policy.open("a") as f:
        f.write("- Repo-name: checkout\n" if declared else "<!-- independent -->\n")
    base, _ = b.fixture_checkout(r.root, r.env)
    policy.write_text((INPUT / "checkout/.agents/orchestration.md").read_text()+"- Repo-name: other\n")
    r.git("commit", "-qam", "New name")
    b.fixture_target(r.root, r.env, base)
    assert not set(r.git("rev-list", "HEAD").splitlines()).intersection(
        b.fixture_git(original, r.env, "rev-list", "HEAD").splitlines())
    name = "declared" if declared else "independent"
    bounds = f"--base {base} --head {r.git('rev-parse', 'HEAD')}"
    r.call("EX-7", SCOPE.replace("--repo checkout", "--repo other")+" "+bounds)
    r.call("EX-7", SELECT+" --repo other --repo-dir other", name+"S", "other")
    r.call("EX-7", f"review-round --repo-dir other --repo-name other {bounds} --run-id r3 --result clean {E}", name+"R", "other")
    r.call("EX-7", f"land-check --repo other --repo-name other {bounds} {AV}", name+"L", "other")


def replay_locality():
    rows = {}
    for declared in (True, False):
        with tempfile.TemporaryDirectory() as tmp:
            r = Replay(Path(tmp).resolve(), "P")
            history_only(r, declared)
            rows.update(r.results)
    with tempfile.TemporaryDirectory() as tmp:
        r = Replay(Path(tmp).resolve(), "D")
        prefixes = r.histories(["#41", PATH+"#5"])
        bounds = f"--base {r.base} --head {r.final}"
        r.restore(prefixes["#41"])
        r.call("#41", SELECT+" --repo other --repo-dir checkout", "lineageS", "other")
        r.call("#41", f"review-round --repo-dir checkout --repo-name other {bounds} --run-id r3 --result clean {E}", "lineageR", "other")
        r.call("#41", f"land-check --repo checkout --repo-name other {bounds} {AV}", "lineageL", "other")
        config = r.ws / "pools.yaml"
        config.write_text(config.read_text().replace("max_rounds: 2", "max_rounds: 3"))
        r.restore(prefixes[PATH+"#5"])
        r.call(PATH+"#6", f"{REVIEW} {bounds} --run-id six --result clean")
        r.call("#41", SELECT_HERE, "max3S")
        r.call("#41", f"{REVIEW} {bounds} --run-id r3 --result clean", "max3R")
        r.call("#41", f"{LAND} {bounds}", "max3L")
        rows.update(r.results)
    with tempfile.TemporaryDirectory() as tmp:
        r = Replay(Path(tmp).resolve(), "D")
        for letter in ("a", "b"):
            r.restore((FIX / "legacy-prefix.jsonl").read_bytes())
            request = "https://forge.example/"+letter*68+"/checkout/pull/41"
            r.call(request, SELECT+" --repo other --repo-dir checkout", "prefix"+letter, "other")
        rows.update(r.results)
    return rows


def target_probe(r, name, repo, ref, target, live):
    r.git("remote", "set-url", "origin", "https://"+repo+".git")
    bounds = f"--base {r.base} --head {r.head}"
    r.call(ref, f"{SCOPE} {bounds}")
    r.call(ref, f"{REVIEW} {bounds} --run-id first --result clean")
    flags = "--full"
    if live:
        adapter = r.ws / "adapter"
        adapter.write_text('#!/bin/sh\necho read >> calls\ncat state.json\n')
        adapter.chmod(0o755)
    state = dict(repo=repo, target=target.lower(), base_ref="main", base=r.base, head=r.head, checks=[])
    (r.ws / "state.json").write_text(json.dumps(state))
    flags += " --adapter ./adapter" if live else " --forge-state state.json"
    flags += " --write-receipt receipt.json"
    r.call(target, f"{LAND} {flags} --target {target} {bounds}", name)
    if not live:
        argv = ["land-check", "--repo", "checkout", "--ref", target, "--target", target, "--full"]
        args = Namespace(cmd="land-check", target=target, repo_dir=str(r.root), assets=str(r.ws / "pools.yaml"),
                         _identity_argv=argv)
        with orch._refs.change_input(orch, args):
            retry = orch._sibling_module("orch_identity_corrections").retry(orch._refs.current_change(), "checkout")
        r.results["M_"+name][4].append(retry)


def replay_targets():
    rows = {}
    gh = "github.com/test/checkout"
    gl = "gitlab.example/test/checkout"
    for name, repo, ref, target, live in (
        ("routeOnly", gl, f"https://{gl}/-/merge_requests/41", gl+"#41", False),
        ("exact", gl, f"https://{gl}/-/merge_requests/41", gl+"#41", True),
        ("opposed", gl, f"https://{gl}/-/issues/41", gl+"#41", True),
        ("mixed", gh, f"https://{gh}/pull/41", "GitHub.com/Test/Checkout#41", True),
        ("bitbucket", "bitbucket.org/team/checkout", "#41", "bitbucket.org/team/checkout#41", False),
        ("ghe", "ghe.example/team/checkout", "#41", "ghe.example/team/checkout#41", False),
        ("gitea", "gitea.example/team/checkout", "#41", "gitea.example/team/checkout#41", False),
        ("opaque", PATH, PATH+"#EX-7", PATH+"#EX-7", False),
    ):
        with tempfile.TemporaryDirectory() as tmp:
            r = Replay(Path(tmp).resolve(), "M", fixed_label=True)
            target_probe(r, name, repo, ref, target, live)
            rows.update(r.results)
    return rows


def _bulk_reject(case, r, mr_url, set_digest, snapshot):
    for flags in (("--dry-run",), ("--expect", set_digest)):
        status, out = run_orch(orch, ORCH, ["correct-identity", "--repo-dir", "checkout", "--ledger",
                                            "ledger.jsonl", "--ref", mr_url, "--bulk", *flags], r.ws, r.env)
        case.assertEqual(status, 1, out)
        case.assertEqual(r.ledger.read_bytes(), snapshot)


def _bulk_interrupted(case, r, corr, gitlab, mr_url, prefix, digests, set_digest):
    store_mod = orch._sibling_module("orch_store")
    orig_write = store_mod.JsonlStore._write

    def partial_write(store, target, rows, mode, limit, paired):
        orig_write(store, target, rows[:1], mode, limit, paired)
        raise OSError("simulated partial I/O failure")

    argv = ["correct-identity", "--repo-dir", "checkout", "--ledger", "ledger.jsonl",
            "--ref", mr_url, "--bulk", "--expect", set_digest]
    r.restore(prefix)
    with patch.object(store_mod.JsonlStore, "_write", partial_write):
        status, out = run_orch(orch, ORCH, argv, r.ws, r.env)
    case.assertEqual(status, 1, out)
    partial = r.ledger.read_bytes()
    case.assertEqual(len(partial.splitlines()) - len(prefix.splitlines()), 1)
    partial_bindings = corr.load_bindings(orch, str(r.ledger))
    case.assertEqual(partial_bindings.get(digests[0]), ("pr", gitlab, "7"))
    case.assertIsNone(partial_bindings.get(digests[1]))
    status, out = run_orch(orch, ORCH, argv, r.ws, r.env)
    case.assertEqual(status, 0, out)
    resumed = r.ledger.read_bytes()
    case.assertEqual(len(resumed.splitlines()) - len(partial.splitlines()), 2)
    for d in digests:
        case.assertEqual(corr.load_bindings(orch, str(r.ledger)).get(d), ("pr", gitlab, "7"))
    status, out = run_orch(orch, ORCH, argv, r.ws, r.env)
    case.assertEqual(status, 0, out)
    case.assertEqual(r.ledger.read_bytes(), resumed)


def verify_bulk_stories(case):
    corr = orch._sibling_module("orch_identity_corrections")
    gitlab = "gitlab.example/g/r"
    mr_url, issue_url, shorthand = f"https://{gitlab}/-/merge_requests/7", f"https://{gitlab}/-/issues/7", gitlab + "#7"

    def run_bulk(r, *extra):
        return run_orch(orch, ORCH, ["correct-identity", "--repo-dir", "checkout", "--ledger", "ledger.jsonl", *extra],
                        r.ws, r.env)

    with tempfile.TemporaryDirectory() as tmp:
        r = Replay(Path(tmp).resolve(), "M", fixed_label=True)
        status, help_text = run_orch(orch, ORCH, ["correct-identity", "--help"], r.ws, r.env)
        case.assertEqual(status, 0)
        case.assertIn("--bulk", help_text)
        case.assertIn("--expect", help_text)
        r.git("remote", "set-url", "origin", f"https://{gitlab}.git")
        r.ledger.unlink(missing_ok=True)
        r.call(mr_url, f"{SCOPE} --base {r.base} --head {r.head}")
        r.call(shorthand, f"review-round --repo-dir checkout --base {r.base} --head {r.head} --run-id r1 --result findings {E}")
        r.call(shorthand, f"review-round --repo-dir checkout --base {r.base} --head {r.head} --run-id r1 --result findings --finding-class security {E}")
        r.second = r.commit("H2", "fix one")
        r.call(shorthand, f"review-round --repo-dir checkout --base {r.base} --head {r.second} --run-id r2 --result findings {E}")
        prefix = r.ledger.read_bytes()
        digests = [corr.digest(row) for row in map(json.loads, prefix.splitlines()) if corr.uncertain(orch, row)]
        case.assertEqual(len(digests), 3)

        with case.subTest(case="#990-F2-preview"):
            status, out = run_bulk(r, "--ref", mr_url, "--bulk", "--dry-run")
            case.assertEqual(status, 0, out)
            case.assertEqual(r.ledger.read_bytes(), prefix)
            match = re.search(r"^set-digest:\s+([0-9a-f]{64})$", out, re.M)
            case.assertIsNotNone(match, out)
            set_digest = match[1]
            case.assertEqual([out.index(d) for d in digests], sorted(out.index(d) for d in digests))
            case.assertIn(f"--bulk --expect {set_digest}", out.splitlines()[-1])

        with case.subTest(case="#990-F2-write"):
            r.restore(prefix)
            status, out = run_bulk(r, "--ref", mr_url, "--bulk", "--expect", set_digest)
            case.assertEqual(status, 0, out)
            written = r.ledger.read_bytes()
            case.assertEqual(len(written.splitlines()) - len(prefix.splitlines()), 3)
            for d in digests:
                case.assertEqual(corr.load_bindings(orch, str(r.ledger)).get(d), ("pr", gitlab, "7"))

        with case.subTest(case="#990-F2-replay"):
            r.restore(written)
            status, out = run_bulk(r, "--ref", mr_url, "--bulk", "--expect", set_digest)
            case.assertEqual(status, 0, out)
            case.assertEqual(r.ledger.read_bytes(), written)

        with case.subTest(case="#990-F2-mixed"):
            r.restore(prefix)
            r.call(issue_url, f"review-round --repo-dir checkout --base {r.base} --head {r.head} --run-id iss1 --result findings {E}")
            _bulk_reject(case, r, mr_url, set_digest, r.ledger.read_bytes())

        with case.subTest(case="#990-F2-drift"):
            r.restore(prefix)
            r.call(shorthand, f"review-round --repo-dir checkout --base {r.base} --head {r.second} --run-id r2 --result findings --finding-class security {E}")
            drifted = r.ledger.read_bytes()
            status, out = run_bulk(r, "--ref", mr_url, "--bulk", "--expect", set_digest)
            case.assertEqual(status, 1, out)
            case.assertIn("drift", out.lower())
            case.assertEqual(r.ledger.read_bytes(), drifted)

        with case.subTest(case="#990-F2-duplicate"):
            dup = next(line for line in prefix.splitlines(True) if corr.uncertain(orch, json.loads(line)))
            r.restore(prefix + dup)
            _bulk_reject(case, r, mr_url, set_digest, prefix + dup)

        with case.subTest(case="#990-F2-conflict"):
            r.restore(prefix)
            case.assertEqual(run_bulk(r, "--digest", digests[0], "--ref", issue_url)[0], 0)
            _bulk_reject(case, r, mr_url, set_digest, r.ledger.read_bytes())

        with case.subTest(case="#990-F2-interrupted"):
            _bulk_interrupted(case, r, corr, gitlab, mr_url, prefix, digests, set_digest)
