"""Gather the review target for select, review-round and land-check; only land-check admits it.

The target is the known base_ref of the forge item, else the chosen remote's default branch.
Other fetched branches are never consulted (#991 amendment 8). An authoritative SHA from forge
state or the remote's advertised default overrides the local remote-tracking ref (clarification
10). `gather` and `promote` never raise (clarification 11). A fact Git cannot give becomes a
warning and a conservative result: an unknown target keeps the checkout policy, and a diff that
cannot be classified counts as high risk. select and review-round use only those two functions
and therefore never hold on target facts. `admit` is land-check's hold on the same facts. The
decisions in `remote_choice`, `project_target`, `project_remote` and `project_head` are pure.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
from typing import NamedTuple


class Facts(NamedTuple):
    """What Git says about one remote's target branch."""

    remote: str
    branch: str | None = None
    named: bool = False
    tip: str | None = None
    base: str | None = None
    contains_base: bool = False
    contains_head: bool = False
    base_on_head: bool = True
    policy: str = "{}"
    error: str = ""
    local: str | None = None
    authority: str | None = None

    @property
    def moved(self):
        """The local remote-tracking ref is missing or differs from the authoritative SHA."""
        return self.authority is not None and (self.local or "").lower() != self.authority.lower()


class Target(NamedTuple):
    remote: str | None
    head: str | None
    base: str | None
    branch: str | None = None
    tip: str | None = None
    fresh: bool = False
    effective: str = "{}"
    error: str = ""
    warnings: tuple[str, ...] = ()
    reason: str = ""
    fix: str = ""
    setup: str = ""
    kind: str = ""
    moved: bool = False
    adapter: bool = False
    resolve: str = ""  # Prints the commit to pass as --head when --head is not one.

    @property
    def policy(self):
        # Keep nested repository settings immutable across consumers.
        return json.loads(self.effective)


def remote_choice(names, preferred, matches):
    """Pick the forge URL match, then the preference, then origin or the sole remote."""
    if matches:
        if len(matches) == 1 or preferred in matches:
            return (matches[0] if len(matches) == 1 else preferred), False
        return None, False
    if preferred in names:
        return preferred, False
    if "origin" in names:
        return "origin", True
    return (names[0] if len(names) == 1 else None), True


def _git_fix(root, *args):
    return shlex.join(["git", "-C", root, *args])


def project_target(facts, head, root):
    """Decide whether one remote's facts name a fresh target; never look at other branches."""
    remote, branch = facts.remote, facts.branch
    target = Target(remote, head, facts.base, branch=branch, moved=facts.moved)
    set_head = _git_fix(root, "remote", "set-head", remote, "--auto")
    if not branch:
        fix = f"{_git_fix(root, 'fetch', remote)} && {set_head}"
        setup = (f"cd {shlex.quote(root)} && git fetch {shlex.quote(remote)}"
                 f" && git remote set-head {shlex.quote(remote)} --auto")
        reason = f"default branch of {remote} is unknown"
        return target._replace(kind="default", reason=reason, fix=fix, setup=setup,
                               warnings=(f"target {reason}; run {fix}",))
    ref = f"{remote}/{branch}"
    fetch = _git_fix(root, "fetch", remote, branch)
    if not facts.tip:
        reason = f"target {ref} is not fetched"
        return target._replace(kind="fetch", reason=reason, fix=fetch, setup=fetch, warnings=(f"{reason}; run {fetch}",))
    if facts.contains_head:
        # Clarification 9.1: a tip that contains H is unknown; refetching the same branch cannot fix it.
        reason = f"head already in target {branch} of {remote}"
        if facts.moved:
            return target._replace(kind="head", reason=reason, fix=fetch, warnings=(f"{reason}; run {fetch}",))
        if facts.named:
            hint = "rerun with --adapter github to read the live base branch"
            return target._replace(kind="head", reason=reason, adapter=True, warnings=(f"{reason}; {hint}",))
        fix = f"{_git_fix(root, 'fetch', remote)} && {set_head}"
        return target._replace(kind="head", reason=reason, fix=fix, adapter=True,
                               warnings=(f"{reason}; run {fix}, or rerun with --adapter github",))
    target = target._replace(tip=facts.tip, effective=facts.policy, error=facts.error,
                             warnings=(facts.error,) if facts.error else ())
    if not facts.contains_base:
        reason = f"target {ref} does not contain the review base"
        warnings = target.warnings + ((f"{reason}; run {fetch}",) if facts.base_on_head else ())
        return target._replace(kind="stale", reason=reason, fix=fetch, warnings=warnings)
    if facts.moved:
        # Review reads the authoritative tip when it is local; landing waits for the fetched ref.
        reason = (f"local {ref} differs from the target tip {facts.authority[:12]}" if facts.local
                  else f"target {ref} is not fetched")
        return target._replace(fresh=True, moved=True, kind="moved", reason=reason, fix=fetch,
                               warnings=target.warnings + (f"{reason}; run {fetch}",))
    return target._replace(fresh=True)


def project_head(remote, root, value, shape):
    """Decide for a --head that is not a commit: `shape` is tree, absent (a full SHA) or other."""
    reason = f"--head {value} is not a commit in this checkout"
    target = Target(remote, None, None, kind="unresolved", reason=reason,
                    warnings=(f"target unknown: {reason}, so the checkout policy applies",))
    quoted = shlex.quote(value)
    if shape == "tree":
        setup = f'(cd {shlex.quote(root)} && test "$(git write-tree)" = {quoted} && git commit)'
        return target._replace(setup=setup, resolve=_git_fix(root, "rev-parse", "HEAD"))
    if shape == "absent":
        return target._replace(fix=_git_fix(root, "fetch", remote, value))
    return target._replace(resolve=_git_fix(root, "rev-parse", "--verify", "--end-of-options", value + "^{commit}"))


def project_remote(names, preferred, matches, facts, head, root, repo=None, unresolved=None):
    """Return the projection, or the name of the next remote whose facts are needed.

    `unresolved` is the (value, shape) of a --head that is not a commit.
    """
    remote, anchored = remote_choice(names, preferred, matches)
    warnings = ()
    if preferred and preferred not in names and not matches:
        warnings = (f"preferences.prod_remote {preferred} is absent, skipping it",)
    if not names:
        setup = ""
        if repo:
            url = shlex.quote("https://" + repo + ".git")
            setup = (f"cd {shlex.quote(root)} && git remote add forge {url} && git fetch forge"
                     " && git remote set-head forge --auto")
        unknown = ("target unknown: the checkout has no remote, so the checkout policy applies; "
                   "add the target repository as a remote or use a forge adapter")
        return Target(None, head, None, warnings=warnings + (unknown,), setup=setup, kind="no-remote",
                      reason="determine the target tip: add a matching remote or use a forge adapter")
    if not remote:
        reason = "set preferences.prod_remote to one of " + ", ".join(matches or names)
        return Target(None, head, None, kind="remote", reason=reason,
                      warnings=warnings + (f"target remote unknown; {reason}",))
    if unresolved:
        return project_head(remote, root, *unresolved)
    if remote not in facts:
        return remote
    result = project_target(facts[remote], head, root)
    other = result.policy.get("Prod-remote") if result.tip else None
    if anchored and other and other != remote:
        if other not in names:
            result = result._replace(warnings=(f"Prod-remote {other} is absent, using {remote}",) + result.warnings)
        elif other not in facts:
            return other
        else:
            redirected = project_target(facts[other], head, root)
            if redirected.tip and redirected.policy.get("Prod-remote") != other:
                reason = f"{remote} redirects to unconfirmed {other}; set preferences.prod_remote"
                redirected = Target(None, head, None, kind="remote", reason=reason,
                                    warnings=(f"target remote unknown; {reason}",))
            result = _follow(result, redirected, other)
    return result._replace(warnings=warnings + result.warnings)


def _follow(anchor, chosen, other):
    """Take the redirected projection but keep what the anchor's facts established.

    The anchor's warnings and invalid policy carry over. An anchor that moved (clarification 10)
    or does not contain the review base may hold an outdated Prod-remote, so landing waits for
    the anchor's fetch; select and review-round only warn.
    """
    labelled = f"{anchor.error} at {anchor.remote}/{anchor.branch}" if anchor.error else ""
    carried = tuple(labelled if warning == anchor.error else warning for warning in anchor.warnings)
    chosen = chosen._replace(warnings=carried + chosen.warnings, error=chosen.error or labelled)
    if not (anchor.moved or anchor.kind == "stale"):
        return chosen
    return chosen._replace(kind="moved", moved=True, adapter=False, fix=anchor.fix,
                           reason=f"{anchor.reason} (its Prod-remote chose {other})")


def _advertised(core, root, remote):
    try:
        result = subprocess.run(["git", "ls-remote", "--symref", "--", remote, "HEAD"], cwd=root, timeout=5,
                                env={**os.environ, "GIT_TERMINAL_PROMPT": "0"}, stdin=subprocess.DEVNULL,
                                capture_output=True, text=True, check=True)
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return None, None
    lines = result.stdout.splitlines()
    if len(lines) == 2 and lines[0].startswith("ref: refs/heads/"):
        sha = lines[1].split("\t")[0].lower()
        return lines[0].split("\t")[0].removeprefix("ref: refs/heads/"), sha if core.COMMIT_SHA.fullmatch(sha) else None
    return None, None


def _policy(core, root, tip, *, detail=False):
    loaded = core._load_repo_policy(root, check_fs=False, decode_errors="strict", base_tip=tip)
    error = ""
    if loaded["errors"]:
        field = ", ".join(sorted(loaded["invalid_fields"])) or loaded.get("source_rel", "unreadable file")
        error = f"repair {field} in repo policy"
        if detail and "Review-options" in loaded["fields"]:
            error += ": " + core._shown(loaded["fields"]["Review-options"], 160)
        if not loaded["invalid_fields"]:
            error = "repair live base policy: " + core._shown(loaded["errors"][0], 160)
    valid = {key: value for key, value in loaded["parsed"].items() if key not in loaded["invalid_fields"]}
    return json.dumps(valid), error


def _ancestor(core, root, older, newer):
    return older == newer or not core._git(root, "--no-replace-objects", "merge-base", "--is-ancestor", older, newer)[0]


def merge_base(core, root, left, right):
    """Return the unique merge base of two commits, else None."""
    if not (left and right):
        return None
    rc, out = core._git(root, "--no-replace-objects", "merge-base", "--all", left, right)
    base = out.strip()
    return base if rc == 0 and core.COMMIT_SHA.fullmatch(base) else None


def _head_shape(core, root, value):
    """Classify a --head that is not a commit, for land-check's fix."""
    sha = value.lower()
    if not core.COMMIT_SHA.fullmatch(sha):
        return value, "other"
    rc, kind = core._git(root, "--no-replace-objects", "cat-file", "-t", sha)
    if rc:
        return sha, "absent"
    return sha, "tree" if kind.strip() == "tree" else "other"


def _gather(core, root, remote, head, base, base_ref, authority=None, *, detail=False):
    """Read one remote's target facts; `authority` is the forge base SHA for `base_ref`, if any."""
    prefix = f"refs/remotes/{remote}/"
    branch = base_ref
    if not branch:
        authority = None
        rc, sym = core._git(root, "symbolic-ref", "--quiet", prefix + "HEAD")
        sym = sym.strip()
        branch = sym.removeprefix(prefix) if not rc and sym.startswith(prefix) else None
    if not branch:
        branch, authority = _advertised(core, root, remote)
    if not branch:
        return Facts(remote, base=base)
    rc, out = core._git(root, "--no-replace-objects", "rev-parse", "--verify", "--quiet", "--end-of-options",
                        prefix + branch + "^{commit}")
    local = out.strip() if rc == 0 and core.COMMIT_SHA.fullmatch(out.strip()) else None
    tip = (authority and core._review_commit(root, authority)) or local
    facts = Facts(remote, branch, bool(base_ref), tip, base, local=local, authority=authority)
    if not tip:
        return facts
    if base:
        contains, on_head = _ancestor(core, root, base, tip), not head or _ancestor(core, root, base, head)
    else:
        base = merge_base(core, root, tip, head)
        contains, on_head = bool(base), True
    policy, error = _policy(core, root, tip, detail=detail)
    return facts._replace(base=base, contains_base=contains, base_on_head=on_head, policy=policy, error=error,
                          contains_head=bool(head) and _ancestor(core, root, head, tip))


def _review_state(core, a, head, ref):
    path = core._opt_str(a, "forge_state")
    if not path:
        return {}
    try:
        data = core._read_json(os.path.expanduser(path))
    except (ValueError, OSError, RecursionError):
        return {}
    if (isinstance(data, dict) and data.get("head") == head and data.get("target") == ref
            and isinstance(data.get("base_ref"), str) and data["base_ref"]):
        return data
    return {}


def _forge_base(core, state):
    base = state.get("base") if state.get("base_ref") else None
    return base.lower() if isinstance(base, str) and core.COMMIT_SHA.fullmatch(base.lower()) else None


def gather(core, a, root, assets, *, state=None):
    """Return the target; never raise. A failure becomes an unknown target with a warning."""
    try:
        return _resolve_target(core, a, root, assets, state)
    except Exception as exc:  # Clarification 11: only land-check may hold on target facts.
        reason = f"target facts are unreadable ({type(exc).__name__}: {core._shown(str(exc), 120)})"
        return Target(None, None, None, kind="unreadable", reason=reason,
                      warnings=(f"target unknown: {reason}, so the checkout policy applies",))


def _resolve_target(core, a, root, assets, state):
    value = core._opt_str(a, "head") or "HEAD"
    head = core._review_commit(root, value)
    supplied = core._opt_str(a, "base")
    base = core._review_commit(root, supplied) if supplied and supplied != "HEAD" else None
    ref = core._opt_str(a, "ref") or ""
    state = state or _review_state(core, a, head, ref)
    item = core.ForgeItem.parse(state.get("target") or ref)
    rc, raw = core._git(root, "remote")
    names = [] if rc else raw.splitlines()
    matches = tuple(core._checkout_forge_remotes(root, item.repo, raw)) if item else ()
    preferred = core._preference(assets, "prod_remote")
    detail = core._opt_bool(a, "text_only")
    unresolved = None if head else _head_shape(core, root, value)
    facts = {}
    while True:
        decision = project_remote(names, preferred, matches, facts, head, root, item.repo if item else None, unresolved)
        if isinstance(decision, Target):
            return decision
        facts[decision] = _gather(core, root, decision, head, base, state.get("base_ref"), _forge_base(core, state),
                                  detail=detail)


def review(core, a, root, assets):
    """Non-admitting commands warn on missing target facts and keep the checkout policy."""
    target = gather(core, a, root, assets)
    for warning in target.warnings:
        print(f"warning: {warning}")
    if target.fresh and not target.error:
        a._target_policy = target.policy
    a._review_target = target
    return target


def promote(core, a, root, target, base, head):
    """Return whether a known target tip's High risk rules match the reviewed diff, and raise risk if so.

    Never raise: a diff the rules cannot classify counts as a match (clarification 11).
    """
    if not (base and head and target and target.tip):
        return False
    try:
        paths = core._sibling_module("orch_risk_paths")
        matches = paths.risk_path_matcher(core, target.policy)
        if not (matches and paths.diff_matches(core, root, matches, base, head)):
            return False
        if core._opt_str(a, "risk") != "high":
            print("risk promoted to high by target High risk rules")
    except Exception as exc:  # Land-check, not review, holds on an unclassified diff.
        detail = str(exc) if isinstance(exc, ValueError) else f"{type(exc).__name__}: {exc}"
        print(f"warning: cannot classify the reviewed diff with target High risk rules "
              f"({core._shown(detail, 120)}); treating risk as high")
    a.risk = "high"
    return True


def round_target(core, a, root, assets):
    if not a.cap and (a.base or a.brief):
        return review(core, a, root, assets)
    return None


def admit(core, a, target, gate, replay, repo_dir):
    """Hold landing until the target is a fetched, known tip that contains the review base.

    Only land-check calls this. It returns None to admit the target, else the hold's exit code.
    """
    if target.fresh and not target.moved:
        return None
    retry = core._land_check_command(replay, "--repo", repo_dir, omit=("repo",))
    if target.kind == "unresolved":
        if target.resolve:
            head = core._land_check_command(replay, "--repo", repo_dir, omit=("repo", "head"))
            retry = f'{head} --head "$({target.resolve})"'
        return _hold_steps(gate, target.reason, (target.setup or target.fix, retry))
    if target.kind == "unreadable":
        return gate.hold("target-tip-unknown", f"hold landing; {target.reason}; run {retry}")
    if target.kind == "stale":
        print(f"target stale: run {target.fix}")
        mode = ("--plan",) if core._opt_bool(a, "plan") else ()
        merge_base = core.shlex.join(("git", "-C", repo_dir, "merge-base", f"{target.remote}/{target.branch}", target.head))
        retry = core._land_check_command(a, *mode, omit=("base",)) + f' --base "$({merge_base})"'
        raise ValueError(f"cannot verify --base as an ancestor of the fetched tip; run {target.fix}, then run {retry}")
    if target.kind == "no-remote":
        if core._opt_str(a, "repo_name") and core._git(repo_dir, "rev-parse", "--git-dir")[0]:
            raise ValueError("pass a git checkout with --repo-dir")
        print(f"hold landing; {target.reason}")
        if not target.setup:
            return gate.hold("target-tip-unknown", "add an origin remote for the target repository "
                             f"and fetch its default branch, then {retry}")
    elif target.kind in ("remote", "head", "moved"):
        adapter = "rerun with --adapter github to read the live base branch"
        if not target.fix:
            return gate.hold("target-tip-unknown", f"hold landing; {target.reason}" + (f"; {adapter}" if target.adapter else ""))
        if target.adapter:
            print(f"alternative: {adapter}")  # Keep the action's retry a command that parses as printed.
        return gate.hold("target-tip-unknown", f"hold landing; {target.reason}; run {target.fix}, then run {retry}")
    elif target.kind == "default":
        print("hold landing; determine the target tip by fetching the default branch, or rerun with --adapter github")
    else:
        print("hold landing; determine the target tip by fetching the target branch")
    action = f"({target.setup}) && {retry}"
    if len("action: " + action) > 350:
        print(f"setup: ({target.setup})")
        print(f"retry: {retry}")
        action = "run the setup command above, then the retry command above"
    return gate.hold("target-tip-unknown", action)


def _hold_steps(gate, reason, steps):
    setup, retry = steps
    action = f"hold landing; {reason}; run " + (f"{setup} && {retry}" if setup else retry)
    if setup and len("action: " + action) > 350:
        print(f"setup: {setup}")
        print(f"retry: {retry}")
        action = f"hold landing; {reason}; run the setup command above, then the retry command above"
    return gate.hold("target-tip-unknown", action)
