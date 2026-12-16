"""Resolve the review target once for select, review-round and land-check.

The target is the known base_ref of the forge item, else the chosen remote's default branch.
Other fetched branches are never consulted (#991 amendment 8). `_gather` reads Git; the
decisions in `remote_choice`, `project_target` and `project_remote` are pure.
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
    target = Target(remote, head, facts.base, branch=branch)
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
        fix = fetch if facts.named else f"{_git_fix(root, 'fetch', remote)} && {set_head}"
        reason = f"head already in target {branch} of {remote}"
        return target._replace(kind="head", reason=reason, fix=fix, warnings=(f"{reason}; run {fix}",))
    target = target._replace(tip=facts.tip, effective=facts.policy, error=facts.error,
                             warnings=(facts.error,) if facts.error else ())
    if not facts.contains_base:
        reason = f"target {ref} does not contain the review base"
        warnings = target.warnings + ((f"{reason}; run {fetch}",) if facts.base_on_head else ())
        return target._replace(kind="stale", reason=reason, fix=fetch, warnings=warnings)
    return target._replace(fresh=True)


def project_remote(names, preferred, matches, facts, head, root, repo=None):
    """Return the projection, or the name of the next remote whose facts are needed."""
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
        return Target(None, head, None, warnings=warnings, setup=setup, kind="no-remote",
                      reason="determine the target tip: add a matching remote or use a forge adapter")
    if not remote:
        reason = "set preferences.prod_remote to one of " + ", ".join(matches or names)
        return Target(None, head, None, kind="remote", reason=reason,
                      warnings=warnings + (f"target remote unknown; {reason}",))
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
            if not redirected.tip or redirected.policy.get("Prod-remote") == other:
                result = redirected
            else:
                reason = f"{remote} redirects to unconfirmed {other}; set preferences.prod_remote"
                result = Target(None, head, None, kind="remote", reason=reason,
                                warnings=(f"target remote unknown; {reason}",))
    return result._replace(warnings=warnings + result.warnings)


def _advertised(core, root, remote):
    try:
        result = subprocess.run(["git", "ls-remote", "--symref", "--", remote, "HEAD"], cwd=root, timeout=5,
                                env={**os.environ, "GIT_TERMINAL_PROMPT": "0"}, stdin=subprocess.DEVNULL,
                                capture_output=True, text=True, check=True)
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return None, None
    lines = result.stdout.splitlines()
    if len(lines) == 2 and lines[0].startswith("ref: refs/heads/"):
        return lines[0].split("\t")[0].removeprefix("ref: refs/heads/"), core._review_commit(root, lines[1].split("\t")[0])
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


def _gather(core, root, remote, head, base, base_ref, *, detail=False):
    prefix = f"refs/remotes/{remote}/"
    branch, advertised = base_ref, None
    if not branch:
        rc, sym = core._git(root, "symbolic-ref", "--quiet", prefix + "HEAD")
        sym = sym.strip()
        branch = sym.removeprefix(prefix) if not rc and sym.startswith(prefix) else None
    if not branch:
        branch, advertised = _advertised(core, root, remote)
    if not branch:
        return Facts(remote, base=base)
    rc, out = core._git(root, "--no-replace-objects", "rev-parse", "--verify", "--quiet", "--end-of-options",
                        prefix + branch + "^{commit}")
    tip = out.strip() if rc == 0 and core.COMMIT_SHA.fullmatch(out.strip()) else advertised
    facts = Facts(remote, branch, bool(base_ref), tip, base)
    if not tip:
        return facts
    if base:
        contains, on_head = _ancestor(core, root, base, tip), not head or _ancestor(core, root, base, head)
    else:
        base = core._landing_preflight._landing_merge_base(core, root, tip, head) if head else None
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


def resolve_target(core, a, root, assets, *, state=None):
    head = core._review_commit(root, core._opt_str(a, "head") or "HEAD")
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
    facts = {}
    while True:
        decision = project_remote(names, preferred, matches, facts, head, root, item.repo if item else None)
        if isinstance(decision, Target):
            return decision
        facts[decision] = _gather(core, root, decision, head, base, state.get("base_ref"), detail=detail)


def review(core, a, root, assets):
    """Non-admitting commands warn on missing target facts and keep the checkout policy."""
    target = resolve_target(core, a, root, assets)
    for warning in target.warnings:
        print(f"warning: {warning}")
    if target.fresh and not target.error:
        a._target_policy = target.policy
    a._review_target = target
    return target


def promote(core, a, root, target, base, head):
    """Raise risk when a known target tip's High risk rules match the reviewed diff."""
    if not (base and head and target and target.tip):
        return False
    if core._landing_check._landing_high_risk(core, a, root, target.policy, reviewed=(base, head)):
        if core._opt_str(a, "risk") != "high":
            print("risk promoted to high by target High risk rules")
        a.risk = "high"
        return True
    return False


def round_target(core, a, root, assets):
    if not a.cap and (a.base or a.brief):
        return review(core, a, root, assets)
    return None
