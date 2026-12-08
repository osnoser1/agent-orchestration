"""Workflow load estimates and pull request validation."""

import json
from pathlib import Path
import posixpath
import re
from .repo_common import (
    ORCH_SCRIPTS,
    REPO_ROOT,
    Report,
    SKILL_PATH,
    capped,
    load_behaviour,
    load_repo_tool,
    read_text,
    sh,
)
from .repo_markdown import (
    INLINE_LINK_RE,
    PR_HEADING,
    SCHEME_RE,
    SKILL_WORD_BUDGET,
    blank_code,
    markdown_headings,
    strip_pr_comments,
    split_frontmatter,
)
from .repo_versions import check_base, git_files, git_output


LOAD_ROUTES = "tools/workflow-load.json"


ORCH_LINE_WARNING = 250
PR_SECTIONS = ("Generality", "Configurability", "Determinism", "Verification", "Not verified")


# ---------- workflow load ----------
LOAD_PATH = re.compile(r"references/[\w.-]+\.md")
LOAD_ANCHOR = re.compile(r"[\w-]+")
LOAD_BARE = re.compile(r"`(references/[\w.-]+\.md(?:#[\w-]+)?)`")


def load_pointers(file, prose):
    """Resolve the skill's inline links and code-form reference pointers."""
    for match in INLINE_LINK_RE.finditer(prose):
        path, _, anchor = match[1].partition("#")
        if path and not SCHEME_RE.match(path):
            yield posixpath.normpath(posixpath.join(posixpath.dirname(file), path)), anchor
        elif not path and anchor:
            yield file, anchor
    for match in LOAD_BARE.finditer(prose):
        path, _, anchor = match[1].partition("#")
        yield path, anchor


def load_counts(text):
    return len(text.split()), (len(text) + 3) // 4


def workflow_load(read, manifest):
    """Return entrypoint budget and (words, approximate tokens, selected routes) per workflow."""
    if not isinstance(manifest, dict) or not manifest:
        raise ValueError(f"{LOAD_ROUTES} must map workflow names to routes")
    documents = {}

    def document(file):
        if file not in documents:
            text = read(SKILL_PATH + file)
            prose = blank_code(text, inline=False)
            lines = text.splitlines(keepends=True)
            headings = list(markdown_headings(prose))
            sections = {
                slug: range(start, next((line for line, level, _ in headings[i + 1:] if level <= depth), len(lines)))
                for i, (start, depth, slug) in enumerate(headings)
            }
            documents[file] = (text, prose.split("\n"), lines, sections)
        return documents[file]

    entry, prose, _, _ = document("SKILL.md")
    entry_points = set(load_pointers("SKILL.md", "\n".join(prose)))
    result = {}
    for name, routes in manifest.items():
        if (not name.strip() or not name.isprintable() or not isinstance(routes, list) or not routes
                or any(not isinstance(route, str) for route in routes) or len(set(routes)) != len(routes)):
            raise ValueError(f"{LOAD_ROUTES}: {name!r} needs a nonempty list of unique routes")
        pending = {}
        for route in routes:
            file, _, anchor = route.partition("#")
            if not LOAD_PATH.fullmatch(file) or ("#" in route and not LOAD_ANCHOR.fullmatch(anchor)):
                raise ValueError(f"{name}: invalid route {route!r}")
            _, _, lines, sections = document(file)
            if anchor and anchor not in sections:
                raise ValueError(f"{name}: route {route} has no such section")
            pending[(file, anchor)] = sections[anchor] if anchor else range(len(lines))

        reachable = set(entry_points)
        selected = {}
        while pending:
            ready = [key for key in pending if key in reachable or (key[0], "") in reachable]
            if not ready:
                file, anchor = next(iter(pending))
                route = file + ("#" + anchor if anchor else "")
                raise ValueError(f"{name}: {route} is not routed from SKILL.md or a selected section")
            for file, anchor in ready:
                span = pending.pop((file, anchor))
                _, prose, _, sections = document(file)
                selected.setdefault(file, set()).update(span)
                reachable.update(load_pointers(file, "\n".join(prose[span.start:span.stop])))
                reachable.update((file, slug) for slug, child in sections.items()
                                 if span.start <= child.start and child.stop <= span.stop)

        loaded = "\n".join("".join(document(file)[2][i] for i in sorted(indices))
                           for file, indices in selected.items())
        result[name] = (*load_counts(entry + "\n" + loaded), routes)
    return len(split_frontmatter(entry)[1].split()), result


def cmd_load(root, full=False, out=print):
    def read(path):
        return read_text(root, path)

    try:
        words, workflows = workflow_load(read, json.loads(read(LOAD_ROUTES)))
    except (OSError, ValueError) as exc:
        out(f"error: load: {exc}")
        out(f"error: 1 problem(s); action: fix {LOAD_ROUTES} or its Markdown targets and rerun load")
        return 1
    out(f"SKILL.md body: {words}/{SKILL_WORD_BUDGET} words")
    summaries = []
    for name, (words, tokens, routes) in workflows.items():
        summaries.append(f"{name}: {words} words, ~{tokens} tokens ({len(routes)} reference selections)")
        if full:
            summaries.extend(f"  {route}" for route in routes)
    for line in capped(summaries, full):
        out(line)
    out(f"ok: estimated {len(workflows)} workflows (SKILL.md included; 4 characters per approximate token)")
    return 0


def pr_load_deltas(root, base, run):
    """Compare committed docs and route maps, seeded by HEAD before the map existed."""
    def git(*args):
        rc, output = run(["git", *args], root)
        if rc:
            raise ValueError(f"cannot read workflow load evidence with git {args[0]} ({args[1]})")
        return output

    def measure(ref, routes):
        def read(path):
            return git("show", f"{ref}:{path}")

        return workflow_load(read, routes)

    # Old repositories and isolated PR-check fixtures have no report to compare.
    if LOAD_ROUTES not in git("ls-tree", "--name-only", "HEAD", "--", LOAD_ROUTES).splitlines():
        if LOAD_ROUTES in git("ls-tree", "--name-only", base, "--", LOAD_ROUTES).splitlines():
            raise ValueError(f"restore {LOAD_ROUTES} in HEAD")
        return []
    merge_base = git("merge-base", base, "HEAD").strip()
    head_routes = json.loads(git("show", f"HEAD:{LOAD_ROUTES}"))
    base_routes = head_routes
    if LOAD_ROUTES in git("ls-tree", "--name-only", merge_base, "--", LOAD_ROUTES).splitlines():
        base_routes = json.loads(git("show", f"{merge_base}:{LOAD_ROUTES}"))
    _, before = measure(merge_base, base_routes)
    _, after = measure("HEAD", head_routes)
    empty = (0, 0, [])
    deltas = []
    for name in dict.fromkeys([*after, *before]):
        words, tokens, _ = after.get(name, empty)
        old_words, old_tokens, _ = before.get(name, empty)
        deltas.append(f"load delta {name}: {words - old_words:+d} words, {tokens - old_tokens:+d} approx tokens")
    return deltas


# ---------- check-pr ----------
def pr_sections(body, titles):
    sections = {title: [] for title in titles}
    lines = strip_pr_comments(body).split("\n")
    plain = blank_code("\n".join(lines), inline=False).split("\n")
    headings = [(i, m) for i, line in enumerate(plain) if (m := PR_HEADING.match(line))]
    for i, (line, heading) in enumerate(headings):
        title = heading[2].strip().rstrip("#").strip()
        if heading[1] == "##" and title in sections:
            end = headings[i + 1][0] if i + 1 < len(headings) else len(lines)
            sections[title].append("\n".join(lines[line + 1:end]))
    return sections


def pr_body_errors(body):
    for title, entries in pr_sections(body, PR_SECTIONS).items():
        if len(entries) != 1:
            yield "expected one ## %s section" % title
            continue
        content = re.sub(r"(?m)^ {0,3}(?:#{1,6}[ \t]+|`{3,}|~{3,}).*$", "", entries[0])
        words = re.sub(r"[^\w/]+", " ", content).strip().lower()
        if not words or words in {"tbd", "todo", "n/a", "placeholder", "fill in"}:
            yield "fill in ## %s" % title


FRICTION_ROW = re.compile(r"^- ([a-z][a-z0-9-]*): (\d+) -> (\d+)(?: \| (.+))?$")


def pr_friction_errors(body, before, after, raised, new_flags, *, suggestions):
    retired = before.keys() - after.keys()
    reasons_required = retired | raised.keys() | new_flags.keys()
    required = (before.keys() ^ after.keys()) | raised.keys() | new_flags.keys()
    if not required:
        return

    def suggest(name):
        suffix = " | <reason>" if name in reasons_required else ""
        suggestions[name] = f"- {name}: {before.get(name, 0)} -> {after.get(name, 0)}{suffix}"

    entries = pr_sections(body, ("Friction",))["Friction"]
    if len(entries) != 1:
        for name in sorted(required):
            suggest(name)
        yield "expected one ## Friction section"
        return
    rows = {}
    for line in blank_code(entries[0], inline=False).splitlines():
        line = line.strip()
        if line in {"", "- none: no gate behaviour change"}:
            continue
        row = FRICTION_ROW.fullmatch(line)
        if not row:
            yield "use '- scenario: before -> after | reason for retirement, budget increase, or added flag' in ## Friction"
            continue
        name, old, new, reason = row.groups()
        if name not in before.keys() | after.keys() or name in rows:
            yield f"unknown or duplicate Friction scenario: {name}"
            continue
        rows[name] = reason
        if name in required and (int(old), int(new)) != (before.get(name, 0), after.get(name, 0)):
            suggest(name)
            yield f"Friction for {name}: expected {before.get(name, 0)} -> {after.get(name, 0)} orch.py invocations"
    for name in sorted(required - rows.keys()):
        suggest(name)
        yield f"report the change to {name} in ## Friction"
    for name in sorted(reasons_required & rows.keys()):
        reason = (rows[name] or "").strip()
        if not reason or reason.casefold().strip(".") in {"tbd", "todo", "n/a", "none", "placeholder", "<reason>"}:
            suggest(name)
            if name in retired:
                yield f"state a reason in ## Friction for retiring {name}"
            if name in raised:
                old, new = raised[name]
                yield f"state a reason in ## Friction for raising the {name} budget from {old} to {new}"
            if name in new_flags:
                flags = ', '.join(f'{command} {flag}' for command, flag in sorted(new_flags[name]))
                yield f"state a reason in ## Friction for flags added to {name}: {flags}"


def pr_happy_path_errors(root, base, body, run, changes, suggestions):
    behaviour = load_behaviour()
    if not changes & {behaviour.HAPPY_PATHS, behaviour.BUDGETS}:
        return
    merge_base = git_output(root, run, "merge-base", base, "HEAD").strip()
    def read_json(rev, path):
        return behaviour.read_workflow_json(rev, path, lambda source: git_output(root, run, "show", source))
    head_config = read_json("HEAD", behaviour.BUDGETS)
    after, new, after_flags = behaviour.scenario_budgets(read_json("HEAD", behaviour.HAPPY_PATHS), head_config)
    if not git_files(root, run, merge_base, behaviour.BUDGETS):
        yield from pr_friction_errors(body, {}, after, {}, {}, suggestions=suggestions)
        return
    base_config = read_json(merge_base, behaviour.BUDGETS)
    before, old, before_flags = behaviour.scenario_budgets(read_json(merge_base, behaviour.HAPPY_PATHS), base_config)
    raised, new_flags = behaviour.happy_path_growth(before, after, old, new, before_flags, after_flags, head_config["default"])
    yield from pr_friction_errors(body, before, after, raised, new_flags, suggestions=suggestions)


def cmd_check_pr(root, base, body_file, out=print, run=sh, orch_line_warning=ORCH_LINE_WARNING, full=False):
    retries = load_repo_tool("repo_retry")
    retry = retries.check_pr_command(root, REPO_ROOT, base, body_file, orch_line_warning, ORCH_LINE_WARNING, full)
    rc, diff = ((1, "") if not base or base.startswith("-") else
                run(["git", "diff", "--no-renames", "--numstat", "-z", base + "...HEAD"], root))
    if rc:
        out("error: check-pr: cannot compare PR paths from %r to HEAD" % base)
        retries.emit_retry(out, "error: 1 problem(s); action: fetch the PR base", retry)
        return 1
    changes = {path: (added, removed) for added, removed, path in
               (line.split("\t", 2) for line in diff.rstrip("\0").split("\0") if line)}
    delta = sum(int(added) - int(removed) for path, (added, removed) in changes.items()
                if path.startswith(ORCH_SCRIPTS) and path.endswith(".py") and added.isdecimal() and removed.isdecimal())
    warning = f" (warning: exceeds +{orch_line_warning}; explain the growth in the PR)" if delta > orch_line_warning else ""
    out(f"scripts line delta (all Python modules): {delta:+d}{warning}")
    try:
        load_deltas = pr_load_deltas(root, base, run)
    except ValueError as exc:
        out(f"error: check-pr: {exc}")
        retries.emit_retry(out, f"error: 1 problem(s); action: fix {LOAD_ROUTES} or its Markdown targets", retry)
        return 1
    for line in capped(load_deltas, full):
        out(line)
    report = Report()
    mechanical = check_base(root, report, base, run, "HEAD")
    if report.errors:
        for line in report.render_compact(full):
            out(line)
        retries.emit_retry(out, report.closing(command=None), retry, ", then rerun ")
        return 1
    if mechanical:
        out("ok: mechanical release matches the pending fragments")
        return 0
    if not diff:
        out("ok: PR does not change the published skill")
        return 0
    suggestions = {}
    action = "fill in the PR body using .github/pull_request_template.md"
    try:
        skill_changed = any(path.startswith(SKILL_PATH) for path in changes)
        try:
            body = Path(body_file).read_text(encoding="utf-8")
        except FileNotFoundError:
            if skill_changed:
                raise
            body = ""
        errors = list(pr_body_errors(body)) if skill_changed else []
        errors += list(pr_happy_path_errors(root, base, body, run, changes.keys(), suggestions))
    except (OSError, UnicodeError):
        errors = ["cannot read --body-file"]
        action = "pass an existing UTF-8 file to --body-file (correct the path in the command)"
    except ValueError as exc:
        errors.append(f"cannot check happy-path friction: {exc}")
        action = "run git fetch origin and retry with a valid base" if str(exc).startswith("git ") else getattr(exc, "action", str(exc))
    except (KeyError, TypeError) as exc:
        errors.append(f"cannot check happy-path friction: {exc}")
        action = "correct the workflows in tests/fixtures/happy-paths.json and budgets in tools/happy-path-budgets.json"
    for error in errors:
        out("error: check-pr: " + error)
    if errors:
        if suggestions:
            out("Keep affected scenarios and replace any <reason>. Paste under ## Friction:")
            for row in suggestions.values():
                out(row)
            action = "fix the PR body with the ## Friction rows above and the PR template"
        retries.emit_retry(out, f"error: {len(errors)} problem(s); action: {action}", retry)
        return 1
    behaviour = load_behaviour()
    if skill_changed or changes.keys() & {behaviour.HAPPY_PATHS, behaviour.BUDGETS}:
        out("ok: PR body has all required sections")
    else:
        out("ok: PR does not change the published skill")
    return 0
