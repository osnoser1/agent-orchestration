"""Block local user configuration when an external oracle bypasses Python's audit hook."""

import json
import os
import shutil
import sys
import tempfile


def sandbox_program():
    if sys.platform == "linux":
        return shutil.which("bwrap")
    if sys.platform == "darwin":
        return shutil.which("sandbox-exec")
    return None


def oracle_command(binary, args, protected):
    import pwd

    program = sandbox_program()
    if not program:
        raise AssertionError("ORCH_BIN requires bubblewrap on Linux or sandbox-exec on macOS")
    executable = shutil.which(binary)
    if not executable:
        raise AssertionError(f"ORCH_BIN is not an executable: {binary}")

    account_config = os.path.join(pwd.getpwuid(os.getuid()).pw_dir, ".config")
    config_dirs = {account_config, *(os.path.dirname(path) for path in protected
                                    if os.path.basename(path) == "agent-orchestration")}
    roots = set(protected)
    for path in config_dirs:
        roots.update((path, os.path.realpath(path)))
    if sys.platform == "darwin":
        rules = "\n".join(
            f"(deny file-read* file-write* (subpath {json.dumps(path, ensure_ascii=False)}))"
            for path in sorted(roots)
        )
        return [program, "-p", f"(version 1)\n(allow default)\n{rules}", os.path.abspath(executable), *args]

    scratch = os.path.realpath(tempfile.gettempdir())
    command = [program, "--die-with-parent", "--unshare-pid", "--ro-bind", "/", "/", "--bind", scratch, scratch,
               "--dev", "/dev", "--proc", "/proc"]
    # Mask existing roots after granting scratch access. Skip descendants of a mask
    # so bubblewrap does not try to mount anything inside the inaccessible tree.
    masked = []
    for path in sorted(roots):
        if any(path.startswith(parent + os.sep) for parent in masked):
            continue
        if os.path.isdir(path):
            command.extend(("--perms", "000", "--tmpfs", path))
        elif os.path.isfile(path):
            command.extend(("--ro-bind", "/dev/null", path))
        else:
            continue
        masked.append(path)
    return [*command, "--", os.path.abspath(executable), *args]
