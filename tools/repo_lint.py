"""Fast repository lint rules that Ruff cannot express."""

import ast
from collections import defaultdict
from fnmatch import fnmatchcase
import json
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import tempfile
from typing import NamedTuple


LIMITS = "tools/lint-limits.json"
RUFF_CONFIG = "ruff.toml"
RUFF_VERSION = "0.15.6"
ENTRY_POINTS = {"main", "build_parser", "run"}
RUFF_LISTS = (
    "file_resolver.exclude", "file_resolver.extend_exclude", "file_resolver.include",
    "file_resolver.extend_include", "linter.exclude", "linter.builtins",
)
RUFF_THRESHOLDS = {
    "linter.mccabe.max_complexity": "lint.mccabe.max-complexity",
    "linter.pylint.max_statements": "lint.pylint.max-statements",
}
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


def line_count(source):
    return source.count("\n") + bool(source and not source.endswith("\n"))


def definitions(source):
    return [node for node in parse_source(source).body if isinstance(node, DEFINITION)]


def named_definitions(rel, nodes, names):
    for node in nodes:
        if node.name not in ENTRY_POINTS:
            names[node.name][rel] = node.lineno


def naming_scope(rel):
    return rel.endswith(".py") and not rel.startswith("tests/")


def check_files(root, paths, config, base, findings):
    lowered = {}
    names = defaultdict(dict)
    limits, baseline = config["limits"], config["baseline"]
    for rel in paths:
        limit = limits_for(rel, limits)
        track_names = base and naming_scope(rel)
        if limit is None and not track_names:
            continue
        try:
            source = (root / rel).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            findings.append(Finding("read", f"{rel}: {exc}", "restore read access and valid UTF-8"))
            continue
        count = line_count(source)
        previous = baseline.get(rel)
        oversized = limit is not None and count > limit
        grown = oversized and (previous is None or count > previous)
        nodes = definitions(source) if track_names or (grown and rel.endswith(".py")) else []
        if track_names:
            named_definitions(rel, nodes, names)
        if grown:
            findings.append(size_finding(rel, count, limit, previous, nodes))
        if oversized and previous is not None:
            lowered[rel] = min(count, previous)
    return lowered, names


def duplicate_names(names, previous):
    for name, locations in sorted(names.items()):
        old = previous.get(name, {})
        excess = len(locations) - max(len(old), 1)
        if excess <= 0:
            continue
        modules = ", ".join(f"{path}:{line}" for path, line in sorted(locations.items()))
        for rel in sorted(locations.keys() - old.keys())[-excess:]:
            yield Finding("duplicate-name", f"duplicate top-level name {name}: {modules}",
                          f"rename {name} at {rel}:{locations[rel]}")


def base_names(root, base, base_paths, changed, names):
    previous = defaultdict(dict)
    for name, locations in names.items():
        previous[name].update((rel, line) for rel, line in locations.items() if rel in base_paths and rel not in changed)
    for rel in sorted(base_paths & changed):
        if naming_scope(rel):
            named_definitions(rel, definitions(lint_git(root, "show", f"{base}:{rel}")), previous)
    return previous


def excepted_growth(root, base, config, previous, paths):
    for rel in sorted(paths & previous.keys() & config["baseline"].keys()):
        source = (root / rel).read_text(encoding="utf-8")
        count, before = line_count(source), line_count(lint_git(root, "show", f"{base}:{rel}"))
        limit = limits_for(rel, config["limits"])
        if limit is not None and count > max(limit, before) and count <= config["baseline"][rel]:
            yield size_finding(rel, count, limit, max(limit, before), definitions(source) if rel.endswith(".py") else [])


def ratchet_limits(config, previous, paths):
    limits, old_limits = config["limits"], previous["limits"]
    if list(limits.items()) == list(old_limits.items()):
        return
    for rel in sorted(paths):
        pattern = next((pattern for pattern in old_limits if fnmatchcase(rel, pattern)), None)
        if pattern is None:
            continue
        old = old_limits[pattern]
        new = limits_for(rel, limits)
        if new is None or new > old:
            detail = f"{rel}: effective line limit relaxed from {old} to {new if new is not None else 'unlimited'}"
            yield Finding("line-limit", detail,
                          f"restore the first matching limit for {rel} to {pattern!r} at {old} in {LIMITS}")
    for pattern, old in old_limits.items():
        if limits.get(pattern, old + 1) > old:
            yield Finding("line-limit", f"{pattern!r}: removed or raised a line limit",
                          f"set the {pattern!r} limit in {LIMITS} to {old} or less")
    yield from ratchet_glob_order(limits, old_limits)


def ratchet_glob_order(limits, old_limits):
    if list(limits) == list(old_limits):
        return
    old_positions = {pattern: index for index, pattern in enumerate(old_limits)}
    preceding = []
    for pattern, value in limits.items():
        if pattern in old_limits:
            before = old_positions[pattern]
            for other, bound in preceding:
                previously_first = old_positions.get(other, len(old_limits)) < before
                if not previously_first and bound > old_limits[pattern]:
                    yield Finding("line-limit", f"{other!r} may shadow the tighter {pattern!r} limit",
                                  f"move {other!r} after {pattern!r} in {LIMITS} or set it to {old_limits[pattern]} or less")
        preceding.append((pattern, value))


def ratchet_baseline(root, base, config, previous, paths, base_paths, changed):
    old_baseline = {rel: count for rel, count in previous["baseline"].items() if rel in base_paths}
    for rel, value in config["baseline"].items():
        if rel not in old_baseline or value > old_baseline[rel]:
            yield Finding("baseline-growth", f"{rel}: increased or added a size allowance",
                          f"restore the base entry for {rel} in {LIMITS} (delete it if absent at the base) and split {rel}")
    yield from ratchet_limits(config, previous, paths | base_paths)
    for rel, fragments in previous["aggregates"].items():
        if config["aggregates"].get(rel) != fragments:
            yield Finding("aggregate-config", f"{rel}: removed or changed its fragment directory",
                          f"set aggregates[{rel!r}] to {fragments!r} in {LIMITS}")
    yield from excepted_growth(root, base, config, old_baseline, paths & changed)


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


def ratchet_ruff(settings, previous, base_paths):
    exceptions, old_exceptions = settings["exceptions"], previous["exceptions"]
    for rel, codes in exceptions.items():
        added = codes - (old_exceptions.get(rel, set()) if rel in base_paths else set())
        if added:
            rules = ", ".join(sorted(added))
            yield Finding("ruff-exception", f"{rel}: added a Ruff exception for {rules}",
                          f"remove {rules} from the {rel!r} per-file-ignores entry in {RUFF_CONFIG} and fix {rel}")

    disabled = previous["rules"] - settings["rules"]
    if disabled:
        rules = ", ".join(sorted(disabled))
        yield Finding("ruff-settings", f"disabled Ruff rules: {rules}",
                      f"edit lint.select and lint.ignore in {RUFF_CONFIG} to re-enable {rules}")
    for key in RUFF_LISTS:
        option = "builtins" if key == "linter.builtins" else key.replace("file_resolver.", "").replace("linter.", "lint.").replace("_", "-")
        old, new = previous[key], settings[key]
        relaxed = old - new if "include" in key else new - old
        if relaxed:
            patterns = ", ".join(sorted(relaxed))
            edit = "restore" if "include" in key else "remove"
            yield Finding("ruff-settings", f"relaxed {option}: {patterns}",
                          f"{edit} {patterns} in {option} in {RUFF_CONFIG}")
    for key, option in RUFF_THRESHOLDS.items():
        if settings[key] > previous[key]:
            yield Finding("ruff-settings", f"increased {option} from {previous[key]} to {settings[key]}",
                          f"set {option} in {RUFF_CONFIG} to {previous[key]} or less")


def check_pr(root, base, config, settings, ruff, paths, names, findings):
    base_paths = set(lint_git(root, "ls-tree", "-r", "--name-only", "-z", base).split("\0")) - {""}
    changed = set(lint_git(root, "diff", "--name-only", "--no-renames", "-z", base, "--").split("\0")) - {""}
    if LIMITS in base_paths:
        source = lint_git(root, "show", f"{base}:{LIMITS}")
        previous = load_config(source)
        findings.extend(ratchet_baseline(root, base, config, previous, paths, base_paths, changed))
    if RUFF_CONFIG in base_paths:
        source = lint_git(root, "show", f"{base}:{RUFF_CONFIG}")
        # The current pin applies to lint. Ignore the old pin when resolving historical settings.
        source = re.sub(r"(?m)^required-version\s*=.*$", "", source, count=1)
        with tempfile.TemporaryDirectory(prefix="repo-ruff-base-") as tmp:
            original = Path(tmp) / RUFF_CONFIG
            original.write_text(source, encoding="utf-8")
            findings.extend(ratchet_ruff(settings, ruff_settings(root, original, ruff), base_paths))

    for rel, fragments in config["aggregates"].items():
        if not ((root / fragments).is_dir() or lint_git(root, "ls-tree", "-d", base, "--", fragments)):
            continue
        if aggregate_expanded(root, base, rel):
            findings.append(Finding("aggregate", f"{rel}: adds content after {fragments}/ became available",
                                    f"put the new entry in {fragments}/"))
    return list(duplicate_names(names, base_names(root, base, base_paths, changed, names)))


def install_action():
    package = f"ruff=={RUFF_VERSION}"
    for installer in ("pip", "pipx", "uv"):
        if shutil.which(installer):
            command = "uv tool" if installer == "uv" else installer
            return f"{command} install {package}"
    return f"python3 -m venv .venv && .venv/bin/pip install {package}"


def ruff_command(root, ruff, *args):
    return subprocess.run([ruff, "check", *args], cwd=root, capture_output=True, text=True)


def version_action(root, ruff, version):
    if version == RUFF_VERSION:
        return f'set required-version in {RUFF_CONFIG} to "=={RUFF_VERSION}"'
    if Path(ruff).parent.parent.name == ".venv":
        pip = Path(ruff).with_name("pip")
        if pip == root / ".venv/bin/pip":
            pip = pip.relative_to(root)
        return f"{shlex.quote(str(pip))} install --upgrade ruff=={RUFF_VERSION}"
    return install_action()


def ruff_findings(root, ruff):
    ignored = lint_git(root, "ls-files", "-z", "-ci", "--exclude-standard", "--", "*.py", "*.pyi") if (root / ".git").exists() else ""
    tracked_paths = [str(root / path) for path in ignored.split("\0") if path and (root / path).is_file()]
    result = ruff_command(root, ruff, "--config", RUFF_CONFIG, "--output-format", "json",
                          "--no-cache", "--force-exclude", "--ignore-noqa", "--no-fix", ".", *tracked_paths)
    if result.returncode not in (0, 1):
        detail = " ".join(result.stderr.split())
        mismatch = re.search(r"does not match the running version `([^`]+)`", detail)
        if mismatch:
            yield Finding("ruff-version", detail, version_action(root, ruff, mismatch[1]))
        else:
            yield Finding("ruff-config", detail, f"correct the key and line reported above in {RUFF_CONFIG}, then rerun python3 tools/repo.py lint")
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
        if code == "F401" and "setUpModule" in message:
            action = f'replace the setUpModule import with "from tests._isolation import isolate_module" and assign setUpModule = isolate_module in {rel}'
        elif code == "F401" and rel.startswith("tests/") and "isolate_module" in message:
            action = f"import isolate_module and assign setUpModule = isolate_module in {rel}"
        yield Finding("ruff", f"{location}: {code} {message}", action)


def ruff_settings(root, config, ruff):
    # Use the pinned Ruff's resolved rules so selector prefixes and overrides are expanded.
    result = ruff_command(root, ruff, "--config", str(config), "--show-settings", str(Path(__file__).resolve()))
    if result.returncode:
        raise ValueError(result.stderr.strip())
    output = result.stdout
    settings = {"exceptions": parse_exceptions(output)}
    rules = setting_value(output, "linter.rules.enabled")
    settings["rules"] = set(re.findall(r"\(([A-Z]+\d+)\)", rules))
    for key in RUFF_LISTS:
        value = setting_value(output, key)
        settings[key] = ({line.strip().removesuffix(",") for line in value.splitlines() if line.strip()}
                         if key == "linter.builtins" else set(json.loads("[" + value.rstrip().removesuffix(",") + "]")))
    for key in RUFF_THRESHOLDS:
        settings[key] = int(setting_value(output, key))
    return settings


def setting_value(output, key):
    match = re.search(rf"(?m)^{re.escape(key)} = (\[\]|\[.*?\n\]|[^\n]+)", output, re.S)
    if not match:
        raise ValueError(f"cannot read {key} from Ruff --show-settings")
    return match[1][1:-1] if match[1].startswith("[") else match[1]


def parse_exceptions(output):
    marker = "linter.per_file_ignores = {"
    _, found, tail = output.partition(marker)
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


def load_config(source):
    config = json.loads(source)
    if not isinstance(config, dict):
        raise ValueError("lint configuration must be an object")
    percent = config.get("headroom_percent", 90)
    if type(percent) not in (int, float) or not 0 <= percent <= 100:
        raise ValueError("headroom_percent must be a number from 0 to 100")
    if any(not isinstance(config[key], dict) for key in ("limits", "baseline", "aggregates")):
        raise ValueError("limits, baseline and aggregates must be objects")
    if any(type(value) is not int or value < 1 for value in config["limits"].values()):
        raise ValueError("limits must be positive integers")
    for rel, count in config["baseline"].items():
        if type(count) is not int or count < 0:
            raise ValueError(f"{rel}: line baseline must be a nonnegative integer")
    if any(not isinstance(value, str) or not value for value in config["aggregates"].values()):
        raise ValueError("aggregate fragment directories must be nonempty strings")
    return config


def stale_entries(paths, config, settings):
    for rel in sorted(config["baseline"].keys() | settings["exceptions"].keys()):
        if rel in paths:
            continue
        edits = []
        if rel in config["baseline"]:
            edits.append(f"delete the {rel!r} baseline entry in {LIMITS}")
        if rel in settings["exceptions"]:
            edits.append(f"delete the {rel!r} per-file-ignores entry in {RUFF_CONFIG}")
        yield Finding("stale-exception", f"{rel}: excepted file is missing", " and ".join(edits))


def input_finding(rule, error, action):
    return Finding(rule, " ".join(str(error).split()), action)


def find_ruff(root):
    for directory in (root, Path(__file__).resolve().parents[1]):
        local = directory / ".venv/bin/ruff"
        if local.is_file():
            return str(local)
    return shutil.which("ruff")


def run_lint(root, base=None, update=False):
    ruff = find_ruff(root)
    if not ruff:
        return [Finding("ruff-install", "Ruff is missing", install_action())], [], False

    findings = list(ruff_findings(root, ruff))
    if findings and findings[0].rule in {"ruff-version", "ruff-config"}:
        return findings, [], False
    try:
        settings = ruff_settings(root, root / RUFF_CONFIG, ruff)
    except (OSError, ValueError, KeyError, TypeError) as error:
        findings.append(input_finding("ruff-config", error, f"edit {RUFF_CONFIG} to correct the setting named above"))
        return findings, [], False
    try:
        config = load_config((root / LIMITS).read_text(encoding="utf-8"))
    except (OSError, ValueError, KeyError, TypeError) as error:
        findings.append(input_finding("lint-config", error, f"fix the reported entry in {LIMITS}, then rerun python3 tools/repo.py lint"))
        return findings, [], False

    paths = set(files(root))
    findings.extend(stale_entries(paths, config, settings))
    lowered, names = check_files(root, sorted(paths), config, base, findings)
    warnings = []
    if base:
        try:
            merge_base = lint_git(root, "merge-base", "--", base, "HEAD").strip()
            warnings = check_pr(root, merge_base, config, settings, ruff, paths, names, findings)
        except (OSError, ValueError, KeyError, TypeError) as error:
            findings.append(input_finding("lint-base", error,
                                           "run git fetch origin, then rerun with --base set to an existing valid base such as origin/main"))
    updated = update and not findings and lowered != config["baseline"]
    if updated:
        config["baseline"] = lowered
        (root / LIMITS).write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
    return findings, warnings, updated


def command(root, base, update, json_output, cap, out, quiet):
    findings, warnings, updated = run_lint(root, base, update)
    if findings:
        decision = f"action: {findings[0].action}"
    else:
        decision = "ok: lint passed" + ("; lowered the size baseline" if updated else "")
    if json_output:
        out(json.dumps({"findings": [item._asdict() for item in findings],
                        "warnings": [item._asdict() for item in warnings], "decision": decision}))
    else:
        for warning in warnings[:cap]:
            out(f"warning: {warning.detail}")
            out(f"action: {warning.action}")
        for finding in findings[:cap]:
            out(f"error: {finding.rule}: {finding.detail}")
            out(f"action: {finding.action}")
        omitted = max(len(findings), len(warnings)) - cap if cap is not None else 0
        if omitted > 0:
            out(f"… {omitted} more")
            out("action: rerun the same command with --full")
        if not findings and not quiet:
            out(decision)
    return int(bool(findings))


def run_with_lint(args, root, lint, check, check_kwargs, out=print):
    lint_lines, check_lines = [], []
    lint_rc, check_rc = 0, None
    try:
        lint_rc = lint(root, args.base, full=args.full, quiet=True, out=lint_lines.append)
        check_rc = check(root, args.base, out=check_lines.append, full=args.full, **check_kwargs)
    finally:
        if check_rc == 0 and lint_rc:
            check_lines = check_lines[:-1]
        lint_last = check_rc is None or (lint_rc and (check_rc == 0 or args.cmd == "check-pr"))
        for line in (*check_lines, *lint_lines) if lint_last else (*lint_lines, *check_lines):
            out(line)
    return lint_rc | check_rc
