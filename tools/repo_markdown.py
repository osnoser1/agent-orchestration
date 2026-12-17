"""Repository Markdown, documentation, and configuration rules."""

import glob
import importlib.util
import os
import re
from urllib.parse import unquote
from .repo_common import (
    ARCHIVE_PREFIX,
    CHANGELOG_PATH,
    FRAGMENT_PATH,
    HERE,
    ORCH_ENTRY,
    ORCH_SCRIPTS,
    REPO_ROOT,
    SKILL_PATH,
    load_json,
    read_text,
)


SKILL_WORD_BUDGET = 1500  # SKILL.md body words
AGENTS_MAX_LINES = 150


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


CLI_SCRIPTS = (("orch", ORCH_ENTRY), ("repo", "tools/repo.py"))


CLI_MENTION_RE = re.compile(r"\b(orch|repo)\.py[ \t]+([a-z][a-z-]*)\b")
CLI_FLAG_RE = re.compile(r"(?<![\w-])(--[a-z][a-z0-9-]*)")
INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
DONE_WHEN_RE = re.compile(r"^\*Done when\*", re.M)
ORDERED_ITEM_RE = re.compile(r"^\d+[.)][ \t]", re.M)
STEP_HEADING_RE = re.compile(r"^##\s+\d+\.")
POINTER_PATH = r"((?:skills/[\w.-]+/)?references/[\w.-]+\.md)"
POINTER_BOLD_RE = re.compile(r"\(`?" + POINTER_PATH + r"`?,\s*\*\*([^*]+?)\*\*")  # (`references/x.md`, **Heading**
POINTER_ANCHOR_RE = re.compile(r"(?<![\w/(.\]<-])" + POINTER_PATH + r"#([\w-]+)")  # not a [link](target): `links` owns those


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
def load_skill_script(script):
    path = os.path.join(REPO_ROOT, ORCH_SCRIPTS, f"{script}.py")
    spec = importlib.util.spec_from_file_location(f"{script}_for_repo_tools", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_orch():
    return load_skill_script("orch")


def read_yaml(text):
    return load_skill_script("orch_assets_yaml").parse_assets_yaml(text)


def catalog_ids(root, report):
    """Known model ids and aliases (lowercase) from every skills/*/catalog.yaml."""
    ids = set()
    paths = sorted(glob.glob(os.path.join(root, "skills", "*", "catalog.yaml")))
    if not paths:
        report.error("model", "no skills/*/catalog.yaml found to resolve model ids against")
        return None
    try:
        for p in paths:
            with open(p, encoding="utf-8") as stream:
                catalog = read_yaml(stream.read()) or {}
            for m in catalog.get("models") or []:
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


def matches_heading(titles, title):
    return any(t == title or t.startswith((title + " (", title + ":")) for t in titles)


CHANGELOG_POINTER = re.compile(r"\bsee +`?((?:references/)?[\w.-]+\.md)`? +under +([^;\n]+)", re.I)


def check_changelog_pointers(report, paths, read):
    """Check printed 'see FILE under SECTION' pointers in release notes."""
    cache = {}
    for path in sorted(paths):
        if path != CHANGELOG_PATH and not path.startswith(ARCHIVE_PREFIX) and not FRAGMENT_PATH.fullmatch(path):
            continue
        body = blank_code(strip_pr_comments(read(path)), inline=False)
        for match in CHANGELOG_POINTER.finditer(body):
            filename, section = match.groups()
            target = filename if filename.startswith("references/") or filename == "SKILL.md" else "references/" + filename
            target = SKILL_PATH + target
            if target not in cache:
                try:
                    cache[target] = heading_titles(read(target))
                except (FileNotFoundError, KeyError, ValueError):
                    cache[target] = set()
            titles = cache[target]
            title = norm_title(section.rstrip(" ."))
            # A pointer can qualify a section with a topic in parentheses.
            name = title.split(" (", 1)[0]
            named = (matches_heading(titles, title) or matches_heading(titles, name)
                     or all(matches_heading(titles, part) for part in name.split(" and ")))
            if not named:
                lineno = body.count("\n", 0, match.start()) + 1
                report.error("pointers", f"{path}:{lineno}: {filename} has no heading {section.rstrip(' .')!r}")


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
            named = title is None or matches_heading(titles, title)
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
    matcher = load_skill_script("orch_private_terms")
    try:
        terms = matcher.load_terms(terms_file)
    except FileNotFoundError:
        report.note("private-terms: scan skipped; configure AO_PRIVATE_TERMS or "
                    "~/.config/agent-orchestration/private-terms.txt (file missing)", compact=True)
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
    for rel in sorted(set(paths.rstrip("\0").split("\0")) - {"", "tools/repo.py", "tools/repo_markdown.py"}):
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
                if matcher.contains_term(line, terms):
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

def preference_examples(text, namespaces):
    """Count opt-in examples of the form '# key: value  # help' alongside active fields."""
    text = re.sub(r"^( +)# (?=[a-z_]+: [^\s#]+  # )", r"\1", text, flags=re.MULTILINE)
    config = read_yaml(text)["preferences"]

    def visit(group, prefix=""):
        for key, val in group.items():
            path = prefix + key
            yield path
            if path in namespaces and isinstance(val, dict):
                yield from visit(val, path + ".")

    return set(visit(config))


def check_knobs(root, report):
    spec = importlib.util.spec_from_file_location("repo_knobs", os.path.join(HERE, "repo_knobs.py"))
    knobs = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(knobs)
    try:
        sources = knobs.load_sources(root, ORCH_SCRIPTS)
        preferences = knobs.knob_registry(sources, ORCH_SCRIPTS, "PREFERENCE_KEYS")
        policies = knobs.knob_registry(sources, ORCH_SCRIPTS, "POLICY_KEYS")
        namespaces = {key.rsplit(".", i)[0] for key in preferences for i in range(1, key.count(".") + 1)}
        examples = preference_examples(read_text(root, SKILL_PATH + "assets/assets.example.yaml"), namespaces)
        reference = read_text(root, SKILL_PATH + "references/repo-policy.md")
    except (OSError, SyntaxError, ValueError, TypeError, AttributeError, KeyError) as exc:
        report.error("knobs", "cannot read preference or policy keys (%s)" % exc)
        return
    for key in sorted(preferences & namespaces):
        report.error("knobs", f"preference {key} overlaps nested keys")
    uses = knobs.preference_uses(sources, ORCH_SCRIPTS, report)
    for key in sorted(uses.keys() - preferences):
        report.error("knobs", f"{uses[key]}: unregistered preference {key}")
    for key in sorted(preferences - uses.keys()):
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
