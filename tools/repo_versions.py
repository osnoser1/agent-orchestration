"""Version fields, change fragments, and mechanical release checks."""

import hashlib
import json
import math
import os
from pathlib import Path
import re
from .repo_common import ARCHIVE_PREFIX, CHANGELOG_PATH, FRAGMENT_PATH, SKILL_PATH, VERSIONS_PATH, load_json, read_text, sh
from .repo_lint import LIMITS, limits_for, line_count
from .repo_markdown import check_changelog_pointers, split_frontmatter


SEMVER = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")


BUMP_LEVELS = ("patch", "minor", "major")
RELEASE_CUT = "Release-Cut"
RELEASE_WEIGHTS = "tools/suite-weights.json"
NO_ORCHESTRATOR_CHANGES = "- No orchestrator-facing changes."
CHANGELOG_BACKFILL = (
    "6479041c660b023cd93834ab92f9d51ca0efd7802657ecd5a7ea7a6e896fa403",
    "52dcf8b683b6d2a0f7e541e4d46dbfbf6b503da9d265dddea18e85fcad860ed1",
)


def semver_tuple(v):
    return tuple(int(x) for x in v.split("."))


# ---------- rule: version ----------
def version_cfg(root, report):
    cfg = load_json(root, VERSIONS_PATH, report, "version")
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
        except FileNotFoundError:
            report.error("version", "%s is missing" % rel)
            continue
        except (OSError, UnicodeDecodeError):
            report.error("version", "%s cannot be read as UTF-8; restore read access and valid UTF-8" % rel)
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


def git_output(root, run, *args):
    rc, output = run(["git", *args], root)
    if rc:
        detail = output.strip().splitlines()
        raise ValueError(f"git {args[0]} failed" + (f": {detail[0]}" if detail else ""))
    return output


def git_files(root, run, ref, *paths):
    output = git_output(root, run, "ls-tree", "-r", "-z", ref, "--", *paths)
    return {path: meta.split(" ", 1)[0] for meta, path in
            (row.split("\t", 1) for row in output.split("\0") if row)}


def changed_paths(root, base, head, run):
    refs = (base, head) if head else (base,)
    output = git_output(root, run, "diff", "--name-only", "--no-renames", "-z", *refs)
    return set(filter(None, output.split("\0")))


def is_ancestor(root, run, base, head):
    rc, output = run(["git", "merge-base", "--is-ancestor", base, head], root)
    if rc not in (0, 1):
        raise ValueError(output.strip() or "git merge-base --is-ancestor failed")
    return rc == 0


def release_cut(root, run, head):
    """Recover the cut from the trailer or from a title-only squash merge."""
    message = git_output(root, run, "show", "-s", f"--format=%s%n%(trailers:key={RELEASE_CUT},valueonly)", head)
    subject, _, value = message.partition("\n")
    value = value.strip()
    if value and not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", value):
        raise ValueError(f"{RELEASE_CUT} must contain exactly one full commit SHA")
    title = re.fullmatch(r"Release v\d+\.\d+\.\d+ \(cut ([0-9a-f]{40}|[0-9a-f]{64})\)(?: \(#[1-9]\d*\))?", subject)
    if value and title and value != title[1]:
        raise ValueError(f"release title and {RELEASE_CUT} trailer disagree")
    return value or (title[1] if title else None)


def commit_parents(root, run, commit):
    return git_output(root, run, "show", "-s", "--format=%P", commit).split()


def parse_fragment(path, text):
    front, body = split_frontmatter(text.replace("\r\n", "\n"))
    match = re.fullmatch(r"---\nbump: (patch|minor|major)[ \t]*\n---\n", front)
    lines = [line.rstrip() for line in body.splitlines() if line.strip()]
    if not FRAGMENT_PATH.fullmatch(path):
        raise ValueError(f"{path}: use changes/<branch-slug>.md")
    if not match:
        raise ValueError(f"{path}: expected front matter with exactly one bump: patch|minor|major")
    if not lines or any(not line.startswith("- ") or "<!--" in line or
                        re.match(r"- (?:TODO\b|TBD\b|\.\.\.$)", line, re.I) for line in lines):
        raise ValueError(f"{path}: write changelog bullets or {NO_ORCHESTRATOR_CHANGES}")
    return match[1], lines


def release_changelog(root, base, run, read, previous, section, combined):
    """Keep each completed volume immutable and start a fresh one on overflow."""
    limits = json.loads(read(LIMITS))["limits"]
    limit = limits_for(CHANGELOG_PATH, limits)
    if limit is None or line_count(combined) <= limit:
        return {CHANGELOG_PATH: combined}
    if line_count(section) > limit:
        raise ValueError(f"{CHANGELOG_PATH}: shorten pending change fragments to fit the {limit}-line limit")
    latest = re.search(r"(?m)^## (\d+\.\d+\.\d+)\s*$", previous)
    if not latest:
        raise ValueError(f"{CHANGELOG_PATH}: restore the previous version heading before releasing")
    archive = f"{ARCHIVE_PREFIX}{latest[1]}.md"
    if git_files(root, run, base, archive):
        raise ValueError(f"{archive} already exists; reconcile the changelog before releasing")
    bound = limits_for(archive, limits)
    if bound is not None and line_count(previous) > bound:
        raise ValueError(f"{archive}: split the previous changelog to fit the {bound}-line limit")
    return {CHANGELOG_PATH: section, archive: previous}


def release_plan(root, base, run=sh, *, consumed=None):
    """Build a release from the committed base, optionally using only the fragments it consumed."""
    modes = git_files(root, run, base, "changes")
    paths = sorted(modes if consumed is None else consumed)
    if not paths:
        return None

    def read(path):
        return git_output(root, run, "show", f"{base}:{path}")

    fragments = []
    for path in paths:
        if modes.get(path) != "100644":
            raise ValueError(f"{path}: use a regular, non-executable fragment file")
        fragments.append(parse_fragment(path, read(path)))
    level = max((level for level, _ in fragments), key=BUMP_LEVELS.index)
    entries = json.loads(read(VERSIONS_PATH))["files"]
    modes.update(git_files(root, run, base, CHANGELOG_PATH, *(entry["file"] for entry in entries)))
    changes, versions = {}, set()
    for entry in entries:
        path = entry["file"]
        if modes.get(path) != "100644":
            raise ValueError(f"{path}: expected a regular, non-executable version file")
        source = read(path)
        hit = find_version(source, entry["pattern"])
        if not hit or not SEMVER.fullmatch(hit[0]):
            raise ValueError(f"{path}: expected exactly one X.Y.Z version at {base}")
        versions.add(hit[0])
        changes[path] = (source, hit[1])
    if len(versions) != 1:
        raise ValueError(f"version files disagree at {base}")
    major, minor, patch = semver_tuple(versions.pop())
    version = "%d.%d.%d" % {
        "major": (major + 1, 0, 0), "minor": (major, minor + 1, 0), "patch": (major, minor, patch + 1),
    }[level]
    replacements = {path: text[:start] + version + text[end:] for path, (text, (start, end)) in changes.items()}
    if CHANGELOG_PATH in modes and modes[CHANGELOG_PATH] != "100644":
        raise ValueError(f"{CHANGELOG_PATH}: expected a regular, non-executable changelog")
    changelog = read(CHANGELOG_PATH) if CHANGELOG_PATH in modes else "# Orchestrator changelog\n"
    newline = "\r\n" if "\r\n" in changelog else "\n"
    head, sep, rest = changelog.partition(newline + "## ")
    if re.search(rf"(?m)^## {re.escape(version)}[ \t]*$", changelog):
        raise ValueError(f"{CHANGELOG_PATH}: already has a section for v{version}")
    bullets = list(dict.fromkeys(line for _, lines in fragments for line in lines))
    if len(bullets) > 1 and NO_ORCHESTRATOR_CHANGES in bullets:
        bullets.remove(NO_ORCHESTRATOR_CHANGES)
    section = newline.join((head.rstrip(), "", f"## {version}", "", *bullets, ""))
    combined = section + (sep + rest if sep else "")
    replacements.update(release_changelog(root, base, run, read, changelog, section, combined))
    return version, replacements, paths


def mechanical_release(root, base, changed, run, head=None, *, consumed=None):
    plan = release_plan(root, base, run, consumed=consumed)
    return matching_release(root, changed, run, head, plan)


def matching_release(root, changed, run, head, plan):
    if plan is None:
        return None
    _, replacements, fragments = plan
    expected = set(replacements).union(fragments)
    has_weights = RELEASE_WEIGHTS in changed and RELEASE_WEIGHTS not in expected
    if changed != expected | ({RELEASE_WEIGHTS} if has_weights else set()):
        return None
    if has_weights:
        try:
            contents = (git_output(root, run, "show", f"{head}:{RELEASE_WEIGHTS}") if head
                        else Path(root, RELEASE_WEIGHTS).read_text(encoding="utf-8"))
            weights = json.loads(contents)
            if not isinstance(weights, dict) or not weights or any(
                not isinstance(k, str) or type(v) not in (int, float) or not 0 <= v < math.inf
                for k, v in weights.items()
            ):
                return None
        except (OSError, ValueError, TypeError):
            return None
    if head:
        modes = git_files(root, run, head, *sorted(changed))
        if modes != dict.fromkeys(set(replacements) | ({RELEASE_WEIGHTS} if has_weights else set()), "100644"):
            return None
        matches = all(git_output(root, run, "show", f"{head}:{path}") == text for path, text in replacements.items())
    else:
        matches = all(not os.path.lexists(os.path.join(root, path)) for path in fragments)
        for path, text in replacements.items():
            file = Path(root, path)
            if file.is_symlink() or not file.is_file() or file.stat().st_mode & 0o111 or file.read_bytes() != text.encode("utf-8"):
                return None
    return plan if matches else None


def release_base_compatible(root, run, cut, base, fragments, *, weights_changed=False):
    """Protect consumed inputs across each first-parent transition since the cut."""
    if not is_ancestor(root, run, cut, base):
        return False
    if cut == base:
        return True
    entries = json.loads(git_output(root, run, "show", f"{cut}:{VERSIONS_PATH}"))["files"]
    protected = {CHANGELOG_PATH, *fragments}
    if weights_changed:
        protected.add(RELEASE_WEIGHTS)
    paths = [entry["file"] for entry in entries]
    commits = git_output(root, run, "log", "--full-history", "--first-parent", "--format=%H",
                         f"{cut}..{base}", "--", VERSIONS_PATH, *sorted(protected), f"{ARCHIVE_PREFIX}*.md", *paths).split()
    for commit in commits:
        parent = f"{commit}^1"
        changed = changed_paths(root, parent, commit, run)
        if changed & protected or any(path.startswith(ARCHIVE_PREFIX) for path in changed):
            return False
        if VERSIONS_PATH in changed and json.loads(git_output(root, run, "show", f"{commit}:{VERSIONS_PATH}"))["files"] != entries:
            return False
        for entry in entries:
            path, pattern = entry["file"], entry["pattern"]
            if path not in changed:
                continue
            hits = [find_version(git_output(root, run, "show", f"{ref}:{path}"), pattern)
                    for ref in (parent, commit)]
            if None in hits or hits[0][0] != hits[1][0]:
                return False
    return True


def recorded_release(root, run, base, head, *, merge_group=False):
    """Verify the original release and its application on the queue's first parent."""
    parents = commit_parents(root, run, head)
    if len(parents) not in (1, 2):
        return False
    prior = parents[0]
    original = parents[1] if len(parents) == 2 else head
    cut = release_cut(root, run, original)
    if not cut:
        return False
    plan = release_plan(root, cut, run)
    if not plan:
        raise ValueError(f"{RELEASE_CUT} has no pending fragments")
    _, replacements, fragments = plan
    archives = [path for path in replacements if path.startswith(ARCHIVE_PREFIX)]
    if len(parents) == 2 or prior == cut:
        if commit_parents(root, run, original) != [cut] or not matching_release(
            root, changed_paths(root, cut, original, run), run, original, plan
        ):
            raise ValueError(f"release changes must match the mechanical release from {RELEASE_CUT}")

    base_tip = git_output(root, run, "rev-parse", "--verify", f"{base}^{{commit}}").strip()
    if len(parents) == 1 and prior == cut:
        ahead = base_tip
    else:
        if not (prior == base_tip or (merge_group and is_ancestor(root, run, base_tip, prior))):
            raise ValueError("release group does not apply the release directly onto its base")
        ahead = prior
    source_base = prior if len(parents) == 1 and prior != cut else cut
    weights_changed = RELEASE_WEIGHTS in changed_paths(root, source_base, original, run)
    if not release_base_compatible(root, run, cut, ahead, fragments, weights_changed=weights_changed):
        raise ValueError("the base advanced across release inputs; regenerate the release from the current default branch")
    if prior != cut:
        applied = release_plan(root, prior, run, consumed=fragments)
        if any(applied[1].get(path) != text for path, text in replacements.items()
               if path == CHANGELOG_PATH or path in archives) or not matching_release(
            root, changed_paths(root, prior, head, run), run, head, applied
        ):
            raise ValueError(f"release changes must match the mechanical release from {RELEASE_CUT}")
    elif len(parents) == 2 and not matching_release(root, changed_paths(root, prior, head, run), run, head, plan):
        raise ValueError(f"release changes must match the mechanical release from {RELEASE_CUT}")
    return True


def clean_recorded_release(root, run, base, head, merge_group):
    if not head and git_output(root, run, "status", "--porcelain").strip():
        return False
    return recorded_release(root, run, base, head or "HEAD", merge_group=merge_group)


def is_changelog_backfill(original, updated):
    """Recognize the exact one-time insertion of the v0.61.0 and v0.62.0 notes."""
    return tuple(hashlib.sha256(text.encode()).hexdigest() for text in (original, updated)) == CHANGELOG_BACKFILL


def initial_archive(original, archives, read):
    """Allow only the exact lossless split of the oversized v0.82.1 history (#583)."""
    path = ARCHIVE_PREFIX + "0.63.0.md"
    if archives != {path} or hashlib.sha256(original.encode()).hexdigest() != (
        "16df81513c7e9fc44ce2891cdb18f365ed36b22b8720d4761273a9794348668b"
    ):
        return False
    recent, heading, older = original.partition("\n## 0.63.0\n")
    return read(CHANGELOG_PATH) == recent and read(path) == "# Orchestrator changelog\n" + heading + older


def check_base(root, report, base, run, head=None, *, merge_group=False):
    """Check ordinary changes and recognize a mechanically generated release."""
    try:
        merge_base = git_output(root, run, "merge-base", base, head or "HEAD").strip()
        args = [merge_base, head] if head else [merge_base]
        changes = git_output(root, run, "diff", "--name-only", "--no-renames", "-z", *args).split("\0")
        if head is None:
            changes += git_output(root, run, "ls-files", "--others", "--exclude-standard", "-z").split("\0")
        changed = set(filter(None, changes))

        def read(path):
            if head:
                return git_output(root, run, "show", f"{head}:{path}")
            return read_text(root, path)

        if not changed:
            return False
        if head:
            notes = git_files(root, run, head, SKILL_PATH + "references", "changes")
            check_changelog_pointers(report, notes, read)
        cfg = json.loads(git_output(root, run, "show", f"{merge_base}:{VERSIONS_PATH}"))
        guarded = any(path.startswith(tuple(cfg["guarded_paths"])) for path in changed)
        fragment_paths = sorted(path for path in changed if path.startswith("changes/"))
        if not guarded and not fragment_paths:
            return False
        archives = {path for path in changed if path.startswith(ARCHIVE_PREFIX)}
        if CHANGELOG_PATH in changed or archives:
            if clean_recorded_release(root, run, base, head, merge_group):
                return True
            try:
                if mechanical_release(root, merge_base, changed, run, head):
                    base_tip = git_output(root, run, "rev-parse", "--verify", f"{base}^{{commit}}").strip()
                    if merge_base == base_tip:
                        return True
                    report.error("fragment", "the base advanced; regenerate the release from the current default branch")
                    return False
            except ValueError:
                pass  # report the protected edits below
            rc, original = run(["git", "show", f"{merge_base}:{CHANGELOG_PATH}"], root)
            # #164 migration. Match the exact before/after text and require the guard to ship with it.
            migrated = rc == 0 and not archives and "tools/repo.py" in changed and is_changelog_backfill(original, read(CHANGELOG_PATH))
            if not migrated and not (rc == 0 and initial_archive(original, archives, read)):
                report.error("fragment", f"{CHANGELOG_PATH} is updated by release; move your notes to a fragment")

        for entry in cfg["files"]:
            path, pattern = entry["file"], entry["pattern"]
            if path in changed:
                old = find_version(git_output(root, run, "show", f"{merge_base}:{path}"), pattern)
                new = find_version(read(path), pattern)
                if old is None or new is None or old[0] != new[0]:
                    report.error("fragment", f"{path}: version fields are updated by release")

        if (guarded or fragment_paths) and len(fragment_paths) != 1:
            report.error("fragment", f"guarded changes require exactly one new fragment (found {len(fragment_paths)})")
        if fragment_paths:
            check_new_fragments(root, report, merge_base, head, fragment_paths, run, read)
    except FileNotFoundError as exc:
        report.error("fragment", f"restore the protected file {os.path.relpath(exc.filename, root)}")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        report.error("version-git", str(exc))
    return False


def check_new_fragments(root, report, merge_base, head, fragment_paths, run, read):
    existing = git_files(root, run, merge_base, "changes")
    current = git_files(root, run, head, "changes") if head else {}
    for path in fragment_paths:
        file = Path(root, path)
        valid_file = (current.get(path) == "100644" if head else
                      not file.is_symlink() and file.is_file() and not file.stat().st_mode & 0o111)
        if path in existing or not valid_file:
            report.error("fragment", f"{path}: add a new regular fragment; preserve existing fragments")
            continue
        try:
            parse_fragment(path, read(path))
        except ValueError as exc:
            report.error("fragment", str(exc))
