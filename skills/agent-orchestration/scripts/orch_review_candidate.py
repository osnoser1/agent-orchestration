"""Bind an immutable, fully reviewed Git tree to its immediate commit."""

import hashlib
import subprocess
import tempfile


def _candidate_object(stream, oid, kind):
    actual, object_type, size = stream.readline().split()
    if (actual, object_type) != (oid, kind):
        raise ValueError("unexpected candidate object")
    remaining = int(size)
    digest = hashlib.sha256()
    content = bytearray()
    while remaining:
        chunk = stream.read(min(remaining, 65536))
        if not chunk:
            raise ValueError("truncated candidate object")
        if kind == b"commit":
            content.extend(chunk)
        else:
            digest.update(chunk)
        remaining -= len(chunk)
    if stream.read(1) != b"\n":
        raise ValueError("missing candidate object delimiter")
    return bytes(content) if kind == b"commit" else digest.digest()


def _candidate_digest(stream, entries, base, target, committed):
    tree, parent = target, None
    if committed:
        commit = _candidate_object(stream, target.encode(), b"commit")
        header = commit.partition(b"\n\n")[0].splitlines()
        tree = header[0].removeprefix(b"tree ").decode("ascii")
        parents = [line[7:] for line in header if line.startswith(b"parent ")]
        if len(parents) != 1:
            raise _ParentCountError
        parent = parents[0].decode("ascii")
    digest = hashlib.sha256(f"{base}\0{tree}\0".encode())
    for path, mode, oid in entries:
        # Deletions use the zero object ID. Gitlinks name commits outside this object store.
        content = (hashlib.sha256(oid).digest() if mode in (b"000000", b"160000")
                   else _candidate_object(stream, oid, b"blob"))
        digest.update(path + b"\0" + mode + content)
    return tree, parent, digest.hexdigest()


def _manifest(root, base, target, *, committed=False):
    """Hash raw paths and modes from Git, streaming changed blobs in one batch."""
    git = ["git", "--no-replace-objects"]
    raw = subprocess.run([*git, "diff-tree", "--raw", "-r", "-z", "--no-abbrev", "--no-renames",
                          "--ignore-submodules=none", base, target, "--"],
                         cwd=root, capture_output=True, check=True).stdout
    fields = raw.removesuffix(b"\0").split(b"\0") if raw else []
    if len(fields) % 2:
        raise ValueError("incomplete candidate diff")
    entries = []
    # A file of object IDs avoids pipe deadlock when the diff spans many paths.
    with tempfile.TemporaryFile() as requests:
        if committed:
            requests.write(target.encode() + b"\n")
        for header, path in zip(fields[::2], fields[1::2]):
            _, mode, _, oid, _ = header.split()
            entries.append((path, mode, oid))
            if mode not in (b"000000", b"160000"):
                requests.write(oid + b"\n")
        requests.seek(0)
        with subprocess.Popen([*git, "cat-file", "--batch"], cwd=root, stdin=requests,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
            result = _candidate_digest(proc.stdout, entries, base, target, committed)
            if proc.stdout.read(1) or proc.wait():
                raise ValueError("invalid candidate batch")
            return result


def is_tree(core, root, oid):
    return (oid and core.COMMIT_SHA.fullmatch(oid.lower())
            and core._git(root, "--no-replace-objects", "cat-file", "-t", oid.lower()) == (0, "tree\n"))


def brief_diff(core, a, root):
    if not is_tree(core, root, a.head):
        return None
    base = core._review_commit(root, a.base) if a.base != "HEAD" else None
    if not base:
        command = core._orch_command(a, "review-round", "--brief", "--ref", a.ref, "--head", a.head,
                                     preserve=("repo", "repo_dir", "assets"))
        raise ValueError(f'pass the merge base with {command} --base "$REVIEW_BASE"')
    return core.shlex.join(("git", "-C", root, "--no-replace-objects", "diff", base, a.head.lower(),
                            "--no-ext-diff", "--no-textconv", "--ignore-submodules=none", "--"))


def capture(core, a, root, base, result, counts):
    tree = a.head.lower()
    if not is_tree(core, root, tree):
        return None
    if (result != "clean" or counts or a.dirty or a.delta_from is not None or a.resolves
            or a.rebase_from is not None or a.merge_from is not None):
        raise ValueError("use a tree SHA only for a full clean review; otherwise commit and rerun "
                         "review-round with --head COMMIT_SHA")
    evidence = core._sibling_module("orch_review_inputs").review_evidence(core, a.evidence, a.report)
    return {"base": base, "head": tree, "dirty": True, "candidate_sha256": None, "evidence": evidence}


def bind_proof(core, root, record, previous):
    """Bind only a new candidate under the review lock. Repeat checks compare the immutable range and evidence."""
    if previous:
        if not previous.get("candidate_parent") or not previous.get("candidate_sha256"):
            raise ValueError("review the committed range with a new reviewer turn ID")
        record["candidate_sha256"] = previous["candidate_sha256"]
        return
    tree = record["head"]
    try:
        _, _, digest = _manifest(root, record["base"], tree)
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        raise ValueError("restore the reviewed tree and blobs and rerun review-round") from exc
    parent = core._review_commit(root, "HEAD")
    if not parent or core._git(root, "--no-replace-objects", "write-tree") != (0, tree + "\n"):
        raise ValueError("stage the reviewed tree and rerun review-round, or review the committed range")
    record.update(candidate_parent=parent, candidate_sha256=digest)


class _ParentCountError(ValueError):
    pass


def _commit_command(core, root, tree):
    cd = core.shlex.join(("cd", root))
    return f'({cd} && test "$(git write-tree)" = {tree} && git commit)'


def commit_action(core, a, root, row):
    explicit = ("--repo-name", a.repo) if a.repo else ()
    command = core._orch_command(a, "land-check", "--ref", row["ref"], "--repo", root, *explicit,
                                 preserve=("assets", "catalog", "ledger"))
    return f'{_commit_command(core, root, row["head"])} && {command} --risk "$REVIEW_RISK"'


def pending_action(core, a, root, rows, base, head):
    if not rows or not (row := rows[-1]).get("candidate_sha256"):
        return None
    if (row.get("base") != base or row.get("candidate_parent") != head or not core._review_row_shape(row)
            or core._review_commit(root, "HEAD") != head):
        return None
    diff = ("--no-replace-objects", "diff", "--cached", "--quiet", "--ignore-submodules=none")
    if core._git(root, *diff, head, "--")[0] == 1 and core._git(root, *diff, row["head"], "--")[0] == 0:
        retry = core._land_check_command(a, "--repo", root, omit=("repo", "base", "head"))
        return f'{_commit_command(core, root, row["head"])} && {retry}'
    return None


def _mismatch(core, row, base, head, tree, parent, digest):
    if row.get("base") != base:
        return "review base differs from the landing base"
    if not row.get("candidate_parent"):
        return "missing candidate parent proof; review the committed range"
    if row.get("candidate_parent") == head:
        return "recorded at the landing head instead of its parent"
    if row.get("candidate_parent") != parent:
        return "commit parent differs from the reviewed checkout HEAD"
    if row.get("head") != tree:
        return "committed tree differs from the reviewed tree"
    if row.get("candidate_sha256") != digest:
        return "content digest differs from the review"
    if (row.get("dirty") is not True or row.get("result") != "clean" or row.get("finding_classes")
            or row.get("resolves") or row.get("role") != "reviewer" or row.get("_implementer_run")
            or row.get("cap_decision") or "delta_from" in row or core._has_range_diff(row)):
        return "requires a full clean independent review"
    return None


def bind_candidate(core, root, rows, base, head):
    """Project matching rows for this target only. Never amend the ledger or reuse patch equivalence."""
    bound = list(rows)
    try:
        manifest = _manifest(root, base, head, committed=True)
    except _ParentCountError:
        reason = "expected a single parent for the landing commit"
    except (OSError, ValueError, IndexError, subprocess.CalledProcessError):
        reason = "could not verify committed objects"
    else:
        reason = None
        for i, row in enumerate(rows):
            if row.get("candidate_sha256"):
                reason = _mismatch(core, row, base, head, *manifest)
                if not reason:
                    bound[i] = dict(row, head=head, dirty=False)
    if reason and rows[-1].get("candidate_sha256") and bound == rows:
        print(f"candidate not applied: {reason}")
    return bound
