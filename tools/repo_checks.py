"""Repository-wide validation and check output."""

import os
from .repo_common import Report, list_md, sh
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
