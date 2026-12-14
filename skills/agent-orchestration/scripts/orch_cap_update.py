"""Patch identity and independent authorship for a review after the cap."""


def patch_hold(core, a, root, repo, ref, final, base, head):
    cap = core._sibling_module("orch_review_cap")
    if (base and head and base != final["base"] and core._review_commit(root, base) == base
            and core._landing_preflight._landing_merge_base(core, root, final["head"], base) == final["head"]):
        retry = core._orch_command(a, "land-check", "--repo", root, "--repo-name", repo, "--ref", ref,
                                   "--risk", core._opt_str(a, "risk") or "high", "--head", head,
                                   preserve=("assets", "catalog", "ledger", "available"))
        return f"the supplied base includes the reviewed head, so recover the full range with {retry}"
    before, after = {}, {}
    original = core._review_patch_id(root, final["base"], final["head"], files=before)
    current = core._review_patch_id(root, base, head, files=after)
    if original and original == current and base != final["base"] and head != final["head"]:
        return None
    close = cap.close_cap_command(core, a, ref, repo, root)
    if original != current:
        changed = sorted(key for key in before.keys() | after.keys() if before.get(key) != after.get(key))
        paths = ", ".join(key.decode("utf-8", "backslashreplace") for key in changed)
        if paths:
            return f"the PR patch changed after the cap ({paths}), so run {close}"
    return "run " + close


def authors(core, root, path, repo, ref, aliases, final, base, head):
    rc, output = core._git(root, "--no-replace-objects", "rev-list", f"{base}..{head}", "--")
    if rc:
        raise ValueError("restore the review history with " + core.shlex.join(("git", "-C", root, "fetch", "--all")))
    commits = set(output.splitlines())
    scope = core._sibling_module("orch_scope")
    rows = scope._scope_receipts(core, path, repo, ref, aliases, core.ForgeItem.parse(ref) is None,
                                 events=("implementation", "review-round", "select", "complete", "self-review"))
    models = {final["implementer"]}
    exact = []
    for row in rows:
        event = row["event"]
        anchor = row.get("head") or row.get("checkout_head")
        if not isinstance(anchor, str) or anchor not in commits:
            continue
        if event == "implementation" and (row.get("base"), anchor) == (base, head):
            exact.append(row)
        if event == "review-round":
            models.add(row.get("implementer"))
        elif event in ("implementation", "self-review") or core._entry_role(row) in ("implementer", "orchestrator"):
            models.add(row.get("model"))
            if effective := core._parse_pme(row.get("effective"), allow_slash=True):
                models.add(effective[1])
    models.discard(None)
    return models, scope._unique_scope_receipt(exact).get("model", final["implementer"])


def exclusions(core, catalog, models, required, options, policy, families):
    explicit = core._map(policy.get("Review-options")).get("cross_family_high_risk") is True
    same = core._sibling_module("orch_review_policy").same_family_allowed
    ids, author_families = set(), set()
    for name in models:
        author = core.resolve_implementer(catalog, name)
        if not author:
            raise ValueError(f"restore model {name!r} in the catalog and run orch.py check")
        ids.add(author["id"])
        author_families.add(author["family"])
    exposed = families if len(author_families) == 1 else families | author_families
    return ids, {family for family in author_families if not same(required, options, explicit, exposed, family)}
