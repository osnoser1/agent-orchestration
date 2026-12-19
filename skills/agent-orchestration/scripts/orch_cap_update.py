"""Patch identity and independent authorship for a review after the cap."""


def _matches_clean_update(core, root, final, base, head):
    try:
        rc, merged = core._git(root, "--no-replace-objects", "merge-tree", "--write-tree",
                               "--merge-base=" + final["base"], base, final["head"])
        if rc or not core.COMMIT_SHA.fullmatch(merged.strip()):
            return False
        rc, recorded = core._git(root, "--no-replace-objects", "rev-parse", f"{head}^{{tree}}")
        return rc == 0 and merged.strip() == recorded.strip()
    except UnicodeError:
        return False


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
    if (original and current and base != final["base"] and head != final["head"]
            and (original == current or _matches_clean_update(core, root, final, base, head))):
        return None
    close = cap.close_cap_command(core, a, ref, repo, root)
    if original != current:
        changed = sorted(key for key in before.keys() | after.keys() if before.get(key) != after.get(key))
        paths = ", ".join(key.decode("utf-8", "backslashreplace") for key in changed)
        if paths:
            return f"the PR patch changed after the cap ({paths}), so run {close}"
    return "run " + close


def _commits(core, root, base, head):
    rc, output = core._git(root, "--no-replace-objects", "rev-list", "--reverse", "--parents", f"{base}..{head}", "--")
    if rc:
        raise ValueError("restore the review history with " + core.shlex.join(("git", "-C", root, "fetch", "--all")))
    return {sha: parents for sha, *parents in map(str.split, output.splitlines())}


def _verified_automatic_merge(core, root, merge, parents):
    try:
        return len(parents) == 2 and core._sibling_module("orch_merge_review")._remerge_empty(core, root, merge)
    except ValueError:
        return False


def authors(core, root, path, repo, ref, aliases, final, base, head, *, a=None):
    original = _commits(core, root, final["base"], final["head"])
    current = _commits(core, root, base, head)
    commits = original.keys() | current.keys()
    scope = core._sibling_module("orch_scope")
    cap = core._sibling_module("orch_review_cap")
    rows = scope._scope_receipts(core, path, repo, ref, aliases, legacy=False, ref_key=cap.cap_ref_key,
                                 events=("implementation", "review-round", "select", "complete", "self-review"))
    models = {final["implementer"]}
    scoped = {}
    for row in rows:
        event = row["event"]
        anchor = row.get("head") or row.get("checkout_head")
        if not isinstance(anchor, str) or anchor not in commits:
            continue
        if event == "implementation" and row.get("model") and row.get("role") in ("implementer", "orchestrator"):
            scoped.setdefault((row.get("base"), anchor), []).append(row)
        if event == "review-round":
            models.add(row.get("implementer"))
        elif event in ("implementation", "self-review") or core._entry_role(row) in ("implementer", "orchestrator"):
            models.add(row.get("model"))
            if effective := core._parse_pme(row.get("effective"), allow_slash=True):
                models.add(effective[1])
    models.discard(None)
    for merge, parents in current.items():
        if len(parents) < 2 or merge in original or (parents[1], merge) in scoped:
            continue
        if not _verified_automatic_merge(core, root, merge, parents):
            command = scope._committed_scope_command(core, a, root, ref, parents[1], merge)
            raise ValueError("run " + command)
    author = scope._unique_scope_receipt(scoped.get((base, head), ()))
    return models, author.get("model", final["implementer"])


def exclusions(core, catalog, models, required, options, policy, families, *, usable_families=None):
    review = core._sibling_module("orch_review_policy")
    explicit = review.explicit_cross_family(core, policy)
    ids, author_families = set(), set()
    for name in models:
        author = core.resolve_implementer(catalog, name)
        if not author:
            raise ValueError(f"restore model {name!r} in the catalog and run orch.py check")
        ids.update(model["id"] for model in catalog["models"] if not review.fresh_context_eligible(author, model))
        author_families.add(core.review_family(author))
    exposed = families if len(author_families) == 1 else families | author_families
    usable = (None if usable_families is None
              else usable_families if len(author_families) == 1 else usable_families | author_families)
    return ids, {family for family in author_families
                 if not review.same_family_allowed(required, options, explicit, exposed, family, usable_families=usable)}
