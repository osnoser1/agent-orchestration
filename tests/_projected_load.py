"""Synthetic ledger telemetry for the existing PR, nightly and weekly tiers."""

import argparse
import json
import os
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter

from tests._concurrency_fixture import FLEETS, NOW, TIERS, calibration, orch, row

# The tier controls writer cardinality, reused from the concurrency contract.
# The row counts are separate: these fixtures represent the projected history.
ROWS = {"pr": 220_591, "nightly": 2_000_000, "weekly": 20_000_000}
REPOS = dict(zip(TIERS, (FLEETS[0], FLEETS[1], FLEETS[-1])))
SAMPLE_ROWS = 500_000
DECISION_INTERVAL = 64


def fixture_row(index, writers, repositories):
    repo = f"fixture-{index // writers % repositories}"
    host = f"writer-{index % writers}"
    ref = f"seed-{index}"
    if index % DECISION_INTERVAL == 0:
        return {**row(ref, repo), "host_id": host, "skill_version": "1.0.0"}
    return {"event": "usage", "repo": repo, "host_id": host, "ts": NOW, "ref": ref,
            "role": "implementer", "source": "manual", "run_key": ref, "observed_at": NOW,
            "usage": {"input_tokens": {"value": 400}, "output_tokens": {"value": 80}},
            "skill_version": "1.0.0"}


def build_fixture(path, tier, rows):
    writers, scale = TIERS[tier]
    repos = REPOS[tier]
    started = perf_counter()
    with path.open("x", encoding="utf-8", newline="\n") as stream:
        for index in range(rows):
            stream.write(json.dumps(fixture_row(index, writers, repos), separators=(",", ":")) + "\n")
    return {"scale": scale, "rows": rows, "writers": writers, "repositories": repos,
            "bytes": path.stat().st_size, "build_s": perf_counter() - started}


def measure(path, tier, rows):
    ledger = orch._ledger
    writers, _ = TIERS[tier]
    last = rows - 1
    if last % DECISION_INTERVAL == 0:
        last -= 1
    previous = fixture_row(last, writers, REPOS[tier])

    started = perf_counter()
    appended = ledger._append_ledger(path, previous, ("run_key",), dedup_events={"usage"})
    dedup = perf_counter() - started
    if appended:
        raise ValueError("the dedup scan did not find the seeded usage key")

    started = perf_counter()
    added, duplicates, *_ = ledger._append_usage(path, [(previous, False)], rows + 1, NOW)
    usage = perf_counter() - started
    if added or duplicates != 1:
        raise ValueError("the usage scan did not find the seeded usage key")

    fresh = {**previous, "run_key": "unseen-key"}
    started = perf_counter()
    if not ledger._append_ledger(path, fresh, ("run_key",), dedup_events={"usage"}):
        raise ValueError("dedup rejected a new key")
    dedup_miss = perf_counter() - started
    started = perf_counter()
    added, *_ = ledger._append_usage(path, [({**fresh, "run_key": "another-key"}, False)], rows + 2, NOW)
    usage_miss = perf_counter() - started
    if added != 1:
        raise ValueError("usage rejected a new key")

    append = []
    for index in range(9):
        record = row(f"append-{index}")
        started = perf_counter()
        ledger._append_ledger(path, record)
        append.append(perf_counter() - started)
    return {"append": median(append), "dedup": dedup, "usage": usage,
            "dedup_miss": dedup_miss, "usage_miss": usage_miss}


def project(sample_rows, measured, tier):
    writers, scale = TIERS[tier]
    ratio = ROWS[tier] / sample_rows
    phases = {name: value if name == "append" else value * ratio for name, value in measured.items()}
    return {"scale": scale, "rows": ROWS[tier], "writers": writers, "repositories": REPOS[tier],
            "per_writer_s": phases, "serial_burst_s": {name: seconds * writers for name, seconds in phases.items()}}


def emit(kind, data):
    print(f"{kind}: " + json.dumps(data, sort_keys=True), flush=True)


def run(root, tier, generate_only):
    if generate_only:
        emit("fixture", build_fixture(root / "ledger.jsonl", tier, ROWS[tier]))
        return

    probe = calibration(root)
    emit("calibration", probe)
    samples = {"pr": ROWS["pr"]}
    if tier != "pr":
        samples["nightly"] = SAMPLE_ROWS
    for sample_tier, rows in samples.items():
        path = root / f"{sample_tier}.jsonl"
        emit("fixture", build_fixture(path, sample_tier, rows))
        measured = measure(path, sample_tier, rows)
        emit("observed", {"rows": rows, "phase_s": measured,
                          "append_fsync_p50_ratio": measured["append"] / probe["fsync_p50"],
                          "startup_p95_ratios": {phase: seconds / probe["startup_p95"]
                                                 for phase, seconds in measured.items()}})
        path.unlink()
    for target in ("nightly", "weekly"):
        projection = project(rows, measured, target)
        emit("section_7_projection", {**projection, "sample_rows": rows,
                                      "startup_p95_s": probe["startup_p95"]})
    if tier != "pr":
        emit("fixture", build_fixture(root / "ledger.jsonl", tier, ROWS[tier]))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--generate-only", action="store_true",
                        help="stream the full fixture and report its size without benchmarking")
    args = parser.parse_args()
    tier = os.getenv("AO_CONCURRENCY_TIER", "pr")
    if tier not in TIERS:
        parser.error("set AO_CONCURRENCY_TIER to pr (default), nightly, or weekly")
    with TemporaryDirectory(prefix="ao-projected-load-") as scratch:
        run(Path(scratch), tier, args.generate_only)


if __name__ == "__main__":
    main()
