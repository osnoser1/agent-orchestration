"""Fast repository lint rules that Ruff cannot express."""

import ast
from fnmatch import fnmatchcase
import json
from pathlib import Path
import re
import subprocess
import tempfile
from typing import NamedTuple


LIMITS = "tools/lint-limits.json"
RUFF_CONFIG = "ruff.toml"
RUFF_INSTALL = "pip install ruff==0.15.6"
FIXTURE_COUNT = re.compile(r"\b\d+ happy-path budgets matched\b")
DIFF_HUNK = re.compile(r"^@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@", re.M)
DEFINITION = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)


class Finding(NamedTuple):
    rule: str
    detail: str
    action: str


def lint_git(root, *args):
    result = subprocess.run(["git", *args], cwd=root, capture_output=True, text=True)
    if result.returncode:
        raise ValueError(result.stderr.strip())
    return result.stdout


def files(root):
    if (root / ".git").exists():
        names = lint_git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
        paths = (root / name for name in names.split("\0") if name)
    else:
        paths = root.rglob("*")
    return sorted({path.relative_to(root).as_posix() for path in paths
                   if not path.is_symlink() and path.is_file()})


def limits_for(rel, limits):
    return next((value for pattern, value in limits.items() if fnmatchcase(rel, pattern)), None)


def parse_source(source):
    try:
        return ast.parse(source)
    except SyntaxError:
        return ast.Module(body=[], type_ignores=[])  # Ruff reports invalid syntax.


def size_finding(rel, count, limit, baseline, definitions):
    bound = str(limit) if baseline is None else f"baseline {baseline}, limit {limit}"
    detail = f"{rel} ({count} > {bound})"
    blocks = [(node.end_lineno - node.lineno + 1, node.name) for node in definitions]
    largest = ", ".join(f"{name} ({size})" for size, name in sorted(blocks, reverse=True)[:3])
    if largest:
        detail += f"; largest blocks: {largest}"
    return Finding("file-size", detail, f"split {detail}")


def count_findings(rel, tree):
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and FIXTURE_COUNT.search(node.value):
            yield Finding("fixture-count", f"{rel}:{node.lineno}: hard-coded happy-path fixture count",
                          "compute the happy-path fixture count from the loaded scenarios")


def line_count(source):
    return source.count("\n") + bool(source and not source.endswith("\n"))


def check_files(root, config, exceptions, findings):
    lowered = {}
    names = {}
    limits, baseline = config["limits"], config["baseline"]
    for rel in files(root):
        limit = limits_for(rel, limits)
        python = rel.endswith(".py")
        if limit is None and not python:
            continue
        source = (root / rel).read_text(encoding="utf-8")
        definitions = []
        if python:
            tree = parse_source(source)
            definitions = [node for node in tree.body if isinstance(node, DEFINITION)]
            for node in definitions:
                names.setdefault(node.name, {})[rel] = node.lineno
            if rel.startswith("tests/") and "happy-path budgets matched" in source:
                findings.extend(count_findings(rel, tree))
        if limit is None:
            continue
        count = line_count(source)
        previous = baseline.get(rel)
        if count > (previous if previous is not None else limit):
            findings.append(size_finding(rel, count, limit, previous, definitions))
        if previous is not None and (count > limit or rel in exceptions):
            lowered[rel] = min(count, previous)
    return lowered, names


def duplicate_names(names):
    for name, locations in sorted(names.items()):
        if len(locations) > 1:
            modules = ", ".join(f"{rel}:{line}" for rel, line in locations.items())
            yield f"duplicate top-level name {name}: {modules}"


def excepted_growth(root, base, config, previous):
    baseline = config["baseline"]
    paths = sorted(previous.keys() & baseline.keys())
    if not paths:
        return
    changed = lint_git(root, "diff", "--name-only", "--no-renames", "-z", base, "--", *paths)
    for rel in filter(None, changed.split("\0")):
        file = root / rel
        if not file.is_file() or file.is_symlink():
            continue
        source = file.read_text(encoding="utf-8")
        count, before = line_count(source), line_count(lint_git(root, "show", f"{base}:{rel}"))
        if before < count <= baseline[rel]:
            limit = limits_for(rel, config["limits"])
            definitions = [node for node in parse_source(source).body if isinstance(node, DEFINITION)] if file.suffix == ".py" else []
            yield size_finding(rel, count, limit, before, definitions)


def json_additions(before, after):
    if isinstance(before, dict) and isinstance(after, dict):
        return (bool(after.keys() - before.keys())
                or any(json_additions(before[key], after[key]) for key in before.keys() & after.keys()))
    if isinstance(before, list) and isinstance(after, list):
        return len(after) > len(before) or any(json_additions(old, new) for old, new in zip(before, after))
    return False


def aggregate_expanded(root, base, rel):
    diff = lint_git(root, "diff", "--no-ext-diff", "--no-textconv", "--no-renames",
                    "--unified=0", "--inter-hunk-context=0", base, "--", rel)
    if any(int(added or 1) > int(removed or 1) for removed, added in DIFF_HUNK.findall(diff)):
        return True
    if not diff or not rel.endswith(".json") or not (root / rel).is_file():
        return False
    try:
        before = json.loads(lint_git(root, "show", f"{base}:{rel}"))
        after = json.loads((root / rel).read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return False
    return json_additions(before, after)


def check_pr(root, base, config, exceptions):
    base = lint_git(root, "merge-base", "--", base, "HEAD").strip()
    if lint_git(root, "ls-tree", base, "--", LIMITS):
        old_baseline = json.loads(lint_git(root, "show", f"{base}:{LIMITS}"))["baseline"]
        for rel, value in config["baseline"].items():
            if rel not in old_baseline or value > old_baseline[rel]:
                yield Finding("baseline-growth", f"{rel}: increased or added a size allowance",
                              f"restore the size allowance in {LIMITS} and split {rel}")
        yield from excepted_growth(root, base, config, old_baseline)

    if lint_git(root, "ls-tree", base, "--", RUFF_CONFIG):
        with tempfile.TemporaryDirectory(prefix="repo-ruff-base-") as tmp:
            original = Path(tmp) / RUFF_CONFIG
            source = lint_git(root, "show", f"{base}:{RUFF_CONFIG}")
            # The current pin applies to lint. An older pin must not block reading base exceptions.
            source = re.sub(r"(?m)^required-version\s*=.*$", "", source, count=1)
            original.write_text(source, encoding="utf-8")
            previous = ruff_exceptions(root, original)
        for rel, codes in exceptions.items():
            added = codes - previous.get(rel, set())
            if added:
                rules = ", ".join(sorted(added))
                yield Finding("ruff-exception", f"{rel}: added a Ruff exception for {rules}",
                              f"remove the {rules} exception in {RUFF_CONFIG} and fix {rel}")

    for rel, fragments in config["aggregates"].items():
        if not ((root / fragments).is_dir() or lint_git(root, "ls-tree", "-d", base, "--", fragments)):
            continue
        if aggregate_expanded(root, base, rel):
            yield Finding("aggregate", f"{rel}: adds content after {fragments}/ became available",
                          f"put the new entry in {fragments}/")


def ruff_findings(root):
    try:
        result = subprocess.run(
            ["ruff", "check", "--config", RUFF_CONFIG, "--output-format", "json", "--no-cache", "."],
            cwd=root, capture_output=True, text=True,
        )
    except FileNotFoundError:
        yield Finding("ruff-install", "Ruff is missing", RUFF_INSTALL)
        return
    if result.returncode not in (0, 1):
        detail = " ".join(result.stderr.split())
        yield Finding("ruff-command", detail, f"fix ruff.toml or install the pinned Ruff with {RUFF_INSTALL}")
        return
    for error in json.loads(result.stdout):
        rel = Path(error["filename"]).relative_to(root).as_posix()
        location = f"{rel}:{error['location']['row']}:{error['location']['column']}"
        code = error["code"] or "syntax"
        message = " ".join(error["message"].split())
        fix = (error.get("fix") or {}).get("message")
        action = f"fix {code} at {location}: {fix or message}"
        if code in {"C901", "PLR0915"}:
            action = f"split the function at {location} ({message})"
        yield Finding("ruff", f"{location}: {code} {message}", action)


def ruff_exceptions(root, config):
    # Ruff resolves its TOML settings for us, including expanded rule selectors, on Python 3.9.
    # Read the per-file section of the pinned release's settings output.
    result = subprocess.run(
        ["ruff", "check", "--config", str(config), "--show-settings", str(Path(__file__).resolve())],
        cwd=root, capture_output=True, text=True,
    )
    if result.returncode:
        raise ValueError(result.stderr.strip())
    marker = "linter.per_file_ignores = {"
    _, found, tail = result.stdout.partition(marker)
    if not found:
        raise ValueError("cannot read Ruff per-file ignores from --show-settings")
    settings = tail.split("\n}", 1)[0] if not tail.startswith("}") else ""
    exceptions = {}
    entries = re.split(r"(?m)^basename_matcher = ", settings)[1:]
    for entry in entries:
        name, _, data = entry.partition("\n")
        rel = json.loads(name)
        path = Path(rel)
        if path.is_absolute() or "/" not in rel or ".." in path.parts or re.search(r"[*?\[\]{}!]", rel) or "negated = true" in data:
            raise ValueError(f"{RUFF_CONFIG}: use an exact repository-relative path for {rel!r}")
        codes = re.findall(r"\(([A-Z]+\d+)\)", data)
        if codes:
            exceptions.setdefault(path.as_posix(), set()).update(codes)
    return exceptions


def load_config(root, exceptions):
    config = json.loads((root / LIMITS).read_text(encoding="utf-8"))
    if any(type(value) is not int or value < 1 for value in config["limits"].values()):
        raise ValueError("limits must be positive integers")
    for rel, count in config["baseline"].items():
        if type(count) is not int or count < 0:
            raise ValueError(f"{rel}: line baseline must be a nonnegative integer")
        limit = limits_for(rel, config["limits"])
        if limit is None:
            raise ValueError(f"{rel}: the baseline must use a configured file type")
    if missing := exceptions.keys() - config["baseline"].keys():
        raise ValueError(f"{RUFF_CONFIG}: missing line baselines for {', '.join(sorted(missing))}")
    return config


def run_lint(root, base=None, update=False):
    findings = []
    warnings = []
    updated = False
    try:
        ruff = list(ruff_findings(root))
        if ruff and ruff[0].rule in {"ruff-install", "ruff-command"}:
            return ruff, warnings, False
        exceptions = ruff_exceptions(root, root / RUFF_CONFIG)
        config = load_config(root, exceptions)
        lowered, names = check_files(root, config, exceptions, findings)
        warnings.extend(duplicate_names(names))
        if base:
            findings.extend(check_pr(root, base, config, exceptions))
        findings.extend(ruff)
        if update and not findings and lowered != config["baseline"]:
            config["baseline"] = lowered
            (root / LIMITS).write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
            updated = True
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        detail = " ".join(str(error).split()).replace(str(root) + "/", "")
        findings.append(Finding("lint-input", detail, f"fix {LIMITS}, {RUFF_CONFIG} or the Git base named above"))
    return findings, warnings, updated
