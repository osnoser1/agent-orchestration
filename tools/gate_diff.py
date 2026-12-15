"""Compare observable gate decisions from two archived CLIs on shared Git histories."""

from concurrent.futures import ThreadPoolExecutor
from functools import partial
import io
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import tempfile
import zipfile

from . import behaviour

STORIES = Path("tests/fixtures/gate-stories")
SKILL = Path(behaviour.SKILL_PATH)
REVIEWER = "pool-b:engine-b@high"
AVAILABLE = "pool-a:engine-a,pool-b:engine-b"


def git(root, *args):
    env = dict(os.environ, GIT_ALLOW_PROTOCOL="", GIT_NO_LAZY_FETCH="1")
    return subprocess.run(["git", *args], cwd=root, env=env, check=True, capture_output=True, timeout=30).stdout


def archive(root, ref, destination):
    revision = git(root, "rev-parse", "--verify", "--end-of-options", ref + "^{commit}").decode().strip()
    data = git(root, "archive", "--format=zip", revision, "--", str(SKILL))
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        archive.extractall(destination)
    return revision


class History:
    def __init__(self, root, cwd, story):
        self.cwd = cwd
        self.env = dict(behaviour.fixture_env(cwd), GIT_ALLOW_PROTOCOL="", GIT_TERMINAL_PROMPT="0")
        inputs = root / behaviour.FIXTURES / "inputs"
        for name in ("catalog.yaml", "pools.yaml"):
            shutil.copy(inputs / name, cwd)
        with (cwd / "pools.yaml").open("a") as stream:
            stream.write(f"preferences: {{review: {{max_rounds: {story.get('max_rounds', 3)}}}}}\n")
        self.repo = cwd / "checkout"
        shutil.copytree(inputs / "checkout", self.repo)
        self.base, self.head = behaviour.fixture_checkout(self.repo, self.env)
        behaviour.fixture_target(self.repo, self.env, self.base)
        topology = story["topology"]
        self.names = {topology["merge_base"]: self.base, topology["head"]: self.head}
        self.ref = story["ref"]
        for remote, url in topology.get("remotes", {}).items():
            self.git("remote", "add", remote, url)
            self.git("update-ref", f"refs/remotes/{remote}/main", self.base)
            self.git("symbolic-ref", f"refs/remotes/{remote}/HEAD", f"refs/remotes/{remote}/main")
        self.git("update-ref", topology["target"], self.base)
        self.target = topology["target"]
        self.actions = {}

    def git(self, *args):
        return behaviour.fixture_git(self.repo, self.env, *args)

    def advance(self, event):
        kind = event["event"]
        if kind == "merge":
            self.base, self.head = behaviour.fixture_merge(self.repo, self.env, self.base, self.head)
        elif kind == "rebase":
            self.git("checkout", "--detach", self.base)
            path = self.repo / event["base"]
            if path.parent != self.repo:
                raise ValueError("use a simple base name")
            path.write_text("upstream\n")
            self.git("add", "--", path.name)
            self.git("commit", "-m", "upstream")
            previous = self.base
            self.base = self.git("rev-parse", "HEAD")
            self.git("cherry-pick", f"{previous}..{self.head}")
        elif kind == "commit":
            (self.repo / "index.txt").write_text(event["head"] + "\n")
            self.git("commit", "-am", event["head"])
        elif kind == "empty":
            self.git("commit", "--allow-empty", "-m", "empty")
        if kind in ("merge", "rebase"):
            self.names[event["base"]] = self.base
            self.git("update-ref", self.target, self.base)
        self.head = self.git("rev-parse", "HEAD")
        self.names[event["head"]] = self.head

    def expand(self, value):
        return re.sub(r"\{(\w+)\}", lambda match: self.names[match[1]], value)

    def arguments(self, event):
        kind = event["event"]
        if "checkout" in event:
            self.git("checkout", "--detach", self.names[event["checkout"]])
        if kind in ("merge", "rebase", "commit", "empty"):
            self.advance(event)
            kind = "scope"
        self.ref = event.get("ref", self.ref)
        base = self.names[event["review_base"]] if "review_base" in event else self.base
        span = ["--base", base, "--head", self.head]
        common = ["--ref", self.ref, "--ledger", "ledger.jsonl", "--catalog", "catalog.yaml"]
        repo = ["--repo-dir", "checkout"]
        if kind == "follow":
            return self.follow(event)
        if kind == "scope":
            args = ["scope", "--repo", "checkout", "--author", "pool-a:engine-a@high",
                    "--author-role", "orchestrator", *span]
        elif kind == "report":
            args = ["review-round", *repo, *span, "--run-id", event["run"], "--result", event["result"],
                    "--reviewer", REVIEWER, "--implementer", "engine-a", "--evidence", "checks:green"]
        elif kind == "cap":
            args = ["review-round", "--cap", *repo, *span]
        elif kind == "dispatch":
            args = ["dispatch-check", *repo, "--final-review", "--role", "reviewer",
                    "--expected", REVIEWER, "--worker-run", event["run"]]
        elif kind == "observe":
            (self.cwd / "observed.json").write_text(json.dumps(event["observation"]))
            args = ["--harness", "t3", "dispatch-check", "--expected", "pool-a:engine-a@high",
                    "--observed", "observed.json"]
        elif kind == "land-check":
            args = ["land-check", "--repo", "checkout", "--risk", "low", *span, "--available", AVAILABLE]
        else:
            raise ValueError(f"unknown event {kind}")
        return [*args, *common, *(self.expand(arg) for arg in event.get("args", []))]

    def follow(self, event):
        """Supply synthetic harness results to the CLI's own next command."""
        command = event["command"]
        if command not in self.actions:
            return None
        values = {"$REVIEW_REPORT": "report.txt", "$REVIEW_REPORT_FILE": "report.txt", "$REVIEW_RUN_ID": event.get("run"),
                  "$REVIEWER": REVIEWER, "$IMPLEMENTER": "engine-a", "$REVIEW_EVIDENCE": "checks:green",
                  "$REVIEW_RISK": "low", "$AVAILABLE_MODELS": AVAILABLE, "$TASK_COMPLEXITY": "hard"}
        args = [values.get(arg, arg) for arg in self.actions[command]]
        for flag in ("--observed", "--from-report"):
            if flag in args:
                path = (self.cwd / args[args.index(flag) + 1]).resolve()
                if not path.is_relative_to(self.cwd.resolve()):
                    raise ValueError(f"invalid adapter path for {flag}")
                path.parent.mkdir(parents=True, exist_ok=True)
                if flag == "--observed":
                    path.write_text(json.dumps(dict(run=event["run"], provider="pool-b", model="engine-b",
                                                    effort="high", service_tier="default")))
                else:
                    path.write_text(event.get("report", "VERDICT: clean\n"))
        return args

    def run(self, script, event):
        args = self.arguments(event)
        if args is None:
            return {"action": "missing " + event["command"]}
        ledger = self.cwd / "ledger.jsonl"
        offset = ledger.stat().st_size if ledger.exists() else 0
        result = behaviour.call_orch(script, *args, cwd=self.cwd, env=self.env, capture_output=True,
                                     text=True, timeout=behaviour.ORCH_COMMAND_TIMEOUT)
        output = result.stdout + result.stderr
        actions = re.findall(r"^action: (.+)$", output, re.M)
        if not actions or result.returncode not in (0, 1, 3):
            raise ValueError(f"{args[0]} exited {result.returncode}: {output[-400:]}")
        if event["event"] != "follow":
            self.actions.clear()
        rows = [json.loads(line) for line in ledger.read_bytes()[offset:].splitlines()] if ledger.exists() else []
        decision = observe(result.returncode, output, actions[-1], rows)
        self.actions.update(decision["next"])
        encoded = json.dumps(decision).replace(str(self.cwd.resolve()), "<workspace>")
        for name, sha in self.names.items():
            encoded = encoded.replace(sha, "{" + name + "}")
        return json.loads(encoded)


def action_commands(action):
    result = {}
    for part in action.split("; "):
        if "orch.py " in part:
            text = part.split("orch.py ", 1)[1].split(" and follow its landing action")[0]
            args = shlex.split(text)
            if args[0] in ("review-round", "select", "dispatch-check", "land-check"):
                result[args[0]] = args
    return result


def observe(rc, output, action, rows):
    decision = {"rc": rc, "action": action.split(";")[0], "next": action_commands(action)}
    decision["commands"] = list(decision["next"])
    if decision["next"] and (action.startswith("run orch.py ") or action.startswith("record that review")):
        decision["action"] = next(iter(decision["next"]))
    decision["close_and_redesign"] = "--close-and-redesign" in decision["next"].get("review-round", [])
    if "--cap" in decision["next"].get("review-round", []):
        decision["action"] = "close-and-redesign" if decision["close_and_redesign"] else "cap"
    if match := re.search(r"call t3_thread_interrupt (\{.*?\})", output):
        decision.update(action="interrupt", interrupt=json.loads(match[1]))
    if match := re.search(r"^round: (\d+/\d+) for (\S+)", output, re.M):
        decision.update(budget=match[1], identity=match[2])
    if match := re.search(r"^review receipt: .*?; run ([^;]+)", output, re.M):
        decision["used"] = match[1]
    if match := re.search(r"^(?:evidence|review range): (\S+) \((.+)\)", output, re.M):
        decision.update(range=match[1], mode=match[2])
    observe_receipts(decision, rows)
    if rc:
        review = decision["next"].get("review-round", [])
        decision["pending"] = [review[i + 1] for i, flag in enumerate(review) if flag == "--resolves"]
        if not decision["pending"]:
            decision["pending"] = decision["commands"] or [decision["action"]]
        decision["reason"] = action.split("orch.py ")[0].rstrip()
    return decision


def observe_receipts(decision, rows):
    for row in rows:
        if row["event"] in ("review-round", "review-cap", "implementation", "select"):
            decision["identity"] = row["ref"]
            if "base" in row and "head" in row:
                decision["range"] = row["base"] + ".." + row["head"]
            for field in ("result", "decision", "cap_decision", "worker_run", "evidence", "resolves",
                          "finding_classes", "relation", "delta_from", "merge_from", "run_id"):
                if field in row:
                    decision[field] = row[field]


def replay_story(root, tree, story):
    with tempfile.TemporaryDirectory(prefix="gate-story-") as folder:
        history = History(root, Path(folder).resolve(), story)
        rows = []
        for i, event in enumerate(story["events"], 1):
            try:
                rows.append(history.run(tree / SKILL / "scripts/orch.py", event))
            except (ValueError, KeyError, TypeError, IndexError, AttributeError, OSError, subprocess.SubprocessError) as exc:
                raise ValueError(f"{tree.name} prefix {i}: {exc}") from exc
        return rows


def differences(expected, actual, *, subset=False):
    keys = expected.keys() if subset else sorted(expected.keys() | actual.keys())
    for key in keys:
        if subset and isinstance(expected[key], dict) and isinstance(actual.get(key), dict):
            for mismatch in differences(expected[key], actual[key], subset=True):
                yield f"{key}.{mismatch}"
        elif (key not in actual or key not in expected or expected[key] != actual[key]
              or type(expected[key]) is not type(actual[key])):
            yield f"{key}: {expected.get(key)!r} -> {actual.get(key)!r}"


def compare_story(path, story, before, after, modules, retry):
    lines = []
    failures = []
    marker = story.get("known_failure")
    if marker is not None and not re.fullmatch(r"#[1-9]\d*", marker):
        raise ValueError("known_failure must name an issue")
    first = None
    for i, (event, old, new) in enumerate(zip(story["events"], before, after, strict=True), 1):
        prefix = f"{path.stem} prefix {i} ({event['event']})"
        if delta := ", ".join(differences(old, new)):
            first = first or i
            lines.append(f"warning: {prefix}, first difference {first}, modules {modules}, base -> branch {delta}; action: {retry}")
        if not isinstance(event["expect"], dict) or not event["expect"]:
            raise ValueError(f"{prefix} needs expectations")
        if mismatch := ", ".join(differences(event["expect"], new, subset=True)):
            failures.append(f"{prefix}, expected -> branch {mismatch}")
    if marker:
        if failures:
            lines.append(f"warning: known failure {marker}: {' | '.join(failures)}; action: {retry}")
        else:
            lines.append(f"warning: {path.stem} now passes {marker}; action: drop known_failure from {STORIES / path.name}")
        failures = []
    return lines, failures


def evaluate(root, base, temp, retry):
    stories = sorted((root / STORIES).glob("*.json"))
    if not stories:
        raise ValueError(f"add a story under {STORIES}")
    old, new = temp / "base", temp / "branch"
    start = archive(root, base, old)
    end = archive(root, "HEAD", new)
    paths = git(root, "diff", "--name-only", start, end, "--", str(SKILL / "scripts")).decode().splitlines()
    modules = ", ".join(Path(p).name for p in paths) or "none"
    warnings, errors = [], []
    compare = partial(evaluate_story, root, old, new, modules, retry)
    with ThreadPoolExecutor(max_workers=4) as pool:
        for lines, failures in pool.map(compare, stories):
            warnings.extend(lines)
            errors.extend(failures)
    return len(stories), warnings, errors


def evaluate_story(root, old, new, modules, retry, path):
    try:
        story = json.loads(path.read_text())
        if not story["events"]:
            raise ValueError("empty history")
        before = replay_story(root, old, story)
        after = replay_story(root, new, story)
        return compare_story(path, story, before, after, modules, retry)
    except (ValueError, KeyError, TypeError, IndexError, AttributeError, OSError, subprocess.SubprocessError) as exc:
        return [], [f"{path.name}: {exc}"]


def run(root, base, out=print, *, full=False, advisory=False):
    location = [] if Path(root).resolve() == Path.cwd() else ["--root", str(root)]
    retry = shlex.join(["python3", "tools/repo.py", "gate-diff", "--base", base, "--full", *location])
    try:
        with tempfile.TemporaryDirectory(prefix="gate-diff-") as folder:
            count, warnings, errors = evaluate(Path(root), base, Path(folder), retry)
    except (OSError, ValueError, subprocess.SubprocessError, zipfile.BadZipFile) as exc:
        count, warnings, errors = 0, [], [str(exc)]
    lines = [f"{'warning' if advisory else 'error'}: gate-diff: {msg}; action: {retry}" for msg in errors] + warnings
    for line in lines if full else lines[:10]:
        out(line)
    if len(lines) > 10 and not full:
        out(f"… {len(lines) - 10} more (rerun with --full); action: {retry}")
    if advisory:
        return 0
    if errors:
        out(f"error: {len(errors)} problem(s); action: fix the gate or story and rerun {retry}")
        return 1
    out(f"ok: {count} gate stories, {len(warnings)} warning(s)")
    return 0
