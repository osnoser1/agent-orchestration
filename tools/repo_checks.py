"""Repository-wide validation and check output."""

import ast
import io
import tokenize
import json
import subprocess
import sys
import os
import re
import shlex
from pathlib import Path
from .repo_common import ORCH_SCRIPTS, REPO_ROOT, SKILL_PATH, Report, list_md, sh
from .repo_markdown import (
    check_budgets,
    check_changelog_pointers,
    check_cli,
    check_done_when,
    check_harnesses,
    check_knobs,
    check_leaks,
    check_links,
    check_models,
    check_pinned,
    check_pointers,
    check_private_terms,
)
from .repo_added_comments import check_added_comments
from .repo_gate_imports import check_gate_imports, has_gate_sources
from .repo_hot_path import check_hot_path
from .repo_lint import LIMITS, limits_for, line_count, load_config
from .repo_suite_cpu import check_suite_cpu
from .repo_versions import check_base, check_versions


# This keeps the declarations in sync and catches syntax drift where feature_version
# enforces it. The Python 3.10 CI job compiles the helpers with the actual floor.
PYTHON_FLOOR = (3, 10)
_PYTHON_FLOOR_TEXT = ".".join(map(str, PYTHON_FLOOR)) + "+"
_ORCH_CLI = ORCH_SCRIPTS + "orch_cli.py"
_CI_WEIGHT_REFRESH = ("after a full validate run, refresh weights with python3 -I tools/performance.py "
                      "--record-weights-from-ci <run-id of a green full validate run for this commit>")


_RUN_FIELDS = {"run_id", "worker_run", "author_run_id", "runId", "childRunId", "complete_event", "run", "implementer_run", "resolves"}


def _raw_run(node, aliases):
    if isinstance(node, ast.Name):
        return node.id in _RUN_FIELDS or node.id in aliases
    if isinstance(node, ast.Attribute):
        return node.attr in _RUN_FIELDS
    if isinstance(node, (ast.Tuple, ast.List)):
        return any(_raw_run(item, aliases) for item in node.elts)
    if isinstance(node, ast.Subscript):
        field = node.slice
    elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "get" and node.args:
        field = node.args[0]
    else:
        return False
    return isinstance(field, ast.Constant) and field.value in _RUN_FIELDS


def _local_nodes(scope):
    for node in ast.iter_child_nodes(scope):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            yield node
            yield from _local_nodes(node)


def _run_aliases(nodes):
    assignments = [(node.targets if isinstance(node, ast.Assign) else [node.target], node.value)
                   for node in nodes if isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr)) and node.value]
    aliases = set()
    while True:
        found = {target.id for targets, value in assignments if _raw_run(value, aliases)
                 for target in targets if isinstance(target, ast.Name)}
        if found <= aliases:
            return aliases
        aliases.update(found)


def _run_bypass(node, aliases):
    if isinstance(node, ast.Compare):
        for left, op, right in zip([node.left, *node.comparators], node.ops, node.comparators):
            if isinstance(op, (ast.Is, ast.IsNot)) and any(isinstance(v, ast.Constant) and v.value is None for v in (left, right)):
                continue
            if isinstance(op, (ast.Eq, ast.NotEq, ast.Is, ast.IsNot, ast.In, ast.NotIn)) and (
                    _raw_run(left, aliases) or _raw_run(right, aliases)):
                return True
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        owner, method = node.func.value, node.func.attr
        if method == "fullmatch" and getattr(owner, "attr", getattr(owner, "id", "")) == "RUN_ID":
            return any(_raw_run(arg, aliases) for arg in node.args)
        if method in ("eq", "ne", "__eq__", "__ne__"):
            return any(_raw_run(arg, aliases) for arg in (owner, *node.args))
    return False


_RUN_EXEMPT = re.compile(r"#\s*run-identity-exempt:\s*\S")


def _run_exemptions(source):
    """An inline or preceding comment can explain one comparison."""
    if "run-identity-exempt:" not in source:
        return set()
    return {token.start[0] + int(not token.line[:token.start[1]].strip())
            for token in tokenize.generate_tokens(io.StringIO(source).readline)
            if token.type == tokenize.COMMENT and _RUN_EXEMPT.match(token.string)}


def check_run_comparisons(tree, path, report, source):
    if path == ORCH_SCRIPTS + "orch_gate_identity_runs.py":
        return
    exemptions = _run_exemptions(source)
    for scope in ast.walk(tree):
        if not isinstance(scope, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            continue
        nodes = list(_local_nodes(scope))
        aliases = _run_aliases(nodes)
        for node in nodes:
            if _run_bypass(node, aliases):
                if node.lineno in exemptions and (not isinstance(node, ast.Compare) or len(node.ops) == 1):
                    exemptions.remove(node.lineno)
                    continue
                report.error("run-identity", f"{path}:{node.lineno}: use core._runs.same or core._runs.key for turn comparisons, "
                             "or state why the comparison is not about turn identity in a "
                             "'# run-identity-exempt: <reason>' comment")


def check_python_floor_declarations(root, texts, cli_description, report):
    skill = SKILL_PATH + "SKILL.md"
    compatibility = re.search(r"^compatibility: (.*)$", texts.get(skill, ""), re.M)
    declarations = {
        skill: compatibility[1] if compatibility else "",
        "README.md": texts.get("README.md", ""),
        _ORCH_CLI: cli_description,
    }
    for path, text in declarations.items():
        versions = set(re.findall(r"\bPython (\d+\.\d+\+?)", text))
        if versions != {_PYTHON_FLOOR_TEXT}:
            report.error("python-floor", f"{path}: declare Python {_PYTHON_FLOOR_TEXT} for the helper")

    try:
        config = (Path(root) / "ruff.toml").read_text(encoding="utf-8")
    except FileNotFoundError:
        config = ""
    top_level = re.split(r"^\s*\[", config, maxsplit=1, flags=re.M)[0]
    target = "py%d%d" % PYTHON_FLOOR
    targets = re.findall(r"""^\s*target-version\s*=\s*["']([^"']+)["']""", top_level, re.M)
    if targets != [target]:
        report.error("python-floor", f'ruff.toml: set target-version = "{target}" for Python {_PYTHON_FLOOR_TEXT}')


def _cli_description(tree):
    for node in tree.body:
        if (isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant)
                and isinstance(node.value.value, str)
                and any(isinstance(t, ast.Name) and t.id == "CLI_DESCRIPTION" for t in node.targets)):
            return node.value.value
    return ""


def check_line_headroom(root, report, base, run):
    """Advise on changed files near their configured hard limit, without adding a gate."""
    try:
        config = load_config((Path(root) / LIMITS).read_text(encoding="utf-8"))
        limits = config["limits"]
        percent = config.get("headroom_percent", 90)
        rc, merge_base = run(["git", "merge-base", "--", base, "HEAD"], root)
        if rc:
            return
        rc, changed = run(["git", "diff", "--name-only", "--no-renames", "-z", merge_base.strip(), "--"], root)
        if rc:
            return
        rc, untracked = run(["git", "ls-files", "--others", "--exclude-standard", "-z"], root)
        if rc:
            return
        for rel in sorted(set(filter(None, (changed + untracked).split("\0")))):
            path = Path(root) / rel
            limit = limits_for(rel, limits)
            if type(limit) is not int or limit <= 0 or path.is_symlink() or not path.is_file():
                continue
            try:
                count = line_count(path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError):
                continue
            if count * 100 > limit * percent:
                report.warning("line-headroom", f"{rel}: {count} lines, limit {limit}; action: "
                               f"split {rel} by responsibility in a separate refactor PR before adding code")
    except (OSError, UnicodeDecodeError, ValueError, KeyError, TypeError) as exc:
        report.warning("line-headroom", f"cannot use {LIMITS}: {exc}; action: "
                       f"fix the reported entry in {LIMITS}, then rerun python3 tools/repo.py check --base {shlex.quote(base)}")


def check_test_weights(root, report, base, run):
    """Warn about unweighted tests, including cases generated from fixtures."""
    rc, _ = run(["git", "merge-base", "--", base, "HEAD"], root)
    if rc:
        report.warning("test-weights", f"cannot resolve merge base; action: run git fetch origin, "
                       f"then rerun python3 tools/repo.py check --base {shlex.quote(base)}")
        return
    performance = Path(root) / "tools/performance.py"
    if not performance.is_file():
        return
    try:
        weights = json.loads((Path(root) / "tools/suite-weights.json").read_text(encoding="utf-8"))
        if not isinstance(weights, dict):
            raise ValueError("suite weights must be an object")
        output = subprocess.run([sys.executable, "-I", str(performance), "--list-tests"], cwd=root,
                                capture_output=True, text=True, check=True, timeout=30)
        missing = set(json.loads(output.stdout)) - weights.keys()
        if missing:
            report.warning("test-weights", f"{len(missing)} discovered tests have no weight; action: {_CI_WEIGHT_REFRESH}")
    except (OSError, ValueError, TypeError, subprocess.SubprocessError) as exc:
        report.warning("test-weights", f"cannot inspect test weights: {exc}; action: {_CI_WEIGHT_REFRESH}")


# ---------- check ----------
def run_checks(root, base=None, run=sh, terms_file=None, *, merge_group=False):
    report = Report()
    md_files = list_md(root)
    texts = {}
    for rel in md_files:
        try:
            with open(os.path.join(root, rel), encoding="utf-8") as fh:
                texts[rel] = fh.read()
        except (OSError, UnicodeDecodeError) as exc:
            report.error("read", f"{rel}: {exc}; action: restore read access and valid UTF-8")
    # These sources are read or imported by later rules. Decode them first so
    # Python's import machinery cannot turn invalid UTF-8 into a SyntaxError.
    cli_description = ""
    target_root = os.path.realpath(root)
    gate_sources = {}
    for source_root in dict.fromkeys((target_root, os.path.realpath(REPO_ROOT))):
        scripts = Path(source_root) / ORCH_SCRIPTS
        paths = list(scripts.rglob("*.py"))
        scan_imports = source_root == target_root and has_gate_sources(scripts, paths)
        paths.append(Path(source_root) / "tools/repo.py")
        for path in sorted(paths):
            try:
                source = path.read_text(encoding="utf-8")
                if source_root == target_root and path.is_relative_to(scripts):
                    tree = ast.parse(source, filename=str(path), feature_version=PYTHON_FLOOR)
                    if scan_imports:
                        gate_sources[path.relative_to(scripts)] = source
                    check_run_comparisons(tree, path.relative_to(source_root).as_posix(), report, source)
                    if path.relative_to(source_root).as_posix() == _ORCH_CLI:
                        cli_description = _cli_description(tree)
            except FileNotFoundError:
                continue  # The CLI rule reports missing entry points.
            except SyntaxError as exc:
                report.error("python-floor", f"{path.relative_to(source_root)}:{exc.lineno}: "
                             f"use Python {_PYTHON_FLOOR_TEXT} syntax ({exc.msg})")
            except (OSError, UnicodeDecodeError) as exc:
                name = path.relative_to(source_root) if source_root == target_root else path
                report.error("read", f"{name}: {exc}; action: restore read access and valid UTF-8")
    if report.errors:
        return report
    check_gate_imports(gate_sources, report, feature_version=PYTHON_FLOOR)
    check_python_floor_declarations(root, texts, cli_description, report)
    check_versions(root, report)
    if base:
        check_base(root, report, base, run, merge_group=merge_group)
        check_added_comments(root, report, base, run)
        check_line_headroom(root, report, base, run)
        if not any(error.startswith("version-git:") for error in report.errors):
            check_suite_cpu(root, report, base, run)
            check_test_weights(root, report, base, run)
    check_harnesses(root, report)
    check_links(root, report, md_files, texts)
    check_pointers(root, report, md_files, texts)
    check_changelog_pointers(report, texts, texts.__getitem__)
    check_budgets(root, report, texts)
    check_leaks(report, md_files, texts)
    check_private_terms(root, report, run, terms_file)
    check_models(root, report, md_files, texts)
    check_pinned(root, report)
    check_knobs(root, report)
    check_cli(root, report, md_files, texts)
    check_done_when(root, report, texts)
    check_hot_path(root, report)
    return report


def cmd_check(root, base, out=print, full=False, *, merge_group=False):
    try:
        report = run_checks(root, base, merge_group=merge_group)
    except (OSError, UnicodeDecodeError) as exc:
        out(f"error: check: cannot read a file: {exc}; action: restore read access and valid UTF-8, then rerun python3 tools/repo.py check")
        return 1
    for line in report.render_compact(full):
        out(line)
    if base and (Path(root) / "tests/fixtures/gate-stories").is_dir():
        from . import gate_diff
        gate_diff.run(root, base, out, full=full, advisory=True)
    out(report.closing())
    return 1 if report.errors else 0
