"""Find blocking reviews recorded after approval of a wider Git range."""

from functools import cache


def _blocking_contained_review(core, row):
    if row.get("result") != "findings":
        return row.get("result") in ("regression", "design-gap")
    classes = row.get("finding_classes")
    if not core._review_rounds._valid_finding_classes(core, classes):
        return True
    return any(kind in classes for kind in (*core._review_rounds.REVIEW_BLOCKING_CLASSES, "false-pass", "hang"))


def later_findings(core, evidence, matching, target):
    options = evidence.options
    direct = {n for n, _ in matching}

    @cache
    def commits(base, head):
        if not all(isinstance(sha, str) and core.COMMIT_SHA.fullmatch(sha) for sha in (base, head)):
            return set()
        rc, output = core._git(evidence.repo_dir, "--no-replace-objects", "rev-list", f"{base}..{head}")
        return set() if rc else set(output.splitlines())

    # Walk backwards so only subsequent rounds can clear each finding. Exact and
    # equivalent reviews already have their own resolution checks at landing.
    full, resolved, pending = [], set(), {}
    for n, row in reversed(evidence.verified):
        if n <= matching[0][0]:
            break
        if row.get("dirty") is not False:
            continue
        if core._review_ranges._last_full_review(core, [(n, row)], options):
            full.append((row["base"], row["head"]))
        resolved.update(row.get("resolves", ()))
        if n in direct or row.get("run_id") in resolved or not _blocking_contained_review(core, row):
            continue
        source = commits(row["base"], row.get("head"))
        if source and source <= commits(*target) and not any(source <= commits(*review) for review in full):
            pending[n] = row
    return pending
