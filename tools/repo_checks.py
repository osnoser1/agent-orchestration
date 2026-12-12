"""Repository-wide validation and check output."""

import os
from pathlib import Path
from .repo_common import ORCH_SCRIPTS, REPO_ROOT, Report, list_md, sh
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
from .repo_hot_path import check_hot_path
from .repo_versions import check_base, check_versions


# ---------- check ----------
def run_checks(root, base=None, run=sh, terms_file=None):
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
    for source_root in dict.fromkeys((os.path.realpath(root), os.path.realpath(REPO_ROOT))):
        paths = list((Path(source_root) / ORCH_SCRIPTS).rglob("*.py"))
        paths.append(Path(source_root) / "tools/repo.py")
        for path in sorted(paths):
            try:
                path.read_text(encoding="utf-8")
            except FileNotFoundError:
                continue  # The CLI rule reports missing entry points.
            except (OSError, UnicodeDecodeError) as exc:
                name = path.relative_to(source_root) if source_root == os.path.realpath(root) else path
                report.error("read", f"{name}: {exc}; action: restore read access and valid UTF-8")
    if report.errors:
        return report
    check_versions(root, report)
    if base:
        check_base(root, report, base, run)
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


def cmd_check(root, base, out=print, full=False):
    try:
        report = run_checks(root, base)
    except (OSError, UnicodeDecodeError) as exc:
        out(f"error: check: cannot read a file: {exc}; action: restore read access and valid UTF-8, then rerun python3 tools/repo.py check")
        return 1
    for line in report.render_compact(full):
        out(line)
    out(report.closing())
    return 1 if report.errors else 0
