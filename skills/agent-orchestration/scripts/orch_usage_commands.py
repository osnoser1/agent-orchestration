"""Usage telemetry collection, attribution and export."""

import hashlib, json, os
from contextlib import suppress
from functools import lru_cache


USAGE_SOURCE_BYTES = 64 * 1024 * 1024
USAGE_MAX_ROWS = 10000
USAGE_LIVE_SECONDS = 300
CONTEXT_UNKNOWN_WINDOW_RATIO = 0.5


def _quality_claim_rows(core, state_path, event, claims, now, day):
    module = core._usage_module()
    namespace = os.path.realpath(state_path)
    rows = {}
    for key, thread, fields in claims:
        if identity := module.thread_key(thread):
            claim = hashlib.sha256(json.dumps([namespace, event, identity, key, day]).encode()).hexdigest()
            rows[claim] = {"event": event, "ts": now.isoformat(timespec="seconds"),
                           "thread_key": identity, "claim": claim, **fields}
    return rows


def _usage_item_label(core, row):
    matches = list(core._forge_matches(row["ref"]))
    label = row["ref"].strip()
    if len(matches) == 1 and not matches[0]["last"]:
        return "#" + matches[0]["first"]
    if matches or not core.RUN_ID.fullmatch(label) or "/" in label:
        return row["id"]
    return label


def _usage_attribution(core, pdir, source, board, aliases):
    # Preserve the snapshot's explicit role and ref, with Items as the fallback.
    refs, item_refs, roles, repos = {}, {}, {}, {}
    try:
        names = os.listdir(pdir)
    except FileNotFoundError:
        names = []
    for _, path, snapshot_path in core._board_paths(pdir, names):
        if path:
            with suppress(OSError, ValueError):
                plan = core._read_plan(path)
                owner = core._owning_thread(plan, {}, board["thread_id_max_chars"])
                repo = core._plan_repo(plan, board) if plan["span"] else None
                repo = core._alias_repo(core._repo_key(repo), aliases) if repo else None
                if owner:
                    roles.setdefault(owner, set()).add("orchestrator")
                    if repo:
                        repos.setdefault(owner, set()).add(repo)
                for row in core._item_rows(plan):
                    label = _usage_item_label(core, row)
                    for thread in row["threads"]:
                        if label and row["thread_harnesses"].get(thread, source) == source:
                            item_refs.setdefault(thread, set()).add(core._clean_ref(label))
                            if repo:
                                repos.setdefault(thread, set()).add(repo)
        if snapshot_path:
            with suppress(OSError, ValueError):
                snapshot = core._read_snapshot(snapshot_path)
                repo = core._alias_repo(snapshot["repo"], aliases)
                for thread in snapshot["threads"]:
                    tid = thread["id"]
                    if thread.get("harness", source) != source:
                        continue
                    refs.setdefault(tid, set()).add(core._clean_ref(thread["ref"]))
                    roles.setdefault(tid, set()).add(thread["role"])
                    repos.setdefault(tid, set()).add(repo)

    def attribute(thread):
        if not isinstance(thread, str):
            return "unknown", None, None
        role, ref = roles.get(thread, ()), refs.get(thread, item_refs.get(thread, ()))
        repo = repos.get(thread, ())
        return (next(iter(role)) if len(role) == 1 else "unknown",
                next(iter(ref)) if len(ref) == 1 else None,
                next(iter(repo)) if len(repo) == 1 else None)

    return attribute


def _quality_item_owners(core, pdir, board, canonical_repo, ref_repos):
    module = core._usage_module()
    owners = {}
    try:
        names = os.listdir(pdir)
    except FileNotFoundError:
        return {}
    for _, path, snapshot_path in core._board_paths(pdir, names):
        if not path:
            continue
        with suppress(OSError, ValueError):
            plan = core._read_plan(path)
            if not plan["span"]:
                continue
            snapshot = {}
            if snapshot_path:
                with suppress(OSError, ValueError):
                    snapshot = core._read_snapshot(snapshot_path)
            owner = module.thread_key(core._owning_thread(plan, snapshot, board["thread_id_max_chars"]))
            if not owner:
                continue
            forge_repo = core._plan_repo(plan, board)
            repo = canonical_repo(core._repo_key(forge_repo)) if forge_repo else canonical_repo(snapshot.get("repo"))
            for item in core._item_rows(plan):
                scopes = [(repo, core._clean_ref(item["id"]))]
                matches = list(core._forge_matches(item["ref"]))
                if not matches:
                    scopes.append((repo, core._clean_ref(_usage_item_label(core, item))))
                for match in matches:
                    if match["last"]:
                        continue
                    explicit = match["url"] or match["repo"]
                    item_repo = canonical_repo(core._repo_key(explicit)) if explicit else repo
                    number = match["first"]
                    scopes.extend(((item_repo, f"#{number}"), (item_repo, f"PR-{number}")))
                for item_repo, label in scopes:
                    if not item_repo:
                        candidates = ref_repos.get(label, ())
                        if len(candidates) != 1:
                            continue
                        item_repo = next(iter(candidates))
                    owners.setdefault((item_repo, label), set()).add(owner)
    return {scope: next(iter(keys)) for scope, keys in owners.items() if len(keys) == 1}


def _usage_replay(core, a, skip_incomplete):
    command = core._orch_command(
        a, "usage", "--from", a.source, "--map-from", *a.map_from,
        *(("--skip-incomplete",) if skip_incomplete else ()),
        preserve=("sessions", "since", "repo", "assets", "plans_dir", "catalog", "now"),
        executable=("python3", os.path.join(core.HERE, "orch.py")),
    )
    return f'usage_ledger=$(mktemp) && {command} --ledger "$usage_ledger"'


def _usage_project_policy(core, repo):
    root = core._default_repo_dir(repo)
    if not os.path.isdir(root):
        return root, None
    policy = core._load_repo_policy(root, check_fs=False, decode_errors="strict")
    if "Ledger" in policy["invalid_fields"] or policy.get("read_error"):
        return root, None
    return root, policy["parsed"]


def t3_sessions_cmd(core, a):
    from pathlib import Path

    module = core._usage_module()
    help_command = core._orch_command(a, "export-sessions", "--help", executable=("python3", os.path.join(core.HERE, "orch.py")))
    usage_help = core._orch_command(a, "usage", "--help", executable=("python3", os.path.join(core.HERE, "orch.py")))

    def fail(message, recovery):
        print("error: " + message)
        print("error: 1 problem(s); action: " + recovery)
        return 1

    try:
        database = Path(a.state_db).expanduser().resolve()
        if not database.is_file():
            raise OSError
    except (OSError, RuntimeError, ValueError):
        return fail("T3 state database is missing or unreadable", help_command + "  # select a readable --state-db")
    try:
        target = Path(a.out).expanduser()
        resolved = target.resolve()
        if resolved in {database.with_name(database.name + suffix) for suffix in ("", "-shm", "-wal", "-journal")}:
            raise OSError
    except (OSError, RuntimeError, ValueError):
        return fail("output path is invalid or overlaps the T3 state database", help_command + "  # choose another --out file")
    try:
        threads, skipped, total = module.t3_session_export(database)
    except module.UsageError as exc:
        return fail(str(exc), usage_help + "  # use saved T3 thread reads with --map-from t3")
    try:
        assets = core._assets_at(a.assets or core.def_assets())
    except core._AssetsReadError:
        return fail("could not read assets", help_command + "  # select readable --assets")
    limit = core._process_option({}, "session_export_skip_ratio", core._preference(assets, "ledger.session_export_skip_ratio"),
                            module.SESSION_EXPORT_SKIP_RATIO, core._RATIO)
    try:
        core._atomic_text(target, json.dumps({"threads": threads}) + "\n")
    except (OSError, ValueError):
        return fail("could not write the session export", help_command + "  # select a writable --out file")
    summary = f"exported {len(threads)} session reference(s) across {len({row['threadId'] for row in threads})} T3 thread(s)"
    if skipped:
        summary += f"; {skipped} invalid row(s) skipped"
    if skipped / total > limit:
        print("export-sessions: " + summary)
        core._action("supplement the partial export with saved T3 thread reads using --map-from t3")
    else:
        print("ok: " + summary)
    return 0


def _print_bulk_usage(a, *, added, already_recorded, input_duplicates, matched, unknown, counts):
    duplicates = already_recorded if a.map_from else already_recorded + input_duplicates
    summary = [f"{added} recorded", f"{duplicates} already recorded"]
    if a.map_from:
        summary.extend((f"{matched} matched to plan threads", f"{unknown} unknown"))
        if input_duplicates:
            summary.append(f"{input_duplicates} duplicate input row(s) skipped")
    incomplete = counts["files"] and not a.skip_incomplete
    file_label = "incomplete file(s) skipped" if a.skip_incomplete else "incomplete file(s)"
    for key, label in (("live", "live file(s)"), ("files", file_label), ("oversized", "oversized file(s) skipped"),
                       ("invalid", "invalid ID(s)"),
                       ("undated", "without a response timestamp" if a.source == "claude" else "without a terminal timestamp")):
        if counts[key]:
            summary.append(f"{counts[key]} {label}")
    if a.skip_incomplete and counts["files"]:
        summary.append("skipped files may hide ambiguous matches")
    print("usage: " + ", ".join(summary))
    return incomplete


def usage_cmd(core, a):
    ap = a.assets or core.def_assets()
    assets = core._assets_at(ap)
    if core._preference(assets, "ledger.usage_enabled") is not True:
        print("ok: usage telemetry disabled (preferences.ledger.usage_enabled)")
        return 0
    root, policy = _usage_project_policy(core, a.repo)
    if policy is None:
        print("error: 1 problem(s); action: pass a readable checkout with a valid UTF-8 Ledger policy")
        return 1
    project = core._map(policy.get("Ledger"))
    if project.get("usage_enabled") is False:
        print("ok: usage telemetry disabled (repo Ledger policy)")
        return 0

    def bound(key, user, default):
        local = user if core._POSITIVE_INT(user) else default
        return min(local, project.get(key, local))

    source_bytes = bound("usage_source_bytes", core._preference(assets, "ledger.usage_source_bytes"), USAGE_SOURCE_BYTES)
    max_rows = bound("usage_max_rows", core._preference(assets, "ledger.usage_max_rows"), USAGE_MAX_ROWS)
    module = core._usage_module()
    bulk = (a.source == "claude" or a.sessions is not None or a.since is not None or a.map_from is not None
            or a.source == "t3" and a.run_id is None and a.input is not None)

    if a.input:
        settings = core._ledger.backend(a.ledger or core.def_ledger(ap)).settings()
        a.reject_ledger_import = settings.layout == "split" and settings.retention_enabled
    resolve_model = _usage_model_resolver(core, a, ap)
    live_seconds = core._process_option({}, "usage_live_seconds", core._preference(assets, "ledger.usage_live_seconds"),
                                   USAGE_LIVE_SECONDS, core._NONNEGATIVE_INT)
    now = core.get_now(a.now)
    clock = (lambda: now.timestamp()) if a.now else (lambda: core.get_now().timestamp())
    counts = dict(files=0, oversized=0, invalid=0, undated=0, live=0)
    if a.skip_incomplete and not (a.map_from and a.source in module.DIRECTORY_SOURCES):
        core._action("use --skip-incomplete with bulk Claude or Codex --map-from")
        return 1
    try:
        if a.ref:
            a.ref = core._clean_ref(a.ref)
        board = core._board_options(assets, policy)
        aliases = core._repo_aliases(assets)
        attribution = _usage_attribution(core, core._plans_dir(a, ap), a.source, board, aliases)
        mapped_attribution = (_usage_attribution(core, core._plans_dir(a, ap), "t3", board, aliases)
                              if a.map_from and a.source in module.DIRECTORY_SOURCES else None)
        entries = (module.bulk_entries(a, source_bytes, resolve_model, attribution, counts, mapped_attribution,
                                       clock=clock, live_seconds=live_seconds) if bulk
                   else ((module.prepare(a, source_bytes, resolve_model, attribution,
                                         core._log_repo(None, aliases, root) if a.repo else None), False),))
        provider = core._native_usage_provider(assets, a.source, a.input or a.sessions)
        if provider:
            entries = (({**entry, "provider": entry.get("provider", provider)}
                        if "service_tier" in entry else entry, mapped) for entry, mapped in entries)
        added, already_recorded, input_duplicates, matched, unknown, over_limit = core._append_usage(
            a.ledger or core.def_ledger(ap), entries, max_rows, now.isoformat(timespec="seconds"))
    except module.UsageError as exc:
        core._action(str(exc))
        return 1
    except (OSError, ValueError):
        core._action("restore catalog, plans and ledger access, then retry usage")
        return 1
    if bulk:
        incomplete = _print_bulk_usage(
            a, added=added, already_recorded=already_recorded, input_duplicates=input_duplicates,
            matched=matched, unknown=unknown, counts=counts,
        )
    if over_limit and not a.map_from:
        core._action("usage row limit reached; review preferences.ledger.usage_max_rows and repo Ledger policy")
        return 1
    if bulk:
        fixes = []
        if incomplete:
            label = "Claude session" if a.source == "claude" else "Codex rollout"
            fixes.append("incomplete files suppress inferred matches" if a.map_from else f"restore readable {label} JSONL")
        if counts["oversized"]:
            fixes.append("raise preferences.ledger.usage_source_bytes and any lower repo Ledger limit")
        if over_limit:
            fixes.append("review preferences.ledger.usage_max_rows and repo Ledger policy (usage row limit reached)")
        if a.map_from and (fixes or already_recorded):
            reasons = ", ".join(fixes)
            if already_recorded:
                reasons += ("; " if reasons else "") + "already-recorded rows keep their first attribution"
            core._action(f"{reasons}; re-import into a fresh ledger with {_usage_replay(core, a, a.skip_incomplete or incomplete)}")
        else:
            core._action(" and ".join(fixes) + ", then retry usage" if fixes else "none")
        return int(bool(incomplete or over_limit))
    else:
        print("ok: usage recorded" if added else "ok: usage already recorded")
    return 0


def _usage_model_resolver(core, a, assets_path):
    @lru_cache(maxsize=1)
    def catalog_resolver():
        return core._catalog_model_resolver(core.load_catalog_with_local(a.catalog or core.DEF_CATALOG, assets_path))

    @lru_cache(maxsize=None)
    def resolve_model(model):
        resolved, _ = catalog_resolver()(model)
        return resolved or {}

    return resolve_model


def _quality_recapture(core, a, rows, lines):
    sources = {row.get("source") for row in rows if isinstance(row.get("source"), str)}
    defaults = {
        "claude": "--from claude",
        "codex": '--from codex --sessions "${CODEX_HOME:-$HOME/.codex}/sessions"',
        "t3": '--from t3 --input "${AO_USAGE_T3_INPUT:?set AO_USAGE_T3_INPUT to your T3 export}"',
    }
    source = next(iter(sources)) if len(sources) == 1 else None
    command = core._orch_command(a, "usage", preserve=("assets", "catalog", "plans_dir"),
                            executable=("python3", os.path.join(core.HERE, "orch.py")))
    lines.append("note: set -- to reuse the original capture flags, including --map-from when needed")
    if source in defaults:
        lines.append(f'run: if [ "$#" -eq 0 ]; then set -- {defaults[source]}; fi')
    lines.append(f'run: usage_ledger=$(mktemp) && {command} "$@" --ledger "$usage_ledger"')
    return 'recapture in a fresh ledger with the command above, then report on "$usage_ledger"'


def _quality_claim_ledger(core, assets_path, assets, repo):
    if core._preference(assets, "ledger.usage_enabled") is True:
        _, policy = _usage_project_policy(core, repo)
        if policy is not None and core._map(policy.get("Ledger")).get("usage_enabled") is not False:
            return core.def_ledger(assets_path)
    return None
