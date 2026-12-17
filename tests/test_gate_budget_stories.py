"""CLI-only admission histories. Restore whole writer prefixes between independent probes."""
from functools import cache
import json
import os
import re
from pathlib import Path
import shlex
import shutil
import tempfile
import unittest
from unittest.mock import patch

from tests._gate_budget_cases import C, PATH, TYPED, moves, pairs, required
from tests._isolation import isolate_module, run_orch
from tests._orch_test_support import ORCH, orch
from tools import behaviour as b, gate_diff

setUpModule = isolate_module

ROOT = Path(__file__).resolve().parents[1]
FIX = ROOT / "tests/fixtures/gate-budget"
INPUT = ROOT / b.FIXTURES / "inputs"
LAYOUTS = ("P", "M", "Fk", "D", "Pp", "Dp", "Mp")
AV = "--risk low --available pool-a:engine-a,pool-b:engine-b"
E = "--reviewer pool-b:engine-b@high --implementer engine-a --evidence checks:green"
SELECT = "select --role reviewer --run-id r3 --implementer engine-a --available pool-b:engine-b --complexity hard --risk low"


class Replay:
    def __init__(self, ws, family, *, fixed_label=False):
        self.ws = ws
        self.root = ws / "checkout"
        self.ledger = ws / "ledger.jsonl"
        self.env = dict(HOME=str(ws), PATH=os.environ["PATH"], GIT_CONFIG_NOSYSTEM="1", GIT_ALLOW_PROTOCOL="",
                        AGENT_ORCHESTRATION_ASSETS=str(ws / "pools.yaml"), AO_HOST_ID="parity-host")
        for role in ("GIT_AUTHOR_", "GIT_COMMITTER_"):
            self.env.update({role+"NAME": "Example", role+"EMAIL": "test@example.invalid", role+"DATE": b.CLOCK})
        shutil.copytree(INPUT / "checkout", self.root)
        if fixed_label:
            with (self.root / ".agents/orchestration.md").open("a") as policy:
                policy.write("- Repo-name: checkout\n")
        shutil.copy(INPUT / "catalog.yaml", ws)
        (ws / "pools.yaml").write_text((INPUT / "pools.yaml").read_text()+"preferences: {review: {max_rounds: 2}}\n")
        self.base, self.head = b.fixture_checkout(self.root, self.env)
        url = {"M": PATH, "Fk": "forge.example/fork/checkout"}.get(family)
        self.git("remote", "add", "origin", "https://"+url+".git" if url else ".")
        b.fixture_target(self.root, self.env, self.base, configure=False)
        self.cache = cache(orch._git)
        self.assets = {}
        self.results = {}
        self.family = family

    def git(self, *args):
        return b.fixture_git(self.root, self.env, *args)

    def restore(self, prefix):
        # Do not carry gate telemetry deduplication across independent invocations.
        self.ledger.with_suffix(".jsonl.gates.json").unlink(missing_ok=True)
        self.ledger.write_bytes(prefix)

    def call(self, ref, command, case=None, project="checkout"):
        argv = shlex.split(command) + ["--ref", ref, "--ledger", "ledger.jsonl"]
        if argv[0] != "correct-identity":
            argv.extend(["--catalog", "catalog.yaml"])
        before = self.ledger.read_bytes() if self.ledger.exists() else b""
        calls = self.ws / "calls"
        calls.unlink(missing_ok=True)
        status, output = run_orch(orch, ORCH, argv, self.ws, self.env)
        if case is None:
            if status:
                raise AssertionError((argv, output))
            return
        assert "setup:" not in output and "usage: orch.py" not in output, (case, output)
        after = self.ledger.read_bytes()
        assert after.startswith(before), case
        cap = orch._sibling_module("orch_review_cap")
        entries = list(enumerate(map(json.loads, before.splitlines())))
        rounds, _, _ = cap.history(orch, self.ledger, orch._alias_repo(project, orch._repo_aliases(self.assets)),
                                   ref, self.assets, entries=entries)
        action = output.strip().splitlines()[-1].replace(str(self.ws), "<ws>")
        if argv[0] == "escalate":
            action = re.sub(r"--selection [0-9a-f]{32} ", "--selection <selection> ", action)
        if "--digest" in argv:
            action = action.replace(argv[argv.index("--digest")+1], "<digest>")
        assert "action:" in action or action in ("merged", "queued"), (argv, output)
        key = self.family + ("p" if self.root.name == "wt-abc" else "") + "_" + case
        assert key not in self.results, key
        self.results[key] = [status, action, cap.ordinary_rounds(rounds), len(after.splitlines()) - len(entries)]

        if "--full" in argv:
            self.results[key].append([line.replace(str(self.ws), "<ws>") for line in output.splitlines()
                                      if "--target" in line or "correct-identity" in line or "unsupported" in line])
        if "--adapter" in argv or "--forge-state" in argv:
            self.results[key].extend([calls.read_text().splitlines() if calls.exists() else [],
                                      (self.ws / "receipt.json").exists() if "--write-receipt" in argv else None])

    def histories(self, refs):
        prefixes = {}
        for ref in refs:
            self.ledger.unlink(missing_ok=True)
            self.call(ref, f"scope --repo checkout --author pool-a:engine-a@high --author-role orchestrator --base {self.base} --head {self.head}")
            self.call(ref, f"review-round --repo-dir checkout --base {self.base} --head {self.head} --run-id r1 --result findings {E}")
            prefixes[ref] = self.ledger.read_bytes()
        self.second = self.commit("H2", "fix one")
        for ref, prefix in prefixes.items():
            self.restore(prefix)
            self.call(ref, f"review-round --repo-dir checkout --base {self.base} --head {self.second} --run-id r2 --result findings {E}")
            prefixes[ref] = self.ledger.read_bytes()
        self.final = self.commit("F", "post-cap fix")
        return prefixes

    def commit(self, name, message):
        self.cache.cache_clear()
        (self.root / "index.txt").write_text(message+"\n")
        self.git("commit", "-qam", name)
        return self.git("rev-parse", "HEAD")

    def rename(self):
        self.cache.cache_clear()
        self.root = self.root.rename(self.ws / "wt-abc")

    def collisions(self, direction=None):
        cases = [(name+way, old, new) for name, layouts, a, b_ref in pairs() if self.family in layouts
                 for way, old, new in (("To", a, b_ref), ("From", b_ref, a))
                 if (direction is None or way == direction) and (a != b_ref or way == "To")]
        with patch.object(orch, "_git", self.cache):
            prefixes = self.histories(dict.fromkeys(old for _, old, _ in cases))
            tip = b.fixture_target_advance(self.root, self.env, self.base, self.final)
            self.git("update-ref", "refs/remotes/origin/main", tip)
            self.git("rebase", "-q", "--onto", tip, self.base)
            self.cache.cache_clear()
            bounds = f"--base {tip} --head {self.git('rev-parse', 'HEAD')}"
            for project in ("other", "wt-abc"):
                if project == "wt-abc":
                    if self.family == "Fk":
                        break
                    self.rename()
                root = self.root.name
                for case, old, new in cases:
                    self.restore(prefixes[old])
                    commands = [
                        ("S", f"{SELECT} --repo {project} --repo-dir {root}"),
                        ("R", f"review-round --repo-name {project} --repo-dir {root} {bounds} --run-id r3 --result clean {E}"),
                        ("L", f"land-check --repo {root} --repo-name {project} {AV} {bounds}"),
                    ]
                    for step, cmd in commands:
                        self.call(new, cmd, case+step, project)
                    for step, cmd in commands[1:]:
                        self.restore(prefixes[old])
                        self.call(new, cmd, case+"Solo"+step, project)

    def final_review(self, ref):
        bounds = f"--base {self.base} --head {self.final}"
        self.call(ref, f"review-round --cap --repo-dir checkout {bounds}")
        self.call(ref, SELECT.replace("r3", "final") + " --repo checkout --repo-dir checkout --final-review")
        self.call(ref, "dispatch-check --repo-dir checkout --final-review --role reviewer --expected pool-b:engine-b@high --worker-run final")
        self.call(ref, f"review-round --repo-dir checkout {bounds} --run-id final --result clean {E}")

    def controls(self, ref, prefix):
        stem = "proof" if ref == TYPED else "eq"
        self.call(ref, f"scope --repo checkout --author pool-a:engine-a@high --author-role orchestrator --base {self.base} --head {self.head}")
        first = self.ledger.read_bytes()
        self.call(ref, f"review-round --repo-dir checkout --base {self.base} --head {self.head} --run-id r1 --result clean {E}")
        clean = self.ledger.read_bytes()
        if stem == "eq":
            for root in self.directories(prefix):
                for case, flags in (("pre0", ""), ("pre1", " --plan"), ("preNamed", " --repo-name checkout")):
                    self.restore(clean)
                    self.call(ref, f"land-check --repo {root} {AV}{flags}", case)
        self.restore(first)
        self.call(ref, f"review-round --repo-dir checkout --base {self.base} --head {self.head} --run-id r1 --result findings {E}")
        self.second = self.commit("H2", "fix one")
        first = self.ledger.read_bytes()
        r2 = f"review-round --repo-dir checkout --base {self.base} --head {self.second} --run-id r2 --result"
        if stem == "eq":
            self.call(ref, f"{r2} clean {E}")
            clean = self.ledger.read_bytes()
            for root in self.directories(prefix):
                for case, flags in (("xClean", f" --base {self.base} --head {self.second}"), ("xClean0", "")):
                    self.restore(clean)
                    self.call(ref, f"land-check --repo {root} {AV}{flags}", case)
        self.restore(first)
        self.call(ref, f"{r2} findings {E}")
        self.final = self.commit("F", "post-cap fix")
        bounds = f"--base {self.base} --head {self.final}"
        spent = self.ledger.read_bytes()
        if stem == "eq":
            for root in self.directories(prefix):
                land = f"land-check --repo {root} {AV}"
                record = f"review-round --repo-dir {root} {bounds} --run-id r3 --result clean {E}"
                for case, cmd in (
                    ("xo0", record+" --repo-name other"), ("xo2", SELECT+f" --repo other --repo-dir {root}"),
                    ("other", land+" --repo-name other"), ("xbase", land+" "+bounds),
                    ("rnL", land+" --repo-name checkout "+bounds), ("rnC", f"review-round --cap --repo-dir {root}"),
                    ("rnS", SELECT+f" --repo-dir {root}"), ("rnR", record),
                ):
                    self.restore(spent)
                    self.call(ref, cmd, case, "other" if case.startswith(("xo", "other")) else "checkout")
                if prefix:
                    self.foreign(ref, bounds, spent, "rnF")
        self.restore(spent)
        self.final_review(ref)
        clean = self.ledger.read_bytes()
        for root in self.directories(prefix):
            land = f"land-check --repo {root} {AV}"
            named = " --repo-name checkout" if stem == "proof" else ""
            for suffix, cmd in (("S", SELECT+f" --repo checkout --repo-dir {root}"),
                                ("C", f"review-round --cap --repo-dir {root}{named}"),
                                ("L", f"{land} {bounds}{named}")):
                self.restore(clean)
                self.call(ref, cmd, stem+suffix)
            if stem == "eq":
                self.restore(clean)
                self.call(ref, f"{land} {bounds} --repo-name checkout", "rnA")
                if self.family == "M":
                    self.landing(land, bounds, clean, prefix)
        if stem == "eq" and (prefix or self.family == "P"):
            tip = b.fixture_target_advance(self.root, self.env, self.base, self.final)
            self.git("update-ref", "refs/remotes/origin/main", tip)
            self.git("rebase", "-q", "--onto", tip, self.base)
            for root in self.directories(prefix):
                self.foreign(ref, f"--base {tip} --head {self.git('rev-parse', 'HEAD')}", spent, "rnFRb" if prefix else "xoRb")

    def directories(self, prime):
        if prime:
            self.rename()
        yield self.root.name
        if prime:
            self.root = self.root.rename(self.ws / "checkout")

    def foreign(self, ref, bounds, spent, stem):
        root = self.root.name
        project = "other" if stem == "xoRb" else root
        named = f"--repo-name {project}"
        land = f"land-check --repo {root} {AV} {bounds}"
        record = f"review-round --repo-dir {root} {named} {bounds} --run-id r3 --result clean {E}"
        select = SELECT+f" --repo {project} --repo-dir {root}"
        dispatch = f"dispatch-check --repo-dir {root} {named} --role reviewer --expected pool-b:engine-b@high --worker-run r3"
        self.restore(spent)
        if stem == "rnF":
            for suffix, cmd in (("d", dispatch), ("2s", land+" "+named), ("2us", land)):
                self.restore(spent)
                self.call(ref, cmd, stem+suffix, project)
            self.restore(spent)
            self.call(ref, record, stem+"1i", project)
            self.call(ref, land+" "+named, stem+"2i", project)
            self.restore(spent)
        if stem != "xoRb":
            self.call(ref, select, stem+"0", project)
        self.call(ref, record, stem+("" if stem == "xoRb" else "1"), project)
        injected = self.ledger.read_bytes()
        self.call(ref, land+" "+named, stem+("L" if stem == "xoRb" else "2"), project)
        if stem == "rnF":
            for suffix, flag in (("2u", ""), ("2c", " --repo-name checkout")):
                self.restore(injected)
                self.call(ref, land+flag, stem+suffix)

    def landing(self, land, bounds, clean, prime):
        payload = dict(repo=PATH, target=C, base_ref="main", base=self.base, head=self.final, checks=[])
        (self.ws / "state.json").write_text(json.dumps(payload))
        adapter = self.ws / "adapter"
        adapter.write_text("""#!/usr/bin/env python3
import json, sys
from pathlib import Path
op = json.load(sys.stdin).get("operation")
with open("calls", "a") as stream:
    print(op, file=stream)
print(json.dumps({"status":"not admitted"}) if op == "status" else Path("state.json").read_text())
""")
        adapter.chmod(0o755)
        if not prime:
            for i, flag in enumerate(("", "--forge-state state.json", "--adapter ./adapter")):
                for j, base in enumerate(("", f"--base {self.base}")):
                    for k, plan in enumerate(("", "--plan")):
                        self.restore(clean)
                        target = f"--target {C} --write-receipt receipt.json" if i else ""
                        (self.ws / "receipt.json").unlink(missing_ok=True)
                        self.call(C, f"{land} {flag} {base} {plan} {target}", f"y{i}{j}{k}")
            for j, base in enumerate(("", f"--base {self.base}")):
                for case, op in (("liveY", "merge"), ("consume1", "merge"), ("reuse1", "queue")):
                    self.restore(clean)
                    receipt = ""
                    if case != "liveY":
                        self.call(C, f"{land} --adapter ./adapter --target {C} --write-receipt receipt.json")
                        receipt = "--receipt receipt.json"
                    self.call(C, f"{land} --adapter ./adapter --target {C} --operation {op} {receipt} {base}", case+str(j))
        key = "--idempotency-key k-land-1"
        self.restore(clean)
        self.call(C, f"{land} {bounds} {key}", "gKy")
        keyed = self.ledger.read_bytes()
        self.commit("G", "push")
        for case, args in (("gB", bounds), ("gH", f"--head {self.final}"), ("gPlan", bounds+" --repo-name checkout --plan"),
                           ("gLink", bounds+" --repo-name checkout"), ("gK", bounds+" "+key), ("gNamed", bounds+" --repo-name checkout")):
            self.restore(clean)
            self.call(C, land+" "+args, case)
        self.restore(keyed)
        self.call(C, f"{land} {bounds} {key}", "gKr")
        self.call(C, f"{land} {bounds} --idempotency-key k-land-2", "gK2")
        self.git("checkout", "-q", "--detach", self.final)

    def move(self, case, old, new, writer, request, *, final=False, concurrent=False):
        self.git("remote", "set-url", "origin", "https://"+old+".git")
        self.histories([writer])
        if final:
            self.final_review(writer)
        prefix = self.ledger.read_bytes()
        assert {json.loads(line)["repo"] for line in prefix.splitlines() if json.loads(line).get("event") in
                ("implementation", "review-round")} == {"checkout"}
        self.git("remote", "add" if concurrent else "set-url", "upstream" if concurrent else "origin", "https://"+new+".git")
        if concurrent:
            self.git("update-ref", "refs/remotes/upstream/main", self.base)
            self.git("symbolic-ref", "refs/remotes/upstream/HEAD", "refs/remotes/upstream/main")
        for root in ("checkout", "wt-abc"):
            if root != "checkout":
                self.rename()
            named = " --repo-name checkout" if case != "diff" else ""
            bounds = f"--base {self.base} --head {self.final}"
            for suffix, cmd in (
                ("S", f"{SELECT} --repo checkout --repo-dir {root}"),
                ("C", f"review-round --cap --repo-dir {root}{named}"),
                ("R", f"review-round --repo-dir {root} --repo-name checkout {bounds} --run-id r3 --result clean {E}"),
                ("L", f"land-check --repo {root} {AV} {bounds}{named}"),
            ):
                self.restore(prefix)
                self.call(request, cmd, case+suffix)


def replay_moves():
    rows = {}
    for case, *args in moves():
        with tempfile.TemporaryDirectory() as tmp:
            r = Replay(Path(tmp).resolve(), "M", fixed_label=True)
            r.move(case, *args, final=case in ("diff", "samelabel", "independent"), concurrent=case == "concurrent")
            rows.update(r.results)
    return rows


def replay_controls():
    rows = {}
    for layout in LAYOUTS:
        for ref in (("EX-7",) if layout.startswith("P") else (C, TYPED)):
            with tempfile.TemporaryDirectory() as tmp:
                r = Replay(Path(tmp).resolve(), layout.rstrip("p"))
                r.controls(ref, layout.endswith("p"))
                rows.update(r.results)
    return rows


def disjoint_cases():
    def refs(name):
        repo = "forge.example/team/" + name
        return {"bare": "#41", "full": repo+"#41", "url": "https://"+repo+"/pull/41", "local": "slice-1"}

    for a, b_ref in (("bare", "full"), ("full", "bare"), ("bare", "bare"), ("url", "bare"),
                     ("full", "url"), ("local", "local"), ("full", "full")):
        for named in (True, False) if (a, b_ref) in (("local", "local"), ("bare", "full")) else (True,):
            for old, new in (("alpha", "beta"), ("beta", "alpha")):
                case = a+"A_"+b_ref+"B"+("" if named else "_noname")+"_"+old
                yield case, old, new, {"alpha": refs("alpha")[a], "beta": refs("beta")[b_ref]}, named


def disjoint(r, case, old, new, refs, named):
    ranges = {}
    for project in (old, new):
        root = r.ws / project
        shutil.copytree(INPUT / "checkout", root)
        with (root / ".agents/orchestration.md").open("a") as policy:
            if named:
                policy.write(f"- Repo-name: {project}\n")
            policy.write(f"<!-- {project} -->\n")
        base, head = b.fixture_checkout(root, r.env)
        b.fixture_target(root, r.env, base, configure=False)
        b.fixture_git(root, r.env, "remote", "add", "origin", f"https://forge.example/team/{project}.git")
        ranges[project] = base, head
    assert set(ranges[old]).isdisjoint(ranges[new])
    for project in (old, new):
        base, head = ranges[project]
        ref = refs[project]
        r.root = r.ws / project
        bounds = f"--base {base} --head {head}"
        r.call(ref, f"scope --repo {project} --author pool-a:engine-a@high --author-role orchestrator {bounds}")
        name = f"--repo-name {project}" if named else ""
        review = f"review-round --repo-dir {project} {name} {E}"
        select = SELECT+f" --repo {project} --repo-dir {project}"
        if project == old:
            r.call(ref, f"{review} {bounds} --run-id r1 --result findings")
            fix = r.commit("H2", "fix one")
            r.call(ref, f"{review} --base {base} --head {fix} --run-id r2 --result findings")
            r.call(ref, select, case+"_cap", project)
        else:
            r.call(ref, select.replace("r3", "b1"), case+"_select", project)
            r.call(ref, f"{review} {bounds} --run-id b1 --result clean", case+"_review", project)
            r.call(ref, f"land-check --repo {project} {name} {AV} {bounds}", case+"_land", project)


def replay_projects():
    rows = {}
    for args in disjoint_cases():
        with tempfile.TemporaryDirectory() as tmp:
            r = Replay(Path(tmp).resolve(), "D")
            disjoint(r, *args)
            rows.update(r.results)
    return rows


def replay_spend():
    rows = {}
    for family in ("P", "D", "M"):
        with tempfile.TemporaryDirectory() as tmp:
            r = Replay(Path(tmp).resolve(), family)
            with patch.object(orch, "_git", r.cache):
                prefixes = r.histories(["EX-7", "test/checkout#41", "#41", "test/checkout#5", PATH+"#5",
                                        "#5", "feature/login", C, "https://forge.example/test/./checkout/pull/41"])
                bounds = f"--base {r.base} --head {r.final}"
                for name, writer, request in (
                    ("owner", "test/checkout#41", "test/checkout#41"), ("bare", "#41", "#41"),
                    ("local", "feature/login", "feature-login"), ("owner5", "test/checkout#5", C),
                    ("full5", PATH+"#5", "#41"), ("short5", "#5", C), ("refSw", "EX-7", C),
                    ("lost", "https://forge.example/test/./checkout/pull/41", C),
                ):
                    r.restore(prefixes[writer])
                    r.call(request, SELECT+" --repo checkout --repo-dir checkout", name+"S")
                    r.call(request, f"review-round --repo-dir checkout {bounds} --run-id r3 --result clean {E}", name+"R")
                    r.call(request, f"land-check --repo checkout {AV} {bounds}", name+"L")
                r.restore(prefixes[PATH+"#5"])
                for number in (7, 8):
                    r.call(f"#{number}", f"review-round --repo-dir checkout --repo-name zzz {bounds} --run-id z{number} --result clean {E}", f"zzz{number}", "zzz")
                r.call(C, f"review-round --repo-dir checkout {bounds} --run-id r3 --result clean {E}", "afterZ")
                r.call(C, f"land-check --repo checkout {AV} {bounds}", "afterZL")
                policies = r.ws / "pools.yaml"
                base_policy = (INPUT / "pools.yaml").read_text()
                for root in ("checkout", "wt-abc"):
                    if root == "wt-abc":
                        r.rename()
                    for limit in (2, 3):
                        for old, new in (("checkout", "other"), ("other", "checkout")):
                            policies.write_text(base_policy+f"preferences: {{review: {{max_rounds: {limit}}}, ledger: {{repo_aliases: {{{old}: {new}}}}}}}\n")
                            r.assets = {"preferences": {"ledger": {"repo_aliases": {old: new}}}}
                            r.restore(prefixes["EX-7"])
                            r.call("EX-7", SELECT+f" --repo other --repo-dir {root}", f"alias{old}{limit}", "other")
            rows.update(r.results)
    return rows


def replay_boundaries():
    rows = {}
    review = f"review-round --repo-dir checkout {E} --result clean"
    scope = "scope --repo checkout --author pool-a:engine-a@high --author-role orchestrator"
    for family in ("P", "D", "M"):
        with tempfile.TemporaryDirectory() as tmp:
            r = Replay(Path(tmp).resolve(), family)
            ref = "EX-7" if family == "P" else C
            bounds = f"--base {r.base} --head {r.head}"
            r.call(ref, f"{scope} {bounds}")
            r.call(ref, f"{review} {bounds} --run-id first")
            r.call(ref, f"{review} {bounds} --repo-name other --run-id second")
            prefix = r.ledger.read_bytes()
            r.rename()
            for label, flag in (("manual", ""), ("plan", " --plan"), ("explicit", " --repo-name checkout")):
                r.restore(prefix)
                r.call(ref, f"land-check --repo wt-abc {AV}{flag}", label)
            rows.update(r.results)
    with tempfile.TemporaryDirectory() as tmp:
        r = Replay(Path(tmp).resolve(), "M")
        prefix = r.histories(["EX-7"])["EX-7"]
        r.restore(prefix)
        b.fixture_target(r.root, r.env, r.second, configure=False)
        child = TYPED.replace("/41", "/42")
        bounds = f"--base {r.second} --head {r.final}"
        r.call(child, f"{scope} {bounds}")
        land = f"land-check --repo checkout {AV} {bounds}"
        r.call(child, land, "childBefore")
        r.call(child, SELECT+" --repo checkout --repo-dir checkout", "childSelect")
        r.call(child, f"{review} {bounds} --run-id r3", "childReview")
        r.call(child, land, "childAfter")
        rows.update(r.results)
    with tempfile.TemporaryDirectory() as tmp:
        r = Replay(Path(tmp).resolve(), "D")
        config = r.ws / "pools.yaml"
        config.write_text(config.read_text().replace("max_rounds: 2", "max_rounds: 1"))
        damaged = TYPED.replace("/checkout", "/./checkout")
        bounds = f"--base {r.base} --head {r.head}"
        r.call(damaged, f"{scope} {bounds}")
        r.call(damaged, f"{review} {bounds} --run-id lost")
        prefix = r.ledger.read_bytes()
        for name, cmd in (("lostS", SELECT+" --repo checkout --repo-dir checkout"),
                          ("lostC", "review-round --cap --repo-dir checkout"),
                          ("lostL", f"land-check --repo checkout {AV} {bounds}")):
            r.restore(prefix)
            r.call(C, cmd, name)
        rows.update(r.results)
    return rows


def replay_readers():
    """Record the existing shadow classification on two independently written histories."""
    with tempfile.TemporaryDirectory() as tmp:
        r = Replay(Path(tmp).resolve(), "M")
        github = "github.com/team/example"
        gitlab = "gitlab.example/g/r"
        forge_cases = [
            ("githubIssue", github, github+"#7", f"https://{github}/issues/7"),
            ("githubPull", github, github+"#7", f"https://{github}/pull/7"),
            ("gitlabIssue", gitlab, gitlab+"#7", f"https://{gitlab}/-/issues/7"),
            ("gitlabMR", gitlab, gitlab+"#7", f"https://{gitlab}/-/merge_requests/7"),
            ("marker", PATH, "PR-7", "PR-7"), ("name", PATH, "example#7", "example#7"),
            ("short", PATH, C, C), ("own", github, github+"#958", github+"#958"),
            ("hostless", github, "team/example#7", github+"#7"),
            ("bitbucket", PATH, PATH+"#EX-7", f"https://{PATH}/pull-requests/EX-7"),
        ]
        for host in ("ghe.example", "gitea.example", "forgejo.example"):
            repo = host+"/team/example"
            forge_cases.append((host, repo, f"https://{repo}/issues/7", f"https://{repo}/pull/7"))
        for case, repo, first, second in forge_cases:
            r.git("remote", "set-url", "origin", f"https://{repo}.git")
            rows = []
            for index, ref in enumerate((first, second)):
                r.restore(b"")
                args = ["review-round", "--repo-name", "checkout", "--base", r.base, "--head", r.head,
                        "--run-id", "r1", "--result", "clean", *shlex.split(E), "--ref", ref,
                        "--ledger", "../ledger.jsonl", "--catalog", "../catalog.yaml"]
                status, output = run_orch(orch, ORCH, args, r.root, r.env)
                assert status == 0, output
                stream = r.ledger.read_bytes().splitlines()
                rows.append(json.loads(stream[0]))
                r.results["M_"+case+str(index)] = [status, output.strip().splitlines()[-1], 0, len(stream)]
                if index == 0 and case == "own":
                    r.rename()
            if case == "own":
                r.root = r.root.rename(r.ws / "checkout")
            r.results["M_"+case+"1"].append(orch._refs.classify_refs(orch, *rows))
        return r.results


def replay_legacy():
    """Unmodified CLI streams from b3f8ac3a (cwd only) and 8ea03eeb (fetch-only)."""
    with tempfile.TemporaryDirectory() as tmp:
        r = Replay(Path(tmp).resolve(), "M")
        github = "github.com/team/example"
        gitlab = "gitlab.example/g/r"
        r.git("remote", "set-url", "origin", f"https://{github}.git")
        with (r.root / ".agents/orchestration.md").open("a") as policy:
            policy.write("- Repo-name: checkout\n")
        for form in ("flat", "slash"):
            prefix = (FIX / f"a1a-{form}.jsonl").read_bytes()
            r.restore(prefix)
            r.call(github+"#958", SELECT+" --repo checkout --repo-dir checkout", "a1a"+form)
        r.git("remote", "add", "fork", "https://github.com/me/example.git")
        for claim in ("github.com-me-example", "gitlab.com-team-example", "me-example", "other", "github.com-team-example",
                      "github.com-Team-Example", "team-example", "example", "checkout", "example-"):
            r.ledger.unlink(missing_ok=True)
            r.call(claim+"#8", f"review-round --repo-dir checkout --base {r.base} --head {r.head} --run-id r1 --result findings {E}")
            digest = orch._sibling_module("orch_identity_corrections").digest(json.loads(r.ledger.read_bytes().splitlines()[0]))
            r.call(github+"#8", f"correct-identity --repo-dir checkout --digest {digest} --dry-run", "name_"+claim)
            if claim == "github.com-me-example":
                rc, out = run_orch(orch, ORCH, ["correct-identity", "--repo-dir", "checkout", "--ledger", "ledger.jsonl",
                                               "--dry-run"], r.ws, r.env)
                assert rc == 0 and "github.com/me/example#8" in out and "github.com/team/example#8" not in out, out
        r.git("remote", "set-url", "origin", f"https://{gitlab}.git")
        for form in ("mr", "issue", "hash"):
            prefix = (FIX / f"fetch-{form}.jsonl").read_bytes()
            digest = orch._sibling_module("orch_identity_corrections").digest(json.loads(prefix.splitlines()[0]))
            for route in ("merge_requests", "issues"):
                r.restore(prefix)
                for suffix, flags in (("Preview", "--dry-run"), ("Write", ""), ("Replay", "")):
                    r.call(f"https://{gitlab}/-/{route}/7", f"correct-identity --repo-dir checkout --digest {digest} {flags}",
                           form+"_"+route+suffix)
        return r.results


def replay_associations():
    from tests import _gate_budget_routes as routes

    with tempfile.TemporaryDirectory() as tmp:
        r = Replay(Path(tmp).resolve(), "M")
        routes.association_cases(r, PATH, C, E)
        return r.results


def replay_edges():
    from tests import _gate_budget_routes as routes

    rows = {}
    for family in ("P", "D", "M"):
        with tempfile.TemporaryDirectory() as tmp:
            r = Replay(Path(tmp).resolve(), family)
            routes.rebased(r, C, AV, SELECT, E)
            rows.update(r.results)
    with tempfile.TemporaryDirectory() as tmp:
        r = Replay(Path(tmp).resolve(), "M")
        routes.escalation(r, C, TYPED)
        rows.update(r.results)
    return rows


def replay_routes():
    from tests import _gate_budget_routes as routes

    rows = {}
    for layout in LAYOUTS:
        family = layout.rstrip("p")
        prime = layout.endswith("p")
        if family == "M":
            with tempfile.TemporaryDirectory() as tmp:
                r = Replay(Path(tmp).resolve(), family)
                routes.post_cap(r, C, AV, SELECT, E, PATH, prime=prime)
                rows.update(r.results)
        with tempfile.TemporaryDirectory() as tmp:
            r = Replay(Path(tmp).resolve(), family)
            r.histories([C])
            routes.foreign_history(r, "EX-7" if family == "P" else C, AV, E, prime)
            rows.update(r.results)
    with tempfile.TemporaryDirectory() as tmp:
        r = Replay(Path(tmp).resolve(), "M")
        routes.adapter_conflicts(r, C, AV, PATH)
        rows.update(r.results)
    return rows


def frozen(group):
    fixture = json.loads((FIX / (group+".json")).read_text())
    return {case: [rc, fixture["actions"][index], *effects]
            for case, (rc, index, *effects) in fixture["cases"].items()}


def contract(group, key, row):
    if group == "readers" and key.endswith("1"):
        expected = "same" if key in ("M_own1", "M_githubIssue1", "M_githubPull1", "M_short1") else "unresolved"
        return {"relation": expected}, {"relation": row[4]}
    want = required(group, key)
    if not want:
        return {}, {}
    rc, action, delta = want
    retry = action in row[1]
    if action.startswith("action:") and ("$CANONICAL_PROJECT" in action or action == "action: land now"
                                         or group == "routes" and key in ("M_issue", "M_host", "M_number", "M_path", "M_drift")):
        retry = row[1] == action
    expected = {"rc": rc, "retry": True, "writes": delta}
    actual = {"rc": row[0], "retry": retry, "writes": row[3]}
    if group == "targets":
        target_decision(key, row, expected, actual)
    if group == "transfers" and key.endswith(("Cap", "Select", "Bind", "Record", "Land")):
        expected["spent"] = 2
        actual["spent"] = row[2]
        if key.endswith("Land"):
            expected["finals"] = 1
            actual["finals"] = row[4]
    return expected, actual


def target_decision(key, row, expected, actual):
    if key in ("M_exact", "M_mixed", "M_opposed"):
        expected.update(reads=["read"], receipt=key != "M_opposed")
        actual.update(reads=row[5], receipt=row[6])
    elif key != "M_opaque":
        target = {"M_bitbucket": "bitbucket.org/team/checkout", "M_ghe": "ghe.example/team/checkout",
                  "M_gitea": "gitea.example/team/checkout", "M_routeOnly": "gitlab.example/test/checkout"}[key]
        expected["canonical"] = True
        actual["canonical"] = any(f"--target '{target}#41'" in line and '--ref "$CHANGE_REQUEST_URL"' in line
                                  for line in row[4])


PINS = json.loads((FIX.parent / "gate-budget-contracts.json").read_text())


class BudgetStories(unittest.TestCase):
    """Pin known #908 differences independently of any regenerated observations."""

    def verify(self, group, actual, layout="", direction=""):
        baseline = {k: v for k, v in frozen(group).items() if k.startswith(layout) and direction in k}
        self.assertEqual(set(actual), set(baseline))
        for key, observed in actual.items():
            with self.subTest(case=key):
                self.assertEqual(observed, baseline[key])
                expected, before = contract(group, key, baseline[key])
                pin = PINS[group][key]
                if not expected:
                    self.assertEqual(pin, observed, key)
                    continue
                self.assertIsInstance(pin, dict)
                self.compare_case(key, before, contract(group, key, observed)[1], expected, pin)

    def compare_case(self, key, before, after, expected, pins):
        event = {"event": key, "expect": expected}
        story = {"events": [event]}
        if pins:
            event["known_actual"] = pins
            story["known_failure"] = "#908"
        notices, errors = gate_diff.compare_story(
            Path(key+".json"), story, [before], [after], [], advisory=True)
        self.assertEqual(errors, [], key)
        self.assertEqual(notices, ["#908"] if pins else [])

    def test_regenerated_binding_regression(self):
        regressed = frozen("legacy")
        key = "M_issue_merge_requestsWrite"
        regressed[key] = [0, "action: binding recorded", 0, 1]
        with patch(__name__+".frozen", return_value=regressed), self.assertRaisesRegex(AssertionError, key):
            BudgetStories("test_legacy").verify("legacy", regressed)
        parity = frozen("projects")
        key = next(iter(parity))
        parity[key] = [1, "action: different result", 0, 0]
        with patch(__name__+".frozen", return_value=parity), self.assertRaisesRegex(AssertionError, key):
            BudgetStories("test_disjoint").verify("projects", parity)

    def test_inventory(self):
        self.assertEqual(set(PINS), {p.stem for p in FIX.glob("*.json")})
        for group, pins in PINS.items():
            self.assertEqual(set(frozen(group)), set(pins))

    def test_locality(self):
        from tests._gate_budget_recovery import replay_locality

        self.verify("locality", replay_locality())

    def test_transfers(self):
        from tests._gate_budget_recovery import replay_transfers

        self.verify("transfers", replay_transfers())

    def test_targets(self):
        from tests._gate_budget_recovery import replay_targets

        self.verify("targets", replay_targets())

    def test_pending_bulk(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = Replay(Path(tmp).resolve(), "M")
            status, help_text = run_orch(orch, ORCH, ["correct-identity", "--help"], r.ws, r.env)
            self.assertEqual(status, 0)
            self.assertNotIn("--bulk", help_text, "activate #990-F2 bulk stories when the command ships")
            for case, expectation in (
                ("preview", "print ordered set digest, no appends"), ("write", "append N corrections"),
                ("replay", "append none"), ("mixed", "reject opposing issue with zero appends"),
                ("drift", "reject changed digest set"), ("duplicate", "reject ambiguous source digest"),
                ("conflict", "reject prior contradictory binding"), ("interrupted", "resume only the identical subset"),
            ):
                with self.subTest(case="#990-F2-"+case):
                    self.skipTest("pending correct-identity --bulk, "+expectation)

    def test_associations(self):
        self.verify("associations", replay_associations())

    def test_edges(self):
        self.verify("edges", replay_edges())

    def test_routes(self):
        self.verify("routes", replay_routes())

    def test_boundaries(self):
        self.verify("boundaries", replay_boundaries())

    def test_readers(self):
        self.verify("readers", replay_readers())

    def test_legacy(self):
        self.verify("legacy", replay_legacy())

    def test_disjoint(self):
        self.verify("projects", replay_projects())

    def test_spend(self):
        self.verify("spend", replay_spend())

    def test_controls(self):
        self.verify("controls", replay_controls())

    def test_moves(self):
        rows = replay_moves()
        for layout in ("M", "Mp"):
            for name in ("basename", "gh_basename", "gl_group"):
                status, _, count, delta = rows[layout+"_"+name+"S"]
                self.assertEqual((status, count, delta), (3, 2, 0))
            self.assertTrue(rows[layout+"_concurrentL"][1].startswith(
                "action: hold landing; run orch.py review-round --cap --ref 'forge.example/team/alpha#41'"))
        self.verify("moves", rows)


    def pairs_for(self, family, direction=""):
        with tempfile.TemporaryDirectory() as tmp:
            replay = Replay(Path(tmp).resolve(), family)
            replay.collisions(direction or None)
            self.verify("pairs", replay.results, family, direction)

    def test_local_pairs(self):
        self.pairs_for("P")

    def test_matching_pairs(self):
        self.pairs_for("M")

    def test_fork_pairs(self):
        self.pairs_for("Fk")

    def test_unverified_writers(self):
        self.pairs_for("D", "To")

    def test_unverified_requests(self):
        self.pairs_for("D", "From")
