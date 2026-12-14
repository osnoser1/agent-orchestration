"""Plan and publish a repository release."""

import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile
import time
from .repo_checks import run_checks
from .repo_common import CHANGELOG_PATH, Report, VERSIONS_PATH, capped, load_repo_tool, sh
from .repo_golden import GOLDEN_DIR
from .repo_markdown import load_orch
from .repo_versions import (
    RELEASE_CUT, SEMVER, changed_paths, check_versions, commit_parents, find_version, git_files, git_output, is_ancestor,
    mechanical_release, release_base_compatible, release_cut, release_plan,
)


# ---------- release ----------
DEFAULT_RELEASE_PERF_RUNS = 3
DEFAULT_RELEASE_WAIT = 900
RELEASE_NETWORK_TIMEOUT = 60
RELEASE_RESUME = "python3 tools/repo.py release --publish"
ACTIVE_RELEASE_KEY = "orchestration.activeRelease"
QUEUE_QUERY = """
query($owner:String!, $name:String!, $branch:String!) {
  repository(owner:$owner, name:$name) { mergeQueue(branch:$branch) { id } }
}
"""
QUEUE_PR_QUERY = """
query($owner:String!, $name:String!, $number:Int!) {
  repository(owner:$owner, name:$name) {
    pullRequest(number:$number) {
      id state headRefOid headRefName baseRefName isCrossRepository
      mergeStateStatus mergeCommit { oid } mergeQueueEntry { id }
      timelineItems(last:1, itemTypes:[REMOVED_FROM_MERGE_QUEUE_EVENT]) {
        nodes { ... on RemovedFromMergeQueueEvent { reason } }
      }
    }
  }
}
"""
QUEUE_ENQUEUE = """
mutation($id:ID!, $head:GitObjectID!) {
  enqueuePullRequest(input:{pullRequestId:$id, expectedHeadOid:$head}) { mergeQueueEntry { id } }
}
"""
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


def fetch_release_base(root, run, branch):
    remote_ref = f"refs/remotes/origin/{branch}"
    git_output(root, run, "fetch", "--quiet", "origin", f"+refs/heads/{branch}:{remote_ref}")
    return git_output(root, run, "rev-parse", "--verify", "--quiet", remote_ref + "^{commit}").strip()


def release_state(root, run=sh, check_fn=run_checks, *, publish=False):
    """Plan the next release from a clean checkout of the remote default branch."""
    problems, notes = [], []
    state = {"repo": None, "steps": [], "notes": notes, "problems": problems, "plan": None}
    report = Report()
    try:
        cfg, version = check_versions(root, report)
    except (OSError, UnicodeDecodeError) as exc:
        problems.append(f"cannot read a version file: {exc}")
        state["action"] = "restore read access and valid UTF-8"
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
        origin = fetch_release_base(root, run, branch)
        head = git_output(root, run, "rev-parse", "HEAD").strip()
        state["head"] = head
        if cfg is not None:
            state["mode"] = release_mode(cfg)
        url = git_output(root, run, "remote", "get-url", "origin")
        match = GITHUB_REMOTE_RE.search(url.strip())
        if match:
            state["repo"] = "%s/%s" % match.groups()
        else:
            problems.append("cannot derive owner/repo from the origin URL (gh needs --repo)")
        queued = state["queue"] = (
            publish and state.get("mode") == "pr" and state["repo"] and release_has_queue(root, run, state)
        )
        if head != origin and not (queued and is_ancestor(root, run, head, origin)):
            problems.append(f"HEAD is not origin/{branch} (pull first)")
        if head == origin:
            rc, out = run(["git", "rev-parse", "--abbrev-ref", "HEAD"], root)
            if rc == 0 and out.strip() != branch:
                notes.append(f"releasing from {out.strip() if out.strip() not in ('', 'HEAD') else 'detached HEAD'} at origin/{branch}")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        problems.append(str(exc))
    try:
        checked = check_fn(root)
        if checked.errors:
            problems.extend(error for error in checked.errors if error.startswith("read: "))
            problems.append("check has %d error(s); run: python3 tools/repo.py check" % len(checked.errors))
    except (OSError, UnicodeDecodeError) as exc:
        problems.append(f"check could not read a file: {exc}")
        state["action"] = "restore read access and valid UTF-8"
    if problems or state["queue"]:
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
        plan_next_release(root, run, state, head, version)
    except (OSError, ValueError) as exc:
        problems.append(str(exc))
    return state


def plan_next_release(root, run, state, head, version):
    plan = release_plan(root, head, run)
    if not plan:
        state["problems"].append("no pending change fragments or unpublished mechanical release")
        state["action"] = "merge a valid changes/<branch-slug>.md fragment into the default branch"
        return
    previous_tag = "v" + version
    previous_commit = remote_release_tag(root, run, previous_tag)
    if not previous_commit:
        state["problems"].append(f"current version v{version} has no tag on origin")
        state["action"] = f"tag the release commit for v{version} first"
        return
    version = plan[0]
    state.update(head=head, plan=plan, version=version, tag="v" + version,
                 previous_release=(previous_tag, previous_commit))
    tag_steps = release_tag_steps(root, run, state, None)
    if state["mode"] == "commit":
        state["steps"] = tag_steps
    state["target"] = "release/" + state["tag"] if state["mode"] == "pr" else state["branch"]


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


def run_release_command(argv, root):
    network = argv[0] == "gh" or argv[:2] in (["git", "fetch"], ["git", "ls-remote"], ["git", "push"])
    return sh(argv, root, timeout=RELEASE_NETWORK_TIMEOUT if network else None)


def release_title(tag, cut):
    return f"Release {tag} (cut {cut})"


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
            git_output(checkout, run, "commit", "-m", release_title("v" + version, head), "-m", f"{RELEASE_CUT}: {head}")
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
                                    "--title", release_title(tag, state["head"]), "--body",
                                    f"Mechanical release from pending change fragments.\n\n{RELEASE_CUT}: {state['head']}"])


def release_graphql(root, run, query, **variables):
    args = ["gh", "api", "graphql", "--hostname", "github.com", "-f", f"query={query.strip()}"]
    for key, value in variables.items():
        args.extend(("-F" if isinstance(value, int) else "-f", f"{key}={value}"))
    response = json.loads(release_step(root, run, args))
    if response.get("errors"):
        raise ValueError(f"GitHub GraphQL: {response['errors'][0]['message']}")
    return response["data"]


def release_has_queue(root, run, state):
    owner, name = state["repo"].split("/")
    data = release_graphql(root, run, QUEUE_QUERY, owner=owner, name=name, branch=state["branch"])
    return data["repository"]["mergeQueue"] is not None


def release_pr_status(root, run, state, active):
    owner, name = state["repo"].split("/")
    match = re.fullmatch(rf"https://github\.com/{re.escape(state['repo'])}/pull/([1-9]\d*)", active["url"], re.I)
    if not match:
        raise ValueError("release PR URL does not belong to the target GitHub repository")
    data = release_graphql(root, run, QUEUE_PR_QUERY, owner=owner, name=name, number=int(match[1]))
    pr = data["repository"]["pullRequest"]
    if (pr["headRefOid"], pr["headRefName"], pr["baseRefName"], pr["isCrossRepository"]) != (
        active["sha"], active["target"], state["branch"], False
    ):
        raise ValueError("release PR head or target changed; reconcile the PR before publishing")
    return pr


def save_queue_release(root, run, active):
    git_output(root, run, "config", "--local", "--replace-all", ACTIVE_RELEASE_KEY, json.dumps(active))


def read_queue_release(root, run, state):
    rc, text = run(["git", "config", "--local", "--get", ACTIVE_RELEASE_KEY], root)
    if rc == 1 and not text.strip():
        return None
    if rc:
        raise ValueError("cannot read the saved release in local Git configuration")
    active = json.loads(text)
    if (active["repo"], active["branch"]) != (state["repo"], state["branch"]):
        raise ValueError("saved release targets a different repository or default branch")
    return active


def release_version_at(root, run, head):
    entries = json.loads(git_output(root, run, "show", f"{head}:{VERSIONS_PATH}"))["files"]
    versions = set()
    for entry in entries:
        path = entry["file"]
        hit = find_version(git_output(root, run, "show", f"{head}:{path}"), entry["pattern"])
        if not hit or not SEMVER.fullmatch(hit[0]):
            raise ValueError(f"{path}: expected exactly one X.Y.Z version at {head}")
        versions.add(hit[0])
    if len(versions) != 1:
        raise ValueError(f"version files disagree at {head}")
    return versions.pop()


def start_queue_release(root, run, state, base):
    plan_next_release(root, run, state, base, release_version_at(root, run, base))
    if state["problems"]:
        raise ValueError("; ".join(state["problems"]))
    active = {key: state[key] for key in ("repo", "branch", "target", "version")}
    active["cut"] = base
    save_queue_release(root, run, active)
    return active


def resume_queue_pr(root, run, state, active):
    cut = active["cut"]
    plan = release_plan(root, cut, run)
    if not plan or plan[0] != active["version"] or active["target"] != "release/v" + plan[0]:
        raise ValueError("saved release does not match the mechanical release at its cut")
    state.update(head=cut, plan=plan, target=active["target"], tag="v" + plan[0])
    sha = publish_release_commit(root, run, state)
    if release_cut(root, run, sha) != cut or commit_parents(root, run, sha) != [cut]:
        raise ValueError("release branch is missing its verified Release-Cut trailer")
    active.update(sha=sha, url=open_release_pr(root, run, state))
    save_queue_release(root, run, active)


def enqueue_ready_release(root, run, pr, url):
    status = pr["mergeStateStatus"]
    if status not in {"CLEAN", "HAS_HOOKS", "BEHIND"}:
        return False
    rc, checks = run(["gh", "pr", "checks", url, "--required", "--json", "bucket"], root)
    if rc == 8:
        return False
    if rc:
        if not checks.strip().startswith(("no checks reported on", "no required checks reported on")):
            raise ValueError(f"cannot read required checks for {url}: {checks.strip()}")
        if status == "BEHIND":
            return False
    if not rc and any(check["bucket"] not in {"pass", "skipping"} for check in json.loads(checks)):
        return False
    result = release_graphql(root, run, QUEUE_ENQUEUE, id=pr["id"], head=pr["headRefOid"])
    if not result["enqueuePullRequest"]["mergeQueueEntry"]["id"]:
        raise ValueError("GitHub did not confirm release queue admission")
    return True


def queue_release_needs_recut(root, run, pr, active, base):
    removed = pr["timelineItems"]["nodes"]
    if active["cut"] == base or not is_ancestor(root, run, active["cut"], base):
        return False
    reason = removed[-1]["reason"].upper() if removed and removed[-1]["reason"] else ""
    if "CONFLICT" in reason or reason.startswith("BASE_") or pr["mergeStateStatus"] == "DIRTY":
        return True
    if reason != "FAILED_CHECKS":
        return False
    _, _, fragments = release_plan(root, active["cut"], run)
    return not release_base_compatible(root, run, active["cut"], base, fragments)


def retire_queue_release(root, run, active, pr):
    if pr["state"] == "OPEN":
        release_step(root, run, ["gh", "pr", "close", active["url"]])
    elif pr["state"] != "CLOSED":
        raise ValueError("release PR changed state during recut; verify the PR before resuming")
    target = "refs/heads/" + active["target"]
    if peeled_sha(git_output(root, run, "ls-remote", "--heads", "origin", target)):
        git_output(root, run, "push", "--no-follow-tags", f"--force-with-lease={target}:{active['sha']}", "origin", f":{target}")


def finish_queue_release(root, run, state, version, sha, base, out, full):
    if not is_ancestor(root, run, sha, base) or pending_release_commit(root, sha, run) != (sha, version):
        raise ValueError("GitHub's merge commit does not verify as the release on the default branch")
    state["tag"] = "v" + version
    steps = release_tag_steps(root, run, state, sha, allow_published=True) or []
    for argv in steps:
        release_step(root, run, argv)
    git_output(root, run, "config", "--local", "--unset-all", ACTIVE_RELEASE_KEY)
    for line in release_notice_lines(root, full):
        out(line)
    out(f"ok: released v{version}; action: update to origin/{state['branch']} before starting another release")
    return 0


def queued_release(root, run, state, wait_seconds, out, full):
    deadline = time.monotonic() + wait_seconds
    base = fetch_release_base(root, run, state["branch"])
    active = read_queue_release(root, run, state)
    if not active:
        committed = pending_release_commit(root, base, run)
        if committed and (not is_ancestor(root, run, committed[0], state["head"]) or release_tag_steps(
            root, run, {**state, "tag": "v" + committed[1]}, committed[0], allow_published=True
        )):
            save_queue_release(root, run, {"repo": state["repo"], "branch": state["branch"],
                                          "merged": committed[0], "version": committed[1]})
            return finish_queue_release(root, run, state, committed[1], committed[0], base, out, full)
        active = start_queue_release(root, run, state, base)
    if "merged" in active:
        return finish_queue_release(root, run, state, active["version"], active["merged"], base, out, full)

    recut = False
    while True:
        if "url" not in active:
            resume_queue_pr(root, run, state, active)
        pr = release_pr_status(root, run, state, active)
        url = active["url"]
        if pr["state"] == "MERGED":
            base = fetch_release_base(root, run, state["branch"])
            return finish_queue_release(root, run, state, active["version"], pr["mergeCommit"]["oid"], base, out, full)
        status = "queued"
        if not pr["mergeQueueEntry"]:
            removed = pr["timelineItems"]["nodes"]
            if active.get("recut") or removed or pr["mergeStateStatus"] == "DIRTY":
                base = fetch_release_base(root, run, state["branch"])
                if active.get("recut") or queue_release_needs_recut(root, run, pr, active, base):
                    if recut and time.monotonic() >= deadline:
                        out(f"ok: release PR {url} needs a new cut; action: rerun {RELEASE_RESUME} to resume")
                        return 0
                    active["recut"] = True
                    save_queue_release(root, run, active)
                    retire_queue_release(root, run, active, pr)
                    active = start_queue_release(root, run, state, base)
                    recut = True
                    continue
            if removed:
                reason = removed[-1]["reason"] or "unknown"
                raise ValueError(f"release PR {url} was removed from the merge queue ({reason}); inspect its merge-group checks")
            if pr["state"] != "OPEN":
                raise ValueError(f"release PR {url} is {pr['state'].lower()}; reconcile it before publishing")
            status = "waiting for required checks or queue admission"
            if active.get("enqueued"):
                status = "awaiting queue status"
            elif enqueue_ready_release(root, run, pr, url):
                active["enqueued"] = True
                save_queue_release(root, run, active)
                status = "queued"
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            out(f"ok: release PR {url} ({status}); action: rerun {RELEASE_RESUME} to resume")
            return 0
        time.sleep(min(10, remaining))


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


def cmd_release(root, publish, run=run_release_command, check_fn=run_checks, out=print, full=False, *,
                perf_runs=DEFAULT_RELEASE_PERF_RUNS, wait_seconds=DEFAULT_RELEASE_WAIT):
    state = release_state(root, run, check_fn, publish=publish)
    for line in capped(["error: release: " + p for p in state["problems"]], full):
        out(line)
    if state["problems"]:
        action = state.get("action", "fix the problems above")
        out(f"error: {len(state['problems'])} problem(s); action: {action}, then rerun python3 tools/repo.py release")
        return 1
    for line in state["notes"]:
        out("note: " + line)
    if state.get("queue"):
        try:
            git_dir = git_output(root, run, "rev-parse", "--path-format=absolute", "--git-common-dir").strip()
            with load_orch()._file_lock(Path(git_dir, "orchestration-release.lock"), blocking=False) as acquired:
                if acquired:
                    return queued_release(root, run, state, wait_seconds, out, full)
            out(f"ok: release publication already running in this clone; action: rerun {RELEASE_RESUME} to resume after it exits")
            return 0
        except (OSError, ValueError, TypeError, KeyError) as exc:
            out(f"error: release: {exc}")
            out(f"error: 1 problem(s); action: fix the cause above, then rerun {RELEASE_RESUME} to resume")
            return 1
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
    out(f"ok: released v{version}; action: update to origin/{state.get('branch', 'HEAD')} before starting another release")
    return 0
