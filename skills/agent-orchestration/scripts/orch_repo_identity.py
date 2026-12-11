"""Repository-name equivalence for ledger readers."""


class IdentityNames(set):
    def __init__(self):
        super().__init__()
        self.inferred = set()


def matches_row(core, row, names, aliases):
    name = core._alias_repo(row.get("repo"), aliases)
    return name in names or (not row.get("checkout_head") and name in getattr(names, "inferred", ()))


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


def checkout_identity(core, repo_dir, *, explicit, base_tip, item, aliases):
    """Collect declared and inferred names without using them to choose the primary."""
    from urllib.parse import unquote, urlsplit
    import os
    import re
    import subprocess

    names = IdentityNames()

    def add(name):
        if isinstance(name, str) and name:
            names.add(core._alias_repo(core._repo_key(name), aliases))

    def infer(name):
        name = core._repo_key(name).removesuffix(".git") if name else ""
        if name and (name in aliases or not core._suspicious_repo(name)):
            names.inferred.add(core._alias_repo(name, aliases))

    try:
        add(core._project_options(repo_dir).get("Repo-name"))
    except core._policy_module.PolicyReadError:
        pass
    if item is not None:
        infer(item.repo.rsplit("/", 1)[-1])
    rc, remote = core._git(repo_dir, "config", "--get", "remote.origin.url")
    if rc == 0:
        raw = remote.strip()
        try:
            path = urlsplit(raw).path if "://" in raw else re.sub(r"^[^/\\]+?:(?![/\\])", "", raw)
            infer(unquote(path))
        except ValueError:
            pass
    rc, common = core._git(repo_dir, "rev-parse", "--git-common-dir")
    if rc == 0:
        path = os.path.realpath(os.path.join(repo_dir, common.strip()))
        infer(os.path.dirname(path) if os.path.basename(path).startswith(".") else path)
    revisions = ["HEAD"] + ([base_tip] if base_tip else [])
    try:
        log = subprocess.run(["git", "log", "-G", "Repo-name", "--format=%H %P", *revisions,
                              "--", ".agents/orchestration.md", "AGENTS.md"], cwd=repo_dir,
                             capture_output=True, text=True, check=False, env={**os.environ, "GIT_NO_LAZY_FETCH": "1"})
    except OSError:
        log = None
    if log is not None and log.returncode == 0:
        for commit in set(log.stdout.split()):
            policy = core._load_repo_policy(repo_dir, check_fs=False, base_tip=commit)
            add(policy["parsed"].get("Repo-name"))
    return names
