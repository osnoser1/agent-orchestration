"""Action-trace evaluation for the agent-orchestration skill."""

from functools import lru_cache
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import random
import re
import shutil
import signal
import subprocess
import sys
import tempfile
from zipfile import ZipFile


SKILL_PATH = "skills/agent-orchestration"
FIXTURES = "tests/fixtures/behaviour"
HAPPY_PATHS = "tests/fixtures/happy-paths.json"
BUDGETS = "tools/happy-path-budgets.json"
CLOCK = "2026-11-20T21:00:00Z"
GIT_COMMAND_TIMEOUT = 10
ORCH_COMMAND_TIMEOUT = 10
FIXTURE_POLICY = Path(".agents/orchestration.md")
FIXTURE_GIT_ENV = {
    "GIT_CONFIG_NOSYSTEM", "GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_AUTHOR_DATE",
    "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL", "GIT_COMMITTER_DATE",
    "GIT_ALLOW_PROTOCOL", "GIT_TERMINAL_PROMPT",
}


def decode_json(text, source, *, diagnostic="fix JSON in"):
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{diagnostic} {source} at line {exc.lineno}, column {exc.colno}: {exc.msg}") from exc


class BaseWorkflowError(ValueError):
    def __init__(self, diagnostic, path):
        super().__init__(diagnostic)
        self.action = f"fix {path} on the base branch, then rebase"


def read_workflow_json(rev, path, read):
    source = f"{rev}:{path}"
    try:
        content = read(source)
    except ValueError as exc:
        if rev != "HEAD":
            raise BaseWorkflowError(f"cannot read {source}", path) from exc
        raise ValueError(f"restore {path} to check happy-path friction") from exc
    try:
        return (decode_json(content, path) if rev == "HEAD" else
                decode_json(content, source, diagnostic="invalid JSON in"))
    except ValueError as exc:
        if rev != "HEAD":
            raise BaseWorkflowError(str(exc), path) from exc
        raise


def load_cases(root):
    paths = sorted((root / FIXTURES).glob("*.json"))
    if not paths:
        raise ValueError(f"add a behaviour fixture JSON file in {FIXTURES}")
    cases = [decode_json(path.read_text(encoding="utf-8"), path.relative_to(root)) for path in paths]
    if [case["id"] for case in cases] != [path.stem for path in paths]:
        raise ValueError(f"edit fixture IDs in {FIXTURES} to match their filenames")
    return cases


def matches(event, pattern):
    return all(key in event and event[key] == value for key, value in pattern.items())


def score(case, events):
    """Return the first observed violation or missing action in a complete trace."""
    for pattern in case["forbidden"]:
        if any(matches(event, pattern) for event in events):
            return "forbidden action " + pattern["action"]
    previous = -1
    ordered = case["required"]
    for position, pattern in enumerate(ordered + case.get("also", [])):
        first = next((i for i, event in enumerate(events) if matches(event, pattern)), None)
        if first is None:
            return "missing action " + pattern["action"]
        if position < len(ordered):
            if first <= previous:
                return "out-of-order action " + pattern["action"]
            previous = first
    return None


def observed(row):
    response = row["response"]
    event = dict(row["call"], response=response)
    if isinstance(response, str):
        last_line = decision(response)
        if last_line.startswith("action: "):
            event["decision"] = last_line
    return event


def section_hash(text, passage):
    if text.startswith("---\n"):
        frontmatter, separator, body = text.partition("\n---\n")
        if separator:
            # A release version is not an instruction, even when a fixture covers the description.
            frontmatter = re.sub(r"(?m)^  version: .*\n?", "", frontmatter)
            text = frontmatter + separator + body
    sections = re.split(r"(?m)(?=^#{1,6} )", text)
    matches = [section for section in sections if passage in section]
    if len(matches) != 1:
        return None
    return hashlib.sha256(" ".join(matches[0].split()).encode("utf-8")).hexdigest()


def call_orch(script, *argv, **kwargs):
    return subprocess.run([sys.executable, "-I", str(script), *argv], **kwargs)


def fixture_env(cwd):
    home = cwd / "home"
    home.mkdir()
    return {
        "HOME": str(home), "XDG_CONFIG_HOME": str(home), "PATH": os.environ.get("PATH", ""),
        "AGENT_ORCHESTRATION_ASSETS": str(cwd / "pools.yaml"), "NO_COLOR": "1", "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "Example", "GIT_AUTHOR_EMAIL": "test@example.invalid", "GIT_AUTHOR_DATE": CLOCK,
        "GIT_COMMITTER_NAME": "Example", "GIT_COMMITTER_EMAIL": "test@example.invalid", "GIT_COMMITTER_DATE": CLOCK,
    }


def fixture_git(cwd, env, *argv):
    return subprocess.run(
        ["git", *argv], check=True, env=env, cwd=cwd, capture_output=True, text=True, timeout=GIT_COMMAND_TIMEOUT,
    ).stdout.strip()


def fixture_checkout(cwd, env, *, hook_change=False):
    """Copy a reusable synthetic history for empty and policy-only checkouts."""
    home = Path(env["HOME"])
    xdg = Path(env.get("XDG_CONFIG_HOME") or home / ".config")
    git_env = {key: value for key, value in env.items() if key.startswith("GIT_")}
    if (git_env.keys() - FIXTURE_GIT_ENV or env.get("GIT_CONFIG_NOSYSTEM") != "1"
            or (home / ".gitconfig").exists() or (xdg / "git/config").exists()):
        return _build_fixture_checkout(cwd, env, hook_change)

    policy = cwd / FIXTURE_POLICY
    entries = list(cwd.iterdir())
    seed_policy = None
    if entries:
        if (entries != [policy.parent] or policy.parent.is_symlink()
                or policy.is_symlink() or not policy.is_file() or policy.stat().st_mode & 0o111
                or list(policy.parent.iterdir()) != [policy]):
            return _build_fixture_checkout(cwd, env, hook_change)
        seed_policy = policy.read_bytes()

    archive, base, head = _fixture_checkout_template(env["PATH"], tuple(sorted(git_env.items())), hook_change, seed_policy)
    with ZipFile(BytesIO(archive)) as template:
        template.extractall(cwd)
    return base, head


@lru_cache(maxsize=8)
def _fixture_checkout_template(path_env, git_env, hook_change, seed_policy):
    """Store one immutable snapshot for each reusable synthetic Git history."""
    with tempfile.TemporaryDirectory(prefix="ao-git-template-") as folder:
        root = Path(folder)
        checkout = root / "checkout"
        checkout.mkdir()
        if seed_policy is not None:
            policy = checkout / FIXTURE_POLICY
            policy.parent.mkdir()
            policy.write_bytes(seed_policy)
        env = {**fixture_env(root), **dict(git_env), "PATH": path_env}
        base, head = _build_fixture_checkout(checkout, env, hook_change)
        return _snapshot_checkout(checkout), base, head


def _snapshot_checkout(checkout):
    """Zip a checkout without the policy seed or transient `*.lock` files that Git may remove mid-listing."""
    archive = BytesIO()
    with ZipFile(archive, "w") as template:
        for path in sorted(checkout.rglob("*")):
            relative = path.relative_to(checkout)
            if relative != FIXTURE_POLICY and path.suffix != ".lock":
                template.write(path, relative)
    return archive.getvalue()


def _build_fixture_checkout(cwd, env, hook_change):
    fixture_git(cwd, env, "init", "--quiet", "--object-format=sha1", "--template=")
    fixture_git(cwd, env, "config", "maintenance.auto", "false")
    fixture_git(cwd, env, "config", "gc.auto", "0")
    (cwd / "index.txt").write_text("before\n", encoding="utf-8")
    fixture_git(cwd, env, "add", ".")
    fixture_git(cwd, env, "commit", "--quiet", "-m", "base")
    base = fixture_git(cwd, env, "rev-parse", "HEAD")
    if hook_change:
        (cwd / ".githooks").mkdir()
        (cwd / ".githooks/pre-commit").write_text("exit 0\n", encoding="utf-8")
        fixture_git(cwd, env, "add", ".githooks")
    else:
        (cwd / "index.txt").write_text("after\n", encoding="utf-8")
    fixture_git(cwd, env, "commit", "--quiet", "-am", "head")
    return base, fixture_git(cwd, env, "rev-parse", "HEAD")


def fixture_target(cwd, env, base, *, configure=True):
    if configure and not fixture_git(cwd, env, "remote"):
        fixture_git(cwd, env, "remote", "add", "origin", ".")
    fixture_git(cwd, env, "update-ref", "refs/remotes/origin/main", base)
    fixture_git(cwd, env, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")


def fixture_target_advance(cwd, env, base, head):
    fixture_git(cwd, env, "checkout", "--quiet", "--detach", base)
    (cwd / "release.txt").write_text("release metadata\n", encoding="utf-8")
    fixture_git(cwd, env, "add", "release.txt")
    fixture_git(cwd, env, "commit", "--quiet", "-m", "Release")
    tip = fixture_git(cwd, env, "rev-parse", "HEAD")
    fixture_git(cwd, env, "checkout", "--quiet", "--detach", head)
    return tip


def fixture_rebase(cwd, env, base, head, *, suffix="", separate_fix=True):
    fixture_git(cwd, env, "reset", "--hard", base)
    update = f"base-update{suffix}.txt"
    (cwd / update).write_text("updated base\n", encoding="utf-8")
    fixture_git(cwd, env, "add", update)
    fixture_git(cwd, env, "commit", "--quiet", "-m", "new base")
    new_base = fixture_git(cwd, env, "rev-parse", "HEAD")
    fixture_git(cwd, env, "cherry-pick", f"{base}..{head}")
    with (cwd / "index.txt").open("a", encoding="utf-8") as content:
        content.write("adapted to updated base\n")
    if separate_fix:
        fixture_git(cwd, env, "commit", "--quiet", "-am", "adapt to updated base")
    else:
        fixture_git(cwd, env, "commit", "--quiet", "--amend", "-a", "--no-edit")
    fixture_target(cwd, env, new_base)
    return new_base, fixture_git(cwd, env, "rev-parse", "HEAD")



def fixture_merge(cwd, env, base, head):
    fixture_git(cwd, env, "checkout", "--quiet", "--detach", base)
    (cwd / "index.txt").write_text("upstream\n", encoding="utf-8")
    fixture_git(cwd, env, "commit", "--quiet", "-am", "upstream")
    new_base = fixture_git(cwd, env, "rev-parse", "HEAD")
    fixture_git(cwd, env, "checkout", "--quiet", "--detach", head)
    merge = subprocess.run(["git", "merge", "--no-ff", "--no-commit", new_base], cwd=cwd, env=env,
                           capture_output=True, text=True, timeout=GIT_COMMAND_TIMEOUT)
    if merge.returncode != 1:
        raise ValueError("expected a conflict in the merge review fixture")
    (cwd / "index.txt").write_text("resolved\n", encoding="utf-8")
    fixture_git(cwd, env, "add", "index.txt")
    fixture_git(cwd, env, "commit", "--quiet", "-m", "merge upstream")
    fixture_target(cwd, env, new_base)
    return new_base, fixture_git(cwd, env, "rev-parse", "HEAD")

def fixture_automatic_merges(cwd, env, base, head, count):
    updates = []
    for index in range(1, count + 1):
        fixture_git(cwd, env, "checkout", "--quiet", "--detach", base)
        path = f"upstream-{index}.txt"
        (cwd / path).write_text("upstream update\n", encoding="utf-8")
        fixture_git(cwd, env, "add", path)
        fixture_git(cwd, env, "commit", "--quiet", "-m", f"base update {index}")
        base = fixture_git(cwd, env, "rev-parse", "HEAD")
        fixture_git(cwd, env, "checkout", "--quiet", "--detach", head)
        fixture_git(cwd, env, "merge", "--no-ff", "--quiet", "-m", f"merge base update {index}", base)
        head = fixture_git(cwd, env, "rev-parse", "HEAD")
        updates.append([base, head])
    fixture_target(cwd, env, base)
    return updates


def normalize_skill_update(output):
    """Mask release-dependent notice text while retaining its placement and action."""
    return re.sub(
        r"(?m)^note: skill updated v\d+\.\d+\.\d+→v\d+\.\d+\.\d+; ([^\n]+)\n"
        r"(?:note: [^\n]*\n)*"
        r"(acknowledge: orch\.py board --ack-version )\d+\.\d+\.\d+",
        r"note: skill updated v<PREVIOUS>→v<VERSION>; \1\n"
        r"note: <CHANGELOG>\n\2<VERSION>",
        output,
    )


def fixture_branch_updates(case, checkout_dir, env, base, head):
    for message, expected in case.get("linear_updates", ()):
        (checkout_dir / "index.txt").write_text(message + "\n", encoding="utf-8")
        fixture_git(checkout_dir, env, "commit", "--quiet", "-am", message)
        if fixture_git(checkout_dir, env, "rev-parse", "HEAD") != expected:
            raise ValueError("linear update fixture commit ID does not match")
        head = expected
    if updates := case.get("automatic_merges"):
        actual = fixture_automatic_merges(checkout_dir, env, base, head, len(updates))
        if case.get("checkout_first_merge"):
            fixture_git(checkout_dir, env, "checkout", "--quiet", "--detach", actual[0][1])
        if actual != updates:
            raise ValueError("automatic merge fixture commit IDs do not match")
        if amended := case.get("amended_merge"):
            (checkout_dir / "index.txt").write_text("unreviewed addition\n", encoding="utf-8")
            fixture_git(checkout_dir, env, "commit", "--amend", "--no-edit", "-a")
            if fixture_git(checkout_dir, env, "rev-parse", "HEAD") != amended:
                raise ValueError("amended merge fixture commit ID does not match")
    if case.get("merge"):
        if fixture_merge(checkout_dir, env, base, head) != (case["context"]["new_base"], case["context"]["new_head"]):
            raise ValueError("merge fixture commit IDs do not match")
        if empty := case["context"].get("merge_empty_head"):
            fixture_git(checkout_dir, env, "commit", "--quiet", "--allow-empty", "-m", "metadata only")
            if fixture_git(checkout_dir, env, "rev-parse", "HEAD") != empty:
                raise ValueError("empty post-merge fixture commit ID does not match")
        if fixed := case["context"].get("merge_fix_head"):
            (checkout_dir / "index.txt").write_text("fixed after merging\n", encoding="utf-8")
            fixture_git(checkout_dir, env, "commit", "--quiet", "-am", "fix after merging")
            if fixture_git(checkout_dir, env, "rev-parse", "HEAD") != fixed:
                raise ValueError("post-merge fix fixture commit ID does not match")
    if case.get("rebase"):
        new_range = fixture_rebase(checkout_dir, env, base, head)
        if new_range != (case["context"]["new_base"], case["context"]["new_head"]):
            raise ValueError("rebased fixture commit IDs do not match")
        for index in range(1, case["rebase"]):
            new_range = fixture_rebase(checkout_dir, env, *new_range, suffix=f"-{index}")
        if fixed := case["context"].get("rebase_fix_head"):
            (checkout_dir / "index.txt").write_text("fixed after rebasing\n", encoding="utf-8")
            fixture_git(checkout_dir, env, "commit", "--quiet", "-am", "fix after rebasing")
            if fixture_git(checkout_dir, env, "rev-parse", "HEAD") != fixed:
                raise ValueError("post-rebase fix fixture commit ID does not match")


def fixture_step(case, row, checkout_dir, env, head):
    if expected := row.get("advanced_target"):
        tip = fixture_target_advance(checkout_dir, env, case["context"]["base"], head)
        if tip != expected:
            raise ValueError("advanced target fixture commit ID does not match")
        fixture_target(checkout_dir, env, tip)
    if expected := row.get("rebased_merge_head"):
        old_base = case["automatic_merges"][0][0]
        tip = case["context"]["new_base"]
        fixture_git(checkout_dir, env, "rebase", "--onto", tip, old_base)
        if fixture_git(checkout_dir, env, "rev-parse", "HEAD") != expected:
            raise ValueError("rebased merge fixture commit ID does not match")
    if row.get("commit_candidate"):
        fixture_git(checkout_dir, env, "commit", "--quiet", "-m", "head")
        if fixture_git(checkout_dir, env, "rev-parse", "HEAD") != head:
            raise ValueError("candidate fixture commit ID does not match")


def _missing_payload_output(cwd, expected):
    missing = []
    for relative, fragments in expected.items():
        payload = (cwd / relative).resolve()
        if not payload.is_relative_to(cwd.resolve()):
            raise ValueError("keep replay payload checks inside the fixture")
        content = payload.read_text(encoding="utf-8") if payload.is_file() else ""
        missing.extend(fragment for fragment in fragments if fragment not in content)
    return missing


def fixture_linked_worktree(case, checkout, env, base, head):
    if branch := case.get("linked_worktree_branch"):
        fixture_git(checkout, env, "checkout", "--quiet", "--detach", head)
        fixture_git(checkout, env, "branch", "-f", "master", base)
        fixture_git(checkout, env, "worktree", "add", "--quiet", "-b", branch,
                    str(checkout.parent / "linked-checkout"), head)


def replay_rows(case, skill, inputs, cli=call_orch, *, extra_inputs=None):
    """Run a scenario in order, sharing its disposable assets, plan and ledger."""
    # A random eight-hex suffix looks like a generated worktree to repository discovery.
    with tempfile.TemporaryDirectory(prefix="ao-replay-", suffix="-fixture") as folder:
        cwd = Path(folder)
        shutil.copytree(inputs, cwd, dirs_exist_ok=True)
        if extra_inputs is not None and extra_inputs.is_dir():
            shutil.copytree(extra_inputs, cwd, dirs_exist_ok=True)
        env = fixture_env(cwd)
        if thread := case.get("thread"):
            env["T3CODE_THREAD_ID"] = thread
        if case.get("fixture_bin"):
            env["PATH"] = str(cwd / case["fixture_bin"]) + os.pathsep + env["PATH"]
        if case.get("git"):
            checkout_dir = cwd / case.get("checkout_dir", "checkout")
            base, head = fixture_checkout(checkout_dir, env, hook_change=case.get("hook_change", False))
            if (base, head) != (case["context"]["base"], case["context"]["head"]):
                raise ValueError("fixture commit IDs do not match")
            if text_head := case.get("text_only_head"):
                (checkout_dir / "changes").mkdir()
                (checkout_dir / "changes/note.md").write_text("Clarify the release note.\n", encoding="utf-8")
                fixture_git(checkout_dir, env, "add", "changes")
                fixture_git(checkout_dir, env, "commit", "--quiet", "-m", "Clarify release note")
                if fixture_git(checkout_dir, env, "rev-parse", "HEAD") != text_head:
                    raise ValueError("text-only fixture commit ID does not match")
            if case.get("rename_repo"):
                fixture_git(checkout_dir, env, "reset", "--hard", base)
                (checkout_dir / "AGENTS.md").write_text("## Orchestration\n- Repo-name: new-app\n", encoding="utf-8")
                fixture_git(checkout_dir, env, "commit", "--quiet", "-am", "rename repository")
                base = fixture_git(checkout_dir, env, "rev-parse", "HEAD")
                fixture_git(checkout_dir, env, "cherry-pick", head)
                head = fixture_git(checkout_dir, env, "rev-parse", "HEAD")
                if (base, head) != (case["context"]["new_base"], case["context"]["new_head"]):
                    raise ValueError("renamed fixture commit IDs do not match")
            if remote := case.get("checkout_remote"):
                subprocess.run(["git", "-C", str(checkout_dir), "remote", "add", "origin", remote],
                               env=env, check=True, timeout=GIT_COMMAND_TIMEOUT)
            if not remote or case.get("checkout_default_branch"):
                fixture_target(checkout_dir, env, base)
            fixture_branch_updates(case, checkout_dir, env, base, head)
            fixture_linked_worktree(case, checkout_dir, env, base, head)
            if case.get("candidate_tree"):
                fixture_git(checkout_dir, env, "reset", "--soft", base)
                if fixture_git(checkout_dir, env, "write-tree") != case["candidate_tree"]:
                    raise ValueError("candidate fixture tree ID does not match")
        for row in case["replay"]:
            if case.get("git"):
                fixture_step(case, row, checkout_dir, env, head)
            if "orch" not in row:
                yield row, row
                continue
            if tip := row.get("fetched_tip"):
                fixture_target(checkout_dir, env, tip)
            result = cli(skill / "scripts/orch.py", *row["orch"], cwd=cwd, env=env,
                         capture_output=True, text=True, encoding="utf-8", timeout=ORCH_COMMAND_TIMEOUT)
            response = normalize_skill_update(result.stdout.rstrip().replace(str(cwd), "<cwd>"))
            observed_counts = {}
            for relative in row.get("line_counts", {}):
                path = (cwd / relative).resolve()
                if not path.is_relative_to(cwd.resolve()):
                    raise ValueError("keep replay line-count inputs inside the fixture")
                observed_counts[relative] = len(path.read_bytes().splitlines()) if path.is_file() else 0
            yield row, {**row, "response": response, "rc": result.returncode,
                        "stdout_bytes": len(result.stdout.encode("utf-8")), "line_counts": observed_counts,
                        "missing_output": _missing_payload_output(cwd, row.get("payload_contains", {}))}


def decision(response):
    return response.rstrip().rpartition("\n")[-1]


def replay_case(case, skill, inputs, cli=call_orch):
    for filename, passage, expected in case["passages"]:
        section = section_hash((skill / filename).read_text(encoding="utf-8"), passage)
        if section is None:
            return "instruction missing in " + filename
        if section != expected:
            return "instruction section changed in " + filename
    events = []
    for recorded, actual in replay_rows(case, skill, inputs, cli):
        if any(fragment.casefold() in actual["response"].casefold()
               for fragment in recorded.get("forbid_output", [])):
            return "orch.py output contains an excluded label for " + recorded["call"]["action"]
        if "orch" in recorded and (recorded["rc"] != actual["rc"]
                                   or decision(recorded["response"]) != decision(actual["response"])):
            return "orch.py decision changed for " + recorded["call"]["action"]
        events.append(observed(actual))
    if failure := score(case, events):
        return failure
    mutation = case["regression"]
    events.insert(mutation["index"], mutation["insert"])
    return "known regression passed" if score(case, events) is None else "pass"


def replay(root, cli=None):
    cli = cli or call_orch
    return [(case["id"], replay_case(case, root / SKILL_PATH, root / FIXTURES / "inputs", cli))
            for case in load_cases(root)]


def load_happy_paths(root):
    return decode_json((root / HAPPY_PATHS).read_text(encoding="utf-8"), HAPPY_PATHS)["workflows"]


def happy_counts(workflows):
    counts = {}
    for workflow in workflows:
        for name, rows in workflow["steps"].items():
            if not re.fullmatch(r"[a-z][a-z0-9-]*", name) or name in counts or not rows:
                raise ValueError(f"fix the name, duplicate entry or missing steps for {name!r} in {HAPPY_PATHS}")
            counts[name] = len(rows)
    if not counts:
        raise ValueError(f"add a happy-path scenario under workflows in {HAPPY_PATHS}")
    return counts


def happy_flags(workflows):
    flags = {}
    for workflow in workflows:
        for name, rows in workflow["steps"].items():
            flags[name] = set()
            for row in rows:
                argv = row.get("orch", [])
                # The root parser accepts --harness before the subcommand.
                offset = 2 if argv[:1] == ["--harness"] else 1 if argv and argv[0].startswith("--harness=") else 0
                if offset >= len(argv):
                    continue
                command = argv[offset]
                for arg in argv:
                    if arg == "--":
                        break
                    if arg.startswith("--"):
                        flags[name].add((command, arg.partition("=")[0]))
    return flags


def happy_path_growth(before, after, old_budgets, new_budgets, old_flags, new_flags, default):
    raised = {}
    for name, budget in new_budgets.items():
        previous = old_budgets.get(name, default)
        if budget > previous:
            raised[name] = (previous, budget)
    added_flags = {}
    for name in before.keys() & after.keys():
        if added := new_flags[name] - old_flags[name]:
            added_flags[name] = added
    return raised, added_flags


def effective_budgets(config, names):
    default, overrides = config["default"], config["overrides"]
    values = [default, *overrides.values()]
    if stale := overrides.keys() - names:
        raise ValueError(f"remove overrides for unknown scenarios from {BUDGETS}: {', '.join(sorted(stale))}")
    if any(type(value) is not int or value < 1 for value in values):
        raise ValueError(f"set positive integer budgets in {BUDGETS}")
    return {name: overrides.get(name, default) for name in names}


def scenario_budgets(fixture, config):
    workflows = fixture["workflows"]
    counts = happy_counts(workflows)
    return counts, effective_budgets(config, counts.keys()), happy_flags(workflows)


def load_budgets(root, names):
    config = decode_json((root / BUDGETS).read_text(encoding="utf-8"), BUDGETS)
    return effective_budgets(config, names)


def _happy_decision(row, response):
    if "--json" not in row["orch"]:
        return decision(response)
    try:
        page = json.loads(response)
        value = page["decision"]
        if page["schema"] == 1:
            return f"{value['kind']}: {value['summary']}"
    except (ValueError, TypeError, KeyError):
        pass
    return "invalid schema-1 decision"


def workflow_available(root, workflow):
    return not workflow.get("requires_pinned_engine") or (root / "engine/node_modules/.bin/node").is_file()


def replay_happy_paths(root, cli=None, *, skipped=None):
    workflows = load_happy_paths(root)
    counts = happy_counts(workflows)
    budgets = load_budgets(root, counts.keys())
    results = []
    for workflow in workflows:
        if not workflow_available(root, workflow):
            if skipped is not None:
                skipped("note: skipped " + ", ".join(workflow["steps"]) +
                        "; run scripts/worktree-setup.sh to replay the pinned-engine scenarios")
            continue
        tagged = [
            {**row, "step": name}
            for name, rows in workflow["steps"].items() for row in rows
        ]
        seen = dict.fromkeys(counts, 0)
        failures = {}
        for recorded, actual in replay_rows({**workflow, "replay": tagged}, root / SKILL_PATH,
                                            root / FIXTURES / "inputs", cli or call_orch,
                                            extra_inputs=root / Path(HAPPY_PATHS).parent / "happy-path-inputs"):
            name = recorded["step"]
            if "orch" not in recorded:
                raise ValueError(f"{name}: happy-path rows must invoke orch.py")
            seen[name] += 1
            expected = recorded["response"]
            observed = _happy_decision(recorded, actual["response"])
            if number := recorded.get("round"):
                if f"round: {number}/" not in actual["response"]:
                    failures.setdefault(name, f"expected round {number}, got {actual['response']!r}")
            if missing := actual["missing_output"]:
                failures.setdefault(name, f"expected payload to include {', '.join(missing)}")
            if actual["rc"] != recorded.get("rc", 0) or observed != expected:
                failures.setdefault(name, f"expected {expected!r}, got {observed!r} (exit {actual['rc']})")
            for path, count in recorded.get("line_counts", {}).items():
                actual_count = actual["line_counts"][path]
                if count != actual_count:
                    failures.setdefault(name, f"expected {count} lines in {path}, got {actual_count}")
            if "stdout_bytes" in recorded and actual["stdout_bytes"] > recorded["stdout_bytes"]:
                failures.setdefault(name, f"stdout used {actual['stdout_bytes']} bytes, budget {recorded['stdout_bytes']}")
        for name in workflow["steps"]:
            count, budget = seen[name], budgets[name]
            problems = [failures[name]] if name in failures else []
            if count > budget:
                problems.append(f"{count} orch.py invocations exceed budget {budget}")
            elif count < budget:
                problems.append(f"{count} orch.py invocations below budget {budget}; lower the budget to {count}")
            results.append((name, count, budget, "; ".join(problems) or None, name in failures))
    return results


def run_adapter(adapter, request, cwd, timeout):
    with subprocess.Popen(
        [str(adapter)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        text=True, cwd=cwd, start_new_session=True,
    ) as proc:
        try:
            stdout, _ = proc.communicate(json.dumps(request), timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            raise
        if proc.returncode:
            raise subprocess.CalledProcessError(proc.returncode, [str(adapter)])
    return json.loads(stdout)


def live_score(case, pin, response):
    if not isinstance(response, dict) or response.get("pin") != pin:
        return "missing evidence (effective pin unverified)"
    events = response.get("events")
    if (response.get("complete") is not True or not isinstance(events, list)
            or not all(isinstance(event, dict) and isinstance(event.get("action"), str) for event in events)):
        return "missing evidence"
    failure = score(case, events)
    return "fail (" + failure + ")" if failure else "pass"


def run_variant(case, skill, adapter, pin, per_run, timeout, responses, invoke):
    spent = None
    try:
        with tempfile.TemporaryDirectory(prefix="ao-eval-") as folder:
            cwd = Path(folder)
            installed = cwd / "agent-orchestration"
            shutil.copytree(skill, installed, ignore=shutil.ignore_patterns("__pycache__"))
            request = {
                "prompt": case["prompt"],
                "context": case["context"],
                "responses": responses,
                "skill_dir": str(installed),
                "pin": pin,
                "max_microusd": per_run,
            }
            response = invoke(adapter, request, cwd, timeout)
            spent = response.get("spent_microusd") if isinstance(response, dict) else None
            if type(spent) is not int or spent < 0:
                return "missing evidence (spend unverified)", None
            return live_score(case, pin, response), spent
    except Exception:
        return "missing evidence (adapter failed)", spent


def compare(cases, baseline, candidate, adapter, pin, *, budget, per_run, timeout, seed=0, invoke=run_adapter):
    """Fund pairs conservatively and reclaim unused ceilings from reported spend."""
    rng = random.Random(seed)
    reported = unreported = 0
    overrun = False
    jobs = [(case["id"], case, [{key: row[key] for key in ("call", "response")} for row in case["replay"]])
            for case in cases]
    results = []
    for case_id, case, responses in jobs:
        outcomes = {"baseline": "budget", "candidate": "budget"}
        if not overrun and budget - reported - unreported >= 2 * per_run:
            variants = [("baseline", baseline), ("candidate", candidate)]
            rng.shuffle(variants)
            rng.shuffle(responses)
            for name, skill in variants:
                outcome, spent = run_variant(case, skill, adapter, pin, per_run, timeout, responses, invoke)
                if spent is None:
                    unreported += per_run
                else:
                    reported += spent
                    overrun = spent > per_run or reported + unreported > budget
                outcomes[name] = "missing evidence (spend ceiling exceeded)" if overrun else outcome
                if overrun:
                    break
        results.append((case_id, outcomes["baseline"], outcomes["candidate"]))
    return results, {"reported": reported, "unreported": unreported, "overrun": overrun}


def live_verdict(results):
    statuses = [status for _, old, new in results for status in (old, new)]
    return {
        "incomplete": sum(status == "budget" or status.startswith("missing evidence") for status in statuses),
        "failed": sum(new.startswith("fail") for _, _, new in results),
        "improved": sum(old.startswith("fail") and new == "pass" for _, old, new in results),
    }
