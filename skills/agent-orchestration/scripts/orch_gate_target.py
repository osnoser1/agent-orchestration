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
    setup: str = ""


class Target(NamedTuple):
    remote: str | None
    head: str | None
    merge_base: str | None
    candidates: tuple[Tip, ...] = ()
    effective: str = "{}"
    warnings: tuple[str, ...] = ()
    missing: Missing | None = None
    stale_tip: str | None = None
    invalid: bool = False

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
    if matches:
        if len(matches) == 1 or preferred in matches:
            return (matches[0] if len(matches) == 1 else preferred), False
        return None, False
    if preferred in names:
        return preferred, False
    if "origin" in names:
        return "origin", True
    return (names[0] if len(names) == 1 else None), True


def _without_risk(policy):
    return {key: value for key, value in policy.items() if key != "High risk"}


def _ambiguity(remote, choices, policies, root):
    refs = [f"{remote}/{tip.branch}" for tip in choices]
    labels = "target candidates " + ", ".join(refs)
    admission = f"{labels}; pass --adapter github or --forge-state"
    first = _without_risk(policies[0])
    if any(_without_risk(policy) != first for policy in policies[1:]):
        fixes = " or ".join(shlex.join(["git", "-C", root, "branch", "-dr", ref]) for ref in refs)
        return Missing(f"{labels}; remove each unintended ref with {fixes}", True, admission)
    return Missing(admission, False, admission)


def _default_wins(tip, default):
    return tip.branch == default and not tip.contains_head and tip.contains_base


def project_target(remote, head, base, tips, default, *, branch=None, expected=None, root="."):
    """Rank eligible tips before reading any policy, including for redirects."""
    target = Target(remote, head, base)
    git = ["git", "-C", root]
    fetch = shlex.join([*git, "fetch", remote] + ([branch] if branch else []))
    if branch:
        named = next((t for t in tips if t.branch == branch), None)
        if named and named.contains_head:
            return target._replace(missing=Missing(f"head already in target {branch}; run {fetch} and verify the PR head"))
        if not named or not named.contains_base or (expected and named.sha != expected):
            return target._replace(missing=Missing(fetch, setup=fetch))
        return target._replace(candidates=(named,))
    primary = next((t for t in tips if _default_wins(t, default)), None)
    if primary:
        return target._replace(candidates=(primary,))
    choices = tuple(t for t in tips if base and not t.contains_head and t.contains_base)
    if choices:
        return target._replace(candidates=choices)
    stale = next((t for t in tips if t.branch == default and not t.contains_head), None)
    if stale and base:
        target = target._replace(stale_tip=stale.sha, candidates=(stale, Tip("base", base, False, True, base)))
    setup = fetch
    if not default:
        fetch += " && " + shlex.join([*git, "remote", "set-head", remote, "--auto"])
        quoted = shlex.quote(remote)
        setup = f"cd {shlex.quote(root)} && git fetch {quoted} && git remote set-head {quoted} --auto"
    return target._replace(missing=Missing(fetch, False, setup=setup), warnings=(fetch,))


def _apply_policy(target, choices, root):
    if not choices:
        return target
    target = target._replace(candidates=choices, merge_base=choices[0].merge_base)
    errors = tuple(t.error for t in choices if t.error)
    if errors:
        target = target._replace(invalid=True, warnings=target.warnings + errors)
        if len(choices) > 1 and not target.missing:
            target = target._replace(missing=_ambiguity(target.remote, choices, [{}] * len(choices), root))
        return target
    policies = [json.loads(t.policy) for t in choices]
    policy = policies[0]
    if len(choices) > 1:
        if not target.missing:
            missing = _ambiguity(target.remote, choices, policies, root)
            target = target._replace(missing=missing, warnings=(missing.action.partition(";")[0],))
        policy["High risk"] = [rule for p in policies for rule in p.get("High risk", [])]
    return target._replace(effective=json.dumps(policy))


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
        fetch = shlex.join(["git", "-C", root, "fetch", remote])
        raise ValueError(f"restore access to remote-tracking refs and run {fetch}")
    refs = {name[len(prefix):]: sha for line in lines.splitlines() for name, sha in [line.split()]
            if name.startswith(prefix) and name != prefix + "HEAD"}
    branch = state.get("base_ref")
    if not branch and not default and (len(refs) != 1 or not base):
        default, advertised = _advertised(core, root, remote)
        if advertised:
            refs.setdefault(default, advertised)
    resolve = core._landing_preflight.resolve_review_base
    tips = []
    # The supplied range has the same merge base for every eligible branch.
    reviewed = resolve(core, root, head, supplied=base).merge_base if base else None
    for name in sorted(refs, key=lambda name: name != default):
        if branch and name != branch or not branch and not base and name != default:
            continue
        sha = refs[name]
        excluded = head and resolve(core, root, None, supplied=head, target_tip=sha).on_target
        span = resolve(core, root, None if base else head, supplied=base, target_tip=sha)
        tip = Tip(name, sha, bool(excluded), span.on_target, reviewed or span.base)
        tips.append(tip)
        if _default_wins(tip, default):
            break
    target = project_target(remote, head, base, tips, default, branch=branch, expected=state.get("base"), root=root)
    choices = tuple(_policy(core, root, t, detail=detail) for t in target.candidates)
    return _apply_policy(target, choices, root)


def confirmed_target(anchor, redirected):
    """A policy redirect ends after one hop and must be independently confirmed."""
    other = anchor.policy["Prod-remote"]
    if redirected is None:
        return anchor._replace(warnings=anchor.warnings + (f"Prod-remote {other} is absent, using {anchor.remote}",))
    if redirected.policy.get("Prod-remote") == other:
        return redirected
    if redirected.missing and not redirected.candidates:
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
    preferred = core._preference(assets, "prod_remote")
    facts = {}
    while True:
        decision = project_remote(names, preferred, matches, facts, head, base, root, item.repo if item else None)
        if isinstance(decision, Target):
            return decision
        facts[decision] = _gather(core, root, decision, head, base, state, detail=core._opt_bool(a, "text_only"))


def project_remote(names, preferred, matches, facts, head, base, root, repo=None):
    """Return the final projection or the name of the next remote whose facts are needed."""
    remote, anchored = remote_choice(names, preferred, matches)
    warnings = ()
    if preferred and preferred not in names and not matches:
        warnings = (f"preferences.prod_remote {preferred} is absent, skipping it",)
    target = Target(remote, head, base, warnings=warnings)
    if not names:
        setup = ""
        if repo:
            url = shlex.quote("https://" + repo + ".git")
            setup = (f"cd {shlex.quote(root)} && git remote add forge {url} && git fetch forge"
                     " && git remote set-head forge --auto")
        return target._replace(missing=Missing("determine the target tip: add a matching remote or use a forge adapter",
                                               False, setup=setup))
    if not remote:
        return target._replace(missing=Missing("set preferences.prod_remote to one of " + ", ".join(matches or names)))
    if remote not in facts:
        return remote
    result = facts[remote]
    other = result.policy.get("Prod-remote")
    if anchored and other and other != remote and not result.missing:
        if other in names and other not in facts:
            return other
        result = confirmed_target(result, facts.get(other))
    return result._replace(warnings=warnings + result.warnings)


def review(core, a, root, assets):
    target = resolve_target(core, a, root, assets)
    if target.missing and target.missing.holds_review:
        raise ValueError(target.missing.action)
    for warning in target.warnings:
        print(f"warning: {warning}")
    if target.candidates:
        if target.invalid:
            target = target._replace(effective=json.dumps(core._project_options(root)))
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
