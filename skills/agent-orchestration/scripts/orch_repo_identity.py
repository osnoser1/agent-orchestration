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

    fields = ("base", "head", "delta_from", "old_base", "old_head", "checkout_head")
    rows = [(pos, row) for pos, row in core._ledger.backend(path).iter_entries(strict=strict)
            if (events is None or row.get("event") in events)
            and any(isinstance(value := row.get(field), str) and core.COMMIT_SHA.fullmatch(value) for field in fields)
            and core._refs.shadow_match(row, core._ledger_ref_key(row.get("ref")) == core._ledger_ref_key(ref),
                                        "checkout", row.get("repo"))]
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
    core._refs.checkout_names(names)
    return rows


class IdentityNames(set):
    def __init__(self):
        super().__init__()
        self.inferred = set()


def checkout_identity(core, repo_dir, *, base_tip, aliases, include_inferred=False):
    """Collect the names this checkout declared in its policy history.

    A Repo-name edit after the target can leave unranged findings under the inferred name once the
    head is amended; include_inferred looks those rows up for holds only and never trusts a candidate name.
    """
    import os
    import subprocess

    names = IdentityNames()

    def add(name):
        if isinstance(name, str) and name:
            names.add(core._alias_repo(core._repo_key(name), aliases))

    if not base_tip:
        try:
            add(core._project_options(repo_dir).get("Repo-name"))
        except core._policy_module.PolicyReadError:
            pass
    undeclared = False
    if include_inferred:
        head_policy = core._load_repo_policy(repo_dir, check_fs=False, base_tip=base_tip or "HEAD")
        undeclared = not head_policy["parsed"].get("Repo-name")
    revisions = [base_tip or "HEAD"]
    try:
        log = subprocess.run(["git", "--no-replace-objects", "log", "-G", "Repo-name", "--format=%H %P", *revisions,
                              "--", ".agents/orchestration.md", "AGENTS.md"], cwd=repo_dir,
                             capture_output=True, text=True, check=False, env={**os.environ, "GIT_NO_LAZY_FETCH": "1"})
    except OSError:
        log = None
    if log is not None and log.returncode == 0:
        for commit in set(log.stdout.split()):
            policy = core._load_repo_policy(repo_dir, check_fs=False, base_tip=commit)
            name = policy["parsed"].get("Repo-name")
            add(name)
            undeclared = undeclared or not name
    if include_inferred and base_tip and not undeclared:
        rc, changed = core._git(repo_dir, "--no-replace-objects", "log", "-1", "--format=%H",
                                "-G", "Repo-name", f"{base_tip}..HEAD", "--", ".agents/orchestration.md", "AGENTS.md")
        undeclared = rc == 0 and bool(changed.strip())
    if include_inferred and undeclared:
        from urllib.parse import unquote, urlsplit
        import re

        def infer(raw):
            name = core._repo_key(raw).removesuffix(".git") if raw else ""
            if name and (name in aliases or not core._suspicious_repo(name)):
                names.inferred.add(core._alias_repo(name, aliases))

        def git(*args):
            try:
                return subprocess.run(["git", "--no-replace-objects", *args], cwd=repo_dir,
                                      capture_output=True, text=True, check=False,
                                      env={**os.environ, "GIT_NO_LAZY_FETCH": "1"})
            except OSError:
                return None

        remote = git("config", "--get", "remote.origin.url")
        if remote and remote.returncode == 0:
            raw = remote.stdout.strip()
            try:
                path = urlsplit(raw).path if "://" in raw else re.sub(r"^[^/\\]+?:(?![/\\])", "", raw)
                infer(unquote(path))
            except ValueError:
                pass
        common = git("rev-parse", "--git-common-dir")
        if common and common.returncode == 0:
            path = os.path.realpath(os.path.join(repo_dir, common.stdout.strip()))
            infer(os.path.dirname(path) if os.path.basename(path).startswith(".") else path)
    return names
