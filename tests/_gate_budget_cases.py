"""Independent fixtures and future expectations for #908 A1b-3c."""

import shlex

PATH = "forge.example/test/checkout"
TYPED = f"https://{PATH}/pull/41"
C = PATH + "#41"


def pairs():
    """case, layouts, writer, request. Append p for the renamed checkout."""
    opaque = PATH + "#EX-7"
    for name, variant, layouts, canonical in (
        ("scheme", PATH + "/pull/41", "DM", C), ("ownerRoute", "test/checkout/pull/41", "D", C),
        ("opaque", "EX-7", "DMP", opaque), ("suffix", "EX-7", "P", "checkout#EX-7"),
        ("ssh", "ssh://git@" + C, "MD", C), ("gitSsh", "git+ssh://" + C, "D", C),
        ("sshRoute", "ssh://git@" + PATH + "/pull/41", "D", TYPED),
        ("scp", "git@forge.example:test/checkout#41", ("D", "Fk", "M"), C),
        ("git", "git://" + C, "D", C), ("sshHost", "ssh://" + C, "D", C),
        ("transport", "git+ssh://" + PATH + "/pull/41", "D", C),
        ("numAlpha", opaque.replace("/", ":443/", 1), "D", opaque),
        ("long", C.replace(".example", ".example.").replace("41", "4"*32), "D", C.replace("41", "4"*32)),
        ("localDot", "./EX-7", "P", "EX-7"), ("bare", "#41", "D", "#41"),
        ("marker", "PR-41", "D", "#41"),
    ):
        yield name, layouts, variant, canonical
    for name, part in (("urlDot", "/./checkout"), ("urlDslash", "//checkout"), ("urlPct", "/%63heckout"),
                       ("padRoute", "/checkout")):
        for suffix, ref in (("U", TYPED), ("C", C)):
            variant = TYPED.replace("/checkout", part)
            yield name+suffix, "D", variant.replace("/41", "/041") if name == "padRoute" else variant, ref
    for width in (31, 32, 36):
        yield f"numPad{width}", "D", "forge.example./test/checkout#" + "41".zfill(width), C
    for name, prefix in (
        ("owner", "test/checkout"), ("slash", PATH+"/"), ("gitSlash", PATH+".git/"),
        ("double", PATH.replace("/", "//")), ("dot", PATH.replace("/", "/./", 1)),
        ("upper", PATH.replace("forge", "FORGE")), ("fqdn", PATH.replace("example", "example.")),
        ("port", PATH.replace("example", "example:443")), ("badPort", PATH.replace("example", "example:99999")),
        ("wide", PATH.replace("forge", "ｆｏｒｇｅ")), ("cyr", PATH.replace("a", "а")),
        ("case", PATH.replace("checkout", "Checkout")), ("look", PATH.replace("c", "с")), ("short", ""),
    ):
        yield name, "D", prefix+"#41", C
    for i, variant in enumerate(("test/checkout#5", PATH+"#5", "#5", PATH+"#005", PATH+"#EX-7",
                                 TYPED.replace("41", "005"), "git@forge.example:test/checkout#5",
                                 PATH+"#041", "forge.example./test/checkout#"+"41".zfill(36))):
        yield f"fresh{i}", "D", variant, PATH+"#42" if i >= 7 else "#41"
    yield "freshLocal", "P", "https://forge.example/test/./checkout/pull/5", "EX-7"


def moves():
    for name, before, after in (
        ("basename", "forge.example/team/alpha", "forge.example/team/alpha-core"),
        ("gh_basename", "github.com/team/alpha", "github.com/team/alpha-core"),
        ("gl_group", "gitlab.example/g/alpha", "gitlab.example/g/sub/alpha"),
        ("diff", "forge.example/other/checkout", PATH),
        ("independent", PATH.replace("forge.", "independent."), PATH),
        ("concurrent", "forge.example/team/alpha", "forge.example/team/alpha-core"),
    ):
        def forms(repo):
            route = "/-/merge_requests/41" if repo.startswith("gitlab.") else "/pull/41"
            return repo + "#41", "https://" + repo + route

        if name == "independent":
            yield name, before, after, forms(before)[1], forms(after)[1]
            continue
        yield name, before, after, forms(before)[0], forms(after)[0]
        if name == "concurrent":
            continue
        yield "samelabel" if name == "diff" else name+"_url", before, after, forms(before)[1], forms(after)[1]
        if name.startswith(("gh_", "gl_")):
            for i, (old, new) in enumerate(((before, after), (after, before))):
                for a, z in ((0, 1), (1, 0), (1, 1)):
                    if not i and a == z:
                        continue
                    yield name+f"_{i}{a}{z}", old, new, forms(old)[a], forms(new)[z]


def other_contract(group, case):
    extra = {"locality": locality_contract, "targets": target_contract, "transfers": transfer_contract}
    if group in extra:
        return extra[group](case)
    if group == "edges":
        if case in ("escalatenamed", "escalateunnamed"):
            return 3, "close or park", 1
        if case in ("other42L", "project42L", "short42L"):
            return 0, "action: land now", 0
        if case.startswith(("below", "unrelated", "reverse", "collision")):
            return (0 if case.endswith("Plan") else 3), '--repo-name "$CANONICAL_PROJECT"', 0
        return
    if group == "legacy":
        if case.startswith(("mr_issues", "issue_merge_requests")) or case == "name_example-":
            return 1, "correct-identity", 0
        return
    if group == "projects":
        return
    if group == "spend":
        if case.startswith("refSw"):
            return 3, ('orch.py review-round --cap --repo-dir checkout --repo-name "$CANONICAL_PROJECT" --ref EX-7 '
                       '--base 5a1d0a29b397bb477ce3ddd313112ac7cf0fc792 --head 55575566e0fa49798859754afd4abe823ef4d36c '
                       '--ledger ledger.jsonl --catalog catalog.yaml'), 0
        if case.startswith("lost"):
            return 3, "orch.py correct-identity --repo-dir", 0
        return
    if group == "moves":
        if case.startswith(("independent", "concurrent")):
            if case.endswith("L"):
                return 3, "action: hold landing; record a full review of ", 2
            if case.startswith("concurrent"):
                return {"S": (0, "action: dispatch reviewer", 1), "C": (3, "review cap has not been reached (0/2)", 0),
                        "R": (0, "action: review complete", 1)}[case[-1]]
            return
        old, new = next(args[:2] for name, *args in moves() if name == case[:-1])
        return 3, f'"{old}": "{new}"', 0


def route_contract(case, layout, root, ref):
    if case in ("foreignland", "sameidland"):
        if layout in ("Pp", "Dp"):
            return 3, 'name the canonical project and run orch.py land-check', 0
        return 3, (f'action: hold landing; run orch.py land-check --repo {root} --repo-name "$CANONICAL_PROJECT" '
                   f'--ref {shlex.quote(ref)} --risk low --base "$REVIEW_BASE" --head "$REVIEW_HEAD" '
                   '--ledger ledger.jsonl --catalog catalog.yaml'), 0
    if case == "matching":
        return 0, "action: pass the receipt", 0
    if case == "drift":
        return 3, "action: hold landing; make the forge adapter return a canonical repo, matching target, base ref, and full base and head SHAs", 0
    if case in ("issue", "host", "path", "number"):
        return 3, "action: hold landing; use the same canonical forge item for --ref and --target", 0
    return


def required(group, key):
    """Return the changed contract only. All other cells keep exact main parity."""
    layout, case = key.split("_", 1)
    prime = layout.endswith("p")
    root = "wt-abc" if prime else "checkout"
    ref = "EX-7" if layout.startswith("P") else C
    if layout in ("M", "Mp"):
        if case in ("change", "newAsk"):
            return 3, 'ask the owner to run orch.py review-round --cap', 0
        if case in ("gB", "gH", "gLink", "gK", "gKr", "gK2", "gNamed", "gPlan", "xClean0",
                    "y000", "y010", "y001", "y011", "wl0", "wl1", "wp0", "wp1"):
            plan = case in ("gPlan", "y001", "y011", "wp0", "wp1")
            return 0 if plan else 3, "pass the current item range and run orch.py land-check", 0
    if group == "boundaries":
        return boundary_contract(case)
    if group == "routes":
        return route_contract(case, layout, root, ref)
    if group not in ("pairs", "controls"):
        return other_contract(group, case)
    if group == "pairs":
        if case.startswith("fresh"):
            if case.endswith("SoloL"):
                return 3, "action: hold landing; record a full review of ", 2
            if case.endswith("L") and not prime:
                return 0, "action: land now", 0
            return
        for name, _, a, b_ref in pairs():
            if case.startswith((name+"From", name+"To")):
                ref = a if case.startswith(name+"To") else b_ref
                break
    if group == "controls":
        if case in ("rnF2u", "rnF2us", "rnF2c"):
            if case.endswith(("u", "us")) and layout != "Mp":
                return 3, 'name the canonical project and run orch.py land-check', 0
            return 3, "action: hold landing; run orch.py review-round --cap", 0
        if layout in ("D", "Dp", "Fk") and case in ("eqL", "proofL", "proofS", "proofC", "xClean", "rnA"):
            return 3, "orch.py correct-identity --repo-dir", 0
        if case == "eqL" and layout == "Pp":
            return 3, "name the canonical project and run orch.py land-check", 0
        if not case.startswith(("rnF", "xo", "other")):
            return
    verb = "landing" if case.endswith(("L", "2i", "2s")) or case in ("other", "rnF2", "rnFRb2") else "review"
    return (3, f"action: hold {verb}; name the canonical project and run orch.py review-round --cap --repo-dir {root} "
            f'--repo-name "$CANONICAL_PROJECT" --ref {shlex.quote(ref)} --ledger ledger.jsonl --catalog catalog.yaml', 0)


def boundary_contract(case):
    if case.startswith("lost"):
        return 3, "orch.py correct-identity --repo-dir", 0
    if case == "explicit":
        return 3, "hold landing; name the canonical project and run orch.py review-round --cap", 0
    if case in ("plan", "manual"):
        return 1 if case == "plan" else 3, 'name the canonical project and run orch.py land-check', 0
    return


def transfer_contract(case):
    endpoints = {name: args for name, *args in moves()}
    name = next(
        label for label in ("basename_url", "basename", "gh_basename", "gl_group", "concurrent", "diff",
                            "samelabel", "owner", "fork", "reverse", "authority", "chain", "override", "unspent") if case.startswith(label))
    old, new, _, request = endpoints.get(name, endpoints["samelabel" if name in ("owner", "fork") else "basename"])
    step = case[len(name):]
    if step == "Before" or name == "fork":
        if name == "concurrent":
            return 0, "action: dispatch reviewer", 1
        return 3, f'"{old}": "{new}"', 0
    if step == "Retry":
        if name in ("chain", "override", "authority"):
            return 1, "repo_transfers", 0
        if name in ("diff", "samelabel", "owner", "unspent"):
            return 0, "action: land now", 0
        return 3, "action: run orch.py review-round --cap --ref "+shlex.quote(request), 0
    return {
        "Cap": (0, "action: run orch.py select --final-review --role reviewer --ref "+shlex.quote(request), 1),
        "Select": (0, "action: dispatch reviewer", 1),
        "Bind": (0, "action: record the unverified settings in the report", 2),
        "Record": (0, "action: run orch.py land-check --repo checkout --repo-name checkout --ref "+shlex.quote(request), 1),
        "Land": (0, "action: land now", 0),
    }[step]


def locality_contract(case):
    if case.startswith(("independent", "max3")) or case == "prefixb":
        return {"S": (0, "action: dispatch reviewer", 1), "R": (0, "action: review complete", 1),
                "L": (0, "action: land now", 0), "b": (0, "action: dispatch reviewer", 1)}[case[-1]]
    verb = "landing" if case.endswith("L") else "review"
    root, ref = ("other", "EX-7") if case.startswith("declared") else ("checkout", "'#41'")
    if case == "prefixa":
        return 3, "name the canonical project and run orch.py review-round --cap", 0
    return (3, f"action: hold {verb}; name the canonical project and run orch.py review-round --cap --repo-dir {root} "
            f'--repo-name "$CANONICAL_PROJECT" --ref {ref} --ledger ledger.jsonl --catalog catalog.yaml', 0)


def target_contract(case):
    if case in ("mixed", "exact"):
        return 0, "action: pass the receipt", 0
    if case == "opposed":
        return 3, "action: hold landing; record a full review of ", 0
    if case == "opaque":
        return 3, "unsupported", 0
    return 3, '--ref "$CHANGE_REQUEST_URL"', 0
