"""Recovery of ledger segments after a layout change or interrupted cleanup."""

from collections import Counter
import glob
import os
import re
import shlex


def segment_names(path):
    """Ignore conventional backup suffixes even after the original rotates away."""
    invalid = {}
    for kind in (".archive-", ".rollup-"):
        prefix = path + kind
        for name in sorted(glob.glob(glob.escape(prefix) + "*")):
            suffix = name[len(prefix):]
            if re.fullmatch(r"[0-9]{16}", suffix) or suffix.lower().endswith((".bak", ".orig", "~")):
                continue
            digits = suffix.rstrip(".,; ")
            invalid[name] = prefix + digits.zfill(16) if re.fullmatch(r"[0-9]{1,16}", digits) else None
    if not invalid:
        return None
    targets = Counter(invalid.values())
    problems = ["Stop writers and back up the ledger family outside the ledger folder before repairing names"]
    for name, target in invalid.items():
        problems.append(f"Invalid segment name {shlex.quote(name)}")
        if target and targets[target] == 1 and not os.path.lexists(target):
            problems.append(shlex.join(["mv", "-n", "--", name, target]))
        else:
            problems.append("Move backups outside the ledger folder. For a missing segment only, use the "
                            f"backup inventory to recover the original 16-digit suffix of {shlex.quote(name)}")
    return "\n".join(problems)


def matches_span(path, index, suffix):
    """Locate the original span, including separators added after unterminated sources."""
    with open(path + ".rollup-" + index["through"], "rb") as data, open(path + suffix, "rb") as source:
        for key, stamp in index["sources"].items():
            if not isinstance(stamp, list) or len(stamp) < 4 or not isinstance(stamp[2], int) or stamp[2] < 0:
                raise OSError("invalid ledger rollup source stamp")
            size = stamp[2]
            if key == suffix:
                if os.fstat(source.fileno()).st_size != size:
                    return False
                while size:
                    block = source.read(min(size, 256 * 1024))
                    if not block or data.read(len(block)) != block:
                        return False
                    size -= len(block)
                return True
            if size:
                data.seek(size - 1, os.SEEK_CUR)
                if data.read(1) != b"\n" and data.read(1) != b"\n":
                    raise OSError("restore the published rollup before deleting sources")
    raise OSError("invalid ledger rollup source")
