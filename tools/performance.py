"""Offline CLI timings and a profiled unittest budget for repo.py perf.

Refresh test weights from the repository root with:
    python3 -I tools/performance.py --record-weights-from-ci RUN_ID
The --record-weights fallback records local CPU seconds; do not commit those as CI weights.
"""

import io
import json
import math
import os
from pathlib import Path
import shlex
import shutil
import statistics
import subprocess
import sys
import tempfile
from time import perf_counter, process_time
import unittest
from zipfile import ZipFile

try:
    from resource import RUSAGE_CHILDREN, getrusage
except ImportError:
    getrusage = None


def suite_cpu():
    """Measure this interpreter and any reaped subprocesses where supported."""
    cpu = process_time()
    if getrusage is not None:
        children = getrusage(RUSAGE_CHILDREN)
        cpu += children.ru_utime + children.ru_stime
    return cpu


NOW = "2026-11-20T21:00:00Z"
AVAILABLE = "codex:gpt-6.2-sol,claudeAgent:claude-opus-5-5"
LARGE_LEDGER_SELECT = "select (large ledger)"
ACTIVE_LEDGER_SELECT = "select (active ledger growth)"
LEDGER_SELECT_COMMANDS = (LARGE_LEDGER_SELECT, ACTIVE_LEDGER_SELECT)
LARGE_LEDGER_BUDGET_MS = 300
LEDGER_USAGE_ROW = json.dumps({
    "event": "usage", "role": "implementer", "source": "manual", "run_key": "<run-key>",
    "observed_at": NOW, "model": "gpt-6.2-sol",
    "usage": {"input_tokens": {"value": 300}, "output_tokens": {"value": 30}},
}, separators=(",", ":")) + "\n"


def commands():
    """Commands with a fixed clock and fresh fixtures apart from the warmed ledger."""
    clock = ["--now", NOW]
    assets = ["--assets", "quota.yaml"]
    select = ["select", "--complexity", "standard", "--risk", "low", "--available", AVAILABLE, *assets, *clock]
    return {
        "--help": ["--help"],
        "select": select,
        LARGE_LEDGER_SELECT: select,
        ACTIVE_LEDGER_SELECT: select,
        "board": ["board", "--plans-dir", ".", *assets, *clock],
        "item": ["item", "plan-items.md", "B", "--state", "queued", *clock],
        "item sync": ["item", "sync", "plan-items.md", *clock],
        "tick": ["tick", "worker.threads.json", *clock],
        "report": ["report", "--ledger", "ledger.jsonl", "--event", "perf-event", "--kind", "update", *clock],
        "land-check": ["land-check", "--ref", "PR-37", "--risk", "low", "--available", AVAILABLE,
                       "--assets", "quota-land.yaml", *clock],
        "plan-check": ["plan-check", "plan-bounded.md"],
        "check": ["check", *assets, "--available", AVAILABLE, *clock],
    }


SKILL_PATH = "skills/agent-orchestration"
ENTRY = Path(SKILL_PATH) / "scripts/orch.py"
DEFAULT_BASE = "origin/main"
CI_WEIGHT_REFRESH = ("after a full validate run, refresh weights with python3 -I tools/performance.py "
                     "--record-weights-from-ci <run-id of a green full validate run for this commit>")


def measure_sample(orch, inputs, name, argv, *, engine=None):
    with tempfile.TemporaryDirectory(prefix="ao-perf-") as tmp:
        work = Path(tmp) / "work"
        shutil.copytree(inputs, work)
        for path in work.glob("*.md"):
            os.utime(path, (1795204800, 1795204800))
        home = Path(tmp) / "home"
        git_path = landing_fixture(work, home) if name == "land-check" else ""
        return measure_cli(orch, work, home, name, argv, path=git_path, engine=engine)


def landing_fixture(work, home):
    """Give landing a local origin whose main stays behind the work branch, and only Git on PATH."""
    git = shutil.which("git")
    if not git:
        raise ValueError("land-check benchmark requires Git")
    bin_dir = home.parent / "bin"
    bin_dir.mkdir()
    (bin_dir / "git").symlink_to(git)
    home.mkdir()
    env = {"HOME": str(home), "XDG_CONFIG_HOME": str(home), "GIT_CONFIG_NOSYSTEM": "1"}
    for args in (
        ("-c", "init.defaultBranch=main", "init", "--quiet", "--template="),
        ("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
         "commit", "--quiet", "--allow-empty", "-m", "Target"),
        ("remote", "add", "origin", str(work)),
        ("update-ref", "refs/remotes/origin/main", "HEAD"),
        ("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main"), ("switch", "--quiet", "-c", "work"),
        ("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
         "commit", "--quiet", "--allow-empty", "-m", "Change"),
    ):
        subprocess.run([git, *args], cwd=work, env=env, check=True, capture_output=True, timeout=30)
    return str(bin_dir)


def measure_cli(orch, work, home, name, argv, *, path="", engine=None):
    home = str(home)
    env = {
        "HOME": home, "USERPROFILE": home, "XDG_CONFIG_HOME": home,
        "AGENT_ORCHESTRATION_ASSETS": str(work / "quota.yaml"),
        "CLAUDE_CONFIG_DIR": home, "CODEX_HOME": home, "LANG": "C.UTF-8", "NO_COLOR": "1",
        # No forge/probe executables, shared Git config, or credentials.
        "PATH": path, "GIT_CONFIG_NOSYSTEM": "1",
    }
    if engine:
        env["AO_ENGINE"] = engine
    python = [sys.executable, "-I", *(["-S"] if name == "hook" else [])]
    started = perf_counter()
    done = subprocess.run([*python, str(orch), *argv], cwd=work, env=env, input=b"{}" if name == "hook" else None,
                          capture_output=True, timeout=30)
    elapsed = (perf_counter() - started) * 1000
    if done.returncode:
        detail = (done.stderr or done.stdout).decode(errors="replace").strip().splitlines()
        raise ValueError(f"{name} exited {done.returncode}: {(detail or ['no output'])[-1][:180]}")
    return elapsed


def _usage_fixture_rows(first, count):
    return "".join(LEDGER_USAGE_ROW.replace("<run-key>", f"{key:064x}") for key in range(first, first + count))


def write_large_ledger(root, *, archived=True):
    """Create a 200k-row ledger with 98.5% usage rows."""
    segments = (("ledger.jsonl.archive-0000000000000001", 960), ("ledger.jsonl", 40)) if archived else (("ledger.jsonl", 1000),)
    root.mkdir()
    (root / "quota.yaml").write_text("preferences: {}\n", encoding="utf-8")
    usage_index = 0
    for segment, attempts in segments:
        with (root / segment).open("w", encoding="utf-8") as stream:
            for item in range(attempts):
                stream.write(_usage_fixture_rows(usage_index, 197))
                usage_index += 197
                common = {"ref": f"item-{item}", "repo": "example", "ts": NOW}
                rework = item % 5 == 0
                provider, model, effort = (("claudeAgent", "claude-opus-5-5", "medium") if item % 5 == 1 else
                                           ("codex", "gpt-6.2-sol", "low"))
                for row in (
                    {"event": "select", "provider": provider, "model": model, "effort": effort,
                     "complexity": "standard", "risk": "low"},
                    {"event": "review-round", "run_id": f"review-{item}", "implementer": model,
                     "result": "findings" if rework else "clean"},
                    {"event": "complete", "outcome": "rework" if rework else "ok"},
                ):
                    stream.write(json.dumps({**common, **row}) + "\n")


def append_ledger_usage(root):
    with (root / "ledger.jsonl").open("a", encoding="utf-8") as stream:
        stream.write(_usage_fixture_rows(197_000, 2000))


def measure(root, runs, base=None, *, sample=measure_sample, candidate=None):
    matrix = commands()
    inputs = root / "tests/fixtures/golden/input"
    candidate = candidate or root
    trees = [base, candidate] if base is not None else [candidate]
    samples = {tree: {name: [] for name in matrix} for tree in trees}
    with tempfile.TemporaryDirectory(prefix="ao-perf-ledger-") as tmp:
        ledger_work = {}
        for name in LEDGER_SELECT_COMMANDS:
            if name in matrix:
                for index, tree in enumerate(trees):
                    work = ledger_work[tree, name] = Path(tmp) / f"{name}-{index}"
                    write_large_ledger(work, archived=name == LARGE_LEDGER_SELECT)
        for round_index in range(runs + 1):
            order = trees if round_index % 2 == 0 else trees[::-1]
            for name, argv in matrix.items():
                for tree in order:
                    if name in LEDGER_SELECT_COMMANDS:
                        work = ledger_work[tree, name]
                        if round_index and name == ACTIVE_LEDGER_SELECT:
                            append_ledger_usage(work)
                        elapsed = measure_cli(tree / ENTRY, work, work / "home", name, argv)
                    else:
                        elapsed = sample(tree / ENTRY, inputs, name, argv)
                    if round_index:
                        samples[tree][name].append(elapsed)
    medians = {tree: {name: round(statistics.median(values), 1) for name, values in rows.items()}
               for tree, rows in samples.items()}
    return medians[candidate], medians.get(base)


def resolve_base(root, explicit):
    ref = explicit or DEFAULT_BASE
    try:
        result = subprocess.run(["git", "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}"],
                                cwd=root, capture_output=True, text=True, timeout=30)
    except FileNotFoundError:
        if explicit is None:
            return None
        raise
    if result.returncode == 0:
        return result.stdout.strip()
    if explicit is not None:
        raise ValueError(f"cannot resolve benchmark base {ref!r}")
    return None


def export_base(root, commit, destination):
    archive = subprocess.run(["git", "archive", "--format=zip", commit, "--", SKILL_PATH],
                             cwd=root, check=True, capture_output=True, timeout=30)
    with ZipFile(io.BytesIO(archive.stdout)) as source:
        source.extractall(destination)


def measure_against(root, runs, commit, *, benchmark=measure, candidate_commit=None):
    with tempfile.TemporaryDirectory(prefix="ao-perf-base-") as tmp:
        base = Path(tmp, "base")
        export_base(root, commit, base)
        if candidate_commit:
            candidate = Path(tmp, "candidate")
            export_base(root, candidate_commit, candidate)
            return benchmark(root, runs, base, candidate=candidate)
        return benchmark(root, runs, base)


def latency_delta(value, reference):
    delta = value - reference
    return f"{delta:+.1f} ms ({100 * delta / reference:+.1f}%)" if reference else f"{delta:+.1f} ms"


def release_delta_rows(measured, baseline):
    yield "| CLI command | Previous median | Release median | Delta |"
    yield "| --- | ---: | ---: | ---: |"
    for name, value in measured.items():
        reference = baseline[name]
        yield f"| `{name}` | {reference:.1f} ms | {value:.1f} ms | {latency_delta(value, reference)} |"


def load_baseline(path):
    baseline = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(baseline, dict) or baseline.keys() != commands().keys() or any(
        type(value) not in (int, float) or not 0 < value < math.inf for value in baseline.values()
    ):
        raise ValueError("baseline needs one positive median per command")
    return baseline


def command_budget(name, absolute):
    return LARGE_LEDGER_BUDGET_MS if name in LEDGER_SELECT_COMMANDS else absolute


def compare(measured, baseline, tolerance, absolute, out, *, noise=0):
    failed = False
    for name, value in measured.items():
        reference = baseline[name]
        budget = command_budget(name, absolute)
        # A base within noise of the budget must not turn jitter into a failure; only a regression beyond noise fails.
        cap = reference + noise if budget - noise < reference <= budget + noise else budget
        limit = min(reference + max(reference * tolerance / 100, noise), cap)
        slower = value > limit
        failed |= slower
        out(f"{name}: {value:.1f} ms (baseline {reference:.1f}, delta {latency_delta(value, reference)}, limit {limit:.1f}) {'FAIL' if slower else 'ok'}")
        if not slower and value > budget:
            out(f"advisory: {name} is over its {budget:.0f} ms budget while its base ({reference:.1f} ms) is within noise of it; fix its latency separately")
    return failed


def perf_command(root, *options):
    command = ["python3", "tools/repo.py", "perf", *options]
    if Path(root).resolve() != Path(__file__).resolve().parents[1]:
        command.extend(("--root", os.fspath(root)))
    return shlex.join(command)


def benchmark_retry(args):
    options = ["--runs", str(args.runs), "--tolerance-percent", str(args.tolerance_percent),
               "--absolute-ms", str(args.absolute_ms), "--noise-ms", str(args.noise_ms)]
    for flag, value in (("--base", args.base), ("--baseline", args.baseline)):
        if value is not None:
            options.append(f"{flag}={value}")
    if getattr(args, "hybrid_margin_ms", 2) != 2:
        options.extend(["--hybrid-margin-ms", str(args.hybrid_margin_ms)])
    if args.record_baseline:
        options.append("--record-baseline")
    return perf_command(args.root, *options)


def rerun_action(out, prefix, command):
    line = f"{prefix} and rerun {command}"
    if len(line) <= 350:
        out(line)
    else:
        out(f"rerun: {command}")
        out(f"{prefix} and run the command above")


def paired(root, runs, margin, out, sample=measure_sample):
    matrix = commands()
    matrix["hook"] = ["hook", "probe"]
    failed = False
    for name in ("select", "land-check", "--help", "hook"):
        times = {"python": [], "hybrid": []}
        for index in range(runs + 1):
            for mode in times if index % 2 == 0 else reversed(times):
                value = sample(root / ENTRY, root / "tests/fixtures/golden/input", name, matrix[name], engine=mode)
                if index:
                    times[mode].append(value)
        direct, hybrid = map(statistics.median, times.values())
        delta = hybrid - direct
        failed |= delta > margin
        out(f"{name}: Python {direct:.2f} ms, hybrid {hybrid:.2f} ms ({delta:+.2f} ms, "
            f"limit +{margin:g} ms) {'FAIL' if delta > margin else 'ok'}")
    return failed


def engine_costs(root, runs, out):
    engine = root / "engine"
    node = engine / "node_modules/.bin/node"
    if not node.is_file():
        out("note: run scripts/worktree-setup.sh for proxy and TS query timings")
        return
    entry = [node, engine / "src/cli.ts"]
    with tempfile.TemporaryDirectory() as home:
        env = {"HOME": home, "PATH": str(Path(sys.executable).parent), "LANG": "C.UTF-8"}
        for label, args, data in (("direct", [sys.executable, "-I", root / ENTRY, "severity"], b""),
                                  ("explicit proxy", [*entry, "severity"], b""),
                                  ("TS query", entry, b'{"event":"ReviewRoundRecorded","run_id":"r","result":"clean"}\n{"end":1}\n')):
            samples = []
            for index in range(runs + 1):
                start = perf_counter()
                subprocess.run(args, cwd=home, env={**env, "AO_INTERNAL_STREAM": "reviews"} if data else env,
                               input=data, capture_output=True, check=True, timeout=30)
                if index:
                    samples.append((perf_counter() - start) * 1000)
            out(f"{label} median: {statistics.median(samples):.2f} ms")


def _hook_budget(root, out):
    # Calibrate both subprocesses in the same session. Allow 2 ms for CI scheduling noise.
    commands = ([sys.executable, "-S", "-c", "pass"], [sys.executable, "-S", str(root / ENTRY), "hook", "probe"])
    with tempfile.TemporaryDirectory(prefix="ao-perf-hook-") as home:
        env = {"HOME": home, "USERPROFILE": home, "XDG_CONFIG_HOME": home, "LANG": "C.UTF-8"}
        for _ in range(2):
            samples = ([], [])
            for index in range(12):
                for slot in (0, 1) if index % 2 == 0 else (1, 0):
                    start = perf_counter()
                    subprocess.run(commands[slot], input=b"{}", cwd=home, env=env,
                                   capture_output=True, check=True, timeout=5)
                    if index:
                        samples[slot].append((perf_counter() - start) * 1000)
            floor, hook = map(statistics.median, samples)
            if hook <= 3 * floor + 2:
                break
    failed = hook > 3 * floor + 2
    out(f"hook probe: {hook:.1f} ms (Python -S floor {floor:.1f} ms, limit {3 * floor + 2:.1f} ms) "
        f"{'FAIL' if failed else 'ok'}")
    return failed


def run(args, out, *, benchmark=measure, suite=None):
    try:
        if args.base is not None and (args.suite or args.record_baseline):
            raise ValueError("--base is only for latency comparisons")
        if args.suite:
            if not math.isfinite(args.suite_seconds) or args.suite_seconds <= 0:
                raise ValueError("--suite-seconds must be positive and finite")
            if args.missing_weight_warning < 0:
                raise ValueError("--missing-weight-warning must be nonnegative")
            index, count = shard_spec(args.shard)
            run = suite or (lambda root: run_suite(root, index, count, full=args.full))
            return report_suite(args.root, args.suite_seconds, out, run, shard=args.shard,
                                missing_weight_warning=args.missing_weight_warning)
        if args.runs < 1:
            raise ValueError("--runs must be positive")
        if not math.isfinite(args.tolerance_percent) or args.tolerance_percent < 0:
            raise ValueError("--tolerance-percent must be nonnegative and finite")
        if not math.isfinite(args.absolute_ms) or args.absolute_ms <= 0:
            raise ValueError("--absolute-ms must be positive and finite")
        if not math.isfinite(args.noise_ms) or args.noise_ms < 0:
            raise ValueError("--noise-ms must be nonnegative and finite")
        margin = getattr(args, "hybrid_margin_ms", 2)
        if not math.isfinite(margin) or margin < 0:
            raise ValueError("--hybrid-margin-ms must be nonnegative and finite")
        root = Path(args.root).resolve()
        path = root / (args.baseline or "tools/perf-baseline.json")
        if args.record_baseline:
            measured, _ = benchmark(root, args.runs)
            if any(value > command_budget(name, args.absolute_ms) for name, value in measured.items()):
                compare(measured, measured, 0, args.absolute_ms, out)
                out("action: reduce latency below the absolute budget before recording the baseline")
                return 1
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as output:
                tmp = Path(output.name)
                try:
                    json.dump(measured, output, indent=2)
                    output.write("\n")
                    output.close()
                    tmp.replace(path)
                finally:
                    if tmp.exists():
                        tmp.unlink()
            compare(measured, measured, 0, args.absolute_ms, out)
            out("action: review and commit the recorded baseline")
            return 0
        commit = resolve_base(root, args.base) if args.baseline is None else None
        if commit:
            measured, baseline = measure_against(root, args.runs, commit, benchmark=benchmark)
            source = f"base {commit[:12]}"
        else:
            baseline = load_baseline(path)
            measured, _ = benchmark(root, args.runs)
            source = "baseline file"
        failed = compare(measured, baseline, args.tolerance_percent, args.absolute_ms, out, noise=args.noise_ms)
        if benchmark is measure:
            failed |= _hook_budget(root, out)
            failed |= paired(root, args.runs, margin, out)
            engine_costs(root, args.runs, out)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        out(f"error: perf: {str(exc).splitlines()[0][:250]}")
        prefix = "error: 1 problem(s); action: correct the benchmark inputs"
        command = (perf_command(args.root, "--suite", "--shard", args.shard, "--suite-seconds",
                                str(args.suite_seconds), "--missing-weight-warning", str(args.missing_weight_warning),
                                "--full") if args.suite else benchmark_retry(args))
        rerun_action(out, prefix, command)
        return 1
    if failed:
        rerun_action(out, f"action: investigate the commands over budget ({source})", benchmark_retry(args))
    else:
        out(f"action: paste this summary in the PR body ({source})")
    return int(failed)


def report_suite(root, budget, out, run, *, shard="1/1", missing_weight_warning=20):
    started = perf_counter()
    result = run(root)
    wall = perf_counter() - started
    if os.environ.get("AO_SUITE_CI_TIMINGS") == "1" and "timings" in result:
        out("suite-weights-json: " + json.dumps(result["timings"], sort_keys=True, separators=(",", ":")))
    cpu = result["cpu"]
    metric = result["metric"]
    child_cpu = metric == "suite CPU"
    budget_metric = "CPU" if child_cpu else "wall"
    failed = (cpu if child_cpu else wall) >= budget
    test_cpu = result["test_cpu"]
    outside_cpu = cpu - test_cpu
    out(f"suite: {result['count']} tests, {wall:.2f} s wall, {cpu:.2f} s {metric} "
        f"({wall - cpu:.2f} s wall minus CPU), {budget:g} s {budget_metric} budget")
    if "missing_weights" in result:
        missing = result["missing_weights"]
        out(f"weights: {missing} of {result['discovered']} discovered tests have no recorded weight")
        if missing > missing_weight_warning:
            out(f"warning: {CI_WEIGHT_REFRESH}")
    if "timings" in result:
        try:
            weights = json.loads((Path(root) / "tools/suite-weights.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            weights = {}
        if not isinstance(weights, dict):
            weights = {}
        for name, cpu_time in sorted(result["timings"].items()):
            weight = weights.get(name)
            recorded = type(weight) in (int, float)
            if cpu_time > (max(3 * weight, weight + 10) if recorded else 10):
                label = f"weight {weight:.2f} s" if recorded else "unweighted"
                out(f"warning: {name} used {cpu_time:.2f} s CPU ({label}); investigate the test or {CI_WEIGHT_REFRESH}")
    out(f"CPU breakdown: {test_cpu:.2f} s in tests, {outside_cpu:.2f} s outside tests")
    slowest = result["slow_cpu"] if failed and child_cpu else result["slow_wall"]
    for elapsed, measured_cpu, name in slowest:
        out(f"slow: {elapsed:.2f} s wall, {measured_cpu:.2f} s {metric} {name}")
    if failed:
        names = slowest[0][2] if slowest else "suite discovery and fixtures"
        setup = None
        if child_cpu and outside_cpu >= test_cpu:
            fixtures = result["fixtures"]
            if fixtures and fixtures[0][0] >= outside_cpu / 2:
                setup = fixtures[0][1]
                names = f"{setup} ({fixtures[0][0]:.2f} s CPU outside tests)"
            else:
                names = "suite discovery, fixtures, and runner overhead"
        detail = "" if child_cpu else " (child CPU unavailable)"
        prefix = f"action: {budget_metric} budget exceeded{detail}; investigate "
        command = perf_command(root, "--suite", "--shard", shard, "--suite-seconds", str(budget),
                               "--missing-weight-warning", str(missing_weight_warning))
        suffix = f" and rerun {command}"
        if len(prefix) + len(names) + len(suffix) > 350:
            if setup:
                out(f"setup: {setup}")
                names = "the setup above"
            else:
                names = "the slow tests above"
        rerun_action(out, f"{prefix}{names}", command)
    elif wall >= budget:
        out("action: suite within CPU budget (wall time exceeded the threshold; wait does not fail the budget)")
    else:
        detail = "" if child_cpu else " (child CPU unavailable)"
        out(f"action: suite within {budget_metric} budget{detail}")
    return int(failed)


class TimedResult(unittest.TextTestResult):
    def __init__(self, *args):
        super().__init__(*args)
        self.timings = []

    def startTest(self, test):
        super().startTest(test)
        self.started = perf_counter(), suite_cpu()

    def stopTest(self, test):
        wall, cpu = self.started
        self.timings.append((perf_counter() - wall, suite_cpu() - cpu, test.id()))
        super().stopTest(test)


def shard_spec(value):
    index, separator, count = value.partition("/")
    if separator and index.isascii() and index.isdecimal() and count.isascii() and count.isdecimal():
        first, total = int(index), int(count)
        if 1 <= first <= total:
            return first, total
    raise ValueError("--shard needs INDEX/COUNT with 1 <= INDEX <= COUNT")


def test_cases(suite):
    for test in suite:
        if isinstance(test, unittest.TestSuite):
            yield from test_cases(test)
        else:
            yield test


class ProfiledSuite(unittest.TestSuite):
    """Time unittest's shared fixture transitions separately from individual tests."""

    def __init__(self, tests):
        super().__init__(tests)
        self.fixtures = []

    def _handleModuleFixture(self, test, result):
        module = type(test).__module__
        previous = self._get_previous_module(result)
        if module == previous:
            return
        label = f"module setup {module}"
        if previous:
            label += f" and teardown {previous}"
        started = suite_cpu()
        super()._handleModuleFixture(test, result)
        self.fixtures.append((suite_cpu() - started, label))

    def _handleClassSetUp(self, test, result):
        cls = type(test)
        if cls == result._previousTestClass:
            return
        started = suite_cpu()
        super()._handleClassSetUp(test, result)
        self.fixtures.append((suite_cpu() - started, f"class setup {cls.__module__}.{cls.__qualname__}"))


BEHAVIOUR_CASE_SECONDS = 4.0
BEHAVIOUR_CASE_PREFIXES = (
    "test_repo_output_contract.RepoContract.test_behaviour_case_",
    "test_repo_output_contract.RepoContract.test_behaviour_workflow_",
)
EMPTY_SUITE_TEST_SECONDS = 0.01


def suite_assignments(weights, count, *, test_ids=None):
    """Place recorded tests by descending cost, then unweighted tests by ID."""
    test_ids = weights.keys() if test_ids is None else set(test_ids)
    recorded = {name: weight for name, weight in weights.items() if name in test_ids}
    ordered = sorted(recorded.items(), key=lambda item: (-item[1], item[0]))
    missing = sorted(test_ids - recorded.keys())
    if missing:
        module_weights = {}
        for name, weight in recorded.items():
            module = name.rsplit(".", 2)[0]
            module_weights.setdefault(module, []).append(weight)
        medians = {module: statistics.median(values) for module, values in module_weights.items()}
        fallback = statistics.median(recorded.values()) if recorded else EMPTY_SUITE_TEST_SECONDS
        ordered.extend((name, BEHAVIOUR_CASE_SECONDS if name.startswith(BEHAVIOUR_CASE_PREFIXES)
                        else medians.get(name.rsplit(".", 2)[0], fallback)) for name in missing)

    loads = [0.0] * count
    assignments = {}
    for name, weight in ordered:
        shard = min(range(count), key=lambda i: (loads[i], i))
        assignments[name] = shard
        loads[shard] += weight
    return assignments


def suite_shard(suite, index, count):
    if count == 1:
        return ProfiledSuite(test_cases(suite))
    weights = json.loads(Path(__file__).with_name("suite-weights.json").read_text(encoding="utf-8"))
    cases = [(test.id(), test) for test in test_cases(suite)]
    assignments = suite_assignments(weights, count, test_ids=(name for name, _ in cases))
    return ProfiledSuite(test for name, test in cases if assignments[name] == index - 1)


def run_suite(root, index, count, *, full=False):
    # A distinct interpreter includes discovery, import and shutdown costs for this shard.
    argv = [sys.executable, "-I", __file__, str(index), str(count)]
    env = dict(os.environ)
    env.pop("AO_SUITE_CI_TIMINGS", None)
    result = subprocess.run(argv, cwd=root, capture_output=True, text=True, env=env)
    if result.returncode:
        if full:
            print(result.stderr, file=sys.stderr, end="")
        raise ValueError("unit tests failed")
    return json.loads(result.stdout)


def unweighted_count(test_ids, weights_path):
    # A missing or unreadable weights file must not block --record-weights from rewriting it.
    try:
        weights = json.loads(weights_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        weights = {}
    return sum(test_id not in weights for test_id in test_ids)


def profile_suite(index, count, weights_path=None):
    import contextlib

    cpu = suite_cpu()
    stream = io.StringIO()
    with contextlib.redirect_stdout(stream):
        discovered = unittest.defaultTestLoader.discover("tests")
        cases = list(test_cases(discovered))
        missing_weights = unweighted_count(
            (case.id() for case in cases), Path(__file__).with_name("suite-weights.json"))
        suite = suite_shard(discovered, index, count)
        result = unittest.TextTestRunner(stream=stream, resultclass=TimedResult).run(suite)
    if not result.wasSuccessful():
        print(stream.getvalue(), file=sys.stderr)
        return 1
    if weights_path is not None:
        weights = {name: round(cpu, 6) for _, cpu, name in result.timings}
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=weights_path.parent,
                                         delete=False) as output:
            tmp = Path(output.name)
            try:
                json.dump(weights, output, indent=2, sort_keys=True)
                output.write("\n")
                output.close()
                tmp.replace(weights_path)
            finally:
                if tmp.exists():
                    tmp.unlink()
    print(json.dumps({
        "timings": {name: round(cpu, 6) for _, cpu, name in result.timings},
        "cpu": suite_cpu() - cpu,
        "metric": "suite CPU" if getrusage is not None else "parent CPU",
        "count": result.testsRun,
        "discovered": len(cases),
        "missing_weights": missing_weights,
        "test_cpu": sum(cpu for _, cpu, _ in result.timings),
        "fixtures": sorted(suite.fixtures, reverse=True),
        "slow_wall": sorted(result.timings, reverse=True)[:5],
        "slow_cpu": sorted(result.timings, key=lambda timing: timing[1], reverse=True)[:5],
    }))
    return 0


def _ledger_module(tree):
    from importlib.util import module_from_spec, spec_from_file_location

    spec = spec_from_file_location("bench_orch", tree / ENTRY)
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _timed(call):
    start = perf_counter()
    value = call()
    return value, (perf_counter() - start) * 1000


def _distribution(times, factor):
    median, p95 = statistics.median(times), sorted(times)[math.ceil(len(times)*0.95)-1]
    return dict(raw_ms=[median, p95], calibrated_ms=[median*factor, p95*factor])


def _ledger_rounds(stores, kind, count, factor):
    import random

    rng = random.Random(601)
    samples = {name: [] for name in stores}
    for i in range(-3, 31):
        ref = str(rng.choice([0, count//2, count-1, count]))
        ids = [rng.randrange(count) for _ in range(49)]
        batch = [(dict(event="usage", role="unknown", run_key=str(k)), False) for k in [*ids, ids[0]]]
        expected = None
        for name in stores if i % 2 else reversed(stores):
            store = stores[name]
            if kind == "ref":
                value, ms = _timed(lambda store=store, ref=ref: list(store.query_ref(ref)))
                if len(value) != int(int(ref) < count):
                    raise AssertionError("incorrect ref result")
            else:
                value, ms = _timed(lambda store=store, batch=batch: store.append_usage(batch, count, NOW))
                if value != (0, 50, 0, 0, 0, False):
                    raise AssertionError("incorrect usage result")
            if expected is not None and value != expected:
                raise AssertionError(f"{name} differs on {kind} round {i}")
            expected = value
            if i >= 0:
                samples[name].append(ms)
    return {k: _distribution(v, factor) for k, v in samples.items()}


def _ledger_fixture(root, old, current, binary, kind, count, factor):
    from types import SimpleNamespace
    from unittest.mock import patch

    path, assets = root / "ledger", root / "assets.yaml"
    assets.write_text("preferences:\n  runtime:\n    engine: hybrid\n  ledger:\n    index_timeout_ms: 300000\n")
    with path.open("w") as stream:
        for i in range(count):
            row = dict(event="select", ref=str(i), repo=str(i % 30)) if kind == "ref" else dict(event="usage", run_key=str(i))
            stream.write(json.dumps(row, separators=(",", ":")) + "\n")
    ledger = current._ledger
    stores = {"release": old._ledger.backend(path), "disabled": ledger.backend(path)}
    with patch.object(ledger, "WRITES_ENABLED", True), ledger.command_settings(
            current, SimpleNamespace(assets=str(assets)), native_entry=binary):
        native = stores["native"] = ledger.backend(path)
        projection = native.projection()
        if not projection or not projection.native:
            raise ValueError("Supply the absolute path of a trusted native build")
        _, cold = _timed(lambda: list(native.query_ref("0")))
        if projection.hits != 1:
            raise AssertionError(projection.warning)
        result = _ledger_rounds(stores, kind, count, factor)
        if projection.hits != 35 or projection.warning:
            raise AssertionError("scanner fallback in native sample")
        print(json.dumps(dict(kind=kind, rows=count, cold_ms=[cold, cold*factor], samples=result,
                              bytes=sum(p.stat().st_size for p in root.rglob("*") if p.is_file()))), flush=True)


def ledger_benchmark(binary, tag, count=2_000_000):
    import platform
    from unittest.mock import patch

    tree = Path(__file__).resolve().parents[1]
    with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, HOME=tmp, AO_ENGINE="", AO_NATIVE="",
                                                          AO_LEDGER_INDEX="", XDG_STATE_HOME=tmp+"/state"):
        root = Path(tmp)
        export_base(tree, tag, root)
        old, current = _ledger_module(root), _ledger_module(tree)
        floor, sync = [], []
        with (root / "sync").open("wb", buffering=0) as out:
            for _ in range(31):
                floor.append(_timed(lambda: subprocess.run([sys.executable, "-S", "-c", "pass"], check=True))[1])
                out.write(b"x")
                sync.append(_timed(lambda: os.fsync(out.fileno()))[1])
        factor = 5.11 / statistics.median(floor)
        print(json.dumps(dict(platform=platform.platform(), load=os.getloadavg(), python=sys.version, tag=tag,
                              floor=_distribution(floor, factor), fsync=_distribution(sync, factor))), flush=True)
        for kind in ("usage", "ref"):
            with tempfile.TemporaryDirectory(dir=tmp) as work:
                os.environ["XDG_CACHE_HOME"] = work + "/cache"
                _ledger_fixture(Path(work), old, current, Path(binary).resolve(), kind, count, factor)


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "--ledger-index":
        ledger_benchmark(sys.argv[2], sys.argv[3])
        sys.exit(0)
    if len(sys.argv) == 3 and sys.argv[1] == "--record-weights-from-ci":
        import importlib.util
        spec = importlib.util.spec_from_file_location("ci_weights", Path(__file__).with_name("ci_weights.py"))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        try:
            count = module.refresh(sys.argv[2], Path(__file__).with_name("suite-weights.json"),
                            lambda: (case.id() for case in test_cases(unittest.defaultTestLoader.discover("tests"))))
        except (ValueError, OSError, subprocess.SubprocessError) as exc:
            sys.exit(f"error: cannot refresh weights: {exc}")
        print(f"recorded {count} CI test weights; review tools/suite-weights.json")
        sys.exit(0)
    if sys.argv[1:] == ["--list-tests"]:
        print(json.dumps([case.id() for case in test_cases(unittest.defaultTestLoader.discover("tests"))]))
        sys.exit(0)
    if sys.argv[1:] == ["--record-weights"]:
        sys.exit(profile_suite(1, 1, Path(__file__).with_name("suite-weights.json")))
    sys.exit(profile_suite(*map(int, sys.argv[1:])))
