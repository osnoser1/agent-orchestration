"""Conversation and production gate decisions."""

import fnmatch
import os
import posixpath


CONVERSATION_RULES = ("owner-steers", "other-repo", "stacked", "phases", "children", "hours")


SURFACE_RULES = (*CONVERSATION_RULES, "bounded-work", "harness")


def _rule_surface(rule):
    return "conversation" if rule in CONVERSATION_RULES else "subagent"


def surface_cmd(core, a):
    core._begin(a)
    if a.phases < 0 or a.children < 0 or not 0 <= a.expected_hours < float("inf"):
        core._action("pass non-negative counts and finite expected hours")
        return 1
    if a.repo is not None and not core._typed_process_field("Repo-name", a.repo):
        core._action("pass a canonical repository name or alias with --repo")
        return 1
    root = core._default_repo_dir()
    assets = core._assets_at(a.assets or core.def_assets())
    loaded = core._load_repo_policy(root, check_fs=False, decode_errors="strict")
    policy = loaded["parsed"]
    if loaded.get("read_error") or "Surface" in loaded["invalid_fields"]:
        core._action("repair the repository's surface policy and rerun surface")
        return 1
    project = core._map(policy.get("Surface"))
    options = {key: core._process_option(project, key, value, core.SURFACE_DEFAULTS[key], core._PROCESS_MAPS["Surface"][key])
               for key, value in core._surface_preferences(assets).items()}
    aliases = {alias.casefold(): name.casefold() for alias, name in core._repo_aliases(assets).items()}
    current = core._log_repo(None, {}, root) if a.repo else None
    if a.repo and current is None:
        print("note: current repository name is unknown; set Repo-name to enable comparison")
    other_repo = bool(a.repo and current and core._alias_repo(a.repo.casefold(), aliases)
                      != core._alias_repo(current.casefold(), aliases))
    triggers = (
        a.owner_steers and options["orchestrator_on_owner_steers"],
        other_repo and options["orchestrator_on_other_repo"],
        a.stacked and options["orchestrator_on_stacked"],
        a.phases >= options["orchestrator_min_phases"],
        a.children >= options["orchestrator_min_children"],
        a.expected_hours >= options["orchestrator_min_hours"],
    )
    rule = ("harness" if a.no_conversations else
            next((rule for rule, fires in zip(CONVERSATION_RULES, triggers) if fires), "bounded-work"))
    surface = _rule_surface(rule)
    print(f"surface: {surface}")
    print("role: orchestrator" if surface == "conversation" else "role: worker")
    print(f"rule: {rule}")
    gate = core._Gate(a, "surface", a.repo, assets=assets, root=root)
    gate.inputs = {"rules": triggers, "policy": policy.get("Conversations"),
                   "preference": core._preference(assets, "new_conversations")}
    if surface == "subagent":
        gate.passed()
        core._action("delegate as subagent")
        return 0
    if not a.approved and (core._preference(assets, "new_conversations") != "allow"
                           or policy.get("Conversations", "allow") != "allow"
                           or "Conversations" in loaded["invalid_fields"]):
        return gate.hold("conversation-approval", "ask the owner to authorize a new orchestrator conversation; then rerun surface with --approved")
    gate.passed(manual="override" if a.approved else None)
    core._action("launch orchestrator conversation via orch.py launch <spec>")
    return 0


def _is_production_target(target, patterns):
    target = posixpath.normpath(target.replace("\\", "/"))
    for raw in patterns:
        pattern = posixpath.normpath(raw.replace("\\", "/"))
        if "/" in pattern and fnmatch.fnmatchcase(target, pattern):
            return True
        if "/" not in pattern and "/" not in target:
            if fnmatch.fnmatchcase(target.rstrip(".").lower(), pattern.rstrip(".").lower()):
                return True
    return False


def _landed_revision(core, root, revision, selected_remote):
    rc, inside = core._git(root, "rev-parse", "--is-inside-work-tree")
    if rc or inside.strip() != "true":
        return "pass a Git checkout containing the landed commit with --repo"
    rc, output = core._git(root, "remote")
    remotes = output.splitlines() if rc == 0 else []
    if not remotes:
        return f"remote {selected_remote!r} unavailable; run git remote -v, then add it with git remote add <name> <url> or rerun the same prod-check with --remote <name>"
    remote = selected_remote if selected_remote is not None else "origin"
    remote_list = ", ".join(core.shlex.quote(name) for name in remotes)
    if not isinstance(remote, str) or remote not in remotes:
        return f"remote {remote!r} unavailable; remotes: {remote_list}; run git remote -v, then rerun the same prod-check with --remote <name>"
    shown = core.shlex.quote(remote)
    prefix = f"refs/remotes/{remote}/"
    rc, ref = core._git(root, "symbolic-ref", "--quiet", prefix + "HEAD")
    ref = ref.strip()
    if not rc and ref.startswith(prefix) and ref != prefix + "HEAD":
        rc, tip = core._git(root, "--no-replace-objects", "rev-parse", "--verify", ref + "^{commit}")
    else:
        rc, tip = 1, ""
    if rc or not core.COMMIT_SHA.fullmatch(tip.strip()):
        fetch_rc, fetch_specs = core._git(root, "config", "--get-all", f"remote.{remote}.fetch")
        single_branch = not fetch_rc and bool(fetch_specs.strip()) and not any(
            "*" in spec.partition(":")[0] for spec in fetch_specs.splitlines())
        if single_branch:
            return (f"remotes: {remote_list}; run git remote set-branches --add {shown} '*' && git fetch {shown}, "
                    f"then git remote set-head {shown} --auto; rerun the same prod-check with --remote {shown}")
        return f"remotes: {remote_list}; run git remote set-head {shown} --auto; rerun the same prod-check with --remote {shown}"
    commit = core._review_commit(root, revision)
    if commit and core._git(root, "--no-replace-objects", "merge-base", "--is-ancestor", commit, tip.strip())[0] == 0:
        return None
    rc, shallow = core._git(root, "rev-parse", "--is-shallow-repository")
    if not rc and shallow.strip() == "true":
        return "run git fetch --unshallow (or deepen the clone), then rerun with --revision set to the commit that landed on the default branch"
    return f"run git fetch {shown}, then rerun with --revision set to the commit that landed on the default branch"


def prod_check_cmd(core, a):
    core._begin(a)
    repo_dir = os.path.expanduser(a.repo) if a.repo is not None else core._default_repo_dir()
    gate = core._Gate(a, "prod-check", a.target, root=repo_dir)
    if not os.path.isdir(repo_dir):
        return gate.hold("checkout-unreadable", "hold production changes; pass an existing checkout with --repo")
    incident = (a.active_incident or "").strip()
    if a.active_incident is not None and not incident:
        core._action("provide the active incident ID with --active-incident or omit the flag")
        return 1
    until = core._ts({"ts": a.observation_until}, require_offset=True)
    if a.observation_until is not None and not until:
        core._action("pass an ISO timestamp with a UTC offset to --observation-until")
        return 1
    repo_dir, loaded = core._policy_module._selected_repo_policy(core, repo_dir, check_fs=False)
    gate.root = repo_dir
    policy = {k: v for k, v in loaded["parsed"].items() if v is not None}
    if loaded["errors"]:
        return gate.hold("prod-policy", "repair repo policy with "
                         f"{core._orch_command(a, 'policy', '--check', '--repo-dir', repo_dir)} before classifying this target")
    gate.inputs = {"policy": policy.get("Prod", [])}
    if not _is_production_target(a.target, policy.get("Prod", [])):
        gate.passed()
        core._action("apply the repository workflow for this target")
        return 0
    assets = core._assets_at(core._opt_str(a, "assets") or core.def_assets())
    mode = core._process_choice(policy, "Prod-changes", core._preference(assets, "prod_changes"), "delegate")
    window_override = core._process_choice(policy, "Prod-window-override", core._preference(assets, "prod_window_override"), "ask")
    now = core.get_now(core._opt_str(a, "now"))
    gate.now, gate.assets = now, assets
    gate.inputs.update(mode=mode, window_override=window_override, landed=a.landed,
                       inside_window=bool(until and now < until), incident=incident, until=a.observation_until)
    gate.grants = {reason: True for reason, enabled in (
        ("exception", a.plan_exception), ("override", a.window_approved or a.change_approved)) if enabled}
    if not (a.landed or a.plan_exception or incident):
        return gate.hold("pending-land", "wait for the carrying PR to land or record an explicit plan exception")
    if a.landed:
        choices = ((getattr(a, "remote", None), "--remote"), (policy.get("Prod-remote"), "Prod-remote"),
                   (core._preference(assets, "prod_remote"), "preferences.prod_remote"), ("origin", "default"))
        selected_remote, source = next((value, source) for value, source in choices if value is not None)
        print(f"remote: {selected_remote} (source: {source})")
        if action := _landed_revision(core, repo_dir, getattr(a, "revision", "HEAD"), selected_remote):
            return gate.hold("landed-unverified", action)
    if until and now < until and window_override == "ask" and not a.window_approved:
        return gate.hold("observation-window",
                         f"observe until {until.isoformat(timespec='seconds')} or ask the owner to shorten the window")
    if mode == "ask" and not a.change_approved:
        return gate.hold("prod-approval", "ask the owner to authorize the production change")
    gate.passed()
    if mode == "direct-on-incident" and incident:
        core._action(f"act directly within incident {core._clean_ref(incident)} and log the change")
    else:
        core._action("delegate with production scope, rollback, and required evidence")
    return 0
