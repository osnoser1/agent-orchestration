"""Repository-name equivalence for ledger readers."""


def matches_row(core, row, names, aliases):
    name = core._alias_repo(row.get("repo"), aliases)
    return name in names


def alias_closure(aliases):
    """Resolve chains and assign a deterministic representative to each cycle."""
    result = {}
    for name in aliases:
        path = []
        current = name
        while current in aliases and current not in path and current not in result:
            path.append(current)
            current = aliases[current]
        if current in path:
            current = min(path[path.index(current):])
        else:
            current = result.get(current, current)
        result.update((part, current) for part in path)
    return result


def ref_rows(core, path, ref, names, repo_dir, events, *, strict=False):
    """Expand identity from rows whose full commit IDs exist in this object store."""
    import os
    import subprocess

    rows = [(pos, row) for pos, row in core._ledger_entries(path, strict=strict)
            if (events is None or row.get("event") in events)
            and core._ledger_ref_key(row.get("ref")) == core._ledger_ref_key(ref)]
    fields = ("base", "head", "delta_from", "old_base", "old_head", "checkout_head")
    commits = {value for _, row in rows for field in fields
               if isinstance(value := row.get(field), str) and core.COMMIT_SHA.fullmatch(value)}
    if commits:
        try:
            proc = subprocess.run(["git", "--no-replace-objects", "cat-file", "--batch-check=%(objectname) %(objecttype)"],
                                  cwd=repo_dir, input="".join(f"{value}\n" for value in commits),
                                  capture_output=True, text=True, check=False, env={**os.environ, "GIT_NO_LAZY_FETCH": "1"})
            present = {line.split()[0] for line in proc.stdout.splitlines() if line.endswith(" commit")}
        except OSError:
            present = set()
        for _, row in rows:
            if any(isinstance(value := row.get(field), str) and value in present for field in fields) and isinstance(row.get("repo"), str):
                names.add(core._repo_key(row["repo"]))
    return rows


def checkout_identity(core, repo_dir, *, base_tip, aliases):
    """Collect the names this checkout declared in its policy history."""
    import os
    import subprocess

    names = set()

    def add(name):
        if isinstance(name, str) and name:
            names.add(core._alias_repo(core._repo_key(name), aliases))

    try:
        add(core._project_options(repo_dir).get("Repo-name"))
    except core._policy_module.PolicyReadError:
        pass
    revisions = ["HEAD"] + ([base_tip] if base_tip else [])
    try:
        log = subprocess.run(["git", "--no-replace-objects", "log", "-G", "Repo-name", "--format=%H %P", *revisions,
                              "--", ".agents/orchestration.md", "AGENTS.md"], cwd=repo_dir,
                             capture_output=True, text=True, check=False, env={**os.environ, "GIT_NO_LAZY_FETCH": "1"})
    except OSError:
        log = None
    if log is not None and log.returncode == 0:
        for commit in set(log.stdout.split()):
            policy = core._load_repo_policy(repo_dir, check_fs=False, base_tip=commit)
            add(policy["parsed"].get("Repo-name"))
    return names
