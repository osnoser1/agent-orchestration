"""Plan and publish a repository release."""

import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile
from .repo_checks import run_checks
from .repo_common import CHANGELOG_PATH, Report, VERSIONS_PATH, capped, load_repo_tool, sh
from .repo_golden import GOLDEN_DIR
from .repo_markdown import load_orch
from .repo_versions import check_versions, git_files, git_output, mechanical_release, release_plan


# ---------- release ----------
DEFAULT_RELEASE_PERF_RUNS = 0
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


def release_mode(cfg):
    settings = cfg.get("release", {})
    if not isinstance(settings, dict) or settings.get("mode", "pr") not in ("pr", "commit"):
        raise ValueError(f"set release.mode to pr or commit in {VERSIONS_PATH}")
    return settings.get("mode", "pr")


def changed_paths(root, base, head, run):
    refs = (base, head) if head else (base,)
    output = git_output(root, run, "diff", "--name-only", "--no-renames", "-z", *refs)
    return set(filter(None, output.split("\0")))


def pending_release_commit(root, head, run):
    commit = git_output(root, run, "log", "-1", "--first-parent", "--format=%H", head, "--", CHANGELOG_PATH).strip()
    if not commit:
        return None
    rc, parent = run(["git", "rev-parse", "--verify", "--quiet", f"{commit}^1"], root)
    parent = parent.strip()
    if rc or not parent:
        return None
    changed = changed_paths(root, parent, commit, run)
    former = git_files(root, run, parent, "changes")
    remaining = git_files(root, run, commit, "changes")
    consumed = set(former) - set(remaining)
    plan = mechanical_release(root, parent, changed, run, commit, consumed=consumed)
    return (commit, plan[0]) if plan else None


def release_state(root, run=sh, check_fn=run_checks):
    """Plan the next release from a clean checkout of the remote default branch."""
    problems, notes = [], []
    state = {"repo": None, "steps": [], "notes": notes, "problems": problems, "plan": None}
    report = Report()
    try:
        cfg, version = check_versions(root, report)
    except (OSError, UnicodeDecodeError) as exc:
        problems.append(f"cannot read a version file: {exc}; action: restore read access and valid UTF-8")
        cfg, version = None, None
    if version is None:
        problems.append("versions are not in sync: " + "; ".join(report.errors or ["unreadable"]))
    rc, out = run(["git", "status", "--porcelain"], root)
    if rc or out.strip():
        problems.append("git status failed" if rc else "working tree is not clean")
    try:
        remote_head = git_output(root, run, "ls-remote", "--symref", "origin", "HEAD")
        match = re.search(r"(?m)^ref: refs/heads/([^\s]+)\tHEAD$", remote_head)
        if not match:
            raise ValueError("cannot discover the default branch from origin")
        branch = state["branch"] = match[1]
        remote_ref = f"refs/remotes/origin/{branch}"
        git_output(root, run, "fetch", "--quiet", "origin", f"+refs/heads/{branch}:{remote_ref}")
        head = git_output(root, run, "rev-parse", "HEAD").strip()
        origin = git_output(root, run, "rev-parse", "--verify", "--quiet", remote_ref + "^{commit}").strip()
        if not head or head != origin:
            problems.append(f"HEAD is not origin/{branch} (pull first)")
        else:
            rc, out = run(["git", "rev-parse", "--abbrev-ref", "HEAD"], root)
            if rc == 0 and out.strip() != branch:
                notes.append(f"releasing from {out.strip() if out.strip() not in ('', 'HEAD') else 'detached HEAD'} at origin/{branch}")
        state["head"] = head
        if cfg is not None:
            state["mode"] = release_mode(cfg)
        url = git_output(root, run, "remote", "get-url", "origin")
        match = GITHUB_REMOTE_RE.search(url.strip())
        if match:
            state["repo"] = "%s/%s" % match.groups()
        else:
            problems.append("cannot derive owner/repo from the origin URL (gh needs --repo)")
    except (OSError, ValueError) as exc:
        problems.append(str(exc))
    try:
        checked = check_fn(root)
        if checked.errors:
            problems.extend(error for error in checked.errors if error.startswith("read: "))
            problems.append("check has %d error(s); run: python3 tools/repo.py check" % len(checked.errors))
    except (OSError, UnicodeDecodeError) as exc:
        problems.append(f"check could not read a file: {exc}; action: restore read access and valid UTF-8")
    if problems:
        return state

    try:
        committed = pending_release_commit(root, head, run)
        if committed and committed[1] == version:
            state["version"] = version
            state["tag"] = "v" + version
            # A release may land before unrelated contributors' changes. Tag
            # the verified release commit, even if the default branch advanced.
            steps = release_tag_steps(root, run, state, committed[0], allow_published=True)
            if steps:
                state.update(steps=steps, candidate_commit=committed[0])
                return state
        plan = release_plan(root, head, run)
        if not plan:
            problems.append("no pending change fragments or unpublished mechanical release")
            state["action"] = "merge a valid changes/<branch-slug>.md fragment into the default branch"
            return state
        previous_tag = "v" + version
        previous_commit = remote_release_tag(root, run, previous_tag)
        if not previous_commit:
            problems.append(f"current version v{version} has no tag on origin")
            state["action"] = f"tag the release commit for v{version} first"
            return state
        version = plan[0]
        state.update(plan=plan, version=version, tag="v" + version,
                     previous_release=(previous_tag, previous_commit))
        tag_steps = release_tag_steps(root, run, state, None)
        if state["mode"] == "commit":
            state["steps"] = tag_steps
        state["target"] = "release/" + state["tag"] if state["mode"] == "pr" else branch
    except (OSError, ValueError) as exc:
        problems.append(str(exc))
    return state


def remote_release_tag(root, run, tag):
    listing = git_output(root, run, "ls-remote", "--tags", "origin", f"refs/tags/{tag}", f"refs/tags/{tag}^{{}}")
    return peeled_sha(listing)


def release_tag_steps(root, run, state, head, allow_published=False):
    tag, repo = state["tag"], state["repo"]
    rc, local = run(["git", "rev-parse", "--verify", "--quiet", f"refs/tags/{tag}^{{commit}}"], root)
    local = local.strip() if rc == 0 else None
    remote = remote_release_tag(root, run, tag)
    for where, sha in (("locally", local), ("on origin", remote)):
        if sha and sha != head:
            target = f"HEAD {head[:7]}" if head else "the planned release commit"
            raise ValueError(f"tag {tag} exists {where} at {sha[:7]}, not at {target}")
    if remote:
        rc, text = run(["gh", "release", "view", tag, "--repo", repo], root)
        if rc == 0:
            if allow_published:
                return None
            raise ValueError(f"release {tag} already exists")
        if text.strip().lower() != "release not found":
            raise ValueError(f"cannot query GitHub releases: {text.strip() or 'no output'}")
    steps = []
    if not local:
        steps.append(["git", "tag", "-a", tag, "-m", "Release " + tag, head or "<release-commit>"])
    if not remote:
        steps.append(["git", "push", "--no-follow-tags", "origin", "refs/tags/" + tag])
    steps.append(["gh", "release", "create", tag, "--repo", repo, "--generate-notes", "--verify-tag"])
    return steps


def release_step(root, run, argv):
    rc, output = run(argv, root)
    if rc:
        details = output.strip().splitlines()
        raise ValueError(" ".join(argv) + " failed" + (": " + details[0] if details else ""))
    return output.strip()


def publish_release_commit(root, run, state):
    version, replacements, fragments = state["plan"]
    head, target = state["head"], state["target"]
    target_ref = "refs/heads/" + target
    if state["mode"] == "pr":
        sha = peeled_sha(git_output(root, run, "ls-remote", "--heads", "origin", target_ref))
        if sha:
            # Retry after a successful push and a failed PR creation.
            git_output(root, run, "fetch", "--quiet", "origin", target_ref)
            if run(["git", "merge-base", "--is-ancestor", head, sha], root)[0] or not mechanical_release(
                root, head, changed_paths(root, head, sha, run), run, sha
            ):
                raise ValueError(f"origin/{target} differs from the planned release; reconcile that branch")
            return sha
    with tempfile.TemporaryDirectory(prefix="ao-release-") as folder:
        checkout = os.path.join(folder, "checkout")
        git_output(root, run, "worktree", "add", "--detach", "--quiet", checkout, head)
        try:
            for path, text in replacements.items():
                file = Path(checkout, path)
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_bytes(text.encode("utf-8"))
            for fragment in fragments:
                Path(checkout, fragment).unlink()
            release_step(checkout, run, ["env", "GOLDEN_UPDATE=1", sys.executable, "-m", "unittest", "tests.test_golden"])
            expected = set(replacements).union(fragments)
            git_output(checkout, run, "add", "--", *sorted(expected))
            untracked = git_output(checkout, run, "ls-files", "--others", "--exclude-standard", "--", GOLDEN_DIR)
            if untracked or changed_paths(checkout, head, None, run) != expected:
                raise ValueError("release changed unexpected paths; normalize golden snapshots")
            git_output(checkout, run, "commit", "-m", "Release v" + version)
            sha = git_output(checkout, run, "rev-parse", "HEAD").strip()
            if run(["git", "merge-base", "--is-ancestor", head, sha], root)[0] or not mechanical_release(
                root, head, changed_paths(root, head, sha, run), run, sha
            ):
                raise ValueError("release output changed beyond the version fields, changelog and consumed fragments; normalize golden snapshots")
            git_output(checkout, run, "push", "--no-follow-tags", "origin", f"{sha}:{target_ref}")
        finally:
            git_output(root, run, "worktree", "remove", "--force", checkout)
    return sha


def open_release_pr(root, run, state):
    repo, target, tag = state["repo"], state["target"], state["tag"]
    args = ["gh", "pr", "list", "--repo", repo, "--head", target, "--state", "open",
            "--json", "url", "--jq", ".[0].url // empty"]
    existing = release_step(root, run, args)
    return existing or release_step(root, run, ["gh", "pr", "create", "--repo", repo, "--head", target, "--base", state["branch"],
                                    "--title", "Release " + tag, "--body", "Mechanical release from pending change fragments."])


def release_notice_lines(root, full):
    orch = load_orch()
    try:
        threads = orch.release_notification_threads(root)
    except orch._policy_module.PolicyReadError:
        return [f"note: release recipients unavailable; run orch.py policy --check --repo-dir {shlex.quote(str(root))} and repair the policy"]
    except (orch._AssetsReadError, orch._AssetsChoiceError) as exc:
        return [f"note: release recipients unavailable; fix {exc.args[0]} before sending notices"]
    except (OSError, ValueError):
        return ["note: release recipients unavailable; restore access to the local plans before sending notices"]
    return capped([f"release notice: {thread}" for thread in threads], full)


def release_performance_lines(root, state, run, perf_runs):
    perf = load_repo_tool("performance")
    title = "Performance delta vs previous release"
    try:
        candidate = state.get("candidate_commit")
        previous = state.get("previous_release")
        if previous is None:
            tag = git_output(root, run, "describe", "--first-parent", "--tags", "--abbrev=0",
                             "--match", "v[0-9]*.[0-9]*.[0-9]*", f"{candidate}^1").strip()
            commit = remote_release_tag(root, run, tag)
            if not commit:
                raise ValueError(f"previous release tag {tag} is missing on origin")
        else:
            tag, commit = previous
        title = f"Performance delta vs {tag}"
        if not Path(root, perf.ENTRY).is_file():
            raise ValueError("the checkout has no Python CLI")
        measured, baseline = perf.measure_against(Path(root), perf_runs, commit, candidate_commit=candidate)
        return [title, *perf.release_delta_rows(measured, baseline)]
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return [f"{title} (unavailable): {str(exc).splitlines()[0]}"]


def cmd_release(root, publish, run=sh, check_fn=run_checks, out=print, full=False, *,
                perf_runs=DEFAULT_RELEASE_PERF_RUNS):
    state = release_state(root, run, check_fn)
    for line in capped(["error: release: " + p for p in state["problems"]], full):
        out(line)
    if state["problems"]:
        action = state.get("action", "fix the problems above")
        out(f"error: {len(state['problems'])} problem(s); action: {action}, then rerun python3 tools/repo.py release")
        return 1
    for line in state["notes"]:
        out("note: " + line)
    version, steps = state["version"], state["steps"]
    out(f"{'publishing' if publish else 'dry run (pass --publish to run)'} release v{version}:")
    if state["plan"]:
        count = len(state["plan"][2])
        out(f"  consume {count} fragment(s), regenerate golden snapshots, commit and push to {state['target']}")
        if state["mode"] == "pr":
            out(f"  open a release PR into {state['branch']}; tag and publish after it lands")
    for argv in steps:
        out("  " + " ".join(argv))
    if not publish:
        if perf_runs:
            for line in release_performance_lines(root, state, run, perf_runs):
                out(line)
        for line in release_notice_lines(root, full) if steps else ():
            out(line)
        out(f"ok: dry run v{version}; action: show the steps above to the user, then rerun with --publish only under "
            "the owner's request or a recorded standing authorization that names releases")
        return 0

    try:
        if state["plan"]:
            sha = publish_release_commit(root, run, state)
            if state["mode"] == "pr":
                url = open_release_pr(root, run, state)
                out(f"ok: release PR {url}; action: after it lands, update to origin/{state['branch']} and rerun release --publish")
                return 0
            steps = release_tag_steps(root, run, state, sha)
        for argv in steps:
            release_step(root, run, argv)
    except (OSError, ValueError) as exc:
        out(f"error: release: {exc}")
        out("error: 1 problem(s); action: fix the cause above, sync with the remote default branch and rerun release --publish")
        return 1
    for line in release_notice_lines(root, full):
        out(line)
    out(f"ok: released v{version}")
    return 0
