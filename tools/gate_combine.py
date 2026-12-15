"""Replay related, provisional integrations without updating the checkout or queue."""

from contextlib import suppress
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from urllib.parse import quote
from zipfile import BadZipFile

from . import gate_diff as gates

INPUTS = Path(gates.behaviour.FIXTURES) / "inputs"
TRANSITION = ("rc", "action", "commands", "decision", "cap_decision")
REPLAY_ERRORS = (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError,
                 BadZipFile, subprocess.SubprocessError)
PROFILE = Path(__file__).with_name("gate_profile.py")


def clip_detail(value, limit, *, keep_end=False):
    if len(value) <= limit:
        return value
    if keep_end:
        start = limit // 3
        return value[:start] + "..." + value[-(limit - start - 3):]
    return value[:limit - 3] + "..."


def short_value(value, *, keep_end=False):
    value = clip_detail(value, 320, keep_end=keep_end)
    return json.dumps(value, ensure_ascii=True).translate(str.maketrans({";": r"\u003b", "$": r"\u0024", "`": r"\u0060"}))


def display_name(value):
    return value if re.fullmatch(r"[\w.#/-]+", value, re.ASCII) else short_value(value)


@dataclass(frozen=True)
class Branch:
    label: str
    ref: str
    sha: str


class MergeConflict(ValueError):
    pass


def git_text(root, *args):
    return gates.git(root, *args).decode().strip()


def resolve_commit(root, ref):
    try:
        return git_text(root, "rev-parse", "--verify", "--end-of-options", ref + "^{commit}")
    except subprocess.CalledProcessError as exc:
        raise ValueError(f"cannot resolve {ref!r}") from exc


class Integration:
    def __init__(self, root, temp, base):
        self.repo = temp / "git"
        self.root = root
        self.base = resolve_commit(root, base)
        self.exec("init", "--bare", "--template=", self.repo)
        objects = git_text(root, "rev-parse", "--path-format=absolute", "--git-path", "objects")
        (self.repo / "objects/info/alternates").write_text(objects + "\n")
        self.revisions = {(): self.base}

    @staticmethod
    def exec(*args, network=False):
        env = dict(os.environ) if network else {key: value for key, value in os.environ.items()
                                                if not key.startswith("GIT_")}
        env.update(GIT_NO_LAZY_FETCH="1", GIT_TERMINAL_PROMPT="0",
                   GIT_AUTHOR_NAME="Gate replay", GIT_AUTHOR_EMAIL="gate@example.invalid",
                   GIT_COMMITTER_NAME="Gate replay", GIT_COMMITTER_EMAIL="gate@example.invalid")
        if not network:
            env.update(GIT_ALLOW_PROTOCOL="", GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                       GIT_ATTR_NOSYSTEM="1")
        return subprocess.run(["git", *args], check=True, capture_output=True,
                              text=True, timeout=60 if network else 30, env=env)

    def fetch(self, branches):
        if branches:
            url = git_text(self.root, "remote", "get-url", "origin")
            specs = [f"+{branch.ref}:refs/gate/{i}" for i, branch in enumerate(branches)]
            self.exec("-C", self.repo, "fetch", "--quiet", "--no-tags", "--no-write-fetch-head",
                      "--", url, *specs, network=True)
            for i, branch in enumerate(branches):
                if resolve_commit(self.repo, f"refs/gate/{i}") != branch.sha:
                    raise ValueError(f"{branch.label} moved during discovery")

    def revision(self, branches):
        if branches not in self.revisions:
            left, right = self.revision(branches[:-1]), branches[-1]
            try:
                tree = self.exec("-C", self.repo, "merge-tree", "--write-tree", left, right.sha).stdout.strip()
            except subprocess.CalledProcessError as exc:
                if exc.returncode == 1:
                    raise MergeConflict(f"Git merge conflict while adding {display_name(right.label)}") from exc
                raise
            result = self.exec("-C", self.repo, "commit-tree", tree, "-p", left, "-p", right.sha,
                               "-m", "Provisional gate merge")
            self.revisions[branches] = result.stdout.strip()
        return self.revisions[branches]

    def changed(self, branch):
        ancestor = git_text(self.repo, "merge-base", self.base, branch.sha)
        data = gates.git(self.repo, "diff", "--name-only", "--no-renames", "-z", ancestor, branch.sha)
        return {Path(os.fsdecode(path)) for path in data.split(b"\0") if path}

    def contains(self, descendant, ancestor):
        return git_text(self.repo, "merge-base", descendant, ancestor) == ancestor


def same_repo(row, repo):
    return (row["head"]["repo"] or {}).get("full_name", "").casefold() == repo.casefold()


def discover(root, target, head):
    """Read immutable PR heads and available GitHub merge-group refs."""
    origin = git_text(root, "remote", "get-url", "origin")
    match = re.fullmatch(r"(?:https://github\.com/|git@github\.com:)([\w.-]+/[\w.-]+?)(?:\.git)?", origin)
    branch = target.removeprefix("refs/remotes/").removeprefix("origin/")
    if not match or target == branch:
        raise ValueError("automatic discovery needs a GitHub origin and an origin target")
    repo = match[1]

    def pages(endpoint):
        result = subprocess.run(["gh", "api", "--paginate", "--jq", ".[]", "repos/" + repo + "/" + endpoint],
                                check=True, capture_output=True, text=True, cwd=root, timeout=30)
        return [json.loads(line) for line in result.stdout.splitlines()]

    include_forks = False
    with suppress(subprocess.CalledProcessError):
        include_forks = git_text(root, "config", "--type=bool", "--get", "gateCombine.includeForks") == "true"

    pull_requests = pages(f"pulls?state=open&base={quote(branch, safe='')}&per_page=100")
    current = git_text(root, "rev-parse", "--abbrev-ref", "HEAD")
    candidates = tuple(
        Branch(f"#{row['number']}", f"refs/pull/{row['number']}/head", row["head"]["sha"])
        for row in pull_requests
        if row["head"]["sha"] != head
        and (include_forks or same_repo(row, repo))
        and not (same_repo(row, repo) and row["head"]["ref"] == current)
    )
    queue = tuple(
        Branch(row["ref"].removeprefix("refs/heads/"), row["ref"], row["object"]["sha"])
        for row in pages(f"git/matching-refs/heads/gh-readonly-queue/{quote(branch, safe='')}/")
    )
    return candidates, queue


def sandbox_prefix():
    """Probe the automatic replay sandbox before downloading forge candidates."""
    bwrap = shutil.which("bwrap")
    runtime = Path(sys.executable).resolve()
    if not bwrap or not runtime.is_relative_to("/usr"):
        raise ValueError("automatic replay needs Bubblewrap and a system Python under /usr")
    mounts = [arg for path in ("/usr", "/bin", "/lib", "/lib64", "/etc/ld.so.cache")
              if Path(path).exists() for arg in ("--ro-bind", path, path)]
    prefix = [bwrap, "--unshare-all", "--unshare-user", "--die-with-parent", "--new-session",
              "--disable-userns", "--dev", "/dev", "--tmpfs", "/tmp", *mounts]
    subprocess.run([*prefix, str(runtime), "-I", "-c", "pass"], check=True, capture_output=True, timeout=10)
    return prefix


@dataclass(frozen=True)
class Replay:
    rows: tuple
    coverage: frozenset
    error: gates.ReplayError | None = None


def profile_story(tree, story, baseline):
    coverage = set()

    def invoke(script, *args, cwd, env, **kwargs):
        report = cwd / "coverage.txt"
        report.unlink(missing_ok=True)
        result = gates.behaviour.call_orch(PROFILE, str(script), str(report), *args, cwd=cwd, env=env, **kwargs)
        if report.exists():
            coverage.update(gates.SKILL / path for path in report.read_text().splitlines())
        return result

    try:
        rows = gates.replay_story(tree, tree, story, invoke=invoke, baseline=baseline)
    except gates.ReplayError as exc:
        return Replay(exc.rows, frozenset(coverage), exc)
    return Replay(tuple(rows), frozenset(coverage))


class Replays:
    def __init__(self, integration, temp, sandbox=None):
        self.integration = integration
        self.temp = temp
        self.sandbox = sandbox
        self.trees = {}
        self.results = {}
        self.hits = 0

    def tree(self, branches):
        revision = self.integration.revision(branches)
        paths = (gates.SKILL, INPUTS)
        identity = git_text(self.integration.repo, "ls-tree", revision, "--", *map(str, paths))
        if identity not in self.trees:
            folder = self.temp / ("tree-" + str(len(self.trees)))
            gates.archive(self.integration.repo, revision, folder, paths=paths)
            self.trees[identity] = folder
        return self.trees[identity]

    def at(self, branches, story, name, indices):
        tree = self.tree(branches)
        baseline = not branches and any(event.get("requires") for event in story["events"])
        key = (tree, json.dumps(story, sort_keys=True), baseline)
        if key in self.results:
            self.hits += 1
        elif self.sandbox is None:
            self.results[key] = profile_story(tree, story, baseline)
        else:
            self.results[key] = protected_replay(self.sandbox, tree, story, baseline, name, indices, branches)
        return self.results[key]


@dataclass(frozen=True)
class Failure:
    index: int | None
    field: str
    detail: str
    design: bool = False

    @property
    def message(self):
        return short_value(self.detail, keep_end=self.field == "replay")


def failures(story, base, replay, indices):
    if replay.error and replay.error.prefix is None:
        return [Failure(None, "replay", replay.error.detail)]
    if base.error and base.error.prefix is None:
        return [Failure(None, "replay", f"baseline: {base.error.detail}")]
    if replay.error:
        index = indices[replay.error.prefix - 1]
        return [Failure(index, "replay", replay.error.detail)] if (
            not base.error or base.error.detail != replay.error.detail
            or base.error.prefix != replay.error.prefix
        ) else []
    old = base.rows if not base.error else ({},) * len(indices)
    result = []
    for index, event, before, after in zip(indices, story["events"], old, replay.rows, strict=True):
        _, unexpected, _ = gates.expectation_errors(event, before, after, f"event {index + 1}")
        for msg in unexpected:
            field = msg.split(":", 1)[0].split(maxsplit=2)[-1]
            result.append(Failure(index, field, msg))
    return result


def interaction(indices, base, singles, merged):
    """Reconcile independent proposals against the original transition."""
    if base.error or any(row.error for row in singles):
        return []
    result = []
    for offset, index in enumerate(indices):
        before = base.rows[offset]
        for field in TRANSITION:
            default = before.get(field, gates.MISSING)
            proposed = {json.dumps(single.rows[offset].get(field, gates.MISSING), sort_keys=True)
                        for single in singles if single.rows[offset].get(field, gates.MISSING) != default}
            if len(proposed) > 1:
                result.append(Failure(index, field, f"competing {field} proposals: {', '.join(sorted(proposed))}", True))
            elif not merged.error:
                observed = merged.rows[offset].get(field, gates.MISSING)
                if json.dumps(observed, sort_keys=True) not in (proposed or {json.dumps(default, sort_keys=True)}):
                    result.append(Failure(index, field, f"combined {field}: {observed!r}"))
    return result


def minimize(items, reproduces):
    """Delta-debug chunks and finish with a one-element removal check."""
    granularity = 2
    while len(items) >= 2:
        width = (len(items) + granularity - 1) // granularity
        for start in range(0, len(items), width):
            rest = items[:start] + items[start + width:]
            if rest and reproduces(rest):
                items, granularity = rest, max(2, granularity - 1)
                break
        else:
            if granularity >= len(items):
                break
            granularity = min(len(items), 2 * granularity)
    return items


def event_inputs(story):
    return {**story, "events": [{key: value for key, value in event.items()
                                if key not in ("expect", "known_actual")} for event in story["events"]],
            "known_failure": None, "critical": None}


class Check:
    def __init__(self, replays, stories, primary, out, retry):
        self.replays = replays
        self.stories = stories
        self.primary = primary
        self.out = out
        self.retry = retry
        self.warned = set()
        self.expected = {}

    def warn(self, message, retry):
        if message not in self.warned:
            self.warned.add(message)
            self.out(f"warning: gate-combine: {' '.join(message.splitlines())}; action: {retry}")

    def expectations(self, revision, name):
        integration = self.replays.integration
        key = (revision, name)
        if key not in self.expected:
            with suppress(subprocess.CalledProcessError):
                self.expected[key] = json.loads(gates.git(integration.repo, "show",
                                                          f"{revision}:{gates.STORIES / name}"))
            self.expected.setdefault(key, None)
        return self.expected[key]

    def story_at(self, branches, name, indices):
        shared = self.stories[name]
        revision = self.replays.integration.revision(branches)
        own = self.expectations(revision, name) or shared
        story = own if event_inputs(own) == event_inputs(shared) else shared
        return {**story, "events": [story["events"][i] for i in indices]}

    def evaluate(self, branches, name, indices):
        base = self.replays.at((), self.story_at((), name, indices), name, indices)
        if len(branches) == 1:
            story = self.story_at(branches, name, indices)
            return failures(story, base, self.replays.at(branches, story, name, indices), indices)
        singles = []
        for branch in branches:
            single_story = self.story_at((branch,), name, indices)
            replay = self.replays.at((branch,), single_story, name, indices)
            if failures(single_story, base, replay, indices):
                return []
            singles.append(replay)
        try:
            story = self.story_at(branches, name, indices)
            merged = self.replays.at(branches, story, name, indices)
        except MergeConflict:
            return [failure for failure in interaction(indices, base, singles, base) if failure.design]
        explicit = failures(story, base, merged, indices)
        observed = interaction(indices, base, singles, merged)
        return [*filter(lambda failure: failure.design, observed), *explicit,
                *filter(lambda failure: not failure.design, observed)]

    def single(self, branch, names):
        for name in names:
            indices = tuple(range(len(self.stories[name]["events"])))
            if found := self.evaluate((branch,), name, indices):
                failure = found[0]
                location = "without a confirmed event" if failure.index is None else f"event {failure.index + 1}"
                self.warn(f"{display_name(branch.label)} alone: {display_name(name)} {location}"
                          f" — {failure.message}",
                          self.retry((branch,), name))

    def group(self, branches, names, *, queued=False):
        for name in names:
            indices = tuple(range(len(self.stories[name]["events"])))
            found = self.evaluate(branches, name, indices)
            if not found:
                continue
            self.shrink(branches, name, indices, found[0], queued)
            return
        try:
            self.replays.integration.revision(branches)
        except MergeConflict as exc:
            self.warn(f"{', '.join(display_name(branch.label) for branch in branches)}: {exc}",
                      self.retry(branches, None))

    def shrink(self, branches, name, indices, target, queued):
        if target.index is None:
            label = ", ".join(display_name(branch.label) for branch in branches)
            self.warn(f"combination {label}: {display_name(name)} without a confirmed event"
                      f" — {target.message}", self.retry(branches, name))
            return

        def same(group, events):
            if len(group) >= 2 and target.index in events:
                with suppress(MergeConflict):
                    return target in self.evaluate(group, name, events)
            return False

        minimal = minimize(branches, lambda group: same(group, indices))
        events = minimize(indices[:target.index + 1], lambda events: same(minimal, events))
        label = ", ".join(display_name(branch.label) for branch in sorted(minimal, key=lambda b: (b != self.primary, b.label)))
        kind = "design decision" if target.design else "incompatible combination"
        numbers = ", ".join(str(i + 1) for i in events)
        self.warn(f"{kind} {label}: {display_name(name)} events [{numbers}] — {target.message}",
                  self.retry(minimal, name))
        if queued:
            self.out(f"note: gate-combine: reproduced on the accumulated queue candidate ({label})")


def related_stories(changed, coverage):
    fixture_change = any(path.is_relative_to(INPUTS) for path in changed)
    return {name for name, paths in coverage.items() if fixture_change or gates.STORIES / name in changed
            or changed.intersection(paths)}


def queue_tip(integration, queue):
    tips = [branch for branch in queue if not any(
        other.sha != branch.sha and integration.contains(other.sha, branch.sha) for other in queue
    )]
    unique = {branch.sha: branch for branch in tips}
    if len(unique) > 1:
        raise ValueError("multiple divergent queue candidates")
    return next(iter(unique.values()), None)


def queue_members(integration, queue, candidates):
    # Only replace the queue snapshot with PR heads if they reconstruct its tree.
    members = tuple(branch for branch in candidates if integration.contains(queue.sha, branch.sha))
    if members:
        with suppress(MergeConflict):
            reconstructed = integration.revision(members)
            if git_text(integration.repo, "rev-parse", reconstructed + "^{tree}") == git_text(
                    integration.repo, "rev-parse", queue.sha + "^{tree}"):
                return members
    return (queue,)


def command_for(root, base, branches=(), name=None, queue=None, *, automatic=False, focus=()):
    args = ["python3", "tools/repo.py", "gate-diff", "--base", base, "--combine"]
    if root != Path.cwd():
        args.extend(("--root", str(root)))
    if name:
        args.extend(("--story", name))
    if automatic:
        prs = {match[1] for branch in branches if (match := re.fullmatch(r"refs/pull/([1-9][0-9]*)/head", branch.ref))}
        for number in sorted(prs or {str(number) for number in focus}, key=int):
            args.extend(("--pr", number))
    elif branches:
        head, *others = branches
        args.extend(("--head", head.sha))
        for branch in others:
            args.extend(("--queue-ref" if branch == queue else "--with", branch.sha))
    return shlex.join(args)


def evaluate_groups(integration, temp, root, base, primary, candidates, queue, story_name, out, sandbox=None):
    names = git_text(integration.repo, "ls-tree", "-r", "--name-only", primary.sha, "--", str(gates.STORIES))
    stories = {Path(name).name: json.loads(gates.git(integration.repo, "show", f"{primary.sha}:{name}"))
               for name in names.splitlines() if name.endswith(".json")}
    if not stories or (story_name and story_name not in stories):
        raise ValueError(f"no matching story in {gates.STORIES} on {primary.label}")
    if any(not story["events"] for story in stories.values()):
        raise ValueError(f"restore a nonempty event history in {gates.STORIES}")
    replays = Replays(integration, temp, sandbox)

    def retry(group, name):
        if len(group) == 1 and group[0] != primary:
            group = (primary, *group)
        if queue is not None and group[0] == queue and primary in group:
            group = (primary, queue)
        return command_for(root, base, group, name, queue, automatic=sandbox is not None)

    check = Check(replays, stories, primary, out, retry)
    selected = [story_name] if story_name else sorted(stories)
    critical = {name for name in selected if stories[name].get("critical", False)}
    check.single(primary, selected)

    def coverage(branches):
        result = {}
        for name in selected:
            indices = tuple(range(len(stories[name]["events"])))
            story = check.story_at(branches, name, indices)
            result[name] = replays.at(branches, story, name, indices).coverage
        return result

    base_paths, head_paths = coverage(()), coverage((primary,))
    primary_changed = integration.changed(primary)
    pairs = 0
    for candidate in candidates:
        try:
            candidate_paths = coverage((candidate,))
        except MergeConflict as exc:
            check.warn(f"{display_name(candidate.label)} alone: {exc}", check.retry((candidate,), None))
            continue
        paths = {name: base_paths[name] | head_paths[name] | candidate_paths[name] for name in selected}
        shared = related_stories(primary_changed, paths) & related_stories(integration.changed(candidate), paths)
        if shared:
            pairs += 1
            names = sorted(shared | critical)
            check.single(candidate, names)
            check.group((primary, candidate), names)

    if queue:
        try:
            check.single(queue, selected)
        except MergeConflict as exc:
            check.warn(f"{display_name(queue.label)} alone: {exc}", check.retry((queue,), None))
        else:
            check.group(accumulated(replays, primary, queue, candidates), selected, queued=True)
    out(f"ok: gate-combine: {pairs} related pair(s), {int(queue is not None)} queue candidate(s), "
        f"{len(replays.results)} replay(s), {replays.hits} cache hit(s); advisory only")
    return 0


def accumulated(replays, primary, queue, candidates):
    group = (queue, primary)
    members = queue_members(replays.integration, queue, candidates)
    if members != (queue,):
        # Shrink individual PRs only when their combined tree matches the queue snapshot.
        proposed = (*members, primary)
        with suppress(MergeConflict):
            if replays.tree(proposed) == replays.tree(group):
                return proposed
    return group


def worker():
    job = json.load(sys.stdin)
    tree = Path("/tree")
    replay = profile_story(tree, job["story"], job["baseline"])
    indices = job["indices"]
    result = dict(job["key"], coverage=sorted(str(path) for path in replay.coverage))
    if replay.error:
        result["error"] = [indices[replay.error.prefix - 1], clip_detail(replay.error.detail, 512, keep_end=True)]
    else:
        result["events"] = list(zip(indices, replay.rows, strict=True))
    print(json.dumps(result))


def read_replay(output, key, indices, tree):
    if len(output) > 1_000_000:
        raise ValueError("sandbox replay returned an oversized record")
    result = json.loads(output)
    if any(result[field] != value for field, value in key.items()):
        raise ValueError("sandbox replay returned a mismatched story or branch")
    outcome = "error" if "error" in result else "events"
    if result.keys() != {*key, "coverage", outcome} or not isinstance(result["coverage"], list):
        raise ValueError("sandbox replay returned unexpected fields")
    coverage = frozenset(Path(path) for path in result["coverage"])
    if any(not path.is_relative_to(gates.SKILL) or ".." in path.parts for path in coverage):
        raise ValueError("sandbox replay returned an invalid coverage path")
    if "error" in result:
        index, detail = result["error"]
        if type(index) is not int or index not in indices or not isinstance(detail, str):
            raise ValueError("sandbox replay returned an invalid error")
        return Replay((), coverage, gates.ReplayError(
            tree, indices.index(index) + 1, clip_detail(detail, 512, keep_end=True)))
    events = result["events"]
    if [index for index, _ in events] != list(indices) or any(
            type(index) is not int or not isinstance(row, dict) for index, row in events):
        raise ValueError("sandbox replay returned unexpected events")
    return Replay(tuple(row for _, row in events), coverage)


def protected_replay(prefix, tree, story, baseline, name, indices, branches):
    key = dict(name=name, branches=[branch.label for branch in branches])
    job = dict(key=key, story=story, baseline=baseline, indices=indices)
    launcher = "import sys; sys.path.insert(0, '/runner'); from tools.gate_combine import worker; worker()"
    try:
        result = subprocess.run([*prefix, "--ro-bind", str(tree), "/tree",
                                 "--ro-bind", str(Path(__file__).resolve().parent), "/runner/tools",
                                 "--chdir", "/tmp", str(Path(sys.executable).resolve()), "-I", "-c", launcher],
                                input=json.dumps(job), check=True, capture_output=True, text=True, timeout=120,
                                env={"PATH": "/usr/bin:/bin", "HOME": "/tmp", "GIT_CONFIG_NOSYSTEM": "1",
                                     "TMPDIR": "/tmp"})
        return read_replay(result.stdout, key, indices, tree)
    except subprocess.TimeoutExpired:
        detail = "sandbox replay worker timed out"
    except subprocess.CalledProcessError as exc:
        detail = f"sandbox replay worker exited with status {exc.returncode}"
    except REPLAY_ERRORS:
        detail = "sandbox replay failed or returned an invalid record"
    return Replay((), frozenset(), gates.ReplayError(tree, None, detail))


def run(root, base, refs=(), queue_ref=None, story_name=None, head_ref=None, out=print, *, discovery=discover, prs=()):
    offline = bool(refs or queue_ref or head_ref)
    start = head_ref or "HEAD"
    discovered = False
    retry = command_for(root, base, name=story_name, automatic=True, focus=prs)
    if offline:
        retry = command_for(root, base, name=story_name) + " --head " + shlex.quote(start)
        for ref in refs:
            retry += " --with " + shlex.quote(ref)
        if queue_ref:
            retry += " --queue-ref " + shlex.quote(queue_ref)
    try:
        if prs and offline:
            raise ValueError("--pr requires automatic sandboxed discovery")
        if not head_ref and gates.git(root, "status", "--porcelain", "--", str(gates.SKILL),
                                     str(INPUTS), str(gates.STORIES)):
            raise ValueError("commit skill and fixture edits before combining")
        with tempfile.TemporaryDirectory(prefix="gate-combine-") as folder:
            temp = Path(folder).resolve()
            integration = Integration(root, temp, base)
            primary = Branch(git_text(root, "rev-parse", "--abbrev-ref", start), start, resolve_commit(root, start))

            def local(ref):
                return Branch(ref, ref, resolve_commit(root, ref))

            if offline:
                candidates = tuple(dict.fromkeys(local(ref) for ref in refs))
                queue = local(queue_ref) if queue_ref else None
                return evaluate_groups(integration, temp, root, base, primary, candidates, queue, story_name, out)
            sandbox = sandbox_prefix()
            candidates, refs_in_queue = discovery(root, base, primary.sha)
            discovered = True
            if prs:
                labels = {f"#{number}" for number in prs}
                candidates = tuple(branch for branch in candidates if branch.label in labels)
                if labels != {branch.label for branch in candidates}:
                    raise ValueError("a requested PR is unavailable under the current discovery preference")
            integration.fetch((*candidates, *refs_in_queue))
            try:
                queue = queue_tip(integration, refs_in_queue)
            except ValueError:
                out(f"warning: gate-combine: divergent queue candidates; action: {retry}")
                queue = None
            return evaluate_groups(integration, temp, root, base, primary, candidates, queue, story_name, out, sandbox)
    except REPLAY_ERRORS as exc:
        if not offline and not prs and not discovered:
            retry += " (for trusted local branches only: append --with <local-ref>)"
        detail = "subprocess failed" if isinstance(exc, subprocess.SubprocessError) else str(exc)
        out(f"warning: gate-combine: {short_value(detail)}; action: {retry}")
        return 0
