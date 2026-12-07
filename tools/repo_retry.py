"""Shell-ready retries for pull request checks."""

import os
import shlex


def check_pr_command(root, default_root, base, body_file, line_warning, default_warning, full):
    args = ["python3", "tools/repo.py", "check-pr", f"--base={base}"]
    body = os.fspath(body_file)
    args.extend([f"--body-file={body}"] if body.startswith("-") else ["--body-file", body])
    if os.path.realpath(root) != os.path.realpath(default_root):
        args.append(f"--root={os.fspath(root)}")
    if line_warning != default_warning:
        args.extend(["--orch-line-warning", str(line_warning)])
    if full:
        args.append("--full")
    return shlex.join(args)


def emit_golden_diff_retry(out, root, default_root, full):
    fetch = shlex.join(["git", "-C", os.fspath(root), "fetch", "origin"])
    args = ["python3", "tools/repo.py", "golden-diff", "--base", "origin/main"]
    if os.path.realpath(root) != os.path.realpath(default_root):
        args.append(f"--root={os.fspath(root)}")
    if full:
        args.append("--full")
    emit_retry(out, "error: 1 problem(s); action: retry against origin/main",
               f"{fetch} && {shlex.join(args)}", ", then run ")


def emit_retry(out, prefix, command, separator=" and rerun "):
    line = f"{prefix}{separator}{command}"
    if len(line) <= 350 and "\n" not in line:
        out(line)
        return
    if len(prefix) + len(" and run the command above") > 350 or "\n" in prefix:
        prefix, _, detail = prefix.partition("; action: ")
        out(f"note: {detail}")
        prefix += "; action: address the details above"
    out(f"rerun: {command}")
    out(f"{prefix} and run the command above")
