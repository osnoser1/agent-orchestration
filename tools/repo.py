#!/usr/bin/env python3
"""Maintainer tooling for this repository (not shipped with the skill).

Stdlib only, Python 3.9+; run it as `python3 -I tools/repo.py <command>`.

Commands:
  check [--base REF] [--root DIR]   repo-wide rules; exit 0 ok, 1 on any `error:` line
  check --self-test                 build broken fixture trees and assert every rule fires
  check-pr --body-file FILE         report workflow deltas and validate skill PR bodies
  load                             estimate Markdown loaded by common workflows
  bump X.Y.Z | --next PART          write a new, higher version to every file in tools/versions.json
  behaviour [--live ...]           replay action traces or opt into paired live evaluation
  conformance [--harness ID ...]   replay versioned harness evidence offline
  golden-diff [--base REF]          per-group count and decision changes of tests/fixtures/golden vs REF
  release [--publish]               verify release preconditions; dry run unless --publish

Output contract (tests/test_output_contract.py is the source of truth): compact by
default, every list capped at 10 per rule followed by `… N more (rerun with --full)`,
no color, no prompts, and the last line is the decision: `ok: …` or
`error: N problem(s); action: <fix or rerun hint>`. `--full` prints every line.

Data files (all under tools/): versions.json (version locators), harnesses.json
(single source for harness lists), pinned-rules.json (rules that must stay in
the docs), model-id-allowlist.json (intentional unknown model-id tokens).

Model-id allowlist: entries are exact, case-insensitive tokens; there is no
globbing. A family prefix written in docs as `claude-opus-*` is read as the
token `claude-opus` (trailing `-` and `.` are stripped), so allow `claude-opus`;
an effort suffix (`-high`, ...) on a catalog id needs no entry.

Output: one line per problem, `error: <rule>: <message>` (fails the run);
`note:` lines appear with --full, except when a check needs to report that it skipped optional input.
Rules: version, version-git (git could not answer for --base), harness, links, pointers, budget,
leak, private-terms, model, pinned, knobs, skills, cli, done-when.

Rule `pointers`: in skills/**/*.md, README.md and AGENTS.md, a section pointer ``(`references/x.md`, **Heading**``
(any `, step N` tail is ignored) must name a heading of that file, ignoring case, backticks, emphasis and a trailing
` (…)` or `: …` qualifier on the heading; `references/x.md#anchor` outside a markdown link must name a GitHub slug in
it. `references/` resolves in the citing skill, or in any skills/*/ for README.md and AGENTS.md. Same-file pointers
(`**Heading**, above`) are not checked.

Rule `cli` (docs <-> CLI): imports `build_parser()` from skills/agent-orchestration/scripts/orch.py and
tools/repo.py under the checked root, then reads every checked markdown file (the `links` set, README.md and
AGENTS.md included). Only code is scanned: inline code spans and fenced lines (a trailing `\\` joins the next
line; ` # comment` tails are dropped). Each `orch.py <sub>` / `repo.py <sub>` mention must name a real subcommand,
and the `--flags` after it, up to the next mention in the same span, must belong to that subcommand (or be --help).
Every subcommand of either script must also be mentioned in README.md.

Rule `done-when`: every `## N.` step of skills/*/SKILL.md, and every `##` section of skills/*/references/*.md that
holds an ordered list (two or more items starting at column 0), needs a line starting `*Done when*` before the next
`##` heading. Lookup lists (rankings, fallback orders) are exempt through tools/done-when-exempt.json, which maps a
file to its exempt section titles; an entry naming a missing section is an error.
"""
import argparse
import ast
import glob
import importlib.util
import json
import os
import posixpath
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from urllib.parse import unquote

HERE = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(HERE)

SKILL_WORD_BUDGET = 1500  # SKILL.md body words
AGENTS_MAX_LINES = 150
VENDORED_PREFIXES = (".agents/skills/writing-for-agents/",)  # `npx skills update` owns these
CAP = 10  # list items shown per rule unless --full
RULE_FIX = {  # one fix hint per rule, joined into the closing `error: N problem(s); action: …` line
    "version": "run python3 tools/repo.py bump <X.Y.Z> (the version files must agree first)",
    "version-git": "run: git fetch --unshallow (or git fetch origin), then rerun with the same --base",
    "harness": "edit the list or table to match tools/harnesses.json (alphabetical)",
    "links": "fix or remove the broken link or anchor",
    "budget": "shorten the file to its budget",
    "leak": "replace the path or email with a placeholder",
    "private-terms": "replace private terms with placeholders or fix the check input named above",
    "model": "use a catalog id or alias, or add the token to tools/model-id-allowlist.json",
    "pinned": "restore the pinned phrase, or change it together with its tools/pinned-rules.json entry",
    "knobs": "sync preference and policy keys with assets.example.yaml and references/repo-policy.md",
    "skills": "restore skills/*/SKILL.md",
    "cli": "fix the doc to match `--help`, or add the missing subcommand mention to README.md",
    "pointers": "point at an existing heading of that file (or fix the heading the pointer names)",
    "done-when": "add a `*Done when*: <checkable bound>` line to the section, or list a lookup section in tools/done-when-exempt.json",
}
SEMVER = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")
EFFORT_SUFFIX = re.compile(r"^(.+)-(none|low|medium|high|xhigh|max|ultra)$")

# Tokens that look like model ids: Anthropic family names, gpt-<digit|o>, gemini-<digit|pro|flash>.
MODEL_RE = re.compile(
    r"(?<![A-Za-z0-9_./-])((?:claude-(?:opus|sonnet|haiku|fable)|gpt-[0-9o]|gemini-(?:[0-9]|pro|flash))[A-Za-z0-9.-]*)"
)
LEAK_PATH_RE = re.compile(r"(?:/home/[A-Za-z0-9._-]+/|/Users/[A-Za-z0-9._-]+/|[A-Za-z]:\\Users\\)")
EMAIL_OK_LOCALS = ("noreply", "no-reply", "git")  # `git@github.com:owner/repo` is an ssh remote, not a person
EMAIL_RE = re.compile(r"\b([A-Za-z0-9._%+-]+)@([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,})\b")
INLINE_LINK_RE = re.compile(r"!?\[[^\]]*\]\(\s*<?([^)\s>]+)>?(?:\s+\"[^\"]*\")?\s*\)")
REF_LINK_RE = re.compile(r"^\s{0,3}\[(?!\^)[^\]]+\]:\s*<?(\S+?)>?(?:\s+.*)?$")
ANCHOR_TAG_RE = re.compile(r"<a\s[^>]*?\b(?:id|name)=[\"']([^\"']+)[\"']", re.I)
FENCE_OPEN_RE = re.compile(r"^\s{0,3}(`{3,}|~{3,})")
FENCE_CLOSE_RE = re.compile(r"^\s{0,3}(`{3,}|~{3,})\s*$")  # a closing fence carries no info string
SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")
SKILL_PATH = "skills/agent-orchestration/"
LOAD_ROUTES = "tools/workflow-load.json"
ORCH_ENTRY = SKILL_PATH + "scripts/orch.py"
ORCH_CORE = SKILL_PATH + "scripts/orch_core.py"
ORCH_SOURCES = {ORCH_ENTRY, ORCH_CORE}
CLI_SCRIPTS = (("orch", ORCH_ENTRY), ("repo", "tools/repo.py"))
ORCH_LINE_WARNING = 250
PR_SECTIONS = ("Generality", "Configurability", "Determinism")
CLI_MENTION_RE = re.compile(r"\b(orch|repo)\.py[ \t]+([a-z][a-z-]*)\b")
CLI_FLAG_RE = re.compile(r"(?<![\w-])(--[a-z][a-z0-9-]*)")
INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
DONE_WHEN_RE = re.compile(r"^\*Done when\*", re.M)
ORDERED_ITEM_RE = re.compile(r"^\d+[.)][ \t]", re.M)
STEP_HEADING_RE = re.compile(r"^##\s+\d+\.")
POINTER_PATH = r"((?:skills/[\w.-]+/)?references/[\w.-]+\.md)"
POINTER_BOLD_RE = re.compile(r"\(`?" + POINTER_PATH + r"`?,\s*\*\*([^*]+?)\*\*")  # (`references/x.md`, **Heading**
POINTER_ANCHOR_RE = re.compile(r"(?<![\w/(.\]<-])" + POINTER_PATH + r"#([\w-]+)")  # not a [link](target): `links` owns those


# ---------- plumbing ----------
def more(n):
    return "… %d more (rerun with --full)" % n


def capped(items, full):
    """`items` limited to CAP unless `full`, plus a trailing `… N more` entry when some were cut."""
    items = list(items)
    if full or len(items) <= CAP:
        return items
    return items[:CAP] + [more(len(items) - CAP)]


class Report:
    def __init__(self):
        self.lines = []  # (kind, text)
        self.briefs = []  # short facts for the closing `ok:` line
        self.compact_notes = []

    def error(self, rule, msg):
        self.lines.append(("error", "%s: %s" % (rule, msg)))

    def note(self, msg, brief=False, compact=False):
        self.lines.append(("note", msg))
        if brief:
            self.briefs.append(msg)
        if compact:
            self.compact_notes.append("note: " + msg)

    @property
    def errors(self):
        return [t for k, t in self.lines if k == "error"]

    def render(self):
        return ["%s: %s" % (k, t) for k, t in self.lines]

    def render_compact(self, full=False):
        """Error lines grouped and capped per rule, plus notes selected for compact output."""
        if full:
            return self.render()
        groups = {}
        for t in self.errors:
            groups.setdefault(t.split(":", 1)[0], []).append("error: " + t)
        return [line for lines in groups.values() for line in capped(lines, False)] + self.compact_notes

    def closing(self):
        """The last line: `ok: …` or `error: N problem(s); action: …`."""
        errors = self.errors
        if not errors:
            return "ok: all checks passed" + (" (%s)" % "; ".join(self.briefs) if self.briefs else "")
        rules = []
        for t in errors:
            rule = t.split(":", 1)[0]
            if rule not in rules:
                rules.append(rule)
        hints = "; ".join("%s: %s" % (r, RULE_FIX[r]) if r in RULE_FIX else r for r in rules)
        return "error: %d problem(s); action: %s, then rerun python3 tools/repo.py check" % (len(errors), hints)


def sh(argv, cwd):
    """Run a command; return (returncode, output): stdout, plus stderr when it fails. Missing binaries return 127."""
    try:
        p = subprocess.run(argv, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
    except OSError as exc:
        return 127, str(exc)
    return p.returncode, p.stdout if p.returncode == 0 else p.stdout + p.stderr


def read_text(root, rel):
    with open(os.path.join(root, rel), encoding="utf-8") as fh:
        return fh.read()


def load_json(root, rel, report, rule, required=True):
    path = os.path.join(root, rel)
    if not os.path.isfile(path):
        if required:
            report.error(rule, "%s is missing" % rel)
        return None
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except ValueError as exc:
        report.error(rule, "%s is not valid JSON (%s)" % (rel, exc))
        return None


def semver_tuple(v):
    return tuple(int(x) for x in v.split("."))


def list_md(root):
    """Tracked (or untracked, not ignored) *.md files, minus vendored skills.

    Asks git first (`.git` is a file in worktrees and submodules); walks the tree only when git fails.
    """
    rc, out = sh(["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"], root)
    rels = {p for p in out.split("\0") if p} if rc == 0 else set()
    if rc != 0:
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d != ".git"]
            for fn in filenames:
                rels.add(os.path.relpath(os.path.join(dirpath, fn), root).replace(os.sep, "/"))
    return sorted(
        p for p in rels
        if p.endswith(".md")
        and not p.startswith(VENDORED_PREFIXES)
        and os.path.isfile(os.path.join(root, p))
    )


def split_frontmatter(text):
    m = re.match(r"^---\n.*?\n---\n", text, re.S)
    return (text[: m.end()], text[m.end():]) if m else ("", text)


def blank_code(text, inline=True):
    """Blank fenced blocks (and optionally inline code spans), keeping line numbers."""
    out, fence = [], None
    for line in text.split("\n"):
        if fence:
            m = FENCE_CLOSE_RE.match(line)
            if m and m.group(1)[0] == fence[0] and len(m.group(1)) >= len(fence):
                fence = None
            out.append("")
        elif FENCE_OPEN_RE.match(line):
            fence = FENCE_OPEN_RE.match(line).group(1)
            out.append("")
        else:
            out.append(re.sub(r"`[^`\n]*`", "", line) if inline else line)
    return "\n".join(out)


def markdown_headings(body):
    """Yield (line, depth, GitHub slug) from Markdown with fenced blocks blanked."""
    seen = {}
    for index, line in enumerate(body.split("\n")):
        m = re.match(r"^\s{0,3}(#{1,6})\s+(.*?)\s*#*\s*$", line)
        if not m:
            continue
        title = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", m.group(2))
        title = re.sub(r"[`*]", "", title)
        title = re.sub(r"(?<![A-Za-z0-9])_+(\S.*?)_+(?![A-Za-z0-9])", r"\1", title)  # _emphasis_, not snake_case
        slug = re.sub(r"[^\w\- ]", "", title.lower()).replace(" ", "-")
        n = seen.get(slug, 0)
        seen[slug] = n + 1
        yield index, len(m.group(1)), slug if n == 0 else "%s-%d" % (slug, n)


def heading_slugs(text):
    """GitHub-style ATX and explicit HTML anchors."""
    body = blank_code(text, inline=False)
    return {a.lower() for a in ANCHOR_TAG_RE.findall(body)} | {slug for _, _, slug in markdown_headings(body)}


# ---------- rule: version ----------
def version_cfg(root, report):
    cfg = load_json(root, "tools/versions.json", report, "version")
    if not isinstance(cfg, dict) or not isinstance(cfg.get("files"), list) or not cfg["files"]:
        if cfg is not None:
            report.error("version", "tools/versions.json needs a non-empty \"files\" list")
        return None
    return cfg


def find_version(text, pattern):
    """Return (version, span) when `pattern` has exactly one match, else None."""
    ms = list(re.finditer(pattern, text, re.M))
    if len(ms) != 1 or not ms[0].groups():
        return None
    return ms[0].group(1), ms[0].span(1)


def read_versions(root, cfg, report):
    found = {}
    for entry in cfg["files"]:
        rel = entry.get("file", "")
        try:
            with open(os.path.join(root, rel), encoding="utf-8", newline="") as fh:
                text = fh.read()
        except OSError:
            report.error("version", "%s is missing" % rel)
            continue
        hit = find_version(text, entry.get("pattern", ""))
        if hit is None:
            report.error("version", "%s: pattern must match exactly one version" % rel)
            continue
        if not SEMVER.match(hit[0]):
            report.error("version", "%s: %r is not X.Y.Z" % (rel, hit[0]))
            continue
        found[rel] = hit[0]
    return found


def check_versions(root, report):
    cfg = version_cfg(root, report)
    if cfg is None:
        return None, None
    found = read_versions(root, cfg, report)
    if len(set(found.values())) > 1:
        report.error("version", "files disagree: " + ", ".join("%s=%s" % kv for kv in sorted(found.items())))
        return cfg, None
    if len(found) != len(cfg["files"]):
        return cfg, None
    return cfg, next(iter(found.values()))


def check_base(root, report, cfg, current, base, run):
    """PR guard: guarded paths changed since the merge-base => version must increase."""
    rc, mb = run(["git", "merge-base", base, "HEAD"], root)
    mb = mb.strip()
    if rc != 0 or not mb:
        report.error("version-git", "cannot find a merge-base with %s; run: git fetch --unshallow (or git fetch origin)" % base)
        return
    rc, diff = run(["git", "diff", "--name-only", "--no-renames", mb], root)  # a rename must list its old path too
    if rc != 0:
        report.error("version-git", "git diff against merge-base %s failed: %s" % (mb[:7], diff.strip() or "no output"))
        return
    rc, untracked = run(["git", "ls-files", "--others", "--exclude-standard"], root)
    if rc != 0:
        report.error("version-git", "git ls-files failed: %s" % (untracked.strip() or "no output"))
        return
    changed = {p for p in (diff + "\n" + untracked).split("\n") if p}
    guards = tuple(cfg.get("guarded_paths") or [])
    touched = sorted(p for p in changed if p.startswith(guards))
    if not touched:
        report.note("no files under %s changed since %s; no version bump needed" % (", ".join(guards), base))
        return
    first = cfg["files"][0]
    rc, old_text = run(["git", "show", "%s:%s" % (mb, first["file"])], root)
    hit = find_version(old_text, first["pattern"]) if rc == 0 else None
    if hit is None:
        report.note("%s has no version at merge-base %s; skipping bump check" % (first["file"], mb[:7]), brief=True)
        return
    old = hit[0]
    if not SEMVER.match(old):
        report.note("%s has a non-semver version %r at merge-base; skipping bump check" % (first["file"], old), brief=True)
        return
    if current is None:
        return  # sync error already reported
    if semver_tuple(current) <= semver_tuple(old):
        report.error(
            "version",
            "%d file(s) under %s changed since %s (e.g. %s) but version is %s (was %s); run: python3 tools/repo.py bump <X.Y.Z>"
            % (len(touched), ", ".join(guards), base, touched[0], current, old),
        )
        return
    rc, tip_text = run(["git", "show", "%s:%s" % (base, first["file"])], root)
    tip_hit = find_version(tip_text, first["pattern"]) if rc == 0 else None
    if tip_hit is not None and SEMVER.match(tip_hit[0]):
        tip = tip_hit[0]
        if semver_tuple(current) <= semver_tuple(tip):
            report.error(
                "version",
                "version %s is not above %s on %s; rebase on %s, then run: python3 tools/repo.py bump --next <level>"
                % (current, tip, base, base),
            )


# ---------- rule: harness ----------
def table_first_cells(text):
    lines = text.split("\n")
    for i, line in enumerate(lines):
        if re.match(r"^\|\s*Harness\s*\|", line):
            names = []
            for row in lines[i + 2:]:
                if not row.startswith("|"):
                    break
                names.append(row.split("|")[1].strip())
            return names
    return None


def check_harnesses(root, report):
    names = load_json(root, "tools/harnesses.json", report, "harness")
    if names is None:
        return
    if not isinstance(names, list) or not names or not all(isinstance(n, str) and n for n in names):
        report.error("harness", "tools/harnesses.json must be a non-empty list of names")
        return
    if names != sorted(names, key=str.casefold) or len(set(names)) != len(names):
        report.error("harness", "tools/harnesses.json must be unique and alphabetical: %s" % names)
    for rel, trailing in (("README.md", True), ("skills/agent-orchestration/references/harnesses.md", False)):
        if not os.path.isfile(os.path.join(root, rel)):
            report.error("harness", "%s is missing" % rel)
            continue
        rows = table_first_cells(read_text(root, rel))
        if rows is None:
            report.error("harness", "%s has no table whose header starts with `| Harness |`" % rel)
            continue
        if trailing:
            rows = [r for r in rows if not r.startswith("Others")]
        if rows != names:
            report.error("harness", "%s lists %s; tools/harnesses.json expects %s" % (rel, rows, names))


# ---------- rule: links, budget, leak, model ----------
def load_orch():
    """Import orch.py (its YAML loader reads catalog.yaml)."""
    path = os.path.join(REPO_ROOT, ORCH_ENTRY)
    spec = importlib.util.spec_from_file_location("orch_for_repo_tools", path)
    orch = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(orch)
    return orch


def catalog_ids(root, report):
    """Known model ids and aliases (lowercase) from every skills/*/catalog.yaml."""
    ids = set()
    paths = sorted(glob.glob(os.path.join(root, "skills", "*", "catalog.yaml")))
    if not paths:
        report.error("model", "no skills/*/catalog.yaml found to resolve model ids against")
        return None
    try:
        orch = load_orch()
        for p in paths:
            for m in (orch.load_file(p) or {}).get("models") or []:
                for key in ("id", "aliases"):
                    val = m.get(key)
                    for v in (val if isinstance(val, list) else [val]):
                        if isinstance(v, str):
                            ids.add(v.lower())
    except Exception as exc:  # noqa: BLE001 - report any loader failure as a rule error
        report.error("model", "cannot read catalog.yaml (%s)" % exc)
        return None
    return ids


def check_links(root, report, md_files, texts):
    slug_cache = {}

    def slugs(rel):
        if rel not in slug_cache:
            try:
                slug_cache[rel] = heading_slugs(texts[rel] if rel in texts else read_text(root, rel))
            except OSError:
                slug_cache[rel] = set()
        return slug_cache[rel]

    for rel in md_files:
        stripped = blank_code(texts[rel])
        for lineno, line in enumerate(stripped.split("\n"), 1):
            targets = INLINE_LINK_RE.findall(line)
            m = REF_LINK_RE.match(line)
            if m:
                targets.append(m.group(1))
            for target in targets:
                if SCHEME_RE.match(target) or target.startswith("//"):
                    continue
                path, _, anchor = target.partition("#")
                if path:
                    rel_path = unquote(path)
                    base = root if rel_path.startswith("/") else os.path.dirname(os.path.join(root, rel))
                    dest = os.path.normpath(os.path.join(base, rel_path.lstrip("/")))
                    if not os.path.exists(dest):
                        report.error("links", "%s:%d: %s does not exist" % (rel, lineno, target))
                        continue
                    dest_rel = os.path.relpath(dest, root).replace(os.sep, "/")
                else:
                    dest, dest_rel = None, rel
                if anchor and (dest is None or (os.path.isfile(dest) and dest.endswith(".md"))):
                    if unquote(anchor).lower() not in slugs(dest_rel):
                        report.error("links", "%s:%d: anchor #%s not found in %s" % (rel, lineno, anchor, dest_rel))


def heading_titles(text):
    """Normalised ATX heading texts (code fences skipped): backticks, emphasis and link syntax dropped, lowercase."""
    titles = set()
    for line in blank_code(text, inline=False).split("\n"):
        m = re.match(r"^\s{0,3}#{1,6}\s+(.*?)\s*#*\s*$", line)
        if m:
            titles.add(norm_title(re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", m.group(1))))
    return titles


def norm_title(s):
    s = re.sub(r"(?<!\w)_([^_]+)_(?!\w)", r"\1", s)  # _emphasis_ like **strong**
    return " ".join(re.sub(r"[`*]", "", s).split()).lower()


def pointer_target(root, rel, target):
    """Repo-relative path a pointer names: a full skills/ path as is, else `references/…` in the citing skill (or any skill)."""
    if target.startswith("skills/"):
        return target if os.path.isfile(os.path.join(root, target)) else None
    m = re.match(r"^(skills/[^/]+)/", rel)
    skill_dirs = [m.group(1)] if m else sorted(
        os.path.relpath(p, root).replace(os.sep, "/") for p in glob.glob(os.path.join(root, "skills", "*")))
    for d in skill_dirs:
        if os.path.isfile(os.path.join(root, d, target)):
            return d + "/" + target
    return None


def check_pointers(root, report, md_files, texts):
    """Section pointers (`references/x.md`, **Heading**) and references/x.md#anchor must name a real heading."""
    cache = {}
    for rel in md_files:
        if not (rel.startswith("skills/") or rel in ("README.md", "AGENTS.md")):
            continue
        body = blank_code(texts[rel], inline=False)
        hits = [(m.start(), m.group(1), "**%s**" % m.group(2), norm_title(m.group(2)), None) for m in POINTER_BOLD_RE.finditer(body)]
        hits += [(m.start(), m.group(1), "#" + m.group(2), None, m.group(2).lower()) for m in POINTER_ANCHOR_RE.finditer(body)]
        for start, target, shown, title, anchor in sorted(hits, key=lambda h: h[0]):
            lineno = body.count("\n", 0, start) + 1
            dest = pointer_target(root, rel, target)
            if dest is None:
                report.error("pointers", "%s:%d: pointer to %s %s: no such file" % (rel, lineno, target, shown))
                continue
            if dest not in cache:
                text = texts[dest] if dest in texts else read_text(root, dest)
                cache[dest] = (heading_titles(text), heading_slugs(text))
            titles = cache[dest][0]
            named = title is None or any(t == title or t.startswith((title + " (", title + ":")) for t in titles)
            if not named or (anchor is not None and anchor not in cache[dest][1]):
                report.error("pointers", "%s:%d: pointer to %s %s has no such heading" % (rel, lineno, target, shown))


def check_budgets(root, report, texts):
    skills = sorted(glob.glob(os.path.join(root, "skills", "*", "SKILL.md")))
    if not skills:
        report.error("skills", "no skills/*/SKILL.md found; refusing to pass an empty skill set")
    for path in skills:
        rel = os.path.relpath(path, root).replace(os.sep, "/")
        with open(path, encoding="utf-8") as fh:
            body = split_frontmatter(fh.read())[1]
        words = len(body.split())
        report.note("%s body: %d/%d words" % (rel, words, SKILL_WORD_BUDGET), brief=True)
        if words > SKILL_WORD_BUDGET:
            report.error("budget", "%s body has %d words; budget is %d" % (rel, words, SKILL_WORD_BUDGET))
    if "AGENTS.md" in texts:
        n = len(texts["AGENTS.md"].splitlines())
        if n > AGENTS_MAX_LINES:
            report.error("budget", "AGENTS.md has %d lines; limit is %d" % (n, AGENTS_MAX_LINES))


def check_leaks(report, md_files, texts):
    for rel in md_files:
        for lineno, line in enumerate(texts[rel].split("\n"), 1):
            m = LEAK_PATH_RE.search(line)
            if m:
                report.error("leak", "%s:%d: absolute home path %r" % (rel, lineno, m.group(0)))
            for local, domain in EMAIL_RE.findall(line):
                d = domain.lower()
                if local.lower() in EMAIL_OK_LOCALS or d.startswith("example.") or d.endswith(".example") or d.endswith("noreply.github.com"):
                    continue
                report.error("leak", "%s:%d: email address %s@%s" % (rel, lineno, local, domain))


def check_private_terms(root, report, run, terms_file=None):
    if terms_file is None:
        terms_file = os.path.expanduser(os.environ.get("AO_PRIVATE_TERMS") or "~/.config/agent-orchestration/private-terms.txt")
    try:
        with open(terms_file, encoding="utf-8-sig") as fh:
            terms = {line.casefold() for line in map(str.strip, fh) if line and not line.startswith("#")}
    except FileNotFoundError:
        report.note("private-terms: skipped (terms file missing)", compact=True)
        return
    except (OSError, UnicodeError):
        report.error("private-terms", "cannot read the terms file (AO_PRIVATE_TERMS)")
        return
    if not terms:
        return

    rc, paths = run(["git", "ls-files", "--cached", "-z", "--", "skills/", "tools/", "tests/", ".github/", ".agents/", ".claude-plugin/",
                     "AGENTS.md", "README.md"], root)
    if rc:
        report.error("private-terms", "cannot list tracked files in this checkout")
        return
    for rel in sorted(set(paths.rstrip("\0").split("\0")) - {"", "tools/repo.py"}):
        path = os.path.join(root, rel)
        try:
            if os.path.islink(path):
                lines = os.readlink(path).splitlines()
            elif os.path.isdir(path):
                continue
            else:
                with open(path, encoding="utf-8", errors="replace") as fh:
                    lines = fh.readlines()
            for number, line in enumerate(lines, 1):
                folded = line.casefold()
                if any(term in folded for term in terms):
                    report.error("private-terms", "%s:%d: private term" % (rel, number))
        except FileNotFoundError:
            continue
        except OSError:
            report.error("private-terms", "%s: could not read tracked file" % rel)


def check_models(root, report, md_files, texts):
    """Every model-id-looking token must be a catalog id or alias, or an exact allowlist token (see the module docstring)."""
    known = catalog_ids(root, report)
    if known is None:
        return
    allow = load_json(root, "tools/model-id-allowlist.json", report, "model", required=False) or []
    known |= {str(a).lower() for a in allow}
    for rel in md_files:
        reported = set()
        for lineno, line in enumerate(texts[rel].split("\n"), 1):
            for tok in MODEL_RE.findall(line):
                tok = tok.rstrip(".-")
                low = tok.lower()
                m = EFFORT_SUFFIX.match(low)  # `gemini-4-neon-high` = base id + effort suffix
                if low in known or (m and m.group(1) in known) or low in reported:
                    continue
                reported.add(low)
                report.error(
                    "model",
                    "%s:%d: %s is not a model id or alias in catalog.yaml (add it there, or to tools/model-id-allowlist.json)"
                    % (rel, lineno, tok),
                )


# ---------- rule: pinned ----------
def check_pinned(root, report):
    rules = load_json(root, "tools/pinned-rules.json", report, "pinned")
    if rules is None:
        return
    if not isinstance(rules, list):
        report.error("pinned", "tools/pinned-rules.json must be a list")
        return
    cache = {}
    for i, r in enumerate(rules):
        if not isinstance(r, dict) or not all(isinstance(r.get(k), str) and r.get(k) for k in ("file", "phrase", "source")):
            report.error("pinned", "rule #%d needs non-empty file, phrase, source" % (i + 1))
            continue
        f = r["file"]
        if f not in cache:
            try:
                cache[f] = " ".join(read_text(root, f).split())
            except OSError:
                cache[f] = None
        if cache[f] is None:
            report.error("pinned", "%s (%s) is missing" % (f, r["source"]))
        elif " ".join(r["phrase"].split()) not in cache[f]:
            report.error("pinned", "%s lost a pinned rule from %s: %r" % (f, r["source"], r["phrase"][:70]))


# ---------- rule: knobs ----------

def knob_registry(tree, name):
    node = next((n.value for n in tree.body if isinstance(n, ast.Assign) and any(
        isinstance(t, ast.Name) and t.id == name for t in n.targets)), None)
    if node is None:
        raise ValueError(f"orch.py is missing {name}")
    keys = ast.literal_eval(node)
    if (not isinstance(keys, (list, tuple)) or not keys
            or not all(isinstance(key, str) and key for key in keys) or len(keys) != len(set(keys))):
        raise ValueError(f"{name} must list unique literal keys")
    return set(keys)


def preference_uses(tree, report):
    """Check the registry accessor convention without attempting to track Python aliases."""
    uses = set()
    for scope in tree.body:
        if isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef)) and scope.name == "_preference":
            continue
        for node in ast.walk(scope):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "_preference":
                key = node.args[1] if len(node.args) > 1 else None
                if not isinstance(key, ast.Constant) or not isinstance(key.value, str):
                    report.error("knobs", f"orch.py:{node.lineno}: pass a literal key to _preference")
                else:
                    uses.add(key.value)
            elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "_preference_value"
                  and getattr(scope, "name", "") != "_invalid_preference_namespaces"):
                report.error("knobs", f"orch.py:{node.lineno}: use the registered _preference accessor")
            elif (isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant) and node.slice.value == "preferences"
                  or isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in ("get", "setdefault", "pop")
                  and node.args and isinstance(node.args[0], ast.Constant) and node.args[0].value == "preferences"):
                report.error("knobs", f"orch.py:{node.lineno}: read assets preferences through _preference")
    return uses


def preference_examples(text, namespaces):
    """YAML fields are defaults. Comment prose and examples are ignored by the same loader orch.py uses."""
    config = load_orch().load_yaml(text)["preferences"]

    def visit(group, prefix=""):
        for key, val in group.items():
            path = prefix + key
            yield path
            if path in namespaces and isinstance(val, dict):
                yield from visit(val, path + ".")

    return set(visit(config))


def check_knobs(root, report):
    try:
        source = ORCH_CORE if os.path.isfile(os.path.join(root, ORCH_CORE)) else ORCH_ENTRY
        tree = ast.parse(read_text(root, source))
        preferences = knob_registry(tree, "PREFERENCE_KEYS")
        policies = knob_registry(tree, "POLICY_KEYS")
        namespaces = {key.rsplit(".", i)[0] for key in preferences for i in range(1, key.count(".") + 1)}
        examples = preference_examples(read_text(root, SKILL_PATH + "assets/assets.example.yaml"), namespaces)
        reference = read_text(root, SKILL_PATH + "references/repo-policy.md")
    except (OSError, SyntaxError, ValueError, TypeError, AttributeError, KeyError) as exc:
        report.error("knobs", "cannot read preference or policy keys (%s)" % exc)
        return
    for key in sorted(preferences & namespaces):
        report.error("knobs", f"preference {key} overlaps nested keys")
    uses = preference_uses(tree, report)
    for key in sorted(uses - preferences):
        report.error("knobs", "unregistered preference %s" % key)
    for key in sorted(preferences - uses):
        report.error("knobs", "unused registered preference %s" % key)
    contract = next((b for h, _, b in md_sections(reference) if h == "## Contract"), "")
    fields = set(re.findall(r"(?m)^\|\s*`([^`]+)`\s*\|", contract))
    for kind, used, documented in (("preference", preferences | namespaces, examples), ("policy field", policies, fields)):
        for key in sorted(used - documented):
            report.error("knobs", "undocumented %s %s" % (kind, key))
        for key in sorted(documented - used):
            report.error("knobs", "unused documented %s %s" % (kind, key))


# ---------- rule: cli ----------
def load_cli_parsers(root, report):
    """{name: {subcommand: set of option strings}} from each script's build_parser() under `root`."""
    parsers = {}
    for name, rel in CLI_SCRIPTS:
        path = os.path.join(root, rel)
        if not os.path.isfile(path):
            report.error("cli", "%s is missing" % rel)
            continue
        try:
            spec = importlib.util.spec_from_file_location("cli_rule_" + name, path)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            choices = next(a for a in mod.build_parser()._actions if a.dest == "cmd").choices
            parsers[name] = {sub: set(p._option_string_actions) | {"-h", "--help"} for sub, p in choices.items()}
        except Exception as exc:  # noqa: BLE001 - any loader failure is a rule error
            report.error("cli", "cannot read the parser of %s (%s)" % (rel, exc))
    return parsers


def code_chunks(text):
    """(lineno, code) for inline code spans and fenced lines; a trailing backslash joins the next fenced line."""
    out, fence, pending = [], None, None
    for lineno, line in enumerate(text.split("\n"), 1):
        if fence:
            m = FENCE_CLOSE_RE.match(line)
            if m and m.group(1)[0] == fence[0] and len(m.group(1)) >= len(fence):
                fence = None
                if pending:  # an unfinished `\` continuation ends with its fence
                    out.append((pending[0], pending[1]))
                    pending = None
                continue
            code = line.split(" #", 1)[0].rstrip()
            if pending:
                code, lineno = pending[1] + " " + code, pending[0]
                pending = None
            if code.endswith("\\"):
                pending = (lineno, code[:-1])
            else:
                out.append((lineno, code))
        elif FENCE_OPEN_RE.match(line):
            fence = FENCE_OPEN_RE.match(line).group(1)
        else:
            out += [(lineno, m) for m in INLINE_CODE_RE.findall(line)]
    return out


def cli_mentions(text):
    """(lineno, script, subcommand, [flags]) for each `orch.py <sub>` / `repo.py <sub>` mention in code."""
    found = []
    for lineno, code in code_chunks(text):
        hits = list(CLI_MENTION_RE.finditer(code))
        for i, m in enumerate(hits):
            tail = code[m.end(): hits[i + 1].start() if i + 1 < len(hits) else len(code)]
            tail = re.split(r"&&|\|\||[|;]", tail)[0]  # flags after a shell operator belong to another command
            found.append((lineno, m.group(1), m.group(2), CLI_FLAG_RE.findall(tail)))
    return found


def check_cli(root, report, md_files, texts):
    parsers = load_cli_parsers(root, report)
    mentioned = set()
    for rel in md_files:
        for lineno, script, sub, flags in cli_mentions(texts[rel]):
            subs = parsers.get(script)
            if subs is None:
                continue
            if rel == "README.md":
                mentioned.add((script, sub))
            if sub not in subs:
                report.error("cli", "%s:%d: %s.py has no subcommand %r (has: %s)" % (rel, lineno, script, sub, ", ".join(sorted(subs))))
                continue
            for flag in dict.fromkeys(flags):
                if flag not in subs[sub]:
                    report.error("cli", "%s:%d: %s.py %s has no flag %s" % (rel, lineno, script, sub, flag))
    for script, subs in sorted(parsers.items()):
        for sub in sorted(subs):
            if (script, sub) not in mentioned:
                report.error("cli", "README.md never mentions `%s.py %s`" % (script, sub))


# ---------- rule: done-when ----------
def md_sections(text):
    """[(heading line, lineno, body)] for each `##` section, skipping headings inside code fences."""
    sections, cur = [], None
    for lineno, line in enumerate(blank_code(text, inline=False).split("\n"), 1):
        if re.match(r"^##\s", line):
            cur = [line.strip(), lineno, []]
            sections.append(cur)
        elif cur is not None:
            cur[2].append(line)
    return [(h, n, "\n".join(b)) for h, n, b in sections]


def check_done_when(root, report, texts):
    exempt = load_json(root, "tools/done-when-exempt.json", report, "done-when", required=False) or {}
    if not isinstance(exempt, dict) or not all(isinstance(v, list) for v in exempt.values()):
        report.error("done-when", "tools/done-when-exempt.json must map a file to a list of section titles")
        exempt = {}
    used = set()
    for rel in sorted(texts):
        is_skill = re.match(r"^skills/[^/]+/SKILL\.md$", rel)
        if not is_skill and not re.match(r"^skills/[^/]+/references/[^/]+\.md$", rel):
            continue
        for heading, lineno, body in md_sections(split_frontmatter(texts[rel])[1] if is_skill else texts[rel]):
            title = heading.lstrip("#").strip()
            if is_skill:
                needs = bool(STEP_HEADING_RE.match(heading))
            else:
                needs = len(ORDERED_ITEM_RE.findall(body)) >= 2
            if title in (exempt.get(rel) or []):
                used.add((rel, title))
                continue
            if needs and not DONE_WHEN_RE.search(body):
                report.error("done-when", "%s: section %r has no `*Done when*` line" % (rel, title))
    for rel, titles in sorted(exempt.items()):
        for title in titles:
            if (rel, title) not in used:
                report.error("done-when", "tools/done-when-exempt.json: %s has no section %r" % (rel, title))


# ---------- check ----------
def run_checks(root, base=None, run=sh, terms_file=None):
    report = Report()
    md_files = list_md(root)
    texts = {}
    for rel in md_files:
        with open(os.path.join(root, rel), encoding="utf-8") as fh:
            texts[rel] = fh.read()
    cfg, current = check_versions(root, report)
    if base and cfg is not None:
        check_base(root, report, cfg, current, base, run)
    check_harnesses(root, report)
    check_links(root, report, md_files, texts)
    check_pointers(root, report, md_files, texts)
    check_budgets(root, report, texts)
    check_leaks(report, md_files, texts)
    check_private_terms(root, report, run, terms_file)
    check_models(root, report, md_files, texts)
    check_pinned(root, report)
    check_knobs(root, report)
    check_cli(root, report, md_files, texts)
    check_done_when(root, report, texts)
    return report


def cmd_check(root, base, out=print, full=False):
    report = run_checks(root, base)
    for line in report.render_compact(full):
        out(line)
    out(report.closing())
    return 1 if report.errors else 0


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
PR_HEADING = re.compile(r"^ {0,3}(#{1,2})[ \t]+(.*)$", re.M)
PR_CODE_SPAN = re.compile(r"(?<!`)(`+)(?!`)[^\n]*?(?<!`)\1(?!`)")


def strip_pr_comments(body):
    """Keep code examples intact and stop unclosed comments at the next top-level section."""
    prose = blank_code(body, inline=False).split("\n")
    scan = "\n".join(PR_CODE_SPAN.sub(lambda m: " " * len(m[0]), plain) if plain else " " * len(original)
                     for original, plain in zip(body.split("\n"), prose))
    parts, last = [], 0
    last_close = scan.rfind("-->")
    while (start := scan.find("<!--", last)) != -1:
        close = scan.find("-->", start + 4) if start + 4 <= last_close else -1
        next_comment = scan.find("<!--", start + 4)
        if close != -1 and (next_comment == -1 or close < next_comment):
            end = close + 3
        else:
            heading = PR_HEADING.search(scan, start + 4)
            end = heading.start() if heading else len(scan)
            if next_comment != -1:
                end = min(end, next_comment)
        parts.append(body[last:start])
        parts.append("\n" * body[start:end].count("\n"))
        last = end
    return "".join(parts) + body[last:]


def pr_body_errors(body):
    sections = {title: [] for title in PR_SECTIONS}
    lines = strip_pr_comments(body).split("\n")
    plain = blank_code("\n".join(lines), inline=False).split("\n")
    headings = [(i, m) for i, line in enumerate(plain) if (m := PR_HEADING.match(line))]
    for i, (line, heading) in enumerate(headings):
        title = heading[2].strip().rstrip("#").strip()
        if heading[1] == "##" and title in sections:
            end = headings[i + 1][0] if i + 1 < len(headings) else len(lines)
            sections[title].append("\n".join(lines[line + 1:end]))
    for title, entries in sections.items():
        if len(entries) != 1:
            yield "expected one ## %s section" % title
            continue
        content = re.sub(r"(?m)^ {0,3}(?:#{1,6}[ \t]+|`{3,}|~{3,}).*$", "", entries[0])
        words = re.sub(r"[^\w/]+", " ", content).strip().lower()
        if not words or words in {"tbd", "todo", "n/a", "placeholder", "fill in"}:
            yield "fill in ## %s" % title


def cmd_check_pr(root, base, body_file, out=print, run=sh, orch_line_warning=ORCH_LINE_WARNING, full=False):
    if not base or base.startswith("-"):
        rc, diff = 1, ""
    else:
        rc, diff = run(["git", "diff", "--no-renames", "--numstat", base + "...HEAD", "--", SKILL_PATH], root)
    if rc:
        out("error: check-pr: cannot compare the skill paths from %r to HEAD" % base)
        out("error: 1 problem(s); action: fetch the PR base and rerun check-pr with --base <ref>")
        return 1
    delta = 0
    for line in diff.splitlines():
        fields = line.split("\t")
        if len(fields) == 3 and fields[2] in ORCH_SOURCES and all(n.isdecimal() for n in fields[:2]):
            delta += int(fields[0]) - int(fields[1])
    warning = f" (warning: exceeds +{orch_line_warning}; explain the growth in the PR)" if delta > orch_line_warning else ""
    out(f"orch.py line delta (entry + implementation): {delta:+d}{warning}")
    try:
        load_deltas = pr_load_deltas(root, base, run)
    except ValueError as exc:
        out(f"error: check-pr: {exc}")
        out(f"error: 1 problem(s); action: fix {LOAD_ROUTES} or its Markdown targets and rerun check-pr")
        return 1
    for line in capped(load_deltas, full):
        out(line)
    if not diff:
        out("ok: PR does not change the published skill")
        return 0
    try:
        with open(body_file, encoding="utf-8") as fh:
            errors = list(pr_body_errors(fh.read()))
    except (OSError, UnicodeError):
        errors = ["cannot read --body-file"]
    for error in errors:
        out("error: check-pr: " + error)
    if errors:
        out("error: %d problem(s); action: fill in the PR body using .github/pull_request_template.md and rerun check-pr" % len(errors))
        return 1
    out("ok: PR body has all required sections")
    return 0


# ---------- self-test ----------
FIX_SKILL = """---
name: agent-orchestration
description: Demo skill.
metadata:
  version: "1.0.0"
---

# Demo

See [the matrix](references/harnesses.md#harnesses) and [self](#demo).
Uses claude-sonnet-9. Pinned phrase stays here.
"""
FIX_TABLE = "## Harnesses\n\n| Harness | Notes |\n|---|---|\n| Alpha | a |\n| Beta | b |\n"
FIX_ORCH = """import argparse


POLICY_KEYS = ("Demo",)
PREFERENCE_KEYS = ("demo.limit",)


def read_config(assets):
    return _preference(assets, "demo.limit", 3)


def build_parser():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("check", "select"):
        sub.add_parser(name).add_argument("--full")
    return ap
"""
FIX_REPO = FIX_ORCH.replace('("check", "select")', '("check",)')
FIX_TERMS_PATH = "private-terms-fixture.txt"
FIX_FILES = {
    "README.md": "# Readme\n\nRun `orch.py check`, `orch.py select --full` and `repo.py check`.\n\n| Harness | Path |\n|---|---|\n| Alpha | a |\n| Beta | b |\n| Others via `skills` | x |\n",
    "AGENTS.md": "# AGENTS.md\n\n- Be brief.\n",
    ".claude-plugin/plugin.json": '{\n  "name": "demo",\n  "version": "1.0.0"\n}\n',
    "skills/agent-orchestration/SKILL.md": FIX_SKILL,
    "skills/agent-orchestration/references/harnesses.md": "# Harnesses\n\n" + FIX_TABLE,
    "skills/agent-orchestration/references/repo-policy.md": "## Contract\n\n| `Demo` | Example field |\n",
    "skills/agent-orchestration/assets/assets.example.yaml": "preferences:\n  demo:\n    limit: 3\nproviders: []\n",
    "skills/agent-orchestration/catalog.yaml": "version: 1\nmodels:\n  - id: claude-sonnet-9\n    name: Sonnet\n    family: anthropic\n",
    "skills/agent-orchestration/scripts/orch.py": FIX_ORCH,
    "tools/repo.py": FIX_REPO,
    "tools/harnesses.json": '["Alpha", "Beta"]\n',
    "tools/model-id-allowlist.json": "[]\n",
    "tools/versions.json": json.dumps({
        "files": [
            {"file": ".claude-plugin/plugin.json", "pattern": '"version":\\s*"([^"]+)"'},
            {"file": "skills/agent-orchestration/SKILL.md", "pattern": '^  version:\\s*"([^"]+)"\\s*$'},
        ],
        "guarded_paths": ["skills/agent-orchestration/", ".claude-plugin/"],
    }),
    "tools/pinned-rules.json": json.dumps([{"file": "skills/agent-orchestration/SKILL.md", "phrase": "Pinned phrase   stays here.", "source": "#0 v0"}]),
}


def write_fixture(root):
    for rel, text in FIX_FILES.items():
        path = os.path.join(root, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="") as fh:
            fh.write(text)


def _edit(root, rel, old, new):
    path = os.path.join(root, rel)
    with open(path, encoding="utf-8", newline="") as fh:
        text = fh.read()
    assert old in text, "fixture edit %r not found in %s" % (old, rel)
    with open(path, "w", encoding="utf-8", newline="") as fh:
        fh.write(text.replace(old, new, 1))


def _write(root, rel, text):
    with open(os.path.join(root, rel), "w", encoding="utf-8", newline="") as fh:
        fh.write(text)


def _append(root, rel, extra):
    with open(os.path.join(root, rel), "a", encoding="utf-8", newline="") as fh:
        fh.write(extra)


GIT_FIXTURE_CFG = [  # keep the fixture repo independent of the caller's git config and hooks
    "-c", "user.name=fixture", "-c", "user.email=fixture@example.com",
    "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null",
]


def _git_repo(root, init_args=()):
    for argv in (["git", "init", "-q"] + list(init_args), ["git", "add", "-A"], ["git"] + GIT_FIXTURE_CFG + ["commit", "-q", "-m", "base"]):
        rc, out = sh(argv, root)
        assert rc == 0, "git fixture setup failed: %s" % out


def self_test_cases():
    """(name, expected rule or None for 'must pass', mutation, base-ref)."""
    words = "word " * (SKILL_WORD_BUDGET + 1)
    return [
        ("baseline fixture passes", None, lambda r: None, None),
        ("version files disagree", "version", lambda r: _edit(r, ".claude-plugin/plugin.json", "1.0.0", "1.0.1"), None),
        ("--base without git history", "version-git", lambda r: None, "origin/main"),
        ("version not X.Y.Z", "version", lambda r: _edit(r, ".claude-plugin/plugin.json", "1.0.0", "v1"), None),
        ("shipped file changed, version same (--base)", "version",
         lambda r: (_git_repo(r), _append(r, "skills/agent-orchestration/SKILL.md", "More text.\n")), "HEAD"),
        ("shipped file changed, version bumped (--base)", None,
         lambda r: (_git_repo(r), _append(r, "skills/agent-orchestration/SKILL.md", "More text.\n"),
                    _edit(r, ".claude-plugin/plugin.json", "1.0.0", "1.0.1"),
                    _edit(r, "skills/agent-orchestration/SKILL.md", '"1.0.0"', '"1.0.1"')), "HEAD"),
        ("shipped file changed, version stale vs base tip (--base)", "version",
         lambda r: (_git_repo(r),
                    _edit(r, ".claude-plugin/plugin.json", "1.0.0", "1.0.1"),
                    _edit(r, "skills/agent-orchestration/SKILL.md", '"1.0.0"', '"1.0.1"'),
                    sh(["git"] + GIT_FIXTURE_CFG + ["commit", "-q", "-am", "main bump"], r),
                    sh(["git", "branch", "main-tip"], r),
                    sh(["git", "checkout", "-q", "HEAD~1"], r),
                    _append(r, "skills/agent-orchestration/SKILL.md", "More text.\n"),
                    _edit(r, ".claude-plugin/plugin.json", "1.0.0", "1.0.1"),
                    _edit(r, "skills/agent-orchestration/SKILL.md", '"1.0.0"', '"1.0.1"')), "main-tip"),
        ("shipped file renamed away (--base)", "version",
         lambda r: (_git_repo(r), sh(["git", "mv", "skills/agent-orchestration/references/harnesses.md", "moved.md"], r)), "HEAD"),
        ("unshipped file changed (--base)", None, lambda r: (_git_repo(r), _append(r, "README.md", "\nMore.\n")), "HEAD"),
        ("harness registry unsorted", "harness", lambda r: _edit(r, "tools/harnesses.json", '["Alpha", "Beta"]', '["Beta", "Alpha"]'), None),
        ("README table drops a harness", "harness", lambda r: _edit(r, "README.md", "| Beta | b |\n", ""), None),
        ("README table out of order", "harness",
         lambda r: _edit(r, "README.md", "| Alpha | a |\n| Beta | b |", "| Beta | b |\n| Alpha | a |"), None),
        ("matrix has an extra harness", "harness",
         lambda r: _edit(r, "skills/agent-orchestration/references/harnesses.md", "| Beta | b |\n", "| Beta | b |\n| Gamma | g |\n"), None),
        ("broken relative link", "links", lambda r: _append(r, "README.md", "\n[x](docs/missing.md)\n"), None),
        ("broken anchor", "links", lambda r: _append(r, "README.md", "\n[x](skills/agent-orchestration/SKILL.md#nope)\n"), None),
        ("dangling section pointer", "pointers",
         lambda r: _append(r, "README.md", "\n(`references/harnesses.md`, **No Such Section**)\n"), None),
        ("dangling anchor pointer", "pointers", lambda r: _append(r, "AGENTS.md", "\nSee references/harnesses.md#nope.\n"), None),
        ("section pointers that resolve pass", None,
         lambda r: _append(r, "skills/agent-orchestration/SKILL.md",
                           "\n(`references/harnesses.md`, **`harnesses`**, step 1) and `references/harnesses.md#harnesses`.\n"), None),
        ("link inside code is ignored", None, lambda r: _append(r, "README.md", "\n`[x](docs/missing.md)`\n"), None),
        ("SKILL.md over word budget", "budget", lambda r: _append(r, "skills/agent-orchestration/SKILL.md", words), None),
        ("AGENTS.md over line limit", "budget", lambda r: _append(r, "AGENTS.md", "- line\n" * AGENTS_MAX_LINES), None),
        ("absolute home path", "leak", lambda r: _append(r, "README.md", "\nSee /home/alice/notes.\n"), None),
        ("macOS home path", "leak", lambda r: _append(r, "README.md", "\nSee /Users/alice/notes.\n"), None),
        ("email address", "leak", lambda r: _append(r, "README.md", "\nMail alice@corp.com.\n"), None),
        ("private term in a tracked file", "private-terms",
         lambda r: (_git_repo(r), _append(r, "README.md", "\nexample-private.account\n"),
                    _write(r, FIX_TERMS_PATH, "example-private.account\n")), None),
        ("noreply and example emails pass", None,
         lambda r: _append(r, "README.md", "\nnoreply@anthropic.com bob@example.com\n"), None),
        ("unknown model id", "model", lambda r: _append(r, "README.md", "\nUse claude-opus-9-9.\n"), None),
        ("allowlisted model id passes", None,
         lambda r: (_append(r, "README.md", "\nUse claude-opus-9-9.\n"),
                    _edit(r, "tools/model-id-allowlist.json", "[]", '["claude-opus-9-9"]')), None),
        ("pinned phrase removed", "pinned", lambda r: _edit(r, "skills/agent-orchestration/SKILL.md", "Pinned phrase stays here.", "Gone."), None),
        ("pinned file missing", "pinned", lambda r: os.remove(os.path.join(r, "skills/agent-orchestration/SKILL.md")), None),
        ("doc names an unknown subcommand", "cli", lambda r: _append(r, "AGENTS.md", "\nRun `orch.py nope`.\n"), None),
        ("doc names an unknown flag", "cli", lambda r: _append(r, "AGENTS.md", "\nRun `orch.py check --bogus`.\n"), None),
        ("fenced command with an unknown flag", "cli",
         lambda r: _append(r, "AGENTS.md", "\n```bash\npython3 tools/repo.py check \\\n  --bogus\n```\n"), None),
        ("flags are checked per mention", None,
         lambda r: _append(r, "AGENTS.md", "\nRun `orch.py check --full`, then `orch.py select --full`; `--bogus` outside a mention is ignored.\n"), None),
        ("subcommand missing from README", "cli",
         lambda r: _edit(r, "README.md", ", `orch.py select --full`", ""), None),
        ("unregistered preference", "knobs",
         lambda r: _append(r, SKILL_PATH + "scripts/orch.py", '\ndef lookup(a):\n    return _preference(a, "demo.missing", 3)\n'), None),
        ("undocumented preference", "knobs",
         lambda r: _edit(r, SKILL_PATH + "assets/assets.example.yaml", "    limit: 3\n", ""), None),
        ("preference overlaps nested keys", "knobs",
         lambda r: (_edit(r, SKILL_PATH + "scripts/orch.py", 'PREFERENCE_KEYS = ("demo.limit",)', 'PREFERENCE_KEYS = ("demo", "demo.limit")'),
                    _append(r, SKILL_PATH + "scripts/orch.py", '\ndef lookup(a):\n    return _preference(a, "demo", {})\n')), None),
        ("raw access bypasses preference registry", "knobs",
         lambda r: _append(r, "skills/agent-orchestration/scripts/orch.py", '\ndef defaults(data):\n    return data["preferences"]\n'), None),
        ("dynamic preference key bypasses source check", "knobs",
         lambda r: _append(r, "skills/agent-orchestration/scripts/orch.py", '\ndef lookup(data, key):\n    return _preference(data, key)\n'), None),
        ("unchecked preference path access", "knobs",
         lambda r: _append(r, "skills/agent-orchestration/scripts/orch.py", '\ndef lookup(data):\n    return _preference_value(data, "demo.anything")\n'), None),
        ("registered preference is unused", "knobs",
         lambda r: (_edit(r, SKILL_PATH + "scripts/orch.py", 'PREFERENCE_KEYS = ("demo.limit",)', 'PREFERENCE_KEYS = ("demo.limit", "demo.unused")'),
                    _edit(r, SKILL_PATH + "assets/assets.example.yaml", "    limit: 3", "    limit: 3\n    unused: false")), None),
        ("unused documented preference", "knobs",
         lambda r: _edit(r, "skills/agent-orchestration/assets/assets.example.yaml", "    limit: 3", "    limit: 3\n    unused: false"), None),
        ("preference example ignores prose comments", None,
         lambda r: _edit(r, "skills/agent-orchestration/assets/assets.example.yaml", "    limit: 3", "    limit: 3\n  # note: prose"), None),
        ("policy reference ignores fenced tables", None,
         lambda r: _append(r, "skills/agent-orchestration/references/repo-policy.md", "```md\n| `Unused` | Code sample |\n```\n"), None),
        ("undocumented policy field", "knobs",
         lambda r: _edit(r, "skills/agent-orchestration/scripts/orch.py", 'POLICY_KEYS = ("Demo",)', 'POLICY_KEYS = ("Demo", "Missing")'), None),
        ("unused documented policy field", "knobs",
         lambda r: _append(r, "skills/agent-orchestration/references/repo-policy.md", "| `Unused` | Example field |\n"), None),
        ("step without a Done when", "done-when",
         lambda r: _append(r, "skills/agent-orchestration/SKILL.md", "\n## 1. Step\nDo it.\n"), None),
        ("step with a Done when", None,
         lambda r: _append(r, "skills/agent-orchestration/SKILL.md", "\n## 1. Step\nDo it.\n\n*Done when*: done.\n"), None),
        ("reference procedure without a Done when", "done-when",
         lambda r: _append(r, "skills/agent-orchestration/references/harnesses.md", "\n## Steps\n1. One.\n2. Two.\n"), None),
        ("reference procedure with a Done when", None,
         lambda r: _append(r, "skills/agent-orchestration/references/harnesses.md", "\n## Steps\n1. One.\n2. Two.\n\n*Done when*: done.\n"), None),
        ("exempt lookup list passes", None,
         lambda r: (_append(r, "skills/agent-orchestration/references/harnesses.md", "\n## Ranking\n1. One.\n2. Two.\n"),
                    _write(r, "tools/done-when-exempt.json", '{"skills/agent-orchestration/references/harnesses.md": ["Ranking"]}')), None),
        ("stale done-when exemption", "done-when",
         lambda r: _write(r, "tools/done-when-exempt.json", '{"skills/agent-orchestration/references/harnesses.md": ["Gone"]}'), None),
        ("no skills at all", "skills", lambda r: os.remove(os.path.join(r, "skills/agent-orchestration/SKILL.md")), None),
    ]


def pr_self_test_cases():
    complete = "## Generality\nAny provider.\n## Configurability\n`limit` defaults to 3.\n## Determinism\n`orch.py` counts rows."
    return [
        ("PR outside published skill", "", "", 0),
        ("PR body is complete", complete, "orch.py", 0),
        ("PR body can quote an HTML comment delimiter", "## Summary\nQuote `<!--` literally.\n" + complete, "orch.py", 0),
        ("PR body can show a delimiter in fenced code", "## Summary\n```html\n<!--\n```\n" + complete, "orch.py", 0),
        ("unclosed PR comment does not erase later sections", "## Summary\n<!-- draft\n" + complete + "\n<!-- note -->", "orch.py", 0),
        ("PR ignores headings in HTML comments", "<!--\n" + complete + "\n-->", "orch.py", 1),
        ("PR section ends at a level-one heading", complete.replace("`orch.py` counts rows.", "# Verification\nAll checks pass."), "orch.py", 1),
        ("PR section is missing", complete.replace("## Generality", "## Other"), "orch.py", 1),
        ("PR section is empty", complete.replace("Any provider.", ""), "orch.py", 1),
        ("PR section has template comment", complete.replace("Any provider.", "<!-- Describe generality. -->"), "orch.py", 1),
        ("PR section has placeholder", complete.replace("Any provider.", "- TBD"), "orch.py", 1),
        ("PR section has empty code block", complete.replace("Any provider.", "```yaml\n```"), "orch.py", 1),
        ("PR section documents defaults in YAML", complete.replace("`limit` defaults to 3.", "```yaml\nlimit: 3\n```"), "orch.py", 0),
        ("PR section is only a code example", "```md\n" + complete + "\n```", "orch.py", 1),
    ]


def cmd_self_test(out=print, full=False):
    failures, cases, failed = 0, 0, []
    for name, rule, mutate, base in self_test_cases():
        tmp = tempfile.mkdtemp(prefix="repo-selftest-")
        try:
            write_fixture(tmp)
            mutate(tmp)
            errors = run_checks(tmp, base, terms_file=os.path.join(tmp, FIX_TERMS_PATH)).errors
            fired = sorted({e.split(":", 1)[0] for e in errors})
            if rule is None:
                good = not errors
                want = "no errors"
            elif rule == "knobs":
                good = sum(error.startswith("knobs:") for error in errors) == 1
                want = "exactly one knobs error"
            else:
                good = rule in fired
                want = "error rule %r" % rule
            cases += 1
            if good:
                if full:
                    out("self-test ok: %s -> %s" % (name, "pass" if rule is None else "%s fired" % rule))
            else:
                failures += 1
                failed.append("error: self-test: %s expected %s, got %s" % (name, want, errors or "no errors"))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    with tempfile.TemporaryDirectory(prefix="repo-pr-selftest-") as tmp:
        for name, body, changes, want in pr_self_test_cases():
            _write(tmp, "body.md", body)
            lines = []
            rc = cmd_check_pr(tmp, "base", os.path.join(tmp, "body.md"), out=lines.append,
                              run=lambda argv, cwd: (0, changes))
            cases += 1
            if rc == want:
                if full:
                    out("self-test ok: %s -> %s" % (name, "pass" if not want else "check-pr fired"))
            else:
                failures += 1
                failed.append("error: self-test: %s expected exit %d, got %d: %s" % (name, want, rc, lines[-1]))
    for line in capped(failed, full):
        out(line)
    if failures:
        out("error: %d problem(s); action: fix the rule or its fixture in tools/repo.py, then rerun check --self-test" % failures)
        return 1
    out("ok: self-test: %d cases, every rule fires" % cases)
    return 0


# ---------- bump ----------
def next_version(root, part, run=sh):
    """(X.Y.Z, source) one `part` above the higher of the version files and the latest local vX.Y.Z tag, or (None, error)."""
    report = Report()
    _, current = check_versions(root, report)
    if current is None:
        return None, "versions must agree before bumping: " + "; ".join(report.errors or ["unreadable"])
    rc, tags = run(["git", "tag", "--list", "v*"], root)
    if rc != 0:
        return None, "cannot list git tags (%s); pass X.Y.Z instead" % (tags.strip() or "git failed")
    found = [t.strip()[1:] for t in tags.split("\n") if SEMVER.match(t.strip()[1:])]
    top = max([current] + found, key=semver_tuple)
    major, minor, patch = semver_tuple(top)
    bumped = {"major": (major + 1, 0, 0), "minor": (major, minor + 1, 0), "patch": (major, minor, patch + 1)}[part]
    return "%d.%d.%d" % bumped, ("tag v" + top if top != current else "version files") + " at " + top


def cmd_bump(root, new, out=print, full=False, part=None, run=sh):
    if (new is None) == (part is None):
        out("error: bump: pass either X.Y.Z or --next patch|minor|major, not both or neither")
        out("error: 1 problem(s); action: rerun bump with exactly one of them")
        return 1
    if part:
        new, source = next_version(root, part, run)
        if new is None:
            out("error: bump: " + source)
            out("error: 1 problem(s); action: fix the cause above, then rerun bump --next %s" % part)
            return 1
        if full:
            out("note: --next %s from %s" % (part, source))
    if not SEMVER.match(new):
        out("error: bump: %r is not X.Y.Z" % new)
        out("error: 1 problem(s); action: pass a version like 1.2.3")
        return 1
    report = Report()
    cfg, current = check_versions(root, report)
    if current is None:
        for line in report.render_compact(full):
            out(line)
        out("error: bump: versions must agree before bumping")
        out("error: %d problem(s); action: fix the version files listed above, then rerun bump" % (len(report.errors) + 1))
        return 1
    if semver_tuple(new) <= semver_tuple(current):
        out("error: bump: %s must be higher than the current %s" % (new, current))
        out("error: 1 problem(s); action: pass a higher X.Y.Z")
        return 1
    # Plan every write before touching any file.
    plans = []
    for entry in cfg["files"]:
        path = os.path.join(root, entry["file"])
        with open(path, encoding="utf-8", newline="") as fh:
            text = fh.read()
        start, end = find_version(text, entry["pattern"])[1]
        plans.append((path, entry["file"], text[:start] + new + text[end:]))
    for path, rel, text in plans:
        with open(path, "w", encoding="utf-8", newline="") as fh:
            fh.write(text)
        if full:
            out("bumped %s: %s -> %s" % (rel, current, new))
    out("ok: bumped %d file(s) %s -> %s" % (len(plans), current, new))
    return 0


# ---------- golden-diff ----------
GOLDEN_DIR = "tests/fixtures/golden"


def golden_cases(text):
    """{`=== <argv>` header: body}, as tests/test_golden.py `parse` splits a snapshot file."""
    cases, head = {}, None
    for line in (text or "").splitlines(keepends=True):
        if line.startswith("=== "):
            head = line.rstrip("\n")
            cases[head] = ""
        elif head is not None:
            cases[head] += line
    return cases


def golden_decision(body):
    """(rc, decision): the `rc:` value and the last `action:` line without its ` (…)` asides."""
    rc = re.search(r"^rc: (-?\d+)", body, re.M)
    acts = re.findall(r"^action: (.*)$", body, re.M)
    return (rc.group(1) if rc else "?"), (re.sub(r"\s*\([^()]*\)", "", acts[-1]).strip() if acts else "(none)")


def decision_change(old, new):
    """`old -> new`; `;`-segments both share at either end print once, around a bracketed `[old -> new]` middle."""
    a, b = old.split("; "), new.split("; ")
    p = 0
    while p < min(len(a), len(b)) and a[p] == b[p]:
        p += 1
    q = 0
    while q < min(len(a), len(b)) - p and a[-1 - q] == b[-1 - q]:
        q += 1
    mid = "%s -> %s" % ("; ".join(a[p:len(a) - q]) or "(none)", "; ".join(b[p:len(b) - q]) or "(none)")
    return "; ".join(a[:p] + ["[%s]" % mid if p or q else mid] + (a[len(a) - q:] if q else []))


def golden_snapshots(root, base, run=sh):
    """({group: text} at the working tree, {group: text} at `base`, error or None)."""
    new = {}
    for path in sorted(glob.glob(os.path.join(root, GOLDEN_DIR, "*.txt"))):
        with open(path, encoding="utf-8") as fh:
            new[os.path.basename(path)[:-4]] = fh.read()
    rc, listing = run(["git", "ls-tree", "--name-only", base, GOLDEN_DIR + "/"], root)
    if rc != 0:
        return new, {}, "cannot read %s at %s: %s" % (GOLDEN_DIR, base, listing.strip() or "git failed")
    old = {}
    for rel in listing.split("\n"):
        if rel.endswith(".txt"):
            rc, text = run(["git", "show", "%s:%s" % (base, rel)], root)
            if rc != 0:
                return new, old, "git show %s:%s failed: %s" % (base, rel, text.strip())
            old[rel.rsplit("/", 1)[-1][:-4]] = text
    return new, old, None


def golden_diff_lines(new, old, full=False):
    """(lines, cases touched, groups touched): per group a count line, then its decision changes, most frequent first."""
    lines, total, groups = [], 0, 0
    for group in sorted(set(new) | set(old)):
        a, b = golden_cases(old.get(group)), golden_cases(new.get(group))
        changed = [h for h in b if h in a and a[h] != b[h]]
        added, removed = [h for h in b if h not in a], [h for h in a if h not in b]
        if not (changed or added or removed):
            continue
        groups += 1
        total += len(changed) + len(added) + len(removed)
        lines.append("%s: %d changed case(s), %d added, %d removed" % (group, len(changed), len(added), len(removed)))
        counts, same = {}, 0
        for h in changed:
            (rc0, d0), (rc1, d1) = golden_decision(a[h]), golden_decision(b[h])
            same += (rc0, d0) == (rc1, d1)
            for key in ([decision_change(d0, d1)] if d0 != d1 else []) + (["rc %s -> rc %s" % (rc0, rc1)] if rc0 != rc1 else []):
                counts[key] = counts.get(key, 0) + 1
        ranked = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
        lines += capped([golden_line(group, k, n, full) for k, n in ranked], full)
        if same:
            lines.append("%s: same rc and action, other output changed: %d" % (group, same))
    return lines, total, groups


def golden_line(group, key, n, full, limit=350):
    """`<group>: <decision change>: <n>`, shortened in the middle when compact so it stays within the output contract."""
    line = "%s: %s: %d" % (group, key, n)
    if full or len(line) <= limit:
        return line
    room = limit - len("%s: : %d" % (group, n)) - 1
    return "%s: %s…%s: %d" % (group, key[: room // 2], key[len(key) - (room - room // 2):], n)


def cmd_golden_diff(root, base, run=sh, out=print, full=False):
    new, old, err = golden_snapshots(root, base, run)
    if err:
        out("error: golden-diff: " + err)
        out("error: 1 problem(s); action: run git fetch origin, or pass --base <ref> that has %s" % GOLDEN_DIR)
        return 1
    lines, total, groups = golden_diff_lines(new, old, full)
    for line in lines:
        out(line)
    out("ok: %d case(s) changed across %d group(s)" % (total, groups) if total else "ok: no golden changes")
    return 0


# ---------- release ----------
GITHUB_REMOTE_RE = re.compile(r"github\.com[:/]([^/\s]+)/([^/\s]+?)(?:\.git)?/?$")


def peeled_sha(ls_remote_out):
    """Commit sha a `git ls-remote --tags` listing points at (the peeled `^{}` line wins for annotated tags)."""
    sha = None
    for line in ls_remote_out.splitlines():
        parts = line.split()
        if len(parts) == 2:
            if parts[1].endswith("^{}"):
                return parts[0]
            sha = parts[0]
    return sha


def release_state(root, run=sh, check_fn=run_checks):
    """Verify release preconditions and work out what is left to do.

    Returns a dict: version, repo (owner/name), tag, steps (argv lists still to run), notes, problems.
    A rerun after a partial publish resumes: a tag already at HEAD (local and/or origin) skips its steps.
    `run` and `check_fn` are injectable so tests need no git or network.
    """
    problems, notes = [], []
    state = {"version": None, "repo": None, "tag": None, "steps": [], "notes": notes, "problems": problems}
    report = Report()
    _, version = check_versions(root, report)
    state["version"] = version
    if version is None:
        problems.append("versions are not in sync: " + "; ".join(report.errors or ["unreadable"]))
    rc, out = run(["git", "status", "--porcelain"], root)
    if rc != 0:
        problems.append("git status failed")
    elif out.strip():
        problems.append("working tree is not clean")
    # Any clean worktree works: HEAD == origin/main pins the commit, not the branch name. The explicit refspec
    # updates refs/remotes/origin/main even when remote.origin.fetch does not cover main.
    rc, _ = run(["git", "fetch", "--quiet", "origin", "+refs/heads/main:refs/remotes/origin/main"], root)
    if rc != 0:
        problems.append("git fetch origin main failed")
    rc_h, head = run(["git", "rev-parse", "HEAD"], root)
    rc_o, origin = run(["git", "rev-parse", "--verify", "--quiet", "refs/remotes/origin/main^{commit}"], root)
    head = head.strip()
    if rc_h != 0 or rc_o != 0 or head != origin.strip():
        problems.append("HEAD is not origin/main (push or pull first)")
    else:
        rc, out = run(["git", "rev-parse", "--abbrev-ref", "HEAD"], root)
        if rc == 0 and out.strip() != "main":
            notes.append("releasing from %s at origin/main" % (out.strip() if out.strip() not in ("", "HEAD") else "detached HEAD"))
    checked = check_fn(root)
    if checked.errors:
        problems.append("check has %d error(s); run: python3 tools/repo.py check" % len(checked.errors))
    rc, url = run(["git", "remote", "get-url", "origin"], root)
    m = GITHUB_REMOTE_RE.search(url.strip()) if rc == 0 else None
    if m:
        state["repo"] = "%s/%s" % m.groups()
    else:
        problems.append("cannot derive owner/repo from the origin URL (gh needs --repo)")
    if not version:
        return state
    tag = state["tag"] = "v" + version
    rc, local = run(["git", "rev-parse", "--verify", "--quiet", "refs/tags/%s^{commit}" % tag], root)
    local = local.strip() if rc == 0 else None
    rc, listing = run(["git", "ls-remote", "--tags", "origin", "refs/tags/" + tag, "refs/tags/%s^{}" % tag], root)
    if rc != 0:
        problems.append("cannot query origin tags")
        return state
    remote = peeled_sha(listing)
    if local and local != head:
        problems.append("tag %s exists locally at %s, not at HEAD %s" % (tag, local[:7], head[:7]))
    if remote and remote != head:
        problems.append("tag %s exists on origin at %s, not at HEAD %s" % (tag, remote[:7], head[:7]))
    if remote and remote == head and state["repo"]:
        rc, text = run(["gh", "release", "view", tag, "--repo", state["repo"]], root)
        if rc == 0:
            problems.append("release %s already exists" % tag)
        elif "not found" not in text.lower():
            problems.append("cannot query GitHub releases: %s" % (text.strip() or "no output"))
    if problems:
        return state
    if local:
        notes.append("tag %s already exists locally at HEAD; not recreating it" % tag)
    else:
        state["steps"].append(["git", "tag", "-a", tag, "-m", "Release " + tag, head])  # tag the checked commit
    if remote:
        notes.append("tag %s is already on origin at HEAD and has no release yet; resuming at gh" % tag)
    else:
        state["steps"].append(["git", "push", "origin", "refs/tags/" + tag])
    state["steps"].append(["gh", "release", "create", tag, "--repo", state["repo"], "--generate-notes", "--verify-tag"])
    return state


def release_notice_lines(root, full):
    try:
        threads = load_orch().release_notification_threads(root)
    except (OSError, ValueError):
        return ["note: release recipients unavailable; restore access to the local plans before sending notices"]
    return capped([f"release notice: {thread}" for thread in threads], full)


def cmd_release(root, publish, run=sh, check_fn=run_checks, out=print, full=False):
    state = release_state(root, run, check_fn)
    for line in capped(["error: release: " + p for p in state["problems"]], full):
        out(line)
    if state["problems"]:
        out("error: %d problem(s); action: fix the problems above, then rerun python3 tools/repo.py release" % len(state["problems"]))
        return 1
    for n in state["notes"]:
        out("note: " + n)
    version, steps = state["version"], state["steps"]
    out("%s release v%s:" % ("publishing" if publish else "dry run (pass --publish to run)", version))
    for argv in steps:  # at most three commands: the approval payload, so shown in full
        out("  " + " ".join(argv))
    if not publish:
        for line in release_notice_lines(root, full):
            out(line)
        out("ok: dry run v%s (%d step(s)); action: show the steps above to the user, then rerun with --publish only under "
            "the owner's request or a recorded standing authorization that names releases" % (version, len(steps)))
        return 0
    for argv in steps:
        rc, text = run(argv, root)
        if rc != 0:
            out("error: release: %s failed: %s" % (" ".join(argv), text.strip()))
            if argv[0] == "gh":
                out("recover: tag %s is on origin; finish with: %s" % (state["tag"], " ".join(argv)))
            out("recover: or fix the cause and rerun `python3 tools/repo.py release --publish` (finished steps are skipped)")
            out("error: 1 problem(s); action: follow the recover: line above")
            return 1
    for line in release_notice_lines(root, full):
        out(line)
    out("ok: released v%s" % version)
    return 0


# ---------- main ----------
def cmd_behaviour(args, out=print, *, cli=None):
    root = Path(args.root).resolve()
    path = Path(REPO_ROOT) / "tools/behaviour.py"
    spec = importlib.util.spec_from_file_location("behaviour", path)
    behaviour = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(behaviour)

    live_args = (args.adapter, args.baseline_skill, args.harness, args.harness_version,
                 args.model, args.budget_microusd, args.per_run_microusd, args.timeout_seconds)
    if args.live:
        if (None in live_args or args.budget_microusd < 0
                or args.per_run_microusd <= 0 or args.timeout_seconds <= 0):
            out("error: 1 problem(s); action: supply all live pins and limits (see behaviour --help)")
            return 1
        if os.name != "posix":
            out("error: 1 problem(s); action: use a POSIX host for live adapter process isolation")
            return 1
        adapter, baseline = (Path(value).resolve() for value in live_args[:2])
        if not (adapter.is_file() and os.access(adapter, os.X_OK) and (baseline / "SKILL.md").is_file()):
            out("error: 1 problem(s); action: supply an executable adapter and a baseline skill directory")
            return 1
    elif args.seed is not None or any(value is not None for value in live_args):
        out("error: 1 problem(s); action: use --live with live options, or rerun behaviour without them")
        return 1

    try:
        if not args.live:
            results = behaviour.replay(root, cli)
            failures = [f"{case}: {status}" for case, status in results if status != "pass"]
            for line in capped(failures, args.full):
                out(line)
            if failures:
                out(f"error: {len(failures)} problem(s); action: restore the replay contract or update the fixtures")
                return 1
            out(f"ok: {len(results)} behaviour case(s) replayed without model calls")
            return 0

        pin = {"harness": args.harness, "harness_version": args.harness_version, "model": args.model}
        seed = args.seed if args.seed is not None else 0
        results, spend = behaviour.compare(
            behaviour.load_cases(root), baseline, root / behaviour.SKILL_PATH, adapter, pin,
            budget=args.budget_microusd, per_run=args.per_run_microusd, timeout=args.timeout_seconds, seed=seed,
        )
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        out("error: 1 problem(s); action: check fixture JSON and skill directory inputs")
        return 1
    for line in capped((f"{case}: baseline {old}; candidate {new}" for case, old, new in results), args.full):
        out(line)
    verdict = behaviour.live_verdict(results)
    incomplete, failed, improved = (verdict[k] for k in ("incomplete", "failed", "improved"))
    out(f"live: {spend['reported']}/{args.budget_microusd} microUSD reported; "
        f"{spend['unreported']} unverified allowance; seed {seed}; "
        f"{incomplete} incomplete; {failed} candidate failure(s); {improved} improvement(s)")
    if incomplete or failed:
        if spend["overrun"]:
            action = "fix the adapter spend ceiling before retrying"
        elif incomplete:
            action = "inspect results and complete the missing pairs"
        else:
            action = "inspect candidate failures"
        out(f"error: {incomplete + failed} problem(s); action: {action}")
        return 1
    out(f"ok: {len(results)} live behaviour pair(s) passed")
    return 0


def cmd_conformance(args, out=print):
    root = Path(args.root).resolve()
    directory = root / "tests/fixtures/conformance"
    if not args.harness and args.harness_version:
        out("error: 1 problem(s); action: pair --harness-version with --harness")
        return 1
    version_pattern = r"[0-9][a-zA-Z0-9.+-]*"
    if args.harness_version is not None and not re.fullmatch(version_pattern, args.harness_version):
        out("error: 1 problem(s); action: pass the exact harness version without a product prefix")
        return 1
    fixtures = [directory / f"{args.harness}.json"] if args.harness else sorted(directory.glob("*.json"))
    if not fixtures or any(not path.is_file() for path in fixtures):
        out("error: 1 problem(s); action: restore the harness conformance fixtures")
        return 1
    tests, versions = [], []
    for path in fixtures:
        try:
            fixture = json.loads(path.read_text(encoding="utf-8"))
            harness, version = fixture["harness"], fixture["version"]
            if (fixture.get("schema") != 1 or harness != path.stem
                    or not re.fullmatch(r"[a-z][a-z0-9_]*", harness)
                    or not re.fullmatch(version_pattern, version)):
                raise ValueError
        except (KeyError, TypeError, ValueError, OSError):
            out(f"error: invalid conformance manifest for {path.stem}")
            out("error: 1 problem(s); action: repair the fixture schema, harness or version")
            return 1
        if args.harness_version is not None and args.harness_version != version:
            out(f"unverified: {harness} {args.harness_version} (fixture: {version})")
            out("action: capture sanitized evidence for the requested harness version")
            return 0
        tests.append(f"tests.test_harness_conformance.HarnessConformance.test_{harness}")
        versions.append(f"{harness} {version}")
    result = subprocess.run([sys.executable, "-m", "unittest", *tests], cwd=root, capture_output=True, text=True)
    if result.returncode:
        lines = [line for line in result.stderr.splitlines() if line.startswith(("FAIL:", "ERROR:", "AssertionError:"))]
        for line in capped(lines, args.full):
            out(line[:160] if not args.full else line)
        out("error: 1 problem(s); action: rerun python3 -m unittest tests.test_harness_conformance for details")
        return 1
    for line in capped((f"fixture: {version}" for version in versions), args.full):
        out(line)
    out(f"ok: replayed {len(tests)} harness fixture(s) offline")
    return 0


def build_parser():
    exits = "exit codes: 0 ok; 1 any `error:` line (the last line says what to do)"
    ap = argparse.ArgumentParser(
        prog="repo.py",
        description="Maintainer tooling for this repository.",
        epilog=exits,
        formatter_class=lambda prog: argparse.RawDescriptionHelpFormatter(prog, width=154),
    )
    sub = ap.add_subparsers(dest="cmd", required=True)

    def add(name, help_text, example):
        p = sub.add_parser(
            name, help=help_text, description=help_text, epilog="example: python3 tools/repo.py " + example,
            formatter_class=lambda prog: argparse.RawDescriptionHelpFormatter(prog, width=154),
        )
        p.add_argument("--root", default=REPO_ROOT, help="repository root (default: this repository)")
        p.add_argument("--full", action="store_true", help="print every line and remove the list caps")
        return p

    c = add("check", "run repo-wide rules", "check --base origin/main")
    c.add_argument("--base", help="git ref (e.g. origin/main): shipped changes since the merge-base need a version bump")
    c.add_argument("--self-test", action="store_true", help="assert every rule fires on a broken fixture tree")
    p = add("check-pr", "report workflow deltas and validate required skill PR body sections", "check-pr --body-file pr.md")
    p.add_argument("--base", default="origin/main", help="PR base ref (default: origin/main)")
    p.add_argument("--body-file", required=True, help="file containing the PR body in Markdown")
    p.add_argument("--orch-line-warning", type=int, default=ORCH_LINE_WARNING,
                   help=f"warn above this net increase in lines (default: {ORCH_LINE_WARNING})")
    add("load", "estimate Markdown loaded by common workflows", "load --full")
    perf = add("perf", "guard offline CLI latency or unit suite wall time", "perf --runs 7")
    perf.add_argument("--runs", type=int, default=7, help="samples per command after one warmup (default: 7)")
    perf.add_argument("--tolerance-percent", type=float, default=20, help="baseline tolerance percent (default: 20)")
    perf.add_argument("--absolute-ms", type=float, default=150, help="per-command median budget in ms (default: 150)")
    perf.add_argument("--noise-ms", type=float, default=10, help="minimum latency margin in ms (default: 10)")
    comparison = perf.add_mutually_exclusive_group()
    comparison.add_argument("--base", metavar="REF", help="interleave with this ref (default: origin/main when available)")
    comparison.add_argument("--baseline", metavar="FILE", help="use this file instead of a Git ref (fallback: tools/perf-baseline.json)")
    mode = perf.add_mutually_exclusive_group()
    mode.add_argument("--record-baseline", action="store_true", help="write measured medians to the baseline file")
    mode.add_argument("--suite", action="store_true", help="profile the full unittest suite instead of CLI calls")
    perf.add_argument("--shard", default="1/1", metavar="INDEX/COUNT",
                      help="one-based test partition with --suite (default: 1/1)")
    perf.add_argument("--suite-seconds", type=float, default=60, help="suite wall budget in seconds (default: 60)")
    b = add("bump", "write a higher X.Y.Z to every version file", "bump --next patch  # or: bump 1.2.0")
    b.add_argument("version", nargs="?", help="explicit X.Y.Z (or use --next)")
    b.add_argument("--next", choices=("patch", "minor", "major"),
                   help="one step above the higher of the version files and the latest local vX.Y.Z tag")
    g = add("golden-diff", "summarise golden snapshot changes against a git ref", "golden-diff --base v0.20.0")
    g.add_argument("--base", default="origin/main", help="git ref to compare tests/fixtures/golden against (default: origin/main)")
    e = add("behaviour", "check the skill's observable actions", "behaviour")
    e.add_argument("--live", action="store_true", help="opt into paired model runs (default: offline replay)")
    e.add_argument("--adapter", metavar="FILE", help="executable harness adapter")
    e.add_argument("--baseline-skill", metavar="DIR", help="path to baseline agent-orchestration skill directory")
    e.add_argument("--harness", help="pinned harness name")
    e.add_argument("--harness-version", metavar="VERSION", help="exact harness version")
    e.add_argument("--model", help="exact model ID")
    e.add_argument("--budget-microusd", metavar="N", type=int, help="total live budget in millionths of USD")
    e.add_argument("--per-run-microusd", metavar="N", type=int, help="enforced maximum cost per live run in millionths of USD")
    e.add_argument("--timeout-seconds", metavar="N", type=int, help="adapter timeout per live run")
    e.add_argument("--seed", type=int, help="shuffle seed (default: 0)")
    f = add("conformance", "replay versioned harness fixtures offline", "conformance --harness t3 --harness-version 0.1.13")
    f.add_argument("--harness", choices=("claude", "codex", "t3"), help="replay one harness (default: all fixtures)")
    f.add_argument("--harness-version", metavar="VERSION", help="report unverified when the fixture version differs")
    r = add("release", "verify preconditions, then tag and publish a release", "release  # dry run before authorized --publish")
    r.add_argument("--publish", action="store_true", help="run the tag, push and gh release commands (default: dry run)")
    return ap


def cmd_perf(args, out=print):
    path = os.path.join(HERE, "performance.py")
    spec = importlib.util.spec_from_file_location("repo_performance", path)
    performance = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(performance)
    return performance.run(args, out)


def main(argv=None):
    a = build_parser().parse_args(argv)
    if a.cmd == "check":
        return cmd_self_test(full=a.full) if a.self_test else cmd_check(os.path.abspath(a.root), a.base, full=a.full)
    if a.cmd == "check-pr":
        return cmd_check_pr(os.path.abspath(a.root), a.base, a.body_file,
                            orch_line_warning=a.orch_line_warning, full=a.full)
    if a.cmd == "load":
        return cmd_load(os.path.abspath(a.root), full=a.full)
    if a.cmd == "perf":
        return cmd_perf(a)
    if a.cmd == "bump":
        return cmd_bump(os.path.abspath(a.root), a.version, full=a.full, part=a.next)
    if a.cmd == "golden-diff":
        return cmd_golden_diff(os.path.abspath(a.root), a.base, full=a.full)
    if a.cmd == "behaviour":
        return cmd_behaviour(a)
    if a.cmd == "conformance":
        return cmd_conformance(a)
    return cmd_release(os.path.abspath(a.root), a.publish, full=a.full)


if __name__ == "__main__":
    sys.exit(main())
