"""Landing inputs and policy preparation."""

from __future__ import annotations

import argparse
import os
import re
from datetime import datetime
from typing import Any, NamedTuple, Optional, TYPE_CHECKING

if TYPE_CHECKING:
    from orch_core import ForgeItem, LandingPreflight
    from orch_gate_state import _Gate

class _LandingInputs(NamedTuple):
    replay: argparse.Namespace
    clearing: bool
    assets_path: str
    raw_assets: dict
    catalog_path: str
    repo_dir: str
    gate: _Gate
    blocking_followups: list[tuple[dict, Optional[str]]]
    prepared: Optional[LandingPreflight]
    receipt_mode: bool
    local_tip: Optional[str]
    target_tip: Optional[str]
    local_remote: Optional[str]
    item: Optional[ForgeItem]
    loaded: dict[str, Any]

class _LandingPolicy(NamedTuple):
    parsed: dict[str, Any]
    raw_assets: dict
    assets: dict
    signal: str
    attestation: dict
    adapter_attestation: Optional[dict]
    ref: str
    now: datetime
    aliases: dict[str, str]
    repo: Optional[str]
    fixed_repo: bool
    names: set[str]
    trusted_names: set[str]
    legacy_item: Optional[dict[str, str]]
    approval_assets: dict
    by_label: Optional[dict[str, ForgeItem]]
    ledger_path: str
    options: dict
    required: bool
    queue: bool
    target_policy: dict

def _target_hold(core, a, target, gate, replay, repo_dir):
    """Hold landing until the target is a fetched, known tip that contains the review base."""
    retry = core._land_check_command(replay, "--repo", repo_dir, omit=("repo",))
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


def _landing_inputs(core, a, *, gate_factory=None) -> _LandingInputs | int:
    core._begin(a)
    replay = argparse.Namespace(**vars(a))
    clearing = core._opt_str(a, "clear_followup") is not None
    ap = core._opt_str(a, "assets") or core.def_assets()
    cpath = core._opt_str(a, "catalog") or core.DEF_CATALOG
    repo_dir = os.path.expanduser(core._opt_str(a, "repo") or core._default_repo_dir())
    gate_id = f"land-check-{a.operation}" if core._opt_str(a, "operation") else "land-check"
    gate = (gate_factory or core._Gate)(a, gate_id, core._opt_str(a, "target") or a.ref, root=repo_dir)
    if core._opt_str(a, "entry") is not None and not clearing:
        return gate.hold("followup-arguments", "hold landing; use --entry with --clear-followup")
    if core._landing_preflight._one_call(a):
        digest = core._landing_fingerprint(a.target)
        a._admission_path = os.path.realpath(gate.path) + f".landing-{digest}.json"
        if clearing:
            options = ("--clear-followup", a.clear_followup, *(("--entry", a.entry) if a.entry else ()))
            if a.adapter or a.forge_state:
                a._landing_recovery = core._sibling_module("orch_landing_once").receipt_preflight(core, a, *options)
            else:
                a._landing_recovery = core._land_check_command(a, *options, omit=("operation", "target"))
            return gate.hold("followup-arguments", "hold landing; clear the follow-up in a separate preflight")
    if clearing and core._opt_str(a, "operation"):
        return gate.hold("followup-arguments", "hold landing; clear a stale follow-up during preflight before consuming a receipt")
    blocking_followups = []
    if not os.path.isdir(repo_dir):
        return gate.hold("checkout-unreadable", "hold landing; pass a readable checkout with --repo-dir")
    repo_dir = core._default_repo_dir(repo_dir)
    prepared = None
    receipt_mode = core._uses_landing_forge(a)
    raw_assets = core._read_assets(ap)
    view = core._asset_view(raw_assets)  # Asset errors leave before the gate records a hold, as on main.
    infer = not receipt_mode and core._opt_str(a, "base") is None
    try:
        if receipt_mode:
            prepared = core._prepare_landing(a, repo_dir)
            core._landing_preflight._report_landing_forge_ci(core, prepared.state, gate.path)
        target = core._sibling_module("orch_gate_target").resolve_target(
            core, a, repo_dir, view, state=prepared.state if prepared else None)
        if infer and target.tip and not target.base:
            raise ValueError("pass --base and a checkout containing the head and a unique merge base")
        if not target.fresh or target.moved:
            return _target_hold(core, a, target, gate, replay, repo_dir)
        for warning in target.warnings:
            print(f"warning: {warning}")
        if target.error:
            a.risk = "high"
        if infer:
            a.base, a.head = target.base, target.head
        local_tip = target.tip if infer else None
        # Identity keeps main's revisions until #908: forge base, inferred target tip, else the checkout.
        identity_tip = prepared.state["base"] if prepared is not None else local_tip
        identity = core._load_repo_policy(repo_dir, check_fs=False, decode_errors="strict", base_tip=identity_tip)
        loaded = {"parsed": target.policy, "invalid": bool(target.error), "identity": identity["parsed"]}
    except ValueError as exc:
        return gate.hold("preflight", f"hold landing; {exc}")
    item = prepared.item if prepared is not None else None
    return _LandingInputs(
        replay=replay, clearing=clearing, assets_path=ap, raw_assets=raw_assets, catalog_path=cpath, repo_dir=repo_dir, gate=gate,
        blocking_followups=blocking_followups, prepared=prepared, receipt_mode=receipt_mode,
        local_tip=local_tip, target_tip=target.tip, local_remote=None if prepared else target.remote, item=item,
        loaded=loaded,
    )

def _landing_repo_identity(core, preflight: _LandingInputs):
    identity = preflight.loaded["identity"]
    if core._opt_str(preflight.replay, "base") is not None:
        return identity.get("Repo-name"), "checkout Repo-name"
    name = identity.get("Repo-name")
    if name and (preflight.item is not None or preflight.local_tip is not None):
        return name, "base-tip Repo-name"
    if preflight.item is not None:
        return preflight.item.repo.rsplit("/", 1)[-1], "forge repository name"
    if preflight.local_tip is not None:
        try:
            name = core._project_options(preflight.repo_dir).get("Repo-name")
        except core._policy_module.PolicyReadError:
            name = None  # Identity falls back like a policy without Repo-name; the landing gates still decide.
    return name, "checkout Repo-name"


def _landing_policy(core, a, preflight: _LandingInputs) -> _LandingPolicy | int:
    gate, item, loaded = preflight.gate, preflight.item, preflight.loaded
    policy = loaded["parsed"]
    raw_assets = preflight.raw_assets
    assets = core._asset_view(raw_assets)
    gate.assets, gate.root = assets, preflight.repo_dir
    if preflight.receipt_mode and core._has_scoped_legacy_item_refs(raw_assets):
        return gate.hold("association-scope", f"hold landing; {core._LEGACY_REFS_BASE_ONLY}")
    verified = _live_signal(core, a, preflight, assets)
    if isinstance(verified, int):
        return verified
    signal, attestation, adapter_attestation = verified
    ref = item.ref if item is not None else core._clean_ref(a.ref)
    now = core.get_now(core._opt_str(a, "now"))
    aliases = core._repo_aliases(assets)
    explicit = core._opt_str(a, "repo_name")
    if explicit is not None and not core._typed_process_field("Repo-name", explicit.strip()):
        return gate.hold("repo-name", "hold landing; pass a canonical repository name or alias with --repo-name")
    requested_repo = core._alias_repo(core._repo_key(explicit), aliases) if explicit else None
    name, _ = _landing_repo_identity(core, preflight)
    if requested_repo and not name:
        rc, inside = core._git(preflight.repo_dir, "rev-parse", "--is-inside-work-tree")
        if rc != 0 or inside.strip() != "true":
            return gate.hold("checkout-unreadable", "hold landing; pass a git checkout with --repo-dir")
        name = core._log_repo(None, aliases, preflight.repo_dir)
    expected_repo = core._alias_repo(name, aliases)
    base_tip = preflight.prepared.state["base"] if preflight.prepared is not None else preflight.local_tip
    names = core._repo_identity.checkout_identity(core, preflight.repo_dir, base_tip=base_tip, aliases=aliases,
                                                   include_inferred=True)
    names.update([expected_repo] if expected_repo else [])
    path = core._opt_str(a, "ledger") or core.def_ledger(preflight.assets_path)
    try:
        core._repo_identity.ref_rows(core, path, ref, names, preflight.repo_dir,
                                    None, strict=signal != "none" or core._opt_str(a, "base") is not None)
    except (OSError, UnicodeError, ValueError):
        return gate.hold("review-ledger", "hold landing; restore access to the review ledger")
    names.update(core._alias_repo(value, aliases) for value in tuple(names))
    trusted_names = set(names)
    names.update(names.inferred)
    if requested_repo and expected_repo and requested_repo != expected_repo:
        gate.repo, gate.now = expected_repo, now
        return gate.hold("repo-identity", f"ask the owner to decide whether to map {explicit.strip()} to {expected_repo} "
                         "in preferences.ledger.repo_aliases")
    repo = (requested_repo or expected_repo or core._alias_repo(loaded["identity"].get("Repo-name"), aliases)
            or core._log_repo(None, aliases, preflight.repo_dir))
    names.update([repo] if repo else [])
    trusted_names.update([repo] if repo else [])
    legacy_item = None
    approval_assets = assets
    gate.repo, gate.now = repo, now
    if item is not None:
        approval_assets = raw_assets
        associations = core._preference(raw_assets, "review.legacy_item_refs", {})
        by_label = core._legacy_item_refs(associations)
        if by_label is None:
            return gate.hold("association-policy", "hold landing; repair preferences.review.legacy_item_refs in assets.yaml")
        legacy_item = next((associations[owner_item.ref] for owner_item in by_label.values()
                            if owner_item.policy_key == item.policy_key), None)
        if legacy_item and legacy_item["repo"] != repo:
            return gate.hold("association-repo", "hold landing; use the ledger repository in the owner's legacy item association")
        if legacy_item:
            gate.grants["association"] = core._landing_fingerprint(legacy_item)
    path = core._opt_str(a, "ledger") or core.def_ledger(preflight.assets_path)
    if loaded.get("invalid"):
        options = core._review_options({}, {})
        options.update(cross_family_high_risk=True, scoped_cross_family_requirement=True,
                       allow_authorized_exception=False)
    else:
        options = core._review_options(assets, policy)
    cross_family_pref = core._preference(assets, "review.cross_family_high_risk", False)
    if (not isinstance(cross_family_pref, bool) and options["scoped_cross_family_requirement"] is None
            and "cross_family_high_risk" not in core._map(policy.get("Review-options"))):
        return gate.hold("family-policy", "hold landing; repair preferences.review.cross_family_high_risk in assets.yaml")
    target_policy = policy
    reason = "risk-evidence"
    try:
        required = options["cross_family_high_risk"] and _landing_high_risk(core, a, preflight.repo_dir, policy)
        reason = "merge-queue"
        queue = not vars(a).get("_observed_landing") and core._landing_preflight.queue_enabled(
            core, a, preflight, assets, target_policy,
        )
    except ValueError as exc:
        return gate.hold(reason, f"hold landing; {exc}")
    return _LandingPolicy(
        queue=queue, target_policy=target_policy,
        parsed=policy, raw_assets=raw_assets, assets=assets, signal=signal, attestation=attestation,
        adapter_attestation=adapter_attestation, ref=ref, now=now, aliases=aliases, repo=repo,
        fixed_repo=expected_repo is not None, names=names, trusted_names=trusted_names, legacy_item=legacy_item,
        approval_assets=approval_assets, by_label=by_label if item is not None else None,
        ledger_path=path, options=options, required=required,
    )

_AUTO_GLOBS = (
    ".github/workflows/**", ".gitea/workflows/**", ".forgejo/workflows/**", ".gitlab-ci.yml",
    ".circleci/config.yml", "azure-pipelines.yml", "bitbucket-pipelines.yml", ".buildkite/**",
    ".travis.yml", "Jenkinsfile", ".claude/settings*.json", ".claude/hooks/**", ".codex/**", ".pi/**",
    ".cursor/hooks.json", ".gemini/settings.json", ".husky/**", ".githooks/**", ".pre-commit-config.yaml",
    "lefthook*.yml", "lefthook*.yaml", ".lefthook*.yml", ".lefthook*.yaml",
)


def _auto_path(path):
    if re.search(r"(?:^|/)(?:docs?|tests?|__tests__|fixtures)(?:/|$)|\.(?:md|rst|txt)$", path, re.I):
        return False
    if path.startswith((".codex/", ".pi/")) and "/hooks/" not in path:
        return not re.search(r"(?:^|/)(?:test_|[^/]+[.-](?:spec|test)\.)", path, re.I)
    return True


def risk_path_matcher(core, policy):
    """Compile explicit rules and opt-in classes once for landing or retro classification."""
    rules = policy.get("High risk", [])
    globs = [rule["value"].removeprefix("./") for rule in rules if rule["kind"] == "glob"]
    sources = {rule["value"].removeprefix("./") for rule in rules if rule["kind"] == "source"}
    auto = _AUTO_GLOBS if core._sibling_module("orch_review_policy").auto_activating(policy) else ()
    if not (globs or sources or auto):
        return None
    patterns = [core._glob_re(glob) for glob in globs]
    automatic = [core._glob_re(glob) for glob in auto]

    def matches(path, subtree=False):
        if path in sources or any(pattern.fullmatch(path) for pattern in patterns):
            return True
        active = automatic and _auto_path(path)
        if active and any(pattern.fullmatch(path) for pattern in automatic):
            return True
        return subtree and _gitlink_is_high_risk(core, path, [*globs, *auto] if active else globs, sources)

    return matches


def _landing_high_risk(core, a, root, policy):
    if a.risk == "high":
        return True
    matches = risk_path_matcher(core, policy)
    if not matches:
        return False
    base = core._review_commit(root, core._opt_str(a, "base"))
    head = core._review_commit(root, core._opt_str(a, "head") or "HEAD")
    if not base or not head:
        raise ValueError("pass the current --base and --head to classify changed paths")
    return _matches_diff(core, root, matches, base, head)


def high_risk_diff(core, root, policy, base, head):
    """Return whether the policy's High risk rules match the committed diff, whatever risk was passed."""
    matches = risk_path_matcher(core, policy)
    return bool(matches) and _matches_diff(core, root, matches, base, head)


def _matches_diff(core, root, matches, base, head):
    try:
        rc, changed = core._git(root, "--no-replace-objects", "diff", "--raw", "--no-renames",
                           "--no-ext-diff", "--no-textconv", "--ignore-submodules=none", "-z", base, head, "--")
    except UnicodeDecodeError:
        raise ValueError("review the committed diff with a path that is not valid UTF-8") from None
    if rc:
        raise ValueError("restore access to the committed diff and rerun the command")
    parts = changed.split("\0")[:-1]
    if len(parts) % 2:
        raise ValueError("restore access to the committed diff and rerun the command")
    return any(matches(path, "160000" in metadata.removeprefix(":").split()[:2])
               for metadata, path in zip(parts[::2], parts[1::2]))


def _gitlink_is_high_risk(core, path, globs, sources):
    # A gitlink records a whole subtree. Match when the glob can reach the subtree or any ancestor of a match.
    if any(source.startswith(path + "/") for source in sources):
        return True
    for glob in globs:
        if core._glob_re(glob).fullmatch(path + "/"):
            return True
        parts = glob.split("/")
        if any(core._glob_re("/".join(parts[:index]), subtree=False).fullmatch(path)
               for index in range(1, len(parts))):
            return True
        prefix, cross_dirs, _ = glob.partition("**")
        if cross_dirs and core._glob_re(prefix + "**").fullmatch(path + "/"):
            return True
    return False

def _read_review_attestation(core, a):
    path = core._opt_str(a, "attestation")
    if path:
        try:
            return core._map(core._read_json(os.path.expanduser(path)))
        except (ValueError, OSError):
            pass
    return {}

def _review_signal(value):
    if not isinstance(value, str):
        return None
    if value.startswith(_STATUS_PREFIX) or "<PR>" in value:
        return value if value == _STATUS_TEMPLATE else None
    kind, _, name = value.partition(":")
    return value if value == "none" or (kind in ("status", "label") and name and name.isprintable() and name == name.strip()) else None


_STATUS_PREFIX = "status:review/cross-family/"
_STATUS_TEMPLATE = _STATUS_PREFIX + "<PR>"


def status_refresh(core, a):
    path = core._opt_str(a, "attestation") or "review-attestation.json"
    command = core._land_check_command(a, "--attestation", path, omit=("attestation",))
    return f"hold landing; refresh the live review status and attestation through the trusted process and run {command}"


def _live_signal(core, a, preflight, assets):
    gate, item, policy = preflight.gate, preflight.item, preflight.loaded["parsed"]
    preference_signal = _review_signal(core._preference(assets, "review.signal", "none"))
    if preference_signal is None:
        return gate.hold("signal-policy", "hold landing; repair preferences.review.signal in assets.yaml")
    signal = policy.get("Review-signal", preference_signal)
    if signal == _STATUS_TEMPLATE:
        if not item or not re.fullmatch(r"[1-9][0-9]*", item.item_id):
            return gate.hold("signal-target", "hold landing; pass --target HOST/REPO#NUMBER with a trusted "
                             "--adapter or --forge-state and --write-receipt FILE")
        signal = signal.replace("<PR>", item.item_id)
    adapter = core._opt_str(a, "adapter")
    if adapter == "github" and signal != "none":
        return gate.hold("adapter-signal", "hold landing; use a trusted executable adapter or --forge-state process to verify the live review signal")
    attestation = _read_review_attestation(core, a) if signal != "none" else {}
    if signal.startswith(_STATUS_PREFIX):
        if (attestation.get("signal") != signal or attestation.get("head") != preflight.prepared.state["head"]
                or attestation.get("target") != item.ref):
            return gate.hold("signal-status", status_refresh(core, preflight.replay))
    adapter_attestation = attestation if adapter and signal != "none" else None
    if adapter_attestation is not None:
        if adapter_attestation.get("signal") != signal:
            return gate.hold("adapter-attestation", "hold landing; supply a current review attestation for the configured signal to the trusted executable adapter")
        try:
            attested_state = core._landing_forge_call(a, "read", attestation=adapter_attestation)
            if not core._landing_preflight._same_forge_range(attested_state, preflight.prepared.state):
                raise ValueError("forge range changed while verifying the live review attestation; rerun land-check")
        except ValueError as exc:
            if signal.startswith(_STATUS_PREFIX):
                return gate.hold("signal-status", status_refresh(core, preflight.replay))
            return gate.hold("forge-attestation", f"hold landing; {exc}")
    return signal, attestation, adapter_attestation


def status_digest(core, review):
    metadata = {"host_id", "idempotency_key", "skill_version", "exact_run", "ref_identity", "ref_shadow"}
    return core._landing_fingerprint({key: value for key, value in review.items() if key not in metadata})


def valid_status(core, evidence, review, head):
    statuses = evidence.get("statuses")
    if not isinstance(statuses, list) or review.get("role") != "reviewer":
        return False
    for status in statuses:
        if not isinstance(status, dict) or not isinstance(status.get("context"), str):
            return False
        if status["context"] != evidence["signal"].removeprefix("status:"):
            continue
        return (status.get("head") == head == review.get("head") and status.get("state") == "success"
                and status.get("producer") == evidence.get("posted_by")
                and core._runs.same(status.get("run_id"), review.get("run_id"))
                and review.get("family") and review.get("relation") == "cross-family"
                and status.get("description") == "v1 review=" + status_digest(core, review))
    return False
