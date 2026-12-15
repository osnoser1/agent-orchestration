"""Verify and carry review evidence through first-parent base merges."""

import os
from pathlib import Path
import re
import subprocess
import tempfile


_REMERGE_FLAGS = (
    "--remerge-diff", "--no-color", "--no-ext-diff", "--no-textconv", "--no-renames", "--binary",
    "--full-index", "--src-prefix=a/", "--dst-prefix=b/", "--unified=3",
    "--submodule=short", "--ignore-submodules=none",
)


def _merge_update(core, repo_dir, old, current):
    if not all(isinstance(sha, str) and core.COMMIT_SHA.fullmatch(sha) for sha in (*old, *current)):
        return False
    rc, parents = core._git(repo_dir, "--no-replace-objects", "rev-list", "--parents", "-n", "1", current[1])
    if rc or parents.split() != [current[1], old[1], current[0]]:
        return False
    return all(core._git(repo_dir, "--no-replace-objects", "merge-base", "--is-ancestor", old[0], tip)[0] == 0
               for tip in (old[1], current[0]))


def _automatic_merge(core, repo_dir, old, current):
    if not _merge_update(core, repo_dir, old, current):
        return False
    rc, diff = core._git(repo_dir, "--no-replace-objects", "show", *_REMERGE_FLAGS, "--format=", current[1], "--")
    return rc == 0 and not diff.strip()


def _merge_chain(core, repo_dir, old, current, *, allow_leading=False, allow_divergent=False):
    """Read the merge path and mark ordinary commits before and after it."""
    fetch = core.shlex.join(("git", "-C", repo_dir, "fetch", "--all"))
    rc, shallow = core._git(repo_dir, "--no-replace-objects", "rev-parse", "--is-shallow-repository")
    if rc or shallow.strip() not in ("true", "false"):
        raise ValueError(f"cannot verify repository history in {repo_dir}; repair it and run {fetch}")
    if shallow.strip() == "true":
        command = core.shlex.join(("git", "-C", repo_dir, "fetch", "--unshallow"))
        raise ValueError(f"cannot verify {old[1]}..{current[1]} in a shallow checkout; run {command}")

    for sha in (*old, *current):
        if not core._review_commit(repo_dir, sha):
            raise ValueError(f"cannot verify commit {sha}; restore it in {repo_dir} with {fetch}")

    # A linear patch can start after merges already incorporated into the new target.
    if allow_divergent and old[0] != current[0] and core._review_deltas._linear_delta(core, repo_dir, *current):
        return [], False, old[1]

    rc, parents = core._git(repo_dir, "--no-replace-objects", "rev-list", "--first-parent",
                            "--parents", "--reverse", f"{old[1]}..{current[1]}")
    if rc:
        raise ValueError(f"cannot read parents in {old[1]}..{current[1]}; run {fetch}")
    commits = [line.split() for line in parents.splitlines()]
    if not any(len(commit) >= 3 for commit in commits):
        return [], False, old[1]

    def require_ancestor(ancestor, tip):
        rc, _ = core._git(repo_dir, "--no-replace-objects", "merge-base", "--is-ancestor", ancestor, tip)
        if rc > 1:
            raise ValueError(f"cannot verify ancestry of {ancestor} in {tip}; run {fetch}")
        return rc == 0

    if not require_ancestor(old[1], current[1]):
        if allow_divergent:
            # Merges on a rebased target do not extend the reviewed branch.
            return [], False, old[1]
        raise ValueError(f"{old[1]} is not an ancestor of {current[1]}")
    for tip in (old[1], current[0]):
        if not require_ancestor(old[0], tip):
            raise ValueError(f"cannot chain the reviewed range {old[0]}..{old[1]}; "
                             f"its base {old[0]} is not reachable from {tip}")
    prior_head = old[1]
    merges = []
    leading = old[1]
    trailing = False
    for sha, *parents in commits:
        if len(parents) == 1 and parents[0] == prior_head:
            if allow_leading and not merges:
                leading = sha
            else:
                trailing = True
            prior_head = sha
            continue
        if trailing:
            raise ValueError(f"cannot chain merge {sha} after unreviewed commit {prior_head}")
        if len(parents) != 2 or parents[0] != prior_head:
            raise ValueError(f"cannot chain merge history at {sha}; expected a two-parent merge "
                             f"directly after the reviewed or chained head {prior_head}")
        second = parents[1]
        if not require_ancestor(second, current[0]):
            raise ValueError(f"cannot chain merge {sha}; second parent {second} is not reachable from {current[0]}")
        merges.append((second, sha))
        prior_head = sha
    return merges, trailing, leading


def _require_merge_chain_git(core, repo_dir, sha):
    rc, version = core._git(repo_dir, "--version")
    parsed = re.match(r"git version (\d+)\.(\d+)", version) if rc == 0 else None
    if parsed and tuple(map(int, parsed.groups())) < (2, 38):
        raise ValueError(f"cannot verify merge {sha} with {version.strip()}; upgrade to Git 2.38 or newer")


def _verify_merge_tree(core, repo_dir, sha):
    rc, output = core._git(repo_dir, "--no-replace-objects", "rev-parse", f"{sha}^1", f"{sha}^2", f"{sha}^{{tree}}")
    objects_rc, objects = core._git(repo_dir, "rev-parse", "--path-format=absolute", "--git-path", "objects")
    ids = output.split()
    objects = objects.rstrip("\n")
    if (rc or len(ids) != 3 or not all(core.COMMIT_SHA.fullmatch(value) for value in ids)
            or objects_rc or not os.path.isabs(objects) or "\n" in objects):
        raise ValueError(f"cannot resolve the parents, tree or object store for merge {sha} in {repo_dir}")
    first, second, recorded = ids
    object_format = "sha256" if len(recorded) == 64 else "sha1"

    # Check the default text merge without tracked union attributes or checkout-local drivers.
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_ATTR_NOSYSTEM="1")
    try:
        with tempfile.TemporaryDirectory(prefix="orch-merge-tree-") as directory:
            subprocess.run(
                ["git", "init", "--bare", "--quiet", "--template=", f"--object-format={object_format}"],
                cwd=directory, env=env, capture_output=True, check=True,
            )
            git_dir = Path(directory)
            (git_dir / "info").mkdir(exist_ok=True)
            (git_dir / "info/attributes").write_text("* merge=text\n", encoding="utf-8")
            (git_dir / "objects/info/alternates").write_text(objects + "\n", encoding="utf-8")
            result = subprocess.run(
                ["git", "--no-replace-objects", "merge-tree", "--write-tree", first, second],
                cwd=directory, env=env, capture_output=True,
            )
    except (OSError, subprocess.CalledProcessError) as exc:
        raise ValueError(f"cannot prepare an isolated merge-tree check for merge {sha} in {repo_dir}") from exc

    if result.returncode == 1:
        raise ValueError(f"merge-tree found conflicts between {first} and {second} for merge {sha}")
    if result.returncode:
        _require_merge_chain_git(core, repo_dir, sha)
        raise ValueError(f"cannot compute the tree of merge {sha} from {first} and {second}; "
                         "use Git 2.38 or newer with both parent histories available")
    if result.stdout.strip() != recorded.encode("ascii"):
        raise ValueError(f"merge-tree from {first} and {second} does not match tree {recorded} of merge {sha}")


def _remerge_empty(core, repo_dir, sha):
    command = ("git", "--no-replace-objects", "show", *_REMERGE_FLAGS, sha, "--")
    try:
        rc, diff = core._git(repo_dir, "--no-replace-objects", "show", *_REMERGE_FLAGS,
                             "--no-notes", "--no-show-signature", "--format=", sha, "--")
    except UnicodeError:
        rc, diff = 1, ""
    if rc:
        _require_merge_chain_git(core, repo_dir, sha)
        raise ValueError(f"cannot verify merge {sha} in {repo_dir}; restore its Git objects "
                         f"and rerun {core.shlex.join(command)}")
    if diff:
        return False
    _verify_merge_tree(core, repo_dir, sha)
    return True


class MergeChainVerificationError(ValueError):
    def __init__(self, action, diagnostic):
        super().__init__(action)
        self.diagnostic = diagnostic


def _full_merge_review_error(core, a, repo_dir, repo, ref, current, exc, *, landing=False):
    base, head = current
    full = core._review_fix_command(a, repo_dir, repo, ref, base, head)
    review = f"review the full range {base}..{head} and record it with: {full}"
    action = core._sibling_module("orch_review_plan").Advice(f"{exc}; {review}" if landing else review, full)
    return MergeChainVerificationError(action, str(exc))


def _merge_review_endpoints(core, repo_dir, old, current):
    if old[0] == old[1] or current[0] == current[1]:
        raise ValueError("use two nonempty committed ranges for merge review")
    route, _, leading = _merge_chain(core, repo_dir, old, current, allow_leading=True)
    if not route or route[-1][0] != current[0]:
        raise ValueError(f"cannot use --merge-from for {old[1]}..{current[1]}; "
                         f"expected a first-parent merge of base {current[0]}")
    return (old[0], leading), route[-1]


def _verify_review_merge_chain(core, repo_dir, old, current, command_args, review_row):
    try:
        route, trailing, _ = _merge_chain(core, repo_dir, old, current)
        if not route or route[-1] != current or trailing:
            raise ValueError(f"cannot use --merge-from at {current[1]}; expected the final merge "
                             f"of base {current[0]} after the reviewed head {old[1]}")
        prefix_heads = {sha for _, sha in route[:-1]}
        for _, sha in route:
            automatic = _remerge_empty(core, repo_dir, sha)
            if not automatic and sha in prefix_heads:
                raise ValueError(f"review merge resolution {sha} before recording {current[1]}")
    except ValueError as exc:
        if review_row is None:
            raise
        raise _full_merge_review_error(core, command_args, repo_dir, review_row["repo"],
                                       review_row["ref"], current, exc) from exc
    return prefix_heads


def _merge_chain_review_action(core, a, repo_dir, repo, ref, old, merge_range, target, earlier, rebase_author):
    if rebase_author is None or merge_range != target:
        full = core._review_fix_command(a, repo_dir, repo, ref, *target)
        return core._sibling_module("orch_review_plan").Advice(f"review the full range {target[0]}..{target[1]} with {full}", full)
    base, sha = merge_range
    show = core.shlex.join(("git", "--no-replace-objects", "show", *_REMERGE_FLAGS, sha, "--"))
    scope_command = None
    scope = ""
    try:
        author = rebase_author(old, merge_range, earlier, merge=True)
        command = core._rebase_review_command(a, repo_dir, repo, ref, old, base, sha, author, merge=True)
    except core._review_ranges._RangeDiffScopeNeeded as exc:
        scope_command = core._sibling_module("orch_scope")._committed_scope_command(core, a, repo_dir, ref, exc.base, exc.head)
        scope = f"run {scope_command} and rerun land-check before recording the review; "
        command = core._rebase_review_command(a, repo_dir, repo, ref, old, base, sha, None, merge=True)
    action = f"review the merge resolution with {show}; {scope}record with {command}"
    steps = [core.shlex.join(("git", "-C", repo_dir, "--no-replace-objects", "show", *_REMERGE_FLAGS, sha, "--")), command]
    return core._sibling_module("orch_review_plan").Advice(action, *((scope_command,) if scope_command else steps), replan=bool(scope_command))


def _clean_merge_reviews(verified):
    return [row for row in verified if row.get("scope") == "merge-resolution" and row.get("result") == "clean"]


def _reviewed_merge_sources(core, repo_dir, current, verified):
    """Follow verified merge edges back from the reviewed tree."""
    base, head = current
    edges = {}
    for row in _clean_merge_reviews(verified):
        destination = row["base"], row["head"]
        edges.setdefault(destination, set()).add((row["old_base"], row["old_head"]))
    pending = [destination for destination in edges if destination[0] == base
               and _same_tree_merge_tail(core, repo_dir, destination[1], head)]
    sources = set()
    while pending:
        new = edges.get(pending.pop(), set()) - sources
        pending.extend(new)
        sources.update(new)
    return sources


def _same_tree_merge_tail(core, repo_dir, merge, head):
    deltas = core._review_deltas
    return merge == head or (deltas._linear_delta(core, repo_dir, merge, head)
                             and deltas._delta_diff_status(core, repo_dir, merge, head) == 0)


def _pending_merge_resolutions(core, a, repo_dir, repo, ref, current, sources, verified):
    if not sources:
        return [], set()
    clean = _clean_merge_reviews(verified)
    reviewed = {(row["base"], row["head"]) for row in clean}
    steps, covered = [], set()
    for source in sorted(sources):
        if source in covered:
            continue
        try:
            route, _, _ = _merge_chain(core, repo_dir, source, current, allow_divergent=True)
        except ValueError:
            continue
        if not route or route[-1][0] != current[0] or not _same_tree_merge_tail(core, repo_dir, route[-1][1], current[1]):
            continue
        missing = [(old, new) for old, new in zip([source, *route], route) if new not in reviewed]
        planned = [{"scope": "merge-resolution", "result": "clean", "old_base": old[0], "old_head": old[1],
                    "base": new[0], "head": new[1]} for old, new in missing]
        future = _reviewed_merge_sources(core, repo_dir, current, [*clean, *planned])
        if source in future:
            steps.extend(_record_merge_resolution_advice(core, a, repo_dir, repo, ref, old, new) for old, new in missing)
            reviewed.update(new for _, new in missing)
            clean.extend(planned)
            covered.update(future)
    return steps, covered


def _record_merge_resolution_advice(core, a, repo_dir, repo, ref, source, destination):
    base, merge = destination
    show = core.shlex.join(("git", "-C", repo_dir, "--no-replace-objects", "show", *_REMERGE_FLAGS, merge, "--"))
    record = core._rebase_review_command(a, repo_dir, repo, ref, source, base, merge, None, merge=True)
    return core._sibling_module("orch_review_plan").Advice(
        f"review the merge resolution with {show}; record with {record}", show, record,
    )


def _rebased_resolution(core, repo_dir, bound, clean, head):
    if not any(row.get("scope") == "merge-resolution" and row.get("result") == "clean" for _, row in bound):
        return None
    full = {id(row) for row in clean if not row.get("delta_from") and not core._has_range_diff(row)}
    for _, row in reversed(bound):
        resolution = row.get("scope") == "merge-resolution" and row.get("result") == "clean"
        if not resolution and id(row) not in full:
            continue
        sha = row.get("head")
        if not isinstance(sha, str) or not core.COMMIT_SHA.fullmatch(sha):
            if resolution:
                return core._shown(sha, 100)
            continue
        rc, _ = core._git(repo_dir, "--no-replace-objects", "merge-base", "--is-ancestor", sha, head)
        if rc == 0 and id(row) in full:
            break  # A later full review can establish a fresh starting point.
        if rc and resolution:
            return sha
    return None


def _stale_linear_review(core, repo_dir, old, target):
    # Preserve range-diff recovery when the missing ledger SHA is outside the current linear range.
    if all(core._review_commit(repo_dir, sha) for sha in old):
        return False
    rc, merges = core._git(repo_dir, "--no-replace-objects", "rev-list", "--merges", "-n", "1", "..".join(target))
    return rc == 0 and not merges.strip()


def _stale_merge_base_action(core, a, repo_dir, ref, target, last_base, last_merge, full):
    base, head = target
    reason = f"merge {last_merge} incorporated base {last_base}, but the declared base is {base}"
    ancestry = ("--no-replace-objects", "merge-base", "--is-ancestor", base, head)
    rc, _ = core._git(repo_dir, *ancestry)
    if rc == 0:
        return f"{reason}; review the full range {base}..{head} with {full}"
    git = ("git", "-C", repo_dir)
    if rc != 1:
        return f"{reason}; restore Git history and verify ancestry with {core.shlex.join((*git, *ancestry))}"

    return f"{reason}; " + _update_stale_base_command(core, a, repo_dir, ref, base, head)


def _update_stale_base_command(core, a, repo_dir, ref, base, head):
    git = ("git", "-C", repo_dir)
    verify_head = core.shlex.join((*git, "rev-parse", "HEAD"))
    update = core.shlex.join((*git, "merge", "--no-edit", "--no-ff", base))
    push = core.shlex.join((*git, "push"))
    retry_args = ("--repo", repo_dir, "--ref", ref, "--risk", a.risk)
    omit = ("repo", "ref", "risk", "base", "head", "now")
    if not core._uses_landing_forge(a):
        retry_args += ("--base", base)
    if receipt := core._opt_str(a, "receipt"):
        retry_args += ("--write-receipt", receipt)
        omit += ("receipt", "operation")
    retry = core._land_check_command(a, *retry_args, omit=omit)
    return (f'on the branch at {head}, run test "$({verify_head})" = {head} '
            f"&& {update} && {push} && {retry}")


def _landing_merge_chain(core, a, repo_dir, repo, ref, target, bound, rebase_errors, rebase_author, options, *,
                         historical=False):
    full = core._review_fix_command(a, repo_dir, repo, ref, *target)
    clean = [row for n, row in bound if n not in rebase_errors and row.get("dirty") is False
             and row.get("result") == "clean" and not row.get("_implementer_run")
             and core._review_row_shape(row)]
    exact = [row for row in clean if (row["base"], row["head"]) == target]

    # Full reviews stand on their own. The landing gate evaluates their findings below.
    if any(n not in rebase_errors and (row.get("base"), row.get("head")) == target
           and row.get("dirty") is False and not row.get("_implementer_run")
           and not row.get("delta_from") and not core._has_range_diff(row) and core._review_row_shape(row)
           for n, row in bound):
        return (), {}
    if resolution_head := _rebased_resolution(core, repo_dir, bound, clean, target[1]):
        message = f"review the full range {target[0]}..{target[1]} after reviewed merge {resolution_head} with {full}"
        raise ValueError(core._sibling_module("orch_review_plan").Advice(message, full))
    if exact:
        resolution = next((row for row in reversed(exact) if row.get("scope") == "merge-resolution"), None)
        if resolution is None:
            return (), {}
        old = resolution["old_base"], resolution["old_head"]
        try:
            merges, _, _ = _merge_chain(core, repo_dir, old, target)
        except ValueError as exc:
            raise _full_merge_review_error(core, a, repo_dir, repo, ref, target, exc, landing=True) from exc
        return (), {"review_base": old[0], "review_head": old[1], "merges": [sha for _, sha in merges],
                    "resolution_run": resolution["run_id"]}

    sources = clean or [row for n, row in bound if n not in rebase_errors
                        and row.get("dirty") is False and not row.get("_implementer_run")
                        and core._review_row_shape(row) and row.get("result") in core.REVIEW_RESULTS
                        and (row["base"], row["head"]) != target]
    if not sources:
        return (), {}
    source = sources[-1]
    old = source["base"], source["head"]
    try:
        merges, trailing, leading = _merge_chain(core, repo_dir, old, target, allow_leading=True, allow_divergent=True)
    except ValueError as exc:
        if _stale_linear_review(core, repo_dir, old, target):
            return (), {}
        raise _full_merge_review_error(core, a, repo_dir, repo, ref, target, exc, landing=True) from exc
    if not merges:
        return (), {}
    last_base, last_merge = merges[-1]
    if historical and (last_base != target[0] or leading != old[1]):
        # A prior range cannot be repaired by updating the current branch.
        raise core._review_ranges._missing_source_review(core, a, repo_dir, target, options)
    if last_base != target[0]:
        raise ValueError(_stale_merge_base_action(core, a, repo_dir, ref, target, last_base, last_merge, full))
    if leading != old[1] or trailing:
        raise ValueError(core._sibling_module("orch_review_plan").full_advice(
            core, a, repo_dir, repo, ref, *target, f"review the merge and fixes together with {full}"))
    # Prefer a verified resolution on the path even if the original range was reviewed again later.
    resolutions = {(row["base"], row["head"]): row for row in clean if row.get("scope") == "merge-resolution"}
    for index in range(len(merges) - 1, -1, -1):
        if merges[index] in resolutions:
            old = merges[index]
            source = resolutions[old]
            merges = merges[index + 1:]
            break
    if not merges:
        return (), {}
    earlier = [(n, row) for n, row in bound if n not in rebase_errors]
    for merge_range in merges:
        try:
            automatic = _remerge_empty(core, repo_dir, merge_range[1])
        except ValueError as exc:
            raise _full_merge_review_error(core, a, repo_dir, repo, ref, target, exc, landing=True) from exc
        if not automatic:
            # A later merge can only be evaluated after this resolution is reviewed.
            raise ValueError(_merge_chain_review_action(
                core, a, repo_dir, repo, ref, old, merge_range, target, earlier, rebase_author))
    return (old, *merges), {"review_base": old[0], "review_head": old[1], "review_run": source.get("run_id"),
                            "merges": [sha for _, sha in merges]}
