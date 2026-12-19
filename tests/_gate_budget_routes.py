"""CLI prefixes for post-cap replay, foreign projects and adapter drift."""


def post_cap(r, ref, available, select, evidence, path, *, prime):
    import json

    r.histories([ref])
    bounds = f"--base {r.base} --head {r.final}"
    r.call(ref, f"review-round --cap --repo-dir checkout {bounds}")
    for selection, worker in (("final", "final"), ("update", "worker")):
        (r.ws / (selection+".json")).write_text(json.dumps(
            dict(run=worker, provider="pool-b", model="engine-b", effort="high", service_tier="default")))
    r.call(ref, select.replace("r3", "final")+" --repo checkout --repo-dir checkout --final-review")
    r.call(ref, "dispatch-check --repo-dir checkout --final-review --selection final --observed final.json")
    r.call(ref, f"review-round --repo-dir checkout {bounds} --run-id final --result clean {evidence}")
    prefix = r.ledger.read_bytes()
    for root in r.directories(prime):
        land = f"land-check --repo {root} {available}"
        pools = r.ws / "pools.yaml"
        config = pools.read_text()
        pools.write_text(config.replace("max_rounds: 2", "max_rounds: 2, on_cap: ask"))
        for case, name in (("change", ""), ("newAsk", " --repo-name checkout")):
            r.restore(prefix)
            r.call(ref, land+" "+bounds+name, case)
        pools.write_text(config)
        r.git("checkout", "-q", "--detach", r.second)
        for case, flags in (("manual", bounds), ("gOlder", bounds), ("off", f"--forge-state state.json --target {ref} --write-receipt receipt.json")):
            r.restore(prefix)
            state = dict(repo=path, target=ref, base_ref="main", base=r.base, head=r.final, checks=[])
            (r.ws / "state.json").write_text(json.dumps(state))
            r.call(ref, land+" "+flags, case)
        r.git("checkout", "-q", "--detach", r.final)
        r.restore(prefix)
        r.call(ref, f"{land} {bounds} --idempotency-key k-land-1", "kLive")
    r.restore(prefix)
    r.git("checkout", "-q", "--detach", r.base)
    (r.root / "up.txt").write_text("up\n")
    r.git("add", "up.txt")
    r.git("commit", "-qm", "T")
    tip = r.git("rev-parse", "HEAD")
    r.git("update-ref", "refs/remotes/origin/main", tip)
    r.git("checkout", "-q", "--detach", r.final)
    r.git("rebase", "-q", "--onto", tip, r.base)
    head = r.git("rev-parse", "HEAD")
    bounds = f"--base {tip} --head {head}"
    r.call(ref, select.replace("r3", "update")+" --repo checkout --repo-dir checkout --final-review "+bounds)
    r.call(ref, "dispatch-check --repo-dir checkout --final-review --selection update --observed update.json "+bounds)
    (r.ws / "update.md").write_text("VERDICT: clean\n")
    r.call(ref, "review-round --repo-dir checkout --selection update --from-report update.md "
           "--implementer engine-a --evidence checks:green "+bounds)
    prefix = r.ledger.read_bytes()
    (r.ws / "state.json").write_text(json.dumps(dict(state, base=tip, head=head)))
    adapter = r.ws / "adapter"
    adapter.write_text('#!/bin/sh\necho read >> calls\ncat state.json\n')
    adapter.chmod(0o755)
    for root in r.directories(prime):
        land = f"land-check --repo {root} {available}"
        r.call(ref, land+" "+bounds, "again")
        if not prime:
            for i, base in enumerate(("", f" --base {tip}")):
                for name, flags in (("wl", ""), ("wp", "--plan"), ("ws", "--forge-state state.json"), ("wa", "--adapter ./adapter")):
                    r.restore(prefix)
                    (r.ws / "receipt.json").unlink(missing_ok=True)
                    target = f"--target {ref} --write-receipt receipt.json" if name in ("ws", "wa") else ""
                    r.call(ref, f"{land} {flags} {target}{base}", name+str(i))


def foreign_history(r, ref, available, evidence, prime):
    old = ref.replace("/test/", "/other/")
    for value, case in ((ref, "foreignland"), (old, "sameidland")):
        r.restore(b"")
        for run, head in (("r1", r.head), ("r2", r.second)):
            r.git("checkout", "-q", "--detach", head)
            r.call(value, f"review-round --repo-name other --repo-dir checkout --base {r.base} --head {head} "
                   f"--run-id {run} --result findings {evidence}")
        r.git("checkout", "-q", "--detach", r.final)
        for root in r.directories(prime):
            r.call(ref, f"land-check --repo {root} {available}", case)


def adapter_conflicts(r, ref, available, path):
    import json

    r.histories([ref])
    r.final_review(ref)
    prefix = r.ledger.read_bytes()
    adapter = r.ws / "adapter"
    adapter.write_text('#!/bin/sh\necho read >> calls\ncat state.json\n')
    adapter.chmod(0o755)
    for case, request in (
        ("matching", f"https://{path}/pull/41"), ("issue", f"https://{path}/issues/41"),
        ("host", "https://another.example/test/checkout/pull/41"), ("path", "https://forge.example/other/checkout/pull/41"),
        ("number", f"https://{path}/pull/42"), ("drift", ref),
    ):
        value = ref if case != "drift" else path+"#42"
        state = dict(repo=path, target=value, base_ref="main", base=r.base, head=r.final, checks=[])
        (r.ws / "state.json").write_text(json.dumps(state))
        r.restore(prefix)
        (r.ws / "receipt.json").unlink(missing_ok=True)
        r.call(request, f"land-check --repo checkout {available} --adapter ./adapter --target {ref} --write-receipt receipt.json", case)


def rebased(r, ref, available, select, evidence):
    from tools import behaviour

    pools = r.ws / "pools.yaml"
    config = pools.read_text()
    damaged = "https://forge.example/test/./checkout/pull/41"
    prefixes = r.histories([ref, "EX-7", "#41", damaged])
    tip = behaviour.fixture_target_advance(r.root, r.env, r.base, r.final)
    r.git("update-ref", "refs/remotes/origin/main", tip)
    r.git("rebase", "-q", "--onto", tip, r.base)
    bounds = f"--base {tip} --head {r.git('rev-parse', 'HEAD')}"
    for case, writer, request, project in (
        ("short42", ref, "#42", "zzz"), ("project42", ref, "forge.example/zzz/proj#42", "zzz"),
        ("other42", ref, ref.replace("#41", "#42"), "other"), ("below", damaged, ref, "other"),
        ("unrelated", "EX-7", "EX-7", "other"), ("reverse", "EX-7", "EX-7", "other"),
        ("collision", "#41", "#41", "other"),
    ):
        policy = config
        if case == "below":
            policy = config.replace("max_rounds: 2", "max_rounds: 3")
        if case in ("unrelated", "reverse"):
            edge = "zzz: other" if case == "unrelated" else "other: zzz"
            policy = config.replace("max_rounds: 2}", "max_rounds: 2}, ledger: {repo_aliases: {"+edge+"}}")
        pools.write_text(policy)
        r.restore(prefixes[writer])
        named = f"--repo-name {project}"
        r.call(request, f"{select} --repo {project} --repo-dir checkout", case+"S", project)
        selected = r.ledger.read_bytes()
        dispatch = f"dispatch-check --repo-dir checkout {named} --role reviewer --expected pool-b:engine-b@high"
        if case == "collision":
            r.restore(prefixes[writer])
            r.call(request, dispatch+" --worker-run r3", case+"Direct", project)
            r.restore(selected)
            (r.ws / "observed.json").write_text('{"run":"r3","provider":"pool-b","model":"engine-b","effort":"high","service_tier":"default"}')
            r.call(request, f"dispatch-check --repo-dir checkout {named} --selection r3 --observed observed.json",
                   case+"Bound", project)
            r.restore(selected)
        record = f"review-round --repo-dir checkout {named} {bounds} --run-id r3 --result clean {evidence}"
        r.call(request, record, case+"R", project)
        land = f"land-check --repo checkout {named} {bounds} {available}"
        clean = r.ledger.read_bytes()
        r.call(request, land, case+"L", project)
        if case == "collision":
            for suffix, flag in (("Plan", "--plan"), ("Key", "--idempotency-key collision")):
                r.restore(clean)
                r.call(request, land+" "+flag, case+suffix, project)


def escalation(r, ref, url):
    config = r.ws / "pools.yaml"
    config.write_text(config.read_text().replace("preferences: {", "preferences: {escalation: {max: 1}, "))
    cmd = ("escalate --repo checkout --role implementer --cause rework --current pool-a:engine-z@high "
           "--available pool-a:engine-z,pool-a:engine-a,pool-b:engine-b --complexity standard --risk low")
    r.call(ref, cmd+" --repo-name checkout", "initial")
    prefix = r.ledger.read_bytes()
    for name, flag, request in (("same", "--repo-name checkout", ref), ("named", "--repo-name checkout", url),
                                ("unnamed", "", url), ("other", "--repo-name other", ref)):
        r.restore(prefix)
        r.call(request, cmd+" "+flag, "escalate"+name)


def association_cases(r, path, ref, evidence):
    import json

    policy = r.root / ".agents/orchestration.md"
    policy.write_text('- Repo-name: checkout\n- High risk: index.txt\n'
                      '- Review-options: {"cross_family_high_risk": true, "allow_authorized_exception": true}\n')
    r.git("commit", "-qam", "Review policy")
    base = r.git("rev-parse", "HEAD")
    r.git("update-ref", "refs/remotes/origin/main", base)
    head = r.commit("Change", "review me")
    bounds = f"--base {base} --head {head}"
    scope = f"scope --repo checkout --author pool-a:engine-a@high --author-role orchestrator {bounds}"
    r.call(ref, scope)
    prefix = r.ledger.read_bytes()
    state = dict(repo=path, target=ref, base_ref="main", base=base, head=head, checks=[])
    adapter = r.ws / "adapter"
    adapter.write_text("""#!/usr/bin/env python3
import json, sys
from pathlib import Path
op = json.load(sys.stdin).get("operation")
with open("calls", "a") as stream:
    print(op, file=stream)
print(json.dumps({"status":"not admitted"}) if op == "status" else Path("state.json").read_text())
""")
    adapter.chmod(0o755)
    assets = r.ws / "pools.yaml"
    original = assets.read_text()
    approval = dict(repo="checkout", ref="PR-41", base=base, head=head, approval="https://example.invalid/approvals/41")
    command = f"land-check --repo checkout --risk high --adapter ./adapter --target {ref}"
    (r.ws / "state.json").write_text(json.dumps(state))
    for case in ("owner", "other", "stale", "override", "followup"):
        authorized = dict(approval)
        if case == "other":
            authorized["repo"] = "other"
        if case == "stale":
            authorized["head"] = base
        mapping = {ref: {"repo": "checkout", "ref": "PR-41"}}
        review = dict(authorized_exceptions=[authorized], legacy_item_refs=mapping)
        config = "preferences:\n  review: "+json.dumps(review)+"\n"
        if case == "override":
            config += "harnesses:\n  fixture:\n    preferences:\n      review:\n        legacy_item_refs: {}\n"
        if case == "followup":
            config += 'followups: [{"kind":"preferred-review","ref":"PR-41","needs":"!family-a/T4"}]\n'
        assets.write_text(config)
        r.restore(prefix)
        (r.ws / "receipt.json").unlink(missing_ok=True)
        r.call(ref, command+" --write-receipt receipt.json", case)
    assets.write_text(original)
    issue = path+"#17"
    r.restore(b"")
    r.call(issue, scope)
    r.call(issue, f"review-round --repo-dir checkout {bounds} --run-id first --result clean {evidence}")
    prefix = r.ledger.read_bytes()
    moved = r.commit("Drift", "later")
    for case, links, tip in (("linked", [issue], head), ("unlinked", [], head), ("moved", [issue], moved)):
        r.restore(prefix)
        r.git("checkout", "-q", "--detach", tip)
        current = dict(state, head=tip, linked_issues=links, merge_queue=True)
        (r.ws / "state.json").write_text(json.dumps(current))
        r.call(ref, command+" --operation merge", case)
