"""Shared plumbing for repository maintenance commands."""

import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess


HERE = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(HERE)

CAP = 10  # list items shown per rule unless --full
RULE_FIX = {  # one fix hint per rule, joined into the closing `error: N problem(s); action: …` line
    "version": "restore matching version fields",
    "python-floor": "correct the Python compatibility declarations or the helper syntax named above",
    "read": "restore read access and valid UTF-8 for the files named above",
    "fragment": "add one valid changes/<branch-slug>.md and restore any protected files",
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
    "run-identity": "compare turn IDs through orch_gate_identity_runs",
    "hot-path": "use the shared reader or cached helper named at the call site",
}


SKILL_PATH = "skills/agent-orchestration/"
CHANGELOG_PATH = SKILL_PATH + "references/changelog.md"
ARCHIVE_PREFIX = SKILL_PATH + "references/changelog-archive-"
VERSIONS_PATH = "tools/versions.json"
FRAGMENT_PATH = re.compile(r"changes/[a-z0-9][a-z0-9._-]*\.md")


ORCH_SCRIPTS = SKILL_PATH + "scripts/"
ORCH_ENTRY = ORCH_SCRIPTS + "orch.py"
ORCH_CORE = ORCH_SCRIPTS + "orch_core.py"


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

    def warning(self, rule, msg):
        self.lines.append(("warning", "%s: %s" % (rule, msg)))

    def note(self, msg, brief=False, compact=False):
        self.lines.append(("note", msg))
        if brief:
            self.briefs.append(msg)
        if compact:
            self.compact_notes.append("note: " + msg)

    def info(self, msg):
        self.lines.append(("", msg))
        self.compact_notes.append(msg)

    @property
    def errors(self):
        return [t for k, t in self.lines if k == "error"]

    def render(self):
        return [f"{k}: {t}" if k else t for k, t in self.lines]

    def render_compact(self, full=False):
        """Group and cap error and warning lines per rule, plus selected notes."""
        if full:
            return self.render()
        groups = {}
        for kind, text in self.lines:
            if kind in {"error", "warning"}:
                groups.setdefault((kind, text.split(":", 1)[0]), []).append(kind + ": " + text)
        return [line for lines in groups.values() for line in capped(lines, False)] + self.compact_notes

    def closing(self, command="check"):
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
        retry = f", then rerun python3 tools/repo.py {command}" if command else ""
        return f"error: {len(errors)} problem(s); action: {hints}{retry}"


def sh(argv, cwd, *, timeout=None):
    """Run a command; return (returncode, output): stdout, plus stderr when it fails. Missing binaries return 127."""
    try:
        env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GH_PROMPT_DISABLED="1")
        p = subprocess.run(argv, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, timeout=timeout)
    except OSError as exc:
        return 127, str(exc)
    except subprocess.TimeoutExpired:
        return 124, f"{argv[0]} timed out after {timeout} seconds"
    output = p.stdout if p.returncode == 0 else p.stdout + p.stderr
    return p.returncode, os.fsdecode(output)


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


def list_md(root):
    """Tracked (or untracked, not ignored) *.md files.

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
        and os.path.isfile(os.path.join(root, p))
    )


def load_behaviour():
    path = Path(REPO_ROOT) / "tools/behaviour.py"
    spec = importlib.util.spec_from_file_location("behaviour", path)
    behaviour = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(behaviour)
    return behaviour


def load_repo_tool(name):
    spec = importlib.util.spec_from_file_location(name, os.path.join(HERE, name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module
