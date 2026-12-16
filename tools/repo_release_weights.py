"""Optional CI suite weight refresh for release pull requests."""

import json
import math
from pathlib import Path
import re
import sys

from . import suite_weights
from .repo_common import VERSIONS_PATH
from .repo_versions import RELEASE_WEIGHTS, changed_paths, git_output
from .unit_shards import shard_count


def _step(root, run, argv):
    rc, output = run(argv, root)
    if rc:
        raise ValueError(f"{argv[0]} failed: {output.strip()}")
    return output.strip()


DEFAULT_WEIGHT_THRESHOLD_SECONDS = 0.5
WEIGHTS_RUN_TRAILER = "Weights-Run"


def release_shards(policy, weights, test_ids=None):
    release = policy.get("release", {})
    if "weight_shards" in release:
        shards = release["weight_shards"]
        if type(shards) is not int or shards < 1:
            raise ValueError("invalid release weight shard count")
        return shards
    return shard_count(release_estimates(policy, weights, test_ids), policy.get("unit_shards", {}))


def release_estimates(policy, weights, test_ids=None):
    suite_weights.weight_total(weights)
    default = suite_weights.unweighted_default(policy.get("unit_shards", {}))
    return suite_weights.estimates(weights, test_ids, unweighted_seconds=default)


def weight_max_load(weights, shards, test_ids=None, *, policy=None):
    _, loads = suite_weights.partition(release_estimates(policy or {}, weights, test_ids), shards)
    return max(loads)


def refresh_release_weights(checkout, run, state):
    """Best-effort refresh; leave the original file untouched on every skip."""
    path = Path(checkout, RELEASE_WEIGHTS)
    original = None
    try:
        policy = json.loads(Path(checkout, VERSIONS_PATH).read_text(encoding="utf-8"))
        settings = policy.get("release", {})
        enabled = settings.get("weight_refresh", True)
        if type(enabled) is not bool:
            raise ValueError("release.weight_refresh must be true or false")
        if not enabled:
            raise ValueError("disabled by release.weight_refresh")
        threshold = settings.get("weight_threshold_seconds", DEFAULT_WEIGHT_THRESHOLD_SECONDS)
        if type(threshold) not in (int, float) or not 0 <= threshold < math.inf:
            raise ValueError("invalid release weight threshold")
        original = path.read_bytes()
        old_weights = json.loads(original)
        release_shards(policy, old_weights)
        suite_weights.weight_total(old_weights)
        runs = json.loads(_step(checkout, run, ["gh", "run", "list", "--repo", state["repo"],
            "--workflow", "validate.yml", "--event", "merge_group", "--status", "success", "--limit", "100",
            "--json", "databaseId,headSha"]))
        selected = next((candidate["databaseId"] for candidate in runs if candidate.get("headSha") == state["head"]), None)
        if type(selected) is not int or selected < 1:
            raise ValueError("no green merge-group run found for the release base")
        _step(checkout, run, [sys.executable, "-I", "tools/performance.py", "--record-weights-from-ci", str(selected)])
        new_weights = json.loads(path.read_bytes())
        shards = release_shards(policy, old_weights, new_weights)
        new_shards = release_shards(policy, new_weights)
        new = weight_max_load(new_weights, new_shards, policy=policy)
        old = weight_max_load(old_weights, shards, new_weights, policy=policy)
        if shards == new_shards and abs(new - old) <= threshold:
            raise ValueError(f"predicted max-shard change {new - old:+.2f}s is at or below {threshold:.2f}s")
        return selected
    except Exception as exc:
        if original is not None:
            try:
                if path.read_bytes() != original:
                    path.write_bytes(original)
            except OSError:
                try:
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
        policy = json.loads(git_output(root, run, "show", f"{state['head']}:{VERSIONS_PATH}"))
        old_weights = json.loads(git_output(root, run, "show", f"{state['head']}:{RELEASE_WEIGHTS}"))
        new_weights = json.loads(git_output(root, run, "show", f"{sha}:{RELEASE_WEIGHTS}"))
        shards = release_shards(policy, old_weights, new_weights)
        new_shards = release_shards(policy, new_weights)
        old = weight_max_load(old_weights, shards, new_weights, policy=policy)
        new = weight_max_load(new_weights, new_shards, policy=policy)
        message = git_output(root, run, "log", "-1", "--format=%B", sha)
        matches = re.findall(rf"(?m)^{WEIGHTS_RUN_TRAILER}: ([1-9][0-9]*)$", message)
        source = f"; CI run {matches[0]}" if len(matches) == 1 else ""
        count = str(shards) if shards == new_shards else f"{shards} → {new_shards}"
        return f"Suite weights: predicted max-shard CPU {old:.2f}s → {new:.2f}s ({new - old:+.2f}s, {count} shards{source})."
    except Exception as exc:
        state.get("out", print)(f"note: suite weights report unavailable: {exc}")
        return ""
