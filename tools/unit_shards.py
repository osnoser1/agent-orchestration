"""Select PR unit shards from the suite's actual discovery and partition."""

import ast
from collections import defaultdict
from importlib.util import resolve_name
import json
import math
import os
from pathlib import Path
import shlex
import subprocess
import sys

from . import performance

COUNT = 24
CPU_BUDGET = 90
ALL = [f"{index}/{COUNT}" for index in range(1, COUNT + 1)]
SHARED = {
    ".github/workflows/validate.yml",
    "tools/ci_weights.py",
    "tools/performance.py",
    "tools/repo.py",
    "tools/repo_common.py",
    "tools/suite-weights.json",
    "tools/unit_shards.py",
}


def git_paths(root, *args):
    output = subprocess.check_output(["git", *args], cwd=root, stderr=subprocess.PIPE, timeout=30)
    return {os.fsdecode(path) for path in output.split(b"\0") if path}


def changed_unit_paths(root, base):
    commit = subprocess.check_output(
        ["git", "merge-base", "--", base, "HEAD"], cwd=root, stderr=subprocess.PIPE, timeout=30
    ).decode("ascii").strip()
    return (git_paths(root, "diff", "--name-only", "--no-renames", "-z", commit, "--")
            | git_paths(root, "ls-files", "--others", "--exclude-standard", "-z"))


def test_file(path):
    return path.startswith("tests/") and Path(path).match("test*.py") and not path.startswith("tests/fixtures/")


def source_module(path):
    return path.endswith(".py") and path.startswith(("skills/", "tools/"))


def module_names(path):
    """Include qualified imports and the flat roots used by scripts and discovery."""
    parts = list(Path(path).with_suffix("").parts)
    if parts[-1] == "__init__":
        parts.pop()
    names = [".".join(parts)]
    if path.startswith("tests/"):
        names.append(".".join(parts[1:]))
    if path.startswith("skills/") and "scripts" in parts[:-1]:
        names.append(".".join(parts[parts.index("scripts") + 1:]))
    return [name for name in names if name]


def imports(root, path):
    tree = ast.parse((root / path).read_bytes(), filename=path)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if node.level:
                name = module_names(path)[0]
                package = name if Path(path).name == "__init__.py" else name.rpartition(".")[0]
                module = resolve_name("." * node.level + module, package)
            yield module
            yield from (f"{module}.{alias.name}" for alias in node.names)


def affected_tests(root, changed, sources):
    names = defaultdict(set)
    for path in sources | changed:
        for name in module_names(path):
            names[name].add(path)
    dependents = defaultdict(set)
    for path in sources:
        for imported in imports(root, path):
            while imported:
                for dependency in names.get(imported, ()):
                    dependents[dependency].add(path)
                imported = imported.rpartition(".")[0]

    affected = set()
    for changed_path in changed:
        visited = {changed_path}
        pending = [changed_path]
        while pending:
            path = pending.pop()
            new = dependents[path] - visited
            visited.update(new)
            pending.extend(new)
        tests = {path for path in visited if path in sources and test_file(path)}
        if not tests:
            return None
        affected.update(tests)
    return affected


def discover_ids(root):
    output = subprocess.check_output(
        [sys.executable, "-I", str(root / "tools/performance.py"), "--list-tests"],
        cwd=root, stderr=subprocess.PIPE, timeout=30,
    )
    ids = json.loads(output)
    if (not isinstance(ids, list) or not ids
            or any(not isinstance(name, str) or name.startswith("unittest.loader._FailedTest.") for name in ids)):
        raise ValueError("unit test discovery failed")
    return ids


def documentation_path(path):
    """Recognize prose locations while keeping unknown Markdown and release data in scope."""
    relative = Path(path)
    if relative.suffix.lower() != ".md":
        return False
    if path == "README.md" or path.startswith("docs/"):
        return True
    return (path.startswith("skills/") and relative.parts[2:3] == ("references",)
            and not relative.name.lower().startswith("changelog"))


def shared_unit_path(path):
    """Include CLI modules even when only some of their callers appear in static imports."""
    return (path in SHARED or
            (path.startswith("skills/") and "scripts" in Path(path).parts[:-1]) or
            not (test_file(path) or source_module(path) or documentation_path(path)))


def select_shards(root, changed):
    """Keep broad coverage for data and code with no statically mapped tests."""
    if any(map(shared_unit_path, changed)):
        return ALL
    code = {path for path in changed if test_file(path) or source_module(path)}
    if not code:
        return []

    sources = {
        path for path in git_paths(root, "ls-files", "--cached", "--others", "--exclude-standard", "-z",
                                   "--", "tests", "skills", "tools")
        if (test_file(path) or source_module(path)) and (root / path).exists()
    }
    tests = affected_tests(root, code, sources)
    if tests is None:
        return ALL
    test_modules = {name for path in tests for name in module_names(path)}
    ids = discover_ids(root)
    weights = json.loads((root / "tools/suite-weights.json").read_bytes())
    if not isinstance(weights, dict) or any(
        type(weight) not in (int, float) or not 0 <= weight < math.inf for weight in weights.values()
    ):
        raise ValueError("invalid suite weights")
    assignments = performance.suite_assignments(weights, COUNT, test_ids=ids)
    selected = {index for name, index in assignments.items()
                if any(name.startswith(module + ".") for module in test_modules)}
    return [ALL[index] for index in sorted(selected)] or ALL


def run_selection(root, base, *, run=False):
    root = Path(root).resolve()
    try:
        shards = select_shards(root, changed_unit_paths(root, base))
    except (ArithmeticError, ImportError, OSError, SyntaxError, ValueError, subprocess.SubprocessError) as exc:
        print(f"warning: shard selection failed ({exc}); running all shards. "
              f"Verify the Git base and test discovery, then rerun python3 -I tools/repo.py "
              f"unit-shards --base {shlex.quote(base)}", file=sys.stderr)
        shards = ALL
    print(json.dumps(shards), flush=True)
    if not run:
        return 0
    failed = False
    for shard in shards:
        failed |= bool(subprocess.call(
            [sys.executable, "-I", str(root / "tools/repo.py"), "perf", "--suite", "--full",
             "--suite-seconds", str(CPU_BUDGET), "--shard", shard], cwd=root,
        ))
    return int(failed)
