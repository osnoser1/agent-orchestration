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
        parent, = (line[7:].decode("ascii") for line in header if line.startswith(b"parent "))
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


def capture(core, a, root, base, result, counts):
    tree = a.head.lower()
    if core._git(root, "--no-replace-objects", "cat-file", "-t", tree) != (0, "tree\n"):
        return None
    if (result != "clean" or counts or a.dirty or a.delta_from is not None or a.resolves
            or a.rebase_from is not None or a.merge_from is not None):
        raise ValueError("use a tree SHA only for a full clean review; otherwise commit and rerun "
                         "review-round with --head COMMIT_SHA")
    evidence = core._sibling_module("orch_review_inputs").review_evidence(core, a.evidence, a.report)
    try:
        _, _, digest = _manifest(root, base, tree)
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        raise ValueError("restore the reviewed tree and blobs and rerun review-round") from exc
    return {"base": base, "head": tree, "dirty": True, "candidate_sha256": digest, "evidence": evidence}


def bind_candidate(core, root, rows, base, head):
    """Project matching rows for this target only. Never amend the ledger or reuse patch equivalence."""
    try:
        tree, parent, digest = _manifest(root, base, head, committed=True)
        bound = list(rows)
        for i, row in enumerate(rows):
            if (row.get("candidate_sha256") != digest or row.get("base") != base or row.get("head") != tree
                    or row.get("checkout_head") != parent or row.get("dirty") is not True
                    or row.get("result") != "clean" or row.get("finding_classes") or row.get("resolves")
                    or row.get("role") != "reviewer" or row.get("_implementer_run") or row.get("cap_decision")
                    or "delta_from" in row or core._has_range_diff(row)):
                continue
            bound[i] = dict(row, head=head, dirty=False)
        return bound
    except (OSError, ValueError, IndexError, subprocess.CalledProcessError):
        return rows
