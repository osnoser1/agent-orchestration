"""Optional CI suite weight refresh for release pull requests."""

import json
import math
import statistics
from pathlib import Path
import sys

from .repo_common import VERSIONS_PATH, load_repo_tool
from .repo_versions import RELEASE_WEIGHTS, changed_paths, git_output


def _step(root, run, argv):
    rc, output = run(argv, root)
    if rc:
        raise ValueError(f"{argv[0]} failed: {output.strip()}")
    return output.strip()


DEFAULT_WEIGHT_THRESHOLD_SECONDS = 0.5
DEFAULT_WEIGHT_SHARDS = 24


def weight_max_load(weights, shards, test_ids=None):
    if not isinstance(weights, dict) or not weights or any(
        not isinstance(k, str) or type(v) not in (int, float) or not 0 <= v < math.inf
        for k, v in weights.items()
    ):
        raise ValueError("invalid suite weights")
    perf = load_repo_tool("performance")
    ids = set(weights) if test_ids is None else set(test_ids)
    assignments = perf.suite_assignments(weights, shards, test_ids=ids)
    recorded = {name: value for name, value in weights.items() if name in ids}
    modules = {}
    for name, value in recorded.items():
        modules.setdefault(name.rsplit(".", 2)[0], []).append(value)
    medians = {name: statistics.median(values) for name, values in modules.items()}
    fallback = statistics.median(recorded.values()) if recorded else perf.EMPTY_SUITE_TEST_SECONDS
    loads = [0.0] * shards
    for name, shard in assignments.items():
        estimate = (perf.BEHAVIOUR_CASE_SECONDS if name.startswith(perf.BEHAVIOUR_CASE_PREFIXES)
                    else medians.get(name.rsplit(".", 2)[0], fallback))
        loads[shard] += recorded.get(name, estimate)
    return max(loads)


def refresh_release_weights(checkout, run, state):
    """Best-effort refresh; leave the original file untouched on every skip."""
    path = Path(checkout, RELEASE_WEIGHTS)
    original = None
    try:
        original = path.read_bytes()
        settings = json.loads(Path(checkout, VERSIONS_PATH).read_text(encoding="utf-8")).get("release", {})
        threshold = settings.get("weight_threshold_seconds", DEFAULT_WEIGHT_THRESHOLD_SECONDS)
        shards = settings.get("weight_shards", DEFAULT_WEIGHT_SHARDS)
        if type(threshold) not in (int, float) or not 0 <= threshold < math.inf or type(shards) is not int or shards < 1:
            raise ValueError("invalid release weight threshold or shard count")
        old_weights = json.loads(original)
        runs = json.loads(_step(checkout, run, ["gh", "run", "list", "--repo", state["repo"],
            "--workflow", "validate.yml", "--event", "merge_group", "--status", "success", "--limit", "100",
            "--json", "databaseId,headSha"]))
        selected = None
        for candidate in runs:
            sha = candidate["headSha"]
            parents = json.loads(_step(checkout, run, ["gh", "api", f"repos/{state['repo']}/commits/{sha}",
                                                               "--jq", "[.parents[].sha]"]))
            if parents and parents[0] == state["head"]:
                selected = candidate["databaseId"]
                break
        if selected is None:
            raise ValueError("no green merge-group run found for the release base")
        _step(checkout, run, [sys.executable, "-I", "tools/performance.py", "--record-weights-from-ci", str(selected)])
        new_weights = json.loads(path.read_bytes())
        new = weight_max_load(new_weights, shards)
        old = weight_max_load(old_weights, shards, new_weights)
        if abs(new - old) <= threshold:
            raise ValueError(f"predicted max-shard change {new - old:+.2f}s is at or below {threshold:.2f}s")
        return f"Suite weights: predicted max-shard CPU {old:.2f}s → {new:.2f}s ({new - old:+.2f}s, {shards} shards; CI run {selected})."
    except Exception as exc:
        if original is not None:
            try:
                if path.read_bytes() != original:
                    path.write_bytes(original)
            except OSError:
                pass
        detail = str(exc).splitlines()
        state.get("out", print)(f"note: suite weights refresh skipped: {detail[0] if detail else type(exc).__name__}")
        return None


def release_weights_body(root, run, state, sha):
    try:
        if RELEASE_WEIGHTS not in changed_paths(root, state["head"], sha, run):
            return ""
        settings = json.loads(git_output(root, run, "show", f"{state['head']}:{VERSIONS_PATH}")).get("release", {})
        shards = settings.get("weight_shards", DEFAULT_WEIGHT_SHARDS)
        old_weights = json.loads(git_output(root, run, "show", f"{state['head']}:{RELEASE_WEIGHTS}"))
        new_weights = json.loads(git_output(root, run, "show", f"{sha}:{RELEASE_WEIGHTS}"))
        old = weight_max_load(old_weights, shards, new_weights)
        new = weight_max_load(new_weights, shards)
        return f"Suite weights: predicted max-shard CPU {old:.2f}s → {new:.2f}s ({new - old:+.2f}s, {shards} shards)."
    except Exception as exc:
        state.get("out", print)(f"note: suite weights report unavailable: {exc}")
        return ""
