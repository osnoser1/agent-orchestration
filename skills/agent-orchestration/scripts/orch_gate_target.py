"""Gather the review target for select, review-round and land-check; only land-check admits it.

The target is the known base_ref of the forge item, else the chosen remote's default branch.
Other fetched branches are never consulted (#991 amendment 8). An authoritative SHA from forge
state or the remote's advertised default overrides the local remote-tracking ref (clarification
10). `gather` and `promote` never raise (clarification 11). A fact Git cannot give becomes a
warning and a conservative result. An unknown target, an invalid target policy or a reviewed range
Git cannot verify keeps the checkout policy without promotion, and a diff that cannot be
classified counts as high risk. select and review-round use only those two functions and
therefore never hold on target facts. `admit` is land-check's hold on the same facts. The
decisions in `remote_choice`, `project_target`, `project_remote` and `project_head` are pure.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
from typing import TYPE_CHECKING, NamedTuple

if TYPE_CHECKING:
    from orch_review_version import Span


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
    current_base: str | None = None
    refetch: str = ""  # Restores the tip's tree or policy file when Git cannot read them.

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
    resolve: str = ""  # Sets REVIEW_HEAD to the commit to pass as --head, or fails.
    ask: str = ""  # What the agent must supply before the retry when no command can find it.
    span: Span | None = None
    current_base: str | None = None
    range_error: str = ""  # Why Git cannot verify the reviewed range from an explicit --base.
    held: Target | None = None  # land-check's hold for an omitted --head without a binding, outside the review cap.

    @property
    def policy(self):
        # Keep nested repository settings immutable across consumers.
        return json.loads(self.effective)

    @property
    def reviewable(self):
        """select and review-round use the target policy only when it is fresh, valid and over a verified range."""
        return self.fresh and not self.error and not self.range_error


REVIEW_HEAD = '"${REVIEW_HEAD:?set REVIEW_HEAD to the current PR head SHA}"'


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
    target = Target(remote, head, facts.base, branch=branch, moved=facts.moved, current_base=facts.current_base)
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
        if facts.authority:
            reason += f" at {facts.authority}"
            fetch = _git_fix(root, "fetch", remote, f"refs/heads/{branch}:refs/remotes/{ref}")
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
    if facts.refetch:
        # The tip is a commit, but Git cannot read its tree or policy file (#1012 review r1, F19).
        reason = f"cannot read the policy of target {ref}: its objects are missing from this checkout"
        return target._replace(kind="unreadable", reason=reason, fix=facts.refetch,
                               warnings=(f"target unknown: {reason}, so the checkout policy applies; "
                                         f"run {facts.refetch}",))
    target = target._replace(tip=facts.tip, effective=facts.policy, error=facts.error,
                             warnings=(facts.error,) if facts.error else ())
    if not facts.contains_base:
        reason = f"target {ref} does not contain the review base"
        note = (f"{reason}; run {fetch}" if facts.base_on_head else
                f"{reason}, which is not an ancestor of --head either, so the checkout policy applies")
        return target._replace(kind="stale", reason=reason, fix=fetch, warnings=target.warnings + (note,))
    if facts.moved:
        # Review reads the authoritative tip when it is local; landing waits for the fetched ref.
        reason = (f"local {ref} differs from the target tip {facts.authority[:12]}" if facts.local
                  else f"target {ref} is not fetched")
        return target._replace(fresh=True, moved=True, kind="moved", reason=reason, fix=fetch,
                               warnings=target.warnings + (f"{reason}; run {fetch}",))
    return target._replace(fresh=True)


def project_head(remote, root, value, shape):
    """Decide for a --head that is not a commit.

    `shape` is empty, tree, blob, absent (a full SHA the checkout lacks) or other. land-check's
    retry reads the commit from REVIEW_HEAD, so a resolution that fails stops before land-check
    runs, and an unset REVIEW_HEAD stops the retry itself (#1012 review r1, F13).
    """
    if shape == "empty":
        reason = "--head is empty"
    elif shape in ("tree", "blob"):
        reason = f"--head {value} is a {shape}, not a commit"
    else:
        reason = f"--head {value} is not a commit in this checkout"
    target = Target(remote, None, None, kind="unresolved", reason=reason,
                    warnings=(f"target unknown: {reason}, so the checkout policy applies",))
    if shape == "tree":
        # HEAD qualifies only when it commits exactly the reviewed tree; otherwise REVIEW_HEAD stays empty.
        commit = _git_fix(root, "rev-parse", "--verify", "HEAD^{commit}")
        tree = _git_fix(root, "rev-parse", "--verify") + ' "$commit^{tree}"'
        return target._replace(ask="commit that tree", resolve=f'REVIEW_HEAD=$(commit=$({commit}) && '
                                                              f'test "$({tree})" = {shlex.quote(value)} && echo "$commit")')
    if shape == "absent":
        ask = f"restore {value} in {shlex.quote(root)} from a ref containing it or use a complete checkout"
        return target._replace(ask=ask, warnings=(f"target unknown: {reason}; {ask} and retry",))
    if shape == "other":
        commit = _git_fix(root, "rev-parse", "--verify", "--end-of-options", value + "^{commit}")
        return target._replace(resolve=f"REVIEW_HEAD=$({commit})")
    return target._replace(ask="set REVIEW_HEAD to the current PR head SHA")


def _shown_remote(name):
    """Show a remote name, escaping bytes that are not UTF-8 as \\xNN."""
    return os.fsencode(name).decode("utf-8", "backslashreplace")


def _shell_word(name):
    """Return a POSIX shell word for a remote name; printf spells bytes that are not UTF-8 in octal."""
    raw = os.fsencode(name)
    try:
        return shlex.quote(raw.decode("utf-8"))
    except UnicodeDecodeError:
        octal = "".join(chr(byte) if (byte < 0x80 and chr(byte).isalnum()) or chr(byte) in "-_." else f"\\{byte:03o}"
                        for byte in raw)
        return f"\"$(printf '{octal}')\""


def _renamed(name, names):
    """Suggest a UTF-8 name for a remote that no other remote uses."""
    stem = re.sub(r"[^\w.-]+", "", os.fsencode(name).decode("utf-8", "ignore")).strip(".-") or "remote"
    candidate, suffix = stem, 1
    while candidate in names:
        suffix += 1
        candidate = f"{stem}-{suffix}"
    return candidate


def _utf8(name):
    try:
        name.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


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
        reason = "set preferences.prod_remote to one of " + ", ".join(map(_shown_remote, matches or names))
        return Target(None, head, None, kind="remote", reason=reason,
                      warnings=warnings + (f"target remote unknown; {reason}",))
    if not _utf8(remote):
        # Git accepts the name, but its refs and output cannot be read as text (#1012 review r1, F17).
        fix = f"{_git_fix(root, 'remote', 'rename')} {_shell_word(remote)} {shlex.quote(_renamed(remote, names))}"
        reason = f"the name of remote {_shown_remote(remote)} is not valid UTF-8"
        return Target(None, head, None, kind="remote", reason=reason, fix=fix,
                      warnings=warnings + (f"target remote unknown; {reason}, so the checkout policy applies; "
                                           f"run {fix}",))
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


def merge_base(core, root, cache, left, right):
    key = left, right
    if key not in cache:
        cache[key] = core._sibling_module("orch_review_version").common_base(core, root, left, right)
    return cache[key]


def _head_shape(core, root, value):
    """Classify a --head that is not a commit: empty, tree, blob, absent (a full SHA Git lacks) or other."""
    if not value:
        return value, "empty"
    sha = value.lower()
    if not core.COMMIT_SHA.fullmatch(sha):
        return value, "other"
    rc, kind = core._git(root, "--no-replace-objects", "cat-file", "-t", sha)
    if rc:
        return sha, "absent"
    kind = kind.strip()
    return sha, kind if kind in ("tree", "blob") else "other"


def _range_error(core, root, supplied, base, head, resolved, error):
    """Say why Git cannot verify the reviewed range from an explicit --base, else return ''."""
    if not supplied:
        return "--base is empty"
    if not base:
        return (f"--base {supplied} is not a commit in this checkout; restore a complete checkout "
                f"at {shlex.quote(root)} and retry")
    if resolved:
        return ""
    reason = f"--base {base} and --head {head} have no unique merge base"
    if error == "multiple merge bases":
        return reason + "; resolve the multiple merge bases and retry with a unique reviewed range"
    rc, shallow = core._git(root, "rev-parse", "--is-shallow-repository")
    if rc == 0 and shallow.strip() == "true":
        return reason + f"; run {_git_fix(root, 'fetch', '--unshallow')} with the source remote and reviewed ref"
    return reason + f"; restore a complete checkout at {shlex.quote(root)} and retry"


def _remote_names(root):
    """List the remotes; a name that is not valid UTF-8 keeps its bytes as surrogate escapes."""
    try:
        listed = subprocess.run(["git", "remote"], cwd=root, capture_output=True, check=False)
    except OSError:
        return []
    return [] if listed.returncode else [os.fsdecode(name) for name in listed.stdout.splitlines() if name]


def _refetch(core, root, remote, branch):
    """Name a fetch that restores a tip's missing objects.

    A plain fetch skips them because the local ref already names the tip, and a partial clone
    would apply its filter again, so the fetch refetches without the filter.
    """
    rc, promisor = core._git(root, "config", "--bool", "--get", f"remote.{remote}.promisor")
    unfiltered = ("-c", f"remote.{remote}.partialclonefilter=") if rc == 0 and promisor.strip() == "true" else ()
    return _git_fix(root, *unfiltered, "fetch", "--refetch", remote, branch)


def _gather(core, root, cache, remote, head, base, base_ref, authority=None, *, detail=False):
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
    tip = core._review_commit(root, authority) if authority else local
    if not tip and not base_ref:
        tip = local
    facts = Facts(remote, branch, bool(base_ref), tip, base, local=local, authority=authority)
    if not tip:
        return facts
    if base:
        contains = _ancestor(core, root, base, tip)
        on_head = contains or not head or _ancestor(core, root, base, head)
        current = merge_base(core, root, cache, tip, head)[0] if contains else None
    else:
        current = base = merge_base(core, root, cache, tip, head)[0]
        contains, on_head = bool(base), True
    facts = facts._replace(base=base, current_base=current, contains_base=contains, base_on_head=on_head,
                           contains_head=bool(head) and _ancestor(core, root, head, tip))
    try:
        policy, error = _policy(core, root, tip, detail=detail)
    except ValueError:  # The policy reader names the tip's missing tree or file this way.
        return facts._replace(refetch=_refetch(core, root, remote, branch))
    return facts._replace(policy=policy, error=error)


def _review_state(core, a, head, ref):
    path = core._opt_str(a, "forge_state")
    if not path:
        return {}
    try:
        data = core._read_json(os.path.expanduser(path))
    except (ValueError, OSError, RecursionError):
        return {}
    item = core.ForgeItem.parse(ref)
    if (item and isinstance(data, dict) and data.get("repo") == item.repo and data.get("target") == ref
            and isinstance(data.get("head"), str) and core.COMMIT_SHA.fullmatch(data["head"])
            and _forge_base(core, data) and (head is None or data.get("head") == head)
            and isinstance(data.get("base_ref"), str) and data["base_ref"]):
        a._review_snapshot = data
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
        reason += f"; restore a complete checkout at {shlex.quote(root)} and retry"
        return Target(None, None, None, kind="unreadable", reason=reason,
                      warnings=(f"target unknown: {reason}, so the checkout policy applies",))


def _bound_head(core, path, item):
    """An exact manual item binding, never an observation of the live forge."""
    latest = None
    history = core._sibling_module("orch_selection_history")
    for _, row in history.ranking_rows(core, path, strict=True, cache_writes=False):
        if row.get("event") not in ("review-round", "review-cap"):
            continue
        proof = core._map(core._map(row.get("ref_identity")).get("proof"))
        if row.get("ref") == item.ref or (row.get("ref") == core._ledger_ref_key(item.ref) and proof.get("fetch") == item.repo):
            latest = row.get("head")
    return latest


def _resolve_target(core, a, root, assets, state):
    versions = core._sibling_module("orch_review_version")
    value = core._opt_str(a, "head")
    ref = core._opt_str(a, "ref") or ""
    cache = {}
    if state is not None:
        cache[state["base"], state["head"]] = (a.base, "")
    else:
        state = _review_state(core, a, value, ref)
    item = core.ForgeItem.parse(state.get("target") or ref)
    supplied = core._opt_str(a, "base")
    explicit = supplied is not None and supplied != "HEAD"
    base = core._review_commit(root, supplied) if explicit and supplied else None
    names = _remote_names(root)
    matches = tuple(core._checkout_forge_remotes(root, item.repo, "\n".join(names))) if item else ()
    unbound = ""
    if value is None and item and not state.get("head") and not core._opt_bool(a, "final_review"):
        path = getattr(a, "_manual_review_ledger", None)
        bound = _bound_head(core, path, item) if matches and path else None
        head, tree = versions.commit_tree(core, root, "HEAD") if path else (None, None)
        if not bound or bound not in (head, tree):
            known = bound if isinstance(bound, str) and core.COMMIT_SHA.fullmatch(bound) else "unknown"
            unbound = f"--head omitted, checkout HEAD {head or 'unknown'}, bound head {known}, current PR head unknown"
        if path:
            value = "HEAD"  # The review cap keeps main's checkout default until #910; `held` covers the rest.
    else:
        if value is None:
            value = state.get("head") or "HEAD"
        head, tree = versions.commit_tree(core, root, value)
    preferred = core._preference(assets, "prod_remote")
    detail = core._opt_bool(a, "text_only")
    unresolved = None if head else _head_shape(core, root, value)
    facts = {}
    while True:
        decision = project_remote(names, preferred, matches, facts, head, root, item.repo if item else None, unresolved)
        if isinstance(decision, Target):
            break
        facts[decision] = _gather(core, root, cache, decision, head, base, state.get("base_ref"), _forge_base(core, state),
                                  detail=detail)
    held = None
    if unbound:
        held = decision if value is None else project_remote(names, preferred, matches, {}, None, root, item.repo, (None, "empty"))
        if held.kind == "unresolved":
            held = held._replace(reason=unbound, warnings=(f"target unknown: {unbound}; pass --head with the current PR head SHA",))
        if value is None:
            decision, held = held, None
    # An explicit --base that Git cannot relate to --head is not an omitted one (#1012 review r1, F14).
    resolved, error = decision.base, ""
    if explicit:
        resolved, error = merge_base(core, root, cache, base, head)
        if head:
            decision = decision._replace(range_error=_range_error(core, root, supplied, base, head, resolved, error))
    return decision._replace(span=versions.Span(base, resolved, head, tree, error), held=held)


def review(core, a, root, assets):
    """Non-admitting commands warn on missing target facts and keep the checkout policy."""
    a._review_snapshot = None
    target = gather(core, a, root, assets)
    if a._review_snapshot and target.head and core._opt_str(a, "head") is None:
        a.head = target.head
    for warning in target.warnings:
        print(f"warning: {warning}")
    if target.range_error:
        print(f"warning: target policy unused: {target.range_error}, so the checkout policy applies")
    elif target.error:  # The warning before this one names the field and the target ref.
        print("warning: the target policy is invalid, so the checkout policy applies")
    if target.reviewable:
        a._target_policy = target.policy
    a._review_target = target
    return target


def promote(core, a, root, target, base, head):
    """Return whether a known target tip's High risk rules match the reviewed diff, and raise risk if so.

    Never raise: a diff the rules cannot classify counts as a match (clarification 11). An invalid
    target policy and a range Git cannot verify are discarded for review, so they never promote.
    """
    if not (base and head and target and target.tip) or target.error or target.range_error:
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
    if target.kind == "unresolved":
        return _head_hold(core, a, target, gate, replay, repo_dir)
    retry = core._land_check_command(replay, "--repo", repo_dir, omit=("repo",))
    if target.kind == "unreadable":
        if target.fix:
            return _hold_steps(gate, target.reason, target.fix, retry)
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


def hold_unbound(core, a, target, gate, replay, repo_dir):
    """land-check's hold, outside the review cap, for an omitted --head that matches no manual binding."""
    return _head_hold(core, a, target.held, gate, replay, repo_dir)


def _head_hold(core, a, target, gate, replay, repo_dir):
    retry = core._land_check_command(replay, "--repo", repo_dir, omit=("repo",))
    if target.resolve or target.ask:
        mode = ("--plan",) if core._opt_bool(a, "plan") else ()
        retry = core._land_check_command(replay, *mode, "--repo", repo_dir, omit=("repo", "head")) + f" --head {REVIEW_HEAD}"
    # Only an omitted --head without a usable binding asks for the PR head; other causes stay target-tip-unknown.
    missing = core._opt_str(replay, "head") is None and target.reason.startswith("--head omitted")
    return _hold_steps(gate, target.reason, target.resolve or target.fix, retry, ask=target.ask,
                       code="current-head-required" if missing else "target-tip-unknown")


def _hold_steps(gate, reason, setup, retry, *, ask="", code="target-tip-unknown"):
    """Hold with a retry that runs only after its setup succeeds; long commands get their own lines."""
    lead = f"hold landing; {reason}; " + (f"{ask}, then " if ask else "")
    action = lead + "run " + (f"{setup} && {retry}" if setup else retry)
    if len("action: " + action) > 350:
        if setup:
            print(f"setup: {setup}")
        print(f"retry: {retry}")
        action = lead + ("run the setup command above and, only if it succeeds, the retry command above" if setup
                         else "run the retry command above")
    return gate.hold(code, action)
