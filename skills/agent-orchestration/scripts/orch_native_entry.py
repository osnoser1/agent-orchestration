"""Resolve the trusted installed native entry shared by engine adapters."""

import os
from pathlib import Path
import stat
import sys


def trusted_native_entry(native_entry=None):
    entry = Path(native_entry) if native_entry else Path(__file__).resolve().with_name("orch-native")
    if entry.is_absolute():
        try:
            info = entry.lstat()
            if (stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid in (0, os.getuid())
                    and not info.st_mode & 0o022 and os.access(entry, os.X_OK)):
                with entry.open("rb") as binary:
                    if binary.read(4) == (b"\x7fELF" if sys.platform == "linux" else b"\xcf\xfa\xed\xfe"):
                        return entry
        except OSError:
            pass
    return None
