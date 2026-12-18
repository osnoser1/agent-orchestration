"""Replay #910 with isolated repositories and frozen f55854e0 receipts."""
from functools import cache
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from tests._isolation import isolate_module, run_orch
from tests._orch_test_support import ORCH, orch
from tools import behaviour as b

setUpModule = isolate_module

ROOT = Path(__file__).resolve().parents[1]
FIX = ROOT / "tests/fixtures/gate-budget"
INPUT = ROOT / b.FIXTURES / "inputs"
LAYOUTS = ("P", "M", "Fk", "D", "Pp", "Dp", "Mp")
ACTIONS = json.loads((FIX / "actions.json").read_text())
STORIES = json.loads((FIX / "stories.json").read_text())
PATH = "forge.example/test/checkout"
TYPED = f"https://{PATH}/pull/41"
AV = "--risk low --available pool-a:engine-a,pool-b:engine-b"
E = "--reviewer pool-b:engine-b@high --implementer engine-a --evidence checks:green"


def history(rows, case, local, ref):
    if case.startswith(("eq", "diff", "unk", "proof", "samelabel", "missing")) or case == "rnA":
        result = rows[:8]
        if case.startswith("diff") and not local:
            return json.loads(json.dumps(result).replace("test/checkout", "other/checkout"))
        for row in result:
            if case.startswith("unk"):
                row.pop("ref_identity")
            elif case.startswith("missing"):
                row["ref_identity"] = dict(version=1, kind="unverified", claim=ref, item_id="41")
            elif local and case.startswith(("diff", "samelabel")):
                row["ref_identity"] = dict(row["ref_identity"], namespace="other")
            elif not local and case.startswith(("proof", "samelabel")):
                path = "test/checkout"
                if case.startswith("samelabel"):
                    path = "other/checkout"
                    row["ref"] = row["ref"].replace("test", "other")
                row["ref_identity"] = dict(version=1, authority="forge.example", repo_path=path, kind="pr",
                                           item_id="41", proof=dict(fetch="forge.example/" + path, route="pull"))
        return result
    result = rows[:3]
    if case in ("foreignland", "sameidland"):
        for row in result:
            row["repo"] = "other"
        if case == "sameidland":
            return json.loads(json.dumps(result).replace("test/checkout", "other/checkout"))
    if case in ("xo1", "xoN", "xoC", "xNo", "xPlan", "xoRbL"):
        result.append(rows[10])
    if case in ("rnF1", "rnF2", "rnF2u", "rnF2c", "rnFRb1", "rnFRb2"):
        result.append(rows[8])
    if case in ("rnF2", "rnF2i", "rnF2u", "rnF2c", "rnFRb2"):
        result.append(rows[9])
    return result


class BudgetStories(unittest.TestCase):
    def invoke(self, command, ref, code):
        argv = shlex.split(command) + ["--ref", ref, "--ledger", "ledger.jsonl", "--catalog", "catalog.yaml"]
        before = self.ledger.read_bytes() if self.ledger.exists() else b""
        status, output = run_orch(orch, ORCH, argv, self.ws, self.env)
        rc, action = code.split("/")
        out = output.strip()
        self.assertEqual(status, int(rc), (argv, out))
        last = out.splitlines()[-1]
        if action in ("N", "NP", "F"):
            prefix = "hold landing; "
            prefix += "" if action == "F" else "name the canonical project and "
            plan = "--plan " if action == "NP" else ""
            project = 'checkout' if action == "F" else '"$CANONICAL_PROJECT"'
            bounds = self.bounds if "--base" in argv else '--base "$REVIEW_BASE" --head "$REVIEW_HEAD"'
            flags = "--risk low" if action == "F" else AV
            expected = (f"{prefix}run orch.py land-check {plan}--repo {self.root.name} --repo-name {project} "
                        f"--ref {ref} {flags} {bounds} --ledger ledger.jsonl --catalog catalog.yaml")
            self.assertNotIn("verified projects:", out)
            self.assertIn(project, last)
        elif action in ("I", "IR"):
            verb = "review" if action == "IR" else "landing"
            expected = f"hold {verb}; run orch.py correct-identity --repo-dir {self.root.name} --ledger ledger.jsonl --dry-run"
        else:
            expected = ACTIONS[action]
            if expected.startswith("like "):
                expected = ACTIONS[expected.split()[1]].replace(" R ", " K ")
            expected = expected.replace(" K ", f" {orch._clean_ref(ref)} ").replace(" R ", f" {ref} ")
            expected = expected.replace("<ws>", str(self.ws)).replace("--repo-dir checkout", "--repo-dir "+self.root.name)
            expected = expected.replace("--repo checkout --repo-name", "--repo "+self.root.name+" --repo-name")
            expected = expected.replace(str(self.ws / "checkout"), str(self.root)).format(**self.names)
            if action in ("44", "75") and "--repo-name wt-abc" in command:
                expected = expected.replace("--repo checkout", "--repo "+self.root.name)
            if action == "29" and ("--repo-name wt-abc" in command or "--repo wt-abc --repo-dir" in command or "--repo wt-abc" in command and command.startswith("select")):
                expected = expected.replace("map other", "map wt-abc")
        self.assertEqual(shlex.split(last), shlex.split("action: " + expected), out)
        if action in ("29", "N", "NP", "IR", "I") or "--plan" in argv:
            self.assertEqual(self.ledger.read_bytes(), before)

    def test_rebased_route_collisions(self):
        cases = [(case, ref, TYPED.replace("/checkout", segment))
                 for case, segment in (("urlDot", "/./checkout"), ("urlDslash", "//checkout"), ("urlPct", "/%63heckout"))
                 for ref in (TYPED, PATH + "#41")]
        for width in (32, 36):
            cases.append((f"numPad{width}", PATH + "#41", "forge.example./test/checkout#" + "41".zfill(width)))
        cases.append(("numAlpha", PATH + "#EX-7", "forge.example:443/test/checkout#EX-7"))
        for case, left, right in cases:
            for layout in ("D", "Dp"):
                for history_ref, request in ((left, right), (right, left)):
                    with self.subTest(case=case, layout=layout, history=history_ref, request=request):
                        self.replay(layout, history_ref, request)

    def replay(self, layout, history_ref=None, request=None):
        family = layout.rstrip("p")
        local = family == "P"
        ref = history_ref or ("EX-7" if local else PATH + "#41")
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.ws = Path(workspace.name).resolve()
        self.env = dict(HOME=str(self.ws), PATH=os.environ["PATH"], GIT_CONFIG_NOSYSTEM="1", GIT_ALLOW_PROTOCOL="",
                        AGENT_ORCHESTRATION_ASSETS=str(self.ws / "pools.yaml"), AO_HOST_ID="parity-host")
        for role in ("GIT_AUTHOR_", "GIT_COMMITTER_"):
            self.env.update({role+"NAME": "Example", role+"EMAIL": "test@example.invalid", role+"DATE": b.CLOCK})
        self.ledger = self.ws / "ledger.jsonl"
        self.root = self.ws / "checkout"
        shutil.copytree(INPUT / "checkout", self.root)
        shutil.copy(INPUT / "catalog.yaml", self.ws)
        pools = self.ws / "pools.yaml"
        pools.write_text((INPUT / "pools.yaml").read_text()+"preferences: {review: {max_rounds: 2}}\n")
        base, head = b.fixture_checkout(self.root, self.env)

        def git(*args):
            return b.fixture_git(self.root, self.env, *args)

        url = {"M": PATH, "Fk": "forge.example/fork/checkout"}.get(family)
        git("remote", "add", "origin", "https://"+url+".git" if url else ".")
        b.fixture_target(self.root, self.env, base, configure=False)
        self.names = dict(B=base, H=head)
        self.invoke(f"scope --repo checkout --author pool-a:engine-a@high --author-role orchestrator --base {base} --head {head}", ref, "0/0")
        first = self.ledger.read_bytes()
        r1 = f"review-round --repo-dir checkout --base {base} --head {head} --run-id r1 --result"
        self.invoke(f"{r1} findings {E}", ref, "0/1")
        for name, message in (("H2", "fix one"), ("F", "post-cap fix")):
            (self.root / "index.txt").write_text(message+"\n")
            git("commit", "-qam", name)
            self.names[name] = git("rev-parse", "HEAD")
            if name == "H2":
                self.invoke(f"review-round --repo-dir checkout --base {base} --head {self.names[name]} "
                            f"--run-id r2 --result findings {E}", ref, "0/79" if family in ("Fk", "D") else "0/2")
        if request:
            tip = b.fixture_target_advance(self.root, self.env, base, self.names["F"])
            git("update-ref", "refs/remotes/origin/main", tip)
            git("rebase", "-q", "--onto", tip, base)
            bounds = f"--base {tip} --head {git('rev-parse', 'HEAD')}"
            project = "other"
            if layout.endswith("p"):
                project = "wt-abc"
                self.root = self.root.rename(self.ws / project)
            root = self.root.name
            for cmd in (f"select --role reviewer --repo {project} --repo-dir {root} --run-id r3 --implementer engine-a "
                        "--available pool-b:engine-b --complexity hard --risk low",
                        f"review-round --repo-name {project} --repo-dir {root} {bounds} --run-id r3 --result clean {E}",
                        f"land-check --repo {root} --repo-name {project} {AV} {bounds}"):
                with self.subTest(command=cmd.split()[0]):
                    self.invoke(cmd, request, "3/29")
            return
        final = self.names["F"]
        fixture = FIX / (("D" if family == "Fk" else family) + ".jsonl")
        source = tuple(map(json.loads, fixture.read_text().splitlines()))
        self.assertEqual(source[7]["head"], final)
        git("checkout", "-q", "--detach", head)
        self.ledger.write_bytes(first)
        self.invoke(f"{r1} clean {E}", ref, "0/41")
        clean = self.ledger.read_bytes()
        if layout.endswith("p"):
            self.root = self.root.rename(self.ws / "wt-abc")
        root = self.root.name
        land = f"land-check --repo {root} {AV}"
        for case in ("pre0", "pre1"):
            self.ledger.write_bytes(clean)
            self.invoke(land + (" --plan" if case == "pre1" else ""), ref, STORIES[case]["expect"].split()[LAYOUTS.index(layout)])
        # Only the external ledger changes between probes of one checkout.
        # Read Git for real on the first query of each snapshot, including after rebases.
        snapshot = cache(orch._git)

        def move(*args):
            snapshot.cache_clear()
            return git(*args)

        with patch.object(orch, "_git", snapshot):
            self.probes(layout, move, base, final, source, ref, local, land, root)

    def probes(self, layout, git, base, final, source, ref, local, land, root):
        git("checkout", "-q", "--detach", final)
        rebased = False
        for case, spec in STORIES.items():
            codes = spec["expect"].split()
            layouts = {7: LAYOUTS, 3: LAYOUTS[4:], 1: ("P",)}[len(codes)]
            if "layout" in spec:
                layouts = (spec["layout"],)
            if layout not in layouts or case.startswith("pre"):
                continue
            if "Rb" in case and not rebased:
                tip = b.fixture_target_advance(self.root, self.env, base, final)
                git("update-ref", "refs/remotes/origin/main", tip)
                git("rebase", "-q", "--onto", tip, base)
                base, final, rebased = tip, git("rev-parse", "HEAD"), True
            with self.subTest(layout=layout, case=case):
                target = TYPED if not local and case.startswith(("proof", "missing", "samelabel")) else ref
                rows = history([row.copy() for row in source], case, local, ref)
                if "history" in spec:
                    # History recorded in a spelling #908 cannot qualify.
                    label, claim = spec["history"]
                    for row in rows:
                        row.update(ref=label, ref_identity=dict(row["ref_identity"], claim=claim))
                if case == "xClean":
                    rows[-1]["result"] = "clean"
                    git("checkout", "-q", self.names["H2"])
                if rebased and rows[-1].get("run_id") == "r3" and rows[-1]["event"] == "review-round":
                    rows[-1].update(base=base, head=final, checkout_head=final)
                self.ledger.write_text("".join(json.dumps(row)+"\n" for row in rows))
                end = self.names["H2"] if case == "xClean" else final
                self.bounds = f"--base {base} --head {end}"
                project = "other" if case.startswith("xo") else root if case.startswith("rnF") else "checkout"
                named = f" --repo-name {project}"
                select = (f"select --role reviewer --repo-dir {root} --run-id r3 --implementer engine-a "
                          "--available pool-b:engine-b --complexity hard --risk low")
                record = f"review-round --repo-dir {root} {self.bounds} --run-id r3 --result clean {E}"
                typed = case.startswith(("proof", "missing", "samelabel"))
                if "layout" in spec:
                    pools = self.ws / "pools.yaml"
                    saved = pools.read_text()
                    if "alias" in spec:
                        pools.write_text(saved.replace("max_rounds: 2}", "max_rounds: 2}, ledger: {repo_aliases: {zzz: "+project+"}}"))
                    try:
                        for cmd in (select + f" --repo {project}", record + named, land + " " + self.bounds + named):
                            with self.subTest(command=cmd.split()[0]):
                                self.invoke(cmd, spec.get("ref", ref), spec["expect"])
                    finally:
                        pools.write_text(saved)
                    continue
                if case.endswith("S") or case in ("rnF0", "rnFRb0", "xo2"):
                    cmd = select + ("" if case == "rnS" else f" --repo {project}")
                elif case.endswith("C"):
                    cmd = f"review-round --cap --repo-dir {root}" + (named if typed else "")
                elif case in ("rnF1", "rnF1i", "rnFRb1", "xo0", "xoRb", "rnR"):
                    cmd = record + ("" if case == "rnR" else named)
                elif case == "rnFd":
                    cmd = f"dispatch-check --repo-dir {root}{named} --role reviewer --expected pool-b:engine-b@high --worker-run r3"
                else:
                    cmd = land + ("" if case in ("xNo", "foreignland", "sameidland") else " "+self.bounds)
                    if typed or case in ("rnA", "rnL", "rnF2", "rnF2i", "rnF2s", "rnFRb2", "xoRbL"):
                        cmd += named
                    elif case in ("xoN", "rnF2c"):
                        cmd += " --repo-name checkout"
                    elif case == "xPlan":
                        cmd += " --plan"
                self.invoke(cmd, target, codes[layouts.index(layout)])
            if case == "xClean":
                git("checkout", "-q", final)

    def test_project_with_spaces(self):
        with tempfile.TemporaryDirectory() as folder:
            ws = Path(folder)
            checkout = ws / "Example Project"
            self.env = dict(HOME=folder, PATH=os.environ["PATH"], GIT_CONFIG_NOSYSTEM="1")
            subprocess.run(["git", "init", "-q", str(checkout)], check=True, env=self.env)
            args = ["review-round", "--repo-dir", checkout.name, "--ref", "EX-7", "--result", "clean",
                    "--ledger", "history.jsonl", "--run-id"]
            ledger = ws / "history.jsonl"
            status, output = run_orch(orch, ORCH, [*args, "initial"], ws, self.env)
            self.assertEqual(status, 0, output)
            before = ledger.read_bytes()
            status, output = run_orch(orch, ORCH, [*args, "next", "--repo-name", "other"], ws, self.env)
            self.assertEqual(ledger.read_bytes(), before)
            self.assertEqual(status, int(STORIES[checkout.name]["expect"].split("/")[0]), output)
            self.assertEqual(output.splitlines()[-1],
                             "action: ask the owner to decide whether to map other to 'Example Project' "
                             "in preferences.ledger.repo_aliases")

            for bad in ("X\u200cY", "X\u200dY"):
                for field in ("request project", "request ref", "recorded project", "recorded ref", "local_id", "claim"):
                    with self.subTest(field=field, label=ascii(bad)):
                        command = [*args, "next"]
                        entry = json.loads(before)
                        if field == "request project":
                            command += ["--repo-name", bad]
                        elif field == "request ref":
                            command[command.index("--ref") + 1] = bad
                        elif field == "recorded project":
                            entry["repo"] = bad
                        elif field == "recorded ref":
                            entry["ref"] = bad
                        elif field == "local_id":
                            entry["ref_identity"]["local_id"] = bad
                        else:
                            entry["ref_identity"] = dict(version=1, kind="unverified", item_id="7", claim=bad)
                        ledger.write_text(json.dumps(entry) + "\n")
                        snapshot = ledger.read_bytes()
                        status, output = run_orch(orch, ORCH, command, ws, self.env)
                        # Invalid explicit project names are rejected before admission.
                        self.assertEqual(status, 1 if field == "request project" else 3, output)
                        self.assertIn("action: ", output)
                        self.assertNotIn("Traceback", output)
                        self.assertEqual(ledger.read_bytes(), snapshot)

    def test_layouts(self):
        for layout in LAYOUTS:
            with self.subTest(layout=layout):
                self.replay(layout)
