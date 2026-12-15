"""Git ranges and finding requirements for review deltas."""

import re


def _front_matter(text):
    lines = text.removeprefix("\ufeff").splitlines(keepends=True)
    if lines[:1] not in (["---\n"], ["---"]):
        return ()
    for i, line in enumerate(lines[1:], 1):
        if line.rstrip("\n") == "---":
            return tuple(lines[:i + 1])
    return tuple(lines)


def _front_matter_issue(core, repo_dir, path, before, after):
    sections = []
    for blob in (before, after):
        try:
            rc, content = core._git(repo_dir, "--no-replace-objects", "cat-file", "blob", blob)
        except UnicodeError:
            return f"{path} (unreadable front matter)"
        if rc:
            return f"{path} (unreadable front matter)"
        sections.append(_front_matter(content))
    old, new = sections
    if old == new:
        return None
    changed = set(old) ^ set(new)
    keys = sorted({match[1] for line in changed if (match := re.match(r"^([\w.-]+):", line))})
    return f"{path} (front matter: {', '.join(keys)})" if keys else f"{path} (front matter)"


def _non_text_delta(core, repo_dir, prior, head, paths):
    rc, diff = core._git(repo_dir, "--no-replace-objects", "diff", "--raw", "-z", "--no-renames", "--no-abbrev",
                        "--no-ext-diff", "--ignore-submodules=none", prior, head, "--")
    if rc:
        return [f"unreadable range {prior}..{head}"]
    changes = iter(diff.rstrip("\0").split("\0") if diff else ())
    outside, modified = [], []
    for header, path in zip(changes, changes):
        old, new, before, after, _ = header[1:].split()
        if (old not in ("000000", "100644") or new != "100644"
                or not any(path.startswith(entry) if entry.endswith("/") else path == entry for entry in paths)):
            outside.append(path)
        elif old != "000000":
            modified.append((path, before, after))
    if not diff:
        return outside
    rc, stats = core._git(repo_dir, "--no-replace-objects", "diff", "--numstat", "-z", "--no-renames",
                         "--no-ext-diff", "--no-textconv", prior, head, "--")
    if rc:
        return [f"unreadable text statistics for {prior}..{head}"]
    binary = {entry[4:] for entry in stats.split("\0") if entry.startswith("-\t-\t")}
    metadata = [issue for path, before, after in modified
                if path not in binary and (issue := _front_matter_issue(core, repo_dir, path, before, after))]
    return [*outside, *sorted(binary.difference(outside)), *metadata]


def _review_delta_history(earlier_rows, base, predecessor):
    """Walk explicit review edges in ledger order without borrowing later evidence."""
    ranges = {(base, predecessor)}
    history = []
    for row in reversed(earlier_rows):
        examined = row.get("base"), row.get("head")
        if examined not in ranges or row.get("dirty") is not False:
            continue
        history.append(row)
        if delta := row.get("delta_from"):
            ranges.add((examined[0], delta))
        if row.get("scope") == "merge-resolution" and row.get("result") == "clean":
            ranges.add((row.get("old_base"), row.get("old_head")))
    return ranges, history


def _delta_commits(core, repo_dir, start, end):
    if not repo_dir or start == end or not all(
        isinstance(sha, str) and core.COMMIT_SHA.fullmatch(sha) for sha in (start, end)
    ):
        return set()
    rc, commits = core._git(repo_dir, "--no-replace-objects", "rev-list", "--ancestry-path", f"{start}..{end}")
    if rc:
        fetch = core.shlex.join(("git", "-C", repo_dir, "fetch", "--all"))
        raise ValueError(f"restore the Git history for delta {start}..{end} with {fetch} and retry")
    return set(commits.splitlines())


def _delta_diff_status(core, repo_dir, start, end):
    return core._git(repo_dir, "--no-replace-objects", "diff", "--quiet", "--no-ext-diff", "--no-textconv",
                     "--ignore-submodules=none", start, end, "--")[0]


def _same_tree_successor(core, repo_dir, start, end):
    return start == end or (
        core._git(repo_dir, "--no-replace-objects", "merge-base", "--is-ancestor", start, end)[0] == 0
        and _delta_diff_status(core, repo_dir, start, end) == 0
    )


def _intermediate_delta_ranges(core, repo_dir, rows, base, start, end):
    candidates = {row.get("head") for row in rows if row.get("base") == base and row.get("dirty") is False
                  and row.get("head") not in (start, end) and row.get("result") in core.REVIEW_RESULTS[1:]}
    if not candidates:
        return set()
    return {(base, sha) for sha in candidates.intersection(_delta_commits(core, repo_dir, start, end))}


class _DeltaEvidence:
    """Index review rows and cache each Git span for one evidence walk."""

    def __init__(self, core, repo_dir, rows, options, errors, qualifies_fix=None):
        self.core = core
        self.repo_dir = repo_dir
        self.options = options
        self.verified = [(n, row) for n, row in rows if n not in errors]
        self.findings = {}
        self.verified_findings = {}
        self.targets = {}
        self.fixes = {}
        self.commits = {}
        self.contained = {}
        self.intermediate = {}
        self.qualification = {}
        self.qualifies_fix = qualifies_fix
        for n, row in rows:
            self._index(n, row, n not in errors)

    def _index(self, n, row, verified):
        base, head = row.get("base"), row.get("head")
        if row.get("dirty") is False and row.get("result") in self.core.REVIEW_RESULTS[1:]:
            self.findings.setdefault(base, {}).setdefault(head, n)
            if verified:
                self.verified_findings.setdefault(base, {}).setdefault(head, n)
                if self.core._review_rounds._resolution_target(self.core, row):
                    self.targets[row["run_id"]] = (n, base, head)
        if (verified and self.qualifies_fix and row.get("delta_from") and row.get("resolves")
                and not row.get("_implementer_run")
                and self.core._review_rounds._resolution_source_ready(self.core, row, n, self.options)):
            self.fixes.setdefault(base, {}).setdefault(head, []).append((n, row))

    def _commits(self, start, end):
        key = start, end
        if key not in self.commits:
            self.commits[key] = _delta_commits(self.core, self.repo_dir, *key)
        return self.commits[key]

    def intermediate_ranges(self, base, start, end, *, before=None, verified=False):
        if not self.repo_dir:
            return set()
        key = base, start, end, verified
        if key not in self.intermediate:
            findings = (self.verified_findings if verified else self.findings).get(base, {})
            ends = {start, end}
            heads = self._commits(start, end).intersection(findings) - ends if findings.keys() - ends else ()
            self.intermediate[key] = [(head, findings[head]) for head in heads]
        return {(base, head) for head, n in self.intermediate[key] if before is None or n < before}

    def qualifies(self, n, row, *, enclosing=None):
        key = n, enclosing
        if key not in self.qualification:
            self.qualification[key] = bool(
                self.qualifies_fix and not row.get("_implementer_run")
                and self.qualifies_fix(row, [prior for m, prior in self.verified if m <= n], enclosing=enclosing)
            )
        return self.qualification[key]

    def resolutions(self, base, start, end, before):
        if not self.fixes.get(base):
            return set()
        key = base, start, end
        if key not in self.contained:
            self.contained[key] = self._contained_resolutions(*key)
        return {run for run, n in self.contained[key].items() if before is None or n < before}

    def _contained_resolutions(self, base, start, end):
        resolved = {}
        fixes = self.fixes[base]
        commits = self._commits(start, end)
        for last in commits.intersection(fixes):
            for n, fix in fixes[last]:
                first = fix["delta_from"]
                if first != start and first not in commits:
                    continue
                targets = tuple(self._contained_targets(fix, n, base, commits, end))
                if not targets:
                    continue
                reviewed = self._commits(first, last)
                if last not in reviewed or not self.qualifies(n, fix):
                    continue
                for run, head in targets:
                    if head == first or head in reviewed:
                        resolved[run] = min(resolved.get(run, n), n)
        return resolved

    def _contained_targets(self, fix, n, base, commits, end):
        for run in fix["resolves"]:
            target_n, target_base, head = self.targets.get(run, (n, None, None))
            if target_n < n and target_base == base and head != end and head in commits:
                yield run, head


def _contained_fix_qualifier(core, catalog, author_for, allow_same_family, author_runs=(), *, required=True):
    def qualifies(row, reviewed, *, enclosing=None):
        if core._runs.key(row.get("run_id")) in author_runs:
            return False
        examined = row["base"], row["head"]
        author = author_for(*examined)
        # A contained review may have no scope of its own. Use the enclosing
        # implementation receipt only for findings in that verified range.
        if not author and enclosing and examined != enclosing:
            author = author_for(*enclosing)
        if enclosing and not required and not author:
            # As in _landing_receipt, an unscoped optional review needs no identity receipt.
            return True
        if row.get("role") != "reviewer":
            return False
        models = catalog()
        family = core._receipt_family(models, author)
        if not family or author.get("role") not in ("implementer", "orchestrator"):
            return False
        return core._qualifying_review(
            reviewed, (row,), models, author, family, verified_transitions=True,
            same_family_range=examined if allow_same_family is None or allow_same_family(family) else None,
        )

    return qualifies


def _delta_coverage(core, repo_dir, rows, earlier, base, start, end):
    ranges, history = _review_delta_history(earlier, base, start)
    ranges.update(_intermediate_delta_ranges(core, repo_dir, rows, base, start, end))
    for row in history:
        if delta := row.get("delta_from"):
            ranges.update(_intermediate_delta_ranges(core, repo_dir, rows, row["base"], delta, row["head"]))
    return ranges, history


def _delta_review_requirements(core, rows, n, row, options, rebase_errors, *, repo_dir=None, historical=False,
                               evidence=None):
    """Return outstanding findings and resolutions borrowed from contained deltas."""
    evidence = evidence or _DeltaEvidence(core, repo_dir, rows, options, rebase_errors)
    base, delta = row["base"], row["delta_from"]
    earlier = {id(prior): i for i, prior in evidence.verified if n is None or i < n}
    ranges, history = _review_delta_history([prior for i, prior in evidence.verified if n is None or i < n],
                                           base, delta)
    spans = [(n, base, delta, row["head"])]
    spans.extend((earlier[id(prior)], prior["base"], prior["delta_from"], prior["head"])
                 for prior in history if prior.get("delta_from"))
    resolved = {run for prior in history if prior.get("resolves")
                and core._review_outcome(prior, earlier[id(prior)], options) in ("clean", "nonblocking")
                for run in prior["resolves"]}
    nested = set()
    for before, span_base, start, end in spans:
        ranges.update(evidence.intermediate_ranges(span_base, start, end, before=n if historical else None,
                                                   verified=historical))
        nested.update(evidence.resolutions(span_base, start, end, before))
    if not historical:
        for i, prior in rows:
            if (prior.get("base"), prior.get("head")) in ranges:
                core._review_ranges._invalid_range_diff_findings(core, i, prior, rebase_errors)
    resolved.update(nested)
    required = {prior["run_id"] for i, prior in rows
                if (not historical or i < n) and (prior.get("base"), prior.get("head")) in ranges
                and prior.get("dirty") is False and prior.get("run_id")
                and core._review_outcome(prior, i, options) not in ("clean", "nonblocking")
                and core._runs.key(prior["run_id"]) not in resolved}
    return required, nested


def _pending_delta_findings(core, repo_dir, rows, source, options, rebase_errors, *, end=None):
    base, head = source
    delta = {"base": base, "head": end or head, "delta_from": head}
    required, _ = _delta_review_requirements(core, rows, None, delta, options, rebase_errors, repo_dir=repo_dir)
    return sorted(required)


def _linear_delta(core, repo_dir, start, end):
    rc, parents = core._git(repo_dir, "--no-replace-objects", "rev-list", "--first-parent", "--parents",
                            f"{start}..{end}")
    commits = [line.split() for line in parents.splitlines()]
    return (rc == 0 and bool(commits) and commits[-1][-1] == start
            and all(len(commit) == 2 for commit in commits))


def _has_delta_predecessor(rows, n, row, errors):
    return any(m < n and m not in errors and prior.get("base") == row["base"]
               and prior.get("head") == row["delta_from"] and prior.get("dirty") is False
               for m, prior in rows)


def _landing_delta_reviews(core, rows, matching, options, rebase_errors, *, record_delta=None, repo_dir=None,
                           evidence=None):
    evidence = evidence or _DeltaEvidence(core, repo_dir, rows, options, rebase_errors)
    eligible, pending = [], None
    for n, row in matching:
        delta = row.get("delta_from")
        if not delta or core._review_outcome(row, n, options) not in ("clean", "nonblocking"):
            eligible.append((n, row))
            continue
        if row.get("scope") != "range-diff" and not _has_delta_predecessor(rows, n, row, rebase_errors):
            pending = n, row, None
            continue
        # Include findings from concurrent reviews recorded after this delta.
        required, _ = _delta_review_requirements(core, rows, n, row, options, rebase_errors, evidence=evidence)
        if required.difference(row.get("resolves", ())):
            pending = n, row, required
        else:
            eligible.append((n, row))
    if pending and _needs_pending_delta(evidence, eligible, pending):
        n_pending, row, runs = pending
        if record_delta is not None:
            raise ValueError(record_delta(n_pending, row, None if runs is None else sorted(runs)))
        if runs is None:
            raise ValueError(f"restore the review of {row['delta_from']} or record a full review of "
                             f"{row['base']}..{row['head']}")
        flags = " ".join(f"--resolves {core.shlex.quote(run)}" for run in sorted(runs))
        raise ValueError(f"re-review from --delta-from {row['delta_from']} and record a qualifying independent review with {flags}")
    return core._unresolved_reviews(eligible)


def _needs_pending_delta(evidence, eligible, pending):
    if not eligible:
        return True
    n, row, _ = pending
    # Keep the fix command for a qualifying wider review when a same-head fix cannot qualify.
    return (evidence.qualifies_fix is not None
            and all(prior.get("delta_from") and prior.get("resolves") and not evidence.qualifies(m, prior)
                    for m, prior in eligible)
            and evidence.qualifies(n, row))
