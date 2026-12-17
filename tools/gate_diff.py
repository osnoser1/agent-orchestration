"""Compare observable gate decisions from two archived CLIs on shared Git histories."""

from collections import Counter, defaultdict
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

from . import behaviour, gate_observations

STORIES = Path("tests/fixtures/gate-stories")
SKILL = Path(behaviour.SKILL_PATH)
REVIEWER = "pool-b:engine-b@high"
AVAILABLE = "pool-a:engine-a,pool-b:engine-b"
NON_UTF8_PATH = b"bad-\xff"
NON_UTF8_REMOTE = b"other\xff"
UNFETCHED_SHA = "f" * 40
MISSING_REF = "nonexistent-ref"
GENERATED_CYCLE = re.compile(r"[0-9a-f]{12}4[0-9a-f]{3}[89ab][0-9a-f]{15}")


def git(root, *args):
    env = dict(os.environ, GIT_ALLOW_PROTOCOL="", GIT_NO_LAZY_FETCH="1")
    return subprocess.run(["git", *args], cwd=root, env=env, check=True, capture_output=True, timeout=30).stdout


def archive(root, ref, destination, *, paths=(SKILL,)):
    revision = git(root, "rev-parse", "--verify", "--end-of-options", ref + "^{commit}").decode().strip()
    data = git(root, "archive", "--format=zip", revision, "--", *map(str, paths))
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        archive.extractall(destination)
        for member in archive.infolist():
            executable = (member.external_attr >> 16) & 0o111
            if executable and not member.is_dir():
                path = destination / member.filename
                if path.is_file() and path.resolve().is_relative_to(destination.resolve()):
                    path.chmod((path.stat().st_mode & 0o777) | executable)
    return revision


def overlay_worktree(root, destination):
    tracked = git(root, "diff", "--no-renames", "--name-only", "-z", "HEAD", "--", str(SKILL))
    untracked = git(root, "ls-files", "-z", "--others", "--exclude-standard", "--", str(SKILL))
    paths = {Path(os.fsdecode(p)) for p in (tracked + untracked).split(b"\0") if p}
    for path in sorted(paths):
        source, target = root / path, destination / path
        if source.is_symlink() or not source.resolve().is_relative_to(root.resolve()):
            raise ValueError(f"replace the symlink at {path} with a regular file")
        if source.is_file():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
        else:
            target.unlink(missing_ok=True)
    return paths


def stage_trees(root, base, temp):
    old, new = temp / "base", temp / "branch"
    start = archive(root, base, old)
    end = archive(root, "HEAD", new)
    changed = overlay_worktree(root, new)
    return old, new, start, end, changed


class History:
    def __init__(self, root, cwd, story, *, invoke=None):
        self.cwd = cwd
        self.call_orch = invoke or behaviour.call_orch
        self.env = dict(behaviour.fixture_env(cwd), GIT_ALLOW_PROTOCOL="", GIT_TERMINAL_PROMPT="0",
                        AO_HOST_ID="gate-story-host")
        self.inputs = inputs = root / behaviour.FIXTURES / "inputs"
        pools = story.get("pools_fixture", "pools.yaml")
        if Path(pools).name != pools:
            raise ValueError("set pools_fixture to a fixture filename under tests/fixtures/behaviour/inputs")
        shutil.copy(inputs / "catalog.yaml", cwd)
        shutil.copyfile(inputs / pools, cwd / "pools.yaml")
        if "max_rounds" in story:
            with (cwd / "pools.yaml").open("a") as stream:
                stream.write(f"preferences: {{review: {{max_rounds: {story['max_rounds']}}}}}\n")
        self.repo = cwd / "checkout"
        shutil.copytree(inputs / "checkout", self.repo)
        policy = self.repo / ".agents/orchestration.md"
        ancestor = self.commit_history(story, policy)
        behaviour.fixture_target(self.repo, self.env, self.base, configure=False)
        topology = story["topology"]
        self.names = {topology["merge_base"]: self.base, topology["head"]: self.head}
        if ancestor:
            self.names["A"] = ancestor
        self.ref = story["ref"]
        self.risk = story.get("risk", "low")
        remotes = dict(topology.get("remotes", {"origin": "."}))
        if url := story.get("non_utf8_remote"):
            remotes[os.fsdecode(NON_UTF8_REMOTE)] = url  # Git accepts a remote name that is not valid UTF-8.
        for remote, url in remotes.items():
            self.git("remote", "add", remote, url)
            self.git("update-ref", f"refs/remotes/{remote}/main", self.base)
            self.git("symbolic-ref", f"refs/remotes/{remote}/HEAD", f"refs/remotes/{remote}/main")
        tip = self.base
        if advanced := topology.get("advanced_target"):
            tip = behaviour.fixture_target_advance(self.repo, self.env, self.base, self.head)
            self.names[advanced] = tip
        if sibling := topology.get("sibling"):
            tree = self.git("rev-parse", f"{self.head}^{{tree}}")
            self.names[sibling] = self.git("commit-tree", tree, "-p", self.base, "-m", "Sibling")
        self.git("update-ref", topology["target"], tip)
        self.target = topology["target"]
        for name, spec in topology.get("commits", {}).items():
            parents = self.parents(name, spec)
            self.git("checkout", "--detach", parents[0] if parents else self.base)
            policy.write_text(spec["policy"], encoding="utf-8")
            if "index" in spec:
                (self.repo / "index.txt").write_text(spec["index"], encoding="utf-8")
            self.git("add", ".agents/orchestration.md", "index.txt")
            tree = self.git("write-tree")
            self.names[name] = self.git("commit-tree", tree, *(arg for sha in parents for arg in ("-p", sha)), "-m", name)
            self.git("restore", "--staged", "--worktree", ".agents/orchestration.md", "index.txt")
            self.git("checkout", "--detach", self.head)
        if shallow := topology.get("shallow"):
            if not isinstance(shallow, list) or not all(name in self.names for name in shallow):
                raise ValueError("set topology.shallow to a list of known commits")
            # Git hides the parents of each listed commit, as in a clone made with --depth=1.
            (self.repo / ".git/shallow").write_text("".join(self.names[name] + "\n" for name in shallow))
        for ref, name in topology.get("branches", {}).items():
            if not ref.startswith("refs/remotes/"):
                raise ValueError("set topology branches to remote-tracking refs such as refs/remotes/origin/parent")
            if name is None:
                self.git("update-ref", "--no-deref", "-d", ref)
            elif name.startswith("refs/remotes/"):
                self.git("symbolic-ref", ref, name)
            else:
                self.git("update-ref", ref, self.names[name])
        for remote, spec in topology.get("advertised", {}).items():
            self.advertise(remote, spec)
        if rows := story.get("initial_rows"):
            (cwd / "ledger.jsonl").write_text("".join(self.expand(json.dumps(row)) + "\n" for row in rows))
        self.actions = {}
        self.follow_dir = None
        self.cycles = {}

    def git(self, *args):
        return behaviour.fixture_git(self.repo, self.env, *args)

    def parents(self, name, spec):
        """Return the parent SHAs of a topology commit: one name, a list of two or more for a merge, or null."""
        parent = spec.get("parent", ())
        names = parent if isinstance(parent, list) else [] if parent is None else [parent]
        if (parent == () or not all(isinstance(item, str) and item in self.names for item in names)
                or (isinstance(parent, list) and len(names) < 2)):
            raise ValueError(f"set topology.commits.{name}.parent to a known commit, a list of known commits "
                             "for a merge, or null for a root")
        return [self.names[item] for item in names]

    def remove_object(self, revision):
        """Delete a loose object from the checkout, as a damaged or partial copy of the clone lacks it."""
        sha = self.git("rev-parse", "--verify", "--end-of-options", revision)
        loose = self.repo / ".git/objects" / sha[:2] / sha[2:]
        if not loose.is_file():
            raise ValueError(f"set missing_objects to loose objects of the checkout; {revision} is not one")
        loose.unlink()

    def commit_history(self, story, policy):
        """Commit the base and head with the story's policies; return the ancestor `A`, if any."""
        if "target_policy" in story:
            # A trailing 0xff byte makes the base policy invalid UTF-8.
            unreadable = b"\xff" if story.get("unreadable_target_policy") else b""
            policy.write_bytes(story["target_policy"].encode() + unreadable)
        elif "unreadable_target_policy" in story:
            raise ValueError("set target_policy with unreadable_target_policy")
        self.base, self.head = behaviour.fixture_checkout(self.repo, self.env)
        ancestor = None
        if "ancestor_policy" in story:
            policy.write_text(story["ancestor_policy"], encoding="utf-8")
            self.git("add", ".agents/orchestration.md")
            ancestor = self.git("commit-tree", self.git("write-tree"), "-m", "ancestor")
            self.base = self.git("commit-tree", self.base + "^{tree}", "-p", ancestor, "-m", "base")
            self.head = self.git("commit-tree", self.head + "^{tree}", "-p", self.base, "-m", "head")
            self.git("checkout", "--force", "--detach", self.head)
        if "head_policy" in story:
            policy.write_text(story["head_policy"], encoding="utf-8")
            self.git("commit", "--amend", "--no-edit", "-a")
            self.head = self.git("rev-parse", "HEAD")
        if story.get("non_utf8_path"):
            name = os.fsdecode(NON_UTF8_PATH)
            (self.repo / name).write_text("path name is not valid UTF-8\n", encoding="utf-8")
            self.git("add", "--", name)
            self.git("commit", "-m", "Add a path that is not valid UTF-8")
            self.head = self.git("rev-parse", "HEAD")
        return ancestor

    def advertise(self, remote, spec):
        """Point a remote at a local bare repository whose HEAD advertises main at a story commit.

        With `{"commit": NAME, "server_only": true}` the commit object moves into that repository,
        so the checkout cannot read it until it fetches, like a push it has not fetched yet.
        """
        name, server_only = spec, False
        if isinstance(spec, dict):
            name, server_only = spec.get("commit"), spec.get("server_only", False)
        if not isinstance(name, str) or name not in self.names or not isinstance(server_only, bool):
            raise ValueError(f"set topology.advertised.{remote} to a known commit or {{commit, server_only}}")
        bare = self.cwd / f"{remote}.git"
        behaviour.fixture_git(self.cwd, self.env, "init", "--quiet", "--bare", str(bare))
        (bare / "objects/info/alternates").write_text(str(self.repo / ".git/objects") + "\n", encoding="utf-8")
        if server_only:
            self.move_to_server(bare, self.names[name])
        behaviour.fixture_git(bare, self.env, "update-ref", "refs/heads/main", self.names[name])
        behaviour.fixture_git(bare, self.env, "symbolic-ref", "HEAD", "refs/heads/main")
        self.git("remote", "set-url", remote, str(bare))
        self.env["GIT_ALLOW_PROTOCOL"] = "file"  # Only local paths; other transports stay disabled.

    def move_to_server(self, bare, sha):
        """Move a story commit's object out of the checkout; its tree stays shared through alternates."""
        if self.git("for-each-ref", "--points-at", sha) or self.git("rev-parse", "HEAD") == sha:
            raise ValueError("keep a server-only commit off the checkout's refs")
        loose = self.repo / ".git/objects" / sha[:2] / sha[2:]
        if not loose.is_file():
            raise ValueError("define a server-only commit under topology.commits")
        (bare / "objects" / sha[:2]).mkdir(exist_ok=True)
        shutil.move(loose, bare / "objects" / sha[:2] / sha[2:])

    def advance(self, event):
        kind = event["event"]
        if kind == "merge":
            self.base, self.head = behaviour.fixture_merge(self.repo, self.env, self.base, self.head)
        elif kind == "automatic-merge":
            updates = behaviour.fixture_automatic_merges(self.repo, self.env, self.base, self.head, event.get("count", 1))
            self.base, self.head = updates[-1]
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
        elif kind == "amend":
            (self.repo / "index.txt").write_text(event.get("content", event["head"]) + "\n")
            self.git("commit", "--amend", "-am", event["head"])
        elif kind == "commit":
            (self.repo / "index.txt").write_text(event.get("content", event["head"]) + "\n")
            self.git("commit", "-am", event["head"])
        elif kind == "empty":
            self.git("commit", "--allow-empty", "-m", "empty")
        if kind in ("merge", "automatic-merge", "rebase"):
            self.names[event["base"]] = self.base
            self.git("update-ref", self.target, self.base)
        self.head = self.git("rev-parse", "HEAD")
        self.names[event["head"]] = self.head

    def head_input(self, event):
        """Return the `--head` value: the head commit, its tree, a blob, a full SHA the checkout lacks or a missing ref."""
        shape = event.get("head_input")
        if "review_head" in event:
            return self.names[event["review_head"]]
        if shape is None:
            return self.head
        if shape == "tree":
            return self.git("rev-parse", f"{self.head}^{{tree}}")
        if shape == "blob":
            return self.git("rev-parse", f"{self.head}:index.txt")
        if shape == "unfetched":
            return UNFETCHED_SHA
        if shape == "missing-ref":
            return MISSING_REF
        raise ValueError("set head_input to tree, blob, unfetched or missing-ref")

    def base_input(self, event, base):
        """Return the `--base` value: the review base, its tree, or a full SHA the checkout lacks."""
        shape = event.get("base_input")
        if shape is None:
            return base
        if shape == "tree":
            return self.git("rev-parse", f"{base}^{{tree}}")
        if shape == "unfetched":
            return UNFETCHED_SHA
        raise ValueError("set base_input to tree or unfetched")

    def expand(self, value):
        return re.sub(r"\{(\w+)\}", lambda match: self.names[match[1]], value)

    @staticmethod
    def inside(event):
        """Run from the checkout without a checkout option, as an agent working inside it does."""
        where = event.get("cwd")
        if where not in (None, "checkout"):
            raise ValueError("set cwd to checkout or remove it")
        if where and (event["event"] in ("follow", "observe") or event.get("forge_target")):
            raise ValueError(f"cwd is not supported on {event['event']} events with these fields")
        return where == "checkout"

    @staticmethod
    def landing_span(event, span):
        if event.get("infer_base"):
            span = span[2:]
        return span[:-2] if event.get("omit_head") else span

    def arguments(self, event):
        kind = event["event"]
        if "stage" in event:
            (self.repo / "index.txt").write_text(event["stage"] + "\n")
            self.git("add", "index.txt")
            self.names[event["stage"]] = self.git("write-tree")
        if "checkout" in event:
            self.git("checkout", "--detach", self.names[event["checkout"]])
        if kind in ("merge", "automatic-merge", "rebase", "commit", "empty", "amend"):
            self.advance(event)
            kind = "scope"
        for revision in event.get("missing_objects", ()):
            self.remove_object(self.expand(revision))
        self.ref = event.get("ref", self.ref)
        base = self.names[event["review_base"]] if "review_base" in event else self.base
        span = ["--base", self.base_input(event, base), "--head", self.head_input(event)]
        up = "../" if self.inside(event) else ""
        common = ["--ref", self.ref, "--ledger", up + "ledger.jsonl", "--catalog", up + "catalog.yaml"]
        repo = [] if up else ["--repo-dir", "checkout"]
        checkout = [] if up else ["--repo", "checkout"]
        if kind == "follow":
            return self.follow(event)
        if kind == "scope":
            args = ["scope", *checkout, "--author", "pool-a:engine-a@high",
                    "--author-role", "orchestrator", *span]
        elif kind == "select":
            args = ["select", *repo, *span, "--role", "reviewer", "--implementer", "engine-a",
                    "--available", "pool-b:engine-b", "--complexity", "hard", "--risk", self.risk, "--run-id", "pick"]
        elif kind == "report":
            if "report" in event:
                (self.cwd / "report.txt").write_text(event["report"], encoding="utf-8")
                verdict = ["--from-report", up + "report.txt"]
            else:
                verdict = ["--result", event["result"]]
            args = ["review-round", *repo, *span, "--run-id", event["run"], *verdict,
                    "--reviewer", REVIEWER, "--implementer", "engine-a", "--evidence", "checks:green"]
        elif kind == "self-review":
            args = ["review-round", "--self", *repo, "--run-id", event["run"]]
        elif kind == "cap":
            args = ["review-round", "--cap", *repo, *(span[:2] if event.get("omit_head") else span)]
        elif kind == "dispatch" and event.get("role") == "implementer":
            args = ["dispatch-check", *repo, "--role", "implementer",
                    "--expected", "pool-a:engine-a@high", "--worker-run", event["run"]]
        elif kind == "dispatch":
            args = ["dispatch-check", *repo, "--final-review", "--role", "reviewer",
                    "--expected", REVIEWER, "--worker-run", event["run"]]
        elif kind == "observe":
            (self.cwd / "observed.json").write_text(json.dumps(event["observation"]))
            args = ["--harness", "t3", "dispatch-check", "--expected", "pool-a:engine-a@high",
                    "--observed", "observed.json"]
        elif kind == "land-check":
            span = self.landing_span(event, span)
            args = ["land-check", *checkout, "--risk", self.risk, *span, "--available", AVAILABLE]
            if target := event.get("forge_target"):
                shutil.copy(self.inputs / "landing-adapter", self.cwd)
                args += ["--adapter", "./landing-adapter", "--target", target]
                if not {"--write-receipt", "--status"}.intersection(event.get("args", [])):
                    args += ["--operation", "merge"]
        else:
            raise ValueError(f"unknown event {kind}")
        if harness := event.get("harness"):
            args = ["--harness", harness, *args]
        if event.get("forge_branch"):
            args += self.forge_state(event, kind, up)
        return [*args, *common, *(self.expand(arg) for arg in event.get("args", []))]

    def forge_state(self, event, kind, up):
        """Write offline forge state; its base SHA is the forge's base-branch tip, not the review base."""
        if event.get("forge_base") not in self.names:
            raise ValueError("set forge_base to a known commit: the forge base SHA is independent of the review base")
        state = dict(repo=self.ref.split("#")[0], target=self.ref, base_ref=event["forge_branch"],
                     base=self.names[event["forge_base"]], head=self.head, checks=[])
        (self.cwd / "state.json").write_text(json.dumps(state))
        args = ["--forge-state", up + "state.json"]
        return args + (["--target", self.ref, "--write-receipt", "receipt.json"] if kind == "land-check" else [])

    def follow(self, event):
        """Supply synthetic harness results to the CLI's own next command."""
        command = event["command"]
        if command not in self.actions:
            return None
        values = {"$REVIEW_REPORT": "report.txt", "$REVIEW_REPORT_FILE": "report.txt", "$REVIEW_RUN_ID": event.get("run"),
                  "$REVIEWER": REVIEWER, "$IMPLEMENTER": "engine-a", "$REVIEW_EVIDENCE": "checks:green",
                  "$REVIEW_RISK": self.risk, "$AVAILABLE_MODELS": AVAILABLE, "$TASK_COMPLEXITY": "hard"}
        args = [values.get(arg, arg) for arg in self.actions[command]]
        if command == "select" and "--run-id" in args:
            index = args.index("--run-id") + 1
            if args[index] == "auto":
                if not event.get("run"):
                    raise ValueError("set run on the follow select event for --run-id auto")
                args[index] = event["run"]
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

    def invoke(self, script, args, cwd=None):
        return self.call_orch(script, *args, cwd=cwd or self.cwd, env=self.env, capture_output=True,
                              text=True, timeout=behaviour.ORCH_COMMAND_TIMEOUT)

    def base_arguments(self, script, args, required, existing):
        command = args[:3] if args[0] == "--harness" else args[:1]
        if existing:
            help_result = self.invoke(script, [*command, "--help"])
            if help_result.returncode:
                raise ValueError(f"cannot read base help for {command[-1]}")
            if required in re.findall(r"--[a-zA-Z0-9_-]+", help_result.stdout):
                raise ValueError(f"base {command[-1]} already supports {required}; remove requires from this event")
        return [arg for arg in args if arg != required]

    def run(self, script, event, *, base=False, existing=False):
        args = self.arguments(event)
        if args is None:
            return {"action": "missing " + event["command"]}
        required = event.get("requires")
        if required is not None:
            if not re.fullmatch(r"--[a-z][a-z0-9-]*", required) or args.count(required) != 1:
                raise ValueError("set requires to one boolean flag present once in this event's arguments")
            if base:
                args = self.base_arguments(script, args, required, existing)
        ledger = self.cwd / "ledger.jsonl"
        offset = ledger.stat().st_size if ledger.exists() else 0
        where = self.follow_dir if event["event"] == "follow" else self.repo if self.inside(event) else None
        result = self.invoke(script, args, where)
        output = result.stdout + result.stderr
        actions = re.findall(r"^action: (.+)$", output, re.M)
        if not actions and event.get("forge_target"):
            actions = re.findall(r"^held: .*?; action: (.+)$", output, re.M)
            if result.returncode == 0 and not actions:
                actions = re.findall(r"^(queued|merged)$", output, re.M)
        command = args[2] if args[0] == "--harness" else args[0]
        codes = (0, 1, 3, 4) if command == "select" else (0, 1, 3)
        if not actions or result.returncode not in codes:
            raise ValueError(f"{command} exited {result.returncode}: {output[-400:].strip()}")
        if event["event"] != "follow":
            self.actions.clear()
            self.follow_dir = where
        rows = [json.loads(line) for line in ledger.read_bytes()[offset:].splitlines()] if ledger.exists() else []
        if command == "review-round" and "--cap" in args:
            for row in rows:
                cycle = row.get("cycle")
                if row["event"] == "review-cap" and isinstance(cycle, str) and GENERATED_CYCLE.fullmatch(cycle):
                    self.cycles.setdefault(cycle, f"{{cycle-{len(self.cycles) + 1}}}")
        decision = observe(result.returncode, output, actions[-1], rows)
        if "messages" in event:
            decision["messages"] = [message for message in event["messages"] if message in output]
        self.actions.update(decision["next"])
        encoded = json.dumps(decision).replace(str(self.cwd.resolve()), "<workspace>")
        encoded = encoded.replace(str(script.parents[3]), "<tree>")
        for name, sha in self.names.items():
            encoded = encoded.replace(sha, "{" + name + "}")
        for cycle, symbol in self.cycles.items():
            encoded = encoded.replace(cycle, symbol)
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
    decision = {"rc": rc, "text": action, "output": output.splitlines(),
                "action": action.split(";")[0], "next": action_commands(action)}
    decision["ledger_delta"] = [
        {key: value for key, value in row.items() if key not in {"ts", "idempotency_key", "skill_version"}}
        for row in rows
    ]
    decision["commands"] = list(decision["next"])
    select = decision["next"].get("select", [])
    decision["selection"] = select[select.index("--run-id") + 1] if "--run-id" in select else None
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


class ReplayError(ValueError):
    def __init__(self, tree, prefix, detail, *, rows=()):
        location = tree.name if prefix is None else f"{tree.name} prefix {prefix}"
        super().__init__(f"{location}: {detail}")
        self.prefix = prefix
        self.rows = tuple(rows)
        self.detail = detail


def replay_story(root, tree, story, *, existing=False, invoke=None, baseline=None):
    """Use a stable workspace name for commands that infer the repo from cwd."""
    baseline = tree.name == "base" if baseline is None else baseline
    with tempfile.TemporaryDirectory(prefix="gate-story-") as folder:
        workspace = Path(folder).resolve() / "workspace"
        workspace.mkdir()
        history = History(root, workspace, story, invoke=invoke)
        rows = []
        for event in story["events"]:
            try:
                rows.append(history.run(tree / SKILL / "scripts/orch.py", event,
                                        base=baseline, existing=existing))
            except (ValueError, KeyError, TypeError, IndexError, AttributeError, OSError, subprocess.SubprocessError) as exc:
                detail = str(exc).replace(str(workspace), "<workspace>").replace(str(tree), "<tree>")
                raise ReplayError(tree, len(rows) + 1, detail, rows=rows) from exc
        return rows


MISSING = {"$missing": True}


def mismatches(expected, actual, prefix=""):
    for key, wanted in expected.items():
        field = prefix + key
        if isinstance(wanted, dict) and "$optional" in wanted:
            if key not in actual:
                continue
            wanted = wanted["$optional"]
        value = actual.get(key, MISSING)
        if wanted == MISSING:
            if key in actual:
                yield field, wanted, value
            continue
        if isinstance(wanted, dict) and key in actual and isinstance(value, dict):
            yield from mismatches(wanted, value, field + ".")
        elif key not in actual or wanted != value or type(wanted) is not type(value):
            yield field, wanted, value


def changed_fields(expected, actual):
    for key in sorted(expected.keys() | actual.keys()):
        left, right = expected.get(key, MISSING), actual.get(key, MISSING)
        if (key in expected) != (key in actual) or left != right or type(left) is not type(right):
            yield key, left, right


def compare_decisions(before, after):
    changes = {key: (left, right) for key, left, right in changed_fields(before, after)}
    observations = Counter()
    old_output, new_output = before.get("output"), after.get("output")
    if "output" in changes and isinstance(old_output, list) and isinstance(new_output, list):
        output_observations = gate_observations.output_changes(old_output, new_output)
        if output_observations is not None:
            observations.update(output_observations)
            del changes["output"]
    old_rows, new_rows = before.get("ledger_delta"), after.get("ledger_delta")
    if isinstance(old_rows, list) and isinstance(new_rows, list) and len(old_rows) == len(new_rows):
        ledger_changed = False
        for old, new in zip(old_rows, new_rows, strict=True):
            if not isinstance(old, dict) or not isinstance(new, dict):
                ledger_changed = True
                continue
            row_changes = gate_observations.ledger_row_changes(old, new)
            if row_changes is None:
                ledger_changed = True
            else:
                observations.update(row_changes)
        if ledger_changed:
            changes["ledger_delta"] = (old_rows, new_rows)
        else:
            changes.pop("ledger_delta", None)
    return changes, observations


def expectation_errors(event, old, new, prefix):
    expected = event["expect"]
    if not isinstance(expected, dict) or not expected:
        raise ValueError(f"{prefix} needs expectations")
    pins = event.get("known_actual", {})
    if not isinstance(pins, dict):
        raise ValueError(f"{prefix} needs a known_actual object")
    known, failures = [], []
    recovered = set(pins)
    old_values = {key: value for key, _, value in mismatches(expected, old)} if pins else {}
    same_decision = bool(pins) and not compare_decisions(old, new)[0]
    for key, wanted, value in mismatches(expected, new):
        recovered.discard(key)
        msg = f"{prefix} {key}: {wanted!r} -> {value!r}"
        if (same_decision and key in old_values and type(old_values[key]) is type(value)
                and old_values[key] == value and key in pins and type(pins[key]) is type(value) and pins[key] == value):
            known.append(msg)
        else:
            failures.append(msg)
    return known, failures, sorted(recovered)


def compare_story(path, story, before, after, modules, *, advisory=False, observations=None):
    lines, failures, known, recovered = [], [], [], []
    marker = story.get("known_failure")
    if marker is not None and not re.fullmatch(r"#[1-9]\d*", marker):
        raise ValueError("known_failure must name an issue")
    if bool(marker) != any("known_actual" in event for event in story["events"]):
        raise ValueError("pair known_failure with known_actual on each affected event")
    first = None
    file = STORIES / path.name
    for i, (event, old, new) in enumerate(zip(story["events"], before, after, strict=True), 1):
        prefix = f"{path.stem} prefix {i} ({event['event']})"
        changes, row_observations = compare_decisions(old, new)
        if observations is not None:
            observations.update(row_observations)
        if changes:
            delta = ", ".join(f"{key}: {left!r} -> {right!r}" for key, (left, right) in sorted(changes.items()))
            first = first or i
            lines.append(f"warning: {prefix}, first difference {first}, modules {modules}, base -> branch {delta}; "
                         f"action: assert the intended change in {file} at prefix {i} or restore the base decision in {SKILL}/scripts")
        pinned, unexpected, stale = expectation_errors(event, old, new, prefix)
        if stale:
            recovered.append(f"warning: {prefix} no longer fails {', '.join(stale)}; "
                             f"action: drop those known_actual entries at prefix {i} in {file}")
        known.extend(pinned)
        if unexpected:
            failures.append(" | ".join(unexpected))
    if known or failures:
        lines.extend(recovered)
    if marker and not failures:
        if not known:
            lines.append(f"warning: {path.stem} now passes {marker}; action: drop known_failure and known_actual from {file}")
        elif advisory and not recovered:
            lines.append(marker)
        else:
            lines.append(f"warning: known failure {marker}: {' | '.join(known)}; "
                         f"action: remove known_failure and known_actual from {file} once {marker} passes")
    return lines, failures


def evaluate(root, base, temp, advisory):
    stories = sorted((root / STORIES).glob("*.json"))
    if not stories:
        raise ValueError(f"add a story under {STORIES}")
    old, new, start, end, changed = stage_trees(root, base, temp)
    paths = git(root, "diff", "--name-only", start, end, "--", str(SKILL / "scripts")).decode().splitlines()
    modules = ", ".join(sorted({Path(p).name for p in paths} | {p.name for p in changed})) or "none"
    warnings, errors, unchanged = [], [], []
    observation_counts, observation_stories = Counter(), Counter()
    names = git(root, "ls-tree", "-rz", "--name-only", start, "--", str(STORIES))
    base_stories = {os.fsdecode(name): start for name in names.split(b"\0") if name}
    compare = partial(evaluate_story, root, old, new, modules, advisory, base_stories=base_stories)
    with ThreadPoolExecutor(max_workers=4) as pool:
        for lines, failures, observations in pool.map(compare, stories):
            observation_counts.update(observations)
            observation_stories.update(observations.keys())
            for line in lines:
                (unchanged if line.startswith("#") else warnings).append(line)
            errors.extend(failures)
    if unchanged:
        warnings.append(f"note: gate-diff: {len(unchanged)} unchanged known failure(s) ({', '.join(unchanged)})")
    summaries = defaultdict(list)
    for (field, direction), count in sorted(observation_counts.items()):
        story_count = observation_stories[field, direction]
        unit = "lines" if field == gate_observations.OUTPUT_FIELD else "rows"
        summaries[field].append(f"{direction} in {count} {unit} across {story_count} stories")
    for field, parts in summaries.items():
        subject = field if field == gate_observations.OUTPUT_FIELD else f"field {field}"
        warnings.append(f"note: gate-diff: {subject} {' and '.join(parts)}")
    return len(stories), warnings, errors


def evaluate_story(root, old, new, modules, advisory, path, *, base_stories):
    try:
        story = json.loads(path.read_text())
        if not story["events"]:
            raise ValueError("empty history")
        file = STORIES / path.name
        revision = base_stories.get(str(file))
        if revision and any(event.get("requires") for event in story["events"]):
            base_events = json.loads(git(root, "show", f"{revision}:{file}"))["events"]
            for i, event in enumerate(story["events"]):
                flag = event.get("requires")
                if flag and (i >= len(base_events) or flag != base_events[i].get("requires")):
                    raise ValueError(f"prefix {i + 1}: declare {flag} in a new story and keep {file} comparable on both trees")
        before = replay_story(root, old, story, existing=revision is not None)
        after = replay_story(root, new, story)
        observations = Counter()
        lines, errors = compare_story(path, story, before, after, modules, advisory=advisory, observations=observations)
        for i, event in enumerate(story["events"], 1):
            if flag := event.get("requires"):
                lines.append(f"warning: {path.stem} prefix {i}: replayed base without {flag}; "
                             f"action: remove requires at prefix {i} in {file} once the base supports {flag}")
        return lines, errors, observations
    except (ValueError, KeyError, TypeError, IndexError, AttributeError, OSError, subprocess.SubprocessError) as exc:
        return [], [f"{path.name}: {exc}"], Counter()


def run(root, base, out=print, *, full=False, advisory=False):
    location = [] if Path(root).resolve() == Path.cwd() else ["--root", str(root)]
    retry = shlex.join(["python3", "tools/repo.py", "gate-diff", "--base", base, "--full", *location])
    action = f"correct the reported gate or expectation in {STORIES}, then run {retry}"
    try:
        with tempfile.TemporaryDirectory(prefix="gate-diff-") as folder:
            count, warnings, errors = evaluate(Path(root), base, Path(folder).resolve(), advisory)
    except (OSError, ValueError, subprocess.SubprocessError, zipfile.BadZipFile) as exc:
        count, warnings, errors = 0, [], [str(exc)]
        if isinstance(exc, subprocess.CalledProcessError) and "rev-parse" in exc.cmd:
            errors = [f"cannot resolve revision {exc.cmd[-1].removesuffix('^{commit}')!r}"]
            action = f"use an existing --base ref or run git fetch origin && {retry}"
    lines = [f"{'warning' if advisory else 'error'}: gate-diff: {' '.join(msg.splitlines())}; action: {action}"
             for msg in errors] + warnings
    for line in lines if full else lines[:10]:
        out(line)
    if len(lines) > 10 and not full:
        out(f"… {len(lines) - 10} more (rerun with --full); action: {retry}")
    if advisory:
        return 0
    if errors:
        out(f"error: {len(errors)} problem(s); action: {action}")
        return 1
    warning_count = sum(line.startswith("warning:") for line in warnings)
    out(f"ok: {count} gate stories, {warning_count} warning(s)")
    return 0
