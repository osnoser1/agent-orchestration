"""Diff scope checks and implementation receipts."""

import fnmatch
import os


MANIFEST_GLOBS = (
    "package.json", "bun.lock*", "package-lock.json", "pnpm-lock.yaml", "yarn.lock", "pyproject.toml",
    "requirements*.txt", "uv.lock", "go.mod", "go.sum", "Cargo.toml", "Cargo.lock", "Gemfile*", "composer.*",
)
STRAY_GLOBS = ("*.orig", "*.rej", "*.log", ".DS_Store", "*.tmp", "*.bak")
STRAY_DIRS = ("scratch", "tmp")
STRAY_TOP = 5  # largest files named when only the size budget is exceeded


def _scope_fail(core, msg):
    print(f"error: {msg}")
    core._action("fix the --base or --repo argument and rerun scope")
    return 1


def _scope_route(core, a, root):
    if not core._opt_str(a, "task"):
        return None
    if a.role is None or a.risk is None:
        core._action("pass --role and --risk with --task")
        return 1
    if (a.task, a.role, a.risk) != ("implementation", "orchestrator", "high"):
        return None
    ap = core._opt_str(a, "assets") or core.def_assets()
    assets = core._assets_at(ap)
    loaded = core._load_repo_policy(core._default_repo_dir(root), check_fs=False, decode_errors="strict")
    if loaded.get("read_error") or "Surface" in loaded["invalid_fields"]:
        core._action("repair the repository's surface policy and rerun scope")
        return 1
    policy = loaded["parsed"]
    if not core._process_option(core._map(policy.get("Surface")), "delegate_high_risk",
                           core._preference(assets, "surface.delegate_high_risk"), core.SURFACE_DEFAULTS["delegate_high_risk"], core._BOOL):
        return None
    if not all(value and value.strip() and value.isprintable() for value in (a.outcome, a.stop)):
        core._action("pass a one-line --outcome and --stop criterion for the implementation brief")
        return 1
    print(f"Outcome: {a.outcome.strip()}\nStop criterion: {a.stop.strip()}")
    print(f"OWNER_LANGUAGE: {core._owner_language(assets, policy, None)}")
    if implement := policy.get("Implement"):
        print(f"Implement: {implement}")
    print("Review: return the committed range, effective author setting and verification evidence")
    if review := policy.get("Review"):
        print(f"Review policy: {review}")
    print(f"Supervision: handle completion in the delivery turn; tick every {core._tick_options(assets, policy)['interval']} min if needed")
    core._action("select --role implementer and dispatch the worker with this brief")
    return 0


def _committed_scope_command(core, a, repo_dir, ref, base, head, *, author="AUTHOR"):
    command = core._orch_command(a, "scope", "--repo", repo_dir, "--base", base, "--head", head,
                                 "--ref", ref, preserve=("assets", "catalog", "ledger"))
    return command + f' --author "${author}" --author-role "${author}_ROLE"'


def _scope_receipts(core, path, repo, ref, aliases, legacy, *, events=("implementation",), ref_key=None):
    expected = ref_key(core, ref) if ref_key else ref
    scope = core._refs.active_scope()
    entries = scope.entries if scope and scope.complete else core._ledger.backend(path).iter_entries(strict=True)
    for _, row in entries:
        if row.get("event") not in events or not core._repo_identity.matches_row(core, row, {repo}, aliases):
            continue
        label = row.get("ref")
        actual = ref_key(core, label) if ref_key else (core._ledger_ref_key(label) if legacy else label)
        if core._refs.shadow_match(row, actual == expected, "scope", repo, aliases=aliases):
            yield {**row, "ref": ref} if legacy or ref_key else row


def _unique_scope_receipt(rows):
    def evidence(row):
        return {key: value for key, value in row.items() if key not in ("ref_identity", "ref_shadow")}

    if rows and any(evidence(row) != evidence(rows[0]) for row in rows):
        raise ValueError("reconcile conflicting scope author receipts for the current range")
    return rows[0] if rows else {}


def _implementation_receipt(core, path, repo, ref, aliases, base, head, *, legacy=False, ref_key=None):
    rows = [row for row in _scope_receipts(core, path, repo, ref, aliases, legacy, ref_key=ref_key)
            if (row.get("base"), row.get("head")) == (base, head)]
    return _unique_scope_receipt(rows)


def _implementation_receipts(core, path, repo, ref, aliases, *, legacy=False, ref_key=None):
    by_range = {}
    for row in _scope_receipts(core, path, repo, ref, aliases, legacy, ref_key=ref_key):
        base, head = row.get("base"), row.get("head")
        if isinstance(base, str) and isinstance(head, str):
            by_range.setdefault((base, head), []).append(row)

    def author_for(base, head):
        return _unique_scope_receipt(by_range.get((base, head), ()))

    return author_for


def _scope_author(core, a, root, base, head):
    ap = core._opt_str(a, "assets") or core.def_assets()
    catalog = core.load_catalog_with_local(core._opt_str(a, "catalog") or core.DEF_CATALOG, ap)
    aliases = core._repo_aliases(core._assets_at(ap))
    repo = core._log_repo(None, aliases, root)
    effective = core._parse_pme(a.author, allow_slash=True)
    model = core.resolve_implementer(catalog, effective[1]) if effective else None
    if not model or not repo or not a.ref or not a.author_role or not head:
        raise ValueError("pass --ref, --author P:M@E and --author-role from the effective author of the committed range")
    if not core.review_family(model):
        raise ValueError(f"set a non-empty family for {model['id']} in the catalog and rerun scope")
    ref = core._review_checkout_ref(root, a.ref)
    path = core._opt_str(a, "ledger") or core.def_ledger(ap)
    row = {"event": "implementation", "repo": repo, "ref": ref, "base": base, "head": head,
           "role": a.author_role, "provider": effective[0], "model": model["id"],
           "effort": effective[2], "family": core.review_family(model)}
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with core._file_lock(os.path.realpath(path) + ".reviews.lock"):
        previous = _implementation_receipt(core, path, repo, ref, aliases, base, head)
        if previous and any(previous.get(key) != value for key, value in row.items()):
            raise ValueError("use the original effective author for this range or reconcile its scope receipt")
        if not previous:
            core._append_ledger(path, {**row, "ts": core.get_now(core._opt_str(a, "now")).isoformat(timespec="seconds")})
    print(f"implementation receipt: {ref} {base}..{head}; {row['role']} {row['family']}")


def scope_cmd(core, a):
    core._begin(a)
    root = core._opt_str(a, "repo") or os.getcwd()
    base = core._opt_str(a, "base")
    if (route := _scope_route(core, a, root)) is not None:
        return route
    max_files, max_lines = core._opt_int(a, "max_files"), core._opt_int(a, "max_lines")
    expect = [e for e in (getattr(a, "expect", None) or []) if isinstance(e, str)]
    rc, out = core._git(root, "rev-parse", "--is-inside-work-tree")
    if rc != 0 or out.strip() != "true":
        print("error: not a git repository" if rc != 127 else "error: git not found")
        print("action: run scope inside the target repo" if rc != 127 else "action: install git, then rerun scope")
        return 1
    selected_head = core._opt_str(a, "head")
    head = core._review_commit(root, selected_head if selected_head is not None else "HEAD")
    if selected_head is not None and (not head or not core.COMMIT_SHA.fullmatch(selected_head.lower())):
        core._action("pass --head with a full commit SHA available in the repository and rerun scope")
        return 1
    rc, mb = core._git(root, "--no-replace-objects", "merge-base", "--", base, head or "HEAD")
    mb = mb.strip()
    if rc != 0 or not mb:
        return _scope_fail(core, f"cannot find a merge-base with {base} (run: git fetch origin; on a shallow clone run: git fetch --unshallow)")
    if any(core._opt_str(a, key) is not None for key in ("author", "author_role", "ref")):
        try:
            if selected_head is None:
                rc, status = core._git(root, "status", "--porcelain=v1", "--untracked-files=no")
                if rc or status:
                    raise ValueError("record the implementation receipt from a clean tracked tree")
            _scope_author(core, a, root, mb, head)
        except (OSError, UnicodeError):
            core._action("restore access to the implementation ledger")
            return 1
        except ValueError as exc:
            core._action(str(exc))
            return 1
    committed = (head,) if selected_head is not None else ()
    rc, num = core._git(root, "--no-replace-objects", "diff", "--numstat", "-z", "-M", mb, *committed, "--")
    if rc != 0:
        return _scope_fail(core, f"git diff against merge-base {mb[:7]} failed: {num.strip() or 'no output'}")
    new = ""
    if selected_head is None:
        rc, new = core._git(root, "ls-files", "--others", "--exclude-standard", "-z")
        if rc != 0:
            return _scope_fail(core, f"git ls-files failed: {new.strip() or 'no output'}")
    changed = {}  # path -> changed lines
    toks, i = num.split("\0"), 0
    while i < len(toks):
        added, _, rest = toks[i].partition("\t")
        deleted, _, path = rest.partition("\t")
        i += 1
        if not rest:
            continue
        if not path:  # rename record: "added<TAB>deleted<TAB>" NUL old NUL new
            path, i = toks[i + 1], i + 2
        changed[path] = (int(added) + int(deleted)) if added.isdigit() and deleted.isdigit() else 0  # binary: 0 lines
    for path in (r for r in new.split("\0") if r):
        try:
            with open(os.path.join(root, path), "rb") as fh:
                data = fh.read()
            changed[path] = 0 if b"\0" in data else data.count(b"\n") + (1 if data and not data.endswith(b"\n") else 0)
        except OSError:
            changed[path] = 0
    return _report_scope(core, base, mb, max_files, max_lines, expect, changed, selected_head or "HEAD")


def _report_scope(core, base, mb, max_files, max_lines, expect, changed, head):
    files, lines = len(changed), sum(changed.values())
    manifests = sorted(p for p in changed if any(fnmatch.fnmatchcase(os.path.basename(p), g) for g in MANIFEST_GLOBS))
    patterns = [core._glob_re(g) for g in expect]
    outside = sorted(p for p in changed if patterns and not any(r.match(p) for r in patterns))
    stray = sorted(
        p for p in changed
        if any(fnmatch.fnmatchcase(os.path.basename(p), g) for g in STRAY_GLOBS) or set(p.split("/")[:-1]) & set(STRAY_DIRS)
    )
    core._detail(f"base: {mb[:7]} (merge-base of {base} and {head})")
    core._detail(f"files: {files}" + (f"/{max_files}" if max_files is not None else ""))
    core._detail(f"lines: {lines}" + (f"/{max_lines}" if max_lines is not None else ""))
    core._detail("manifests/lockfiles: " + (", ".join(manifests) or "none"))
    if patterns:
        core._detail("outside --expect: " + (", ".join(outside) or "none"))
    core._detail("stray: " + (", ".join(stray) or "none"))
    over = []
    if max_files is not None and files > max_files:
        over.append(f"files {files}>{max_files}")
    if max_lines is not None and lines > max_lines:
        over.append(f"lines {lines}>{max_lines}")
    flagged = sorted(set(manifests) | set(outside) | set(stray))
    if over and not flagged:
        flagged = sorted(changed, key=lambda p: (-changed[p], p))[:STRAY_TOP]
    if not flagged and not over:
        core._action("ok")
        return 0
    shown = flagged
    if not core._FULL:  # compact: say why each file is flagged
        why = {p: [] for p in flagged}
        for label, group in (("manifest", manifests), ("outside", outside), ("stray", stray)):
            for p in group:
                why[p].append(label)
        shown = [f"{p} ({', '.join(why[p])})" if why[p] else f"{p} (largest)" for p in flagged]
    core._action(
        "trim: ask the implementer to justify or drop: " + ", ".join(core._capped(shown, 5))  # labeled names are long: 5 keep the line short
        + (f"; over budget: {', '.join(over)}" if over else "")
    )
    return 0
