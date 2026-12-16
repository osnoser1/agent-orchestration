"""Capture Git facts once and project the review policy for all three gates."""

from __future__ import annotations

import json
import os
import shlex
import subprocess
from typing import NamedTuple


class Tip(NamedTuple):
    branch: str
    sha: str
    contains_head: bool
    contains_base: bool
    merge_base: str | None
    policy: str = "{}"
    error: str = ""


class Missing(NamedTuple):
    action: str
    holds_review: bool = True
    admission: str = ""


class Target(NamedTuple):
    remote: str | None
    head: str | None
    merge_base: str | None
    candidates: tuple[Tip, ...] = ()
    effective: str = "{}"
    warnings: tuple[str, ...] = ()
    missing: Missing | None = None
    stale_tip: str | None = None

    @property
    def tip(self):
        return self.candidates[0].sha if len(self.candidates) == 1 else None

    @property
    def branch(self):
        return self.candidates[0].branch if len(self.candidates) == 1 else None

    @property
    def policy(self):
        # Keep nested repository settings immutable across consumers.
        return json.loads(self.effective)


def remote_choice(names, preferred, matches):
    if preferred or matches:
        return preferred or matches[0], False
    if "origin" in names:
        return "origin", True
    return (names[0] if len(names) == 1 else None), True


def _without_risk(policy):
    return {key: value for key, value in policy.items() if key != "High risk"}


def _ambiguity(remote, choices, policies):
    refs = [f"{remote}/{tip.branch}" for tip in choices]
    labels = "target candidates " + ", ".join(refs)
    admission = f"{labels}; pass --adapter github or --forge-state"
    first = _without_risk(policies[0])
    if any(_without_risk(policy) != first for policy in policies[1:]):
        fixes = " or ".join(shlex.join(["git", "branch", "-dr", ref]) for ref in refs)
        return Missing(f"{labels}; remove each unintended ref with {fixes}", True, admission)
    return Missing(admission, False, admission)


def project_target(remote, head, base, tips, default, *, branch=None, stale_base=None):
    """Exclude topic descendants before counting, even when the default points there."""
    target = Target(remote, head, base)
    fetch = shlex.join(["git", "fetch", remote] + ([branch] if branch else []))
    if branch and any(t.branch == branch and t.contains_head for t in tips):
        return target._replace(missing=Missing(f"head already in target {branch}; run {fetch} and verify the PR head"))
    eligible = [t for t in tips if not t.contains_head]
    choices = tuple(t for t in eligible if (t.branch == branch if branch else
                    t.contains_base if base else t.branch == default))
    if branch and (not choices or not choices[0].contains_base):
        return target._replace(missing=Missing(fetch))
    if not choices:
        stale = next((t for t in eligible if t.branch == default), None)
        if not default:
            fetch += " && git remote set-head " + shlex.quote(remote) + " --auto"
        target = target._replace(missing=Missing(fetch, False), warnings=(fetch,))
        if not stale or not stale_base:
            return target
        choices = (stale, stale_base)
        target = target._replace(stale_tip=stale.sha)
    for tip in choices:
        if tip.error:
            return target._replace(missing=Missing(tip.error))
    policies = [json.loads(t.policy) for t in choices]
    policy = policies[0]
    if len(choices) > 1:
        if not target.missing:
            missing = _ambiguity(remote, choices, policies)
            target = target._replace(missing=missing, warnings=(missing.action.partition(";")[0],))
        policy["High risk"] = [rule for p in policies for rule in p.get("High risk", [])]
    return target._replace(candidates=choices, effective=json.dumps(policy),
                           merge_base=choices[0].merge_base)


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
    loaded = core._load_repo_policy(root, check_fs=False, decode_errors="strict", base_tip=tip.sha)
    error = ""
    if loaded["errors"]:
        field = ", ".join(sorted(loaded["invalid_fields"])) or loaded.get("source_rel", "unreadable file")
        error = f"repair {field} in repo policy"
        if detail and "Review-options" in loaded["fields"]:
            error += ": " + core._shown(loaded["fields"]["Review-options"], 160)
        if not loaded["invalid_fields"]:
            error = "repair live base policy: " + core._shown(loaded["errors"][0], 160)
    return tip._replace(policy=json.dumps(loaded["parsed"]), error=error)


def _gather(core, root, remote, head, base, state, *, detail=False):
    prefix = f"refs/remotes/{remote}/"
    rc, sym = core._git(root, "symbolic-ref", "--quiet", prefix + "HEAD")
    default = None if rc else sym.strip().removeprefix(prefix)
    rc, lines = core._git(root, "--no-replace-objects", "for-each-ref", "--format=%(refname) %(objectname)", prefix)
    if rc:
        raise ValueError(f"restore access to remote-tracking refs and run git fetch {shlex.quote(remote)}")
    refs = {name[len(prefix):]: sha for line in lines.splitlines() for name, sha in [line.split()]
            if name.startswith(prefix) and name != prefix + "HEAD"}
    branch = state.get("base_ref")
    if not branch and not default and (not refs or not base):
        default, advertised = _advertised(core, root, remote)
        if advertised:
            refs[default] = advertised
    resolve = core._landing_preflight.resolve_review_base
    tips = []
    # The supplied range has the same merge base for every eligible branch.
    reviewed = resolve(core, root, head, supplied=base).merge_base if base else None
    for name, sha in refs.items():
        if branch and name != branch or not branch and not base and name != default:
            continue
        excluded = head and resolve(core, root, None, supplied=head, target_tip=sha).on_target
        if branch and not excluded and sha != state.get("base"):
            continue
        span = resolve(core, root, None if base else head, supplied=base, target_tip=sha)
        tip = Tip(name, sha, bool(excluded), span.on_target, reviewed or span.base)
        if not excluded and (span.on_target or name == default):
            tip = _policy(core, root, tip, detail=detail)
        tips.append(tip)
    fallback = None
    if base and not branch and any(t.branch == default and not t.contains_head for t in tips) and not any(
            t.contains_base and not t.contains_head for t in tips):
        fallback = _policy(core, root, Tip("base", base, False, True, base))
    return project_target(remote, head, base, tips, default, branch=branch, stale_base=fallback)


def confirmed_target(anchor, redirected):
    """A policy redirect ends after one hop and must be independently confirmed."""
    other = anchor.policy["Prod-remote"]
    if redirected and redirected.policy.get("Prod-remote") == other:
        return redirected
    if redirected and redirected.missing and not redirected.candidates:
        return redirected
    return Target(anchor.remote, anchor.head, anchor.merge_base, missing=Missing(
        f"{anchor.remote} redirects to unconfirmed {other}; set preferences.prod_remote"))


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
    base = core._review_commit(root, supplied) if supplied != "HEAD" else None
    ref = core._opt_str(a, "ref") or ""
    state = state or _review_state(core, a, head, ref)
    item = core.ForgeItem.parse(state.get("target") or ref)
    rc, raw = core._git(root, "remote")
    names = [] if rc else raw.splitlines()
    matches = tuple(core._checkout_forge_remotes(root, item.repo, raw)) if item else ()
    remote, anchored = remote_choice(names, core._preference(assets, "prod_remote"), matches)
    missing = Target(remote, head, base)
    if not names:
        return missing._replace(missing=Missing('determine the target tip: add an origin remote: git remote add origin "$TARGET_URL" && git fetch origin', False))
    if not remote or remote not in names:
        return missing._replace(missing=Missing("set preferences.prod_remote to one of " + ", ".join(names)))
    def read(name):
        return _gather(core, root, name, head, base, state, detail=core._opt_bool(a, "text_only"))

    result = read(remote)
    other = result.policy.get("Prod-remote")
    if anchored and other and other != remote and not result.missing:
        return confirmed_target(result, read(other) if other in names else None)
    return result


def review(core, a, root, assets):
    target = resolve_target(core, a, root, assets)
    if target.missing and target.missing.holds_review:
        raise ValueError(target.missing.action)
    for warning in target.warnings:
        print(f"warning: {warning}")
    if target.candidates:
        a._target_policy = target.policy
        a._review_target = target
    return target


def promote(core, a, root, target, base, head):
    if not (base and head and target.candidates):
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
