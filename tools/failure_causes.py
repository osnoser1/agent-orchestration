# Provisional pending https://github.com/swarm-ax/swarmready/issues/278.
from __future__ import annotations

import re
from collections.abc import Collection, Mapping
from typing import NamedTuple

FUNCTIONAL = "functional-defect"
INFRASTRUCTURE = (
    b"econnreset", b"etimedout", b"no space left", b"oomkilled", b"runner lost",
    b"runner shutdown", b"runner was shut down", b"runner has received a shutdown",
    b"lost communication with the server", b"connection reset",
)
INFRA_STATUS = re.compile(
    rb"\b(?:http(?:/[\d.]+)?(?: error)?|status(?: ?code)?(?:[:=])?|returned error:)\s*(?:502|503|504)\b"
    rb"|\b(?:exit(?:ed with)?(?: code)?|status)\s*[:=]?\s*137\b"
    rb"|\b(?:502 bad gateway|503 service unavailable|504 gateway timeout)\b"
)
SETUP_ERROR = re.compile(
    rb"setup-node.{0,150}(?:failed|error)|(?:failed|error).{0,150}setup-node|unable to find node version"
    rb"|err_pnpm_(?:meta_fetch_fail|fetch_[45]\d\d)|"
    rb"(?:pnpm|download).{0,150}(?:eai_again|enotfound|network error|err_socket_timeout)"
)
TIMESTAMP = rb"(?:\xef\xbb\xbf)?\d{4}-\d\d-\d\dT[\d:.]+Z "
START = re.compile(TIMESTAMP + rb"Current runner version:")
END = re.compile(TIMESTAMP + rb"Cleaning up orphan processes\r?\n\Z")
TEST_CUES = (b"testtimeoutfailure", b"test timed out", b"err_test_timeout")
RECORD = re.compile(
    rb"^" + TIMESTAMP + rb"(?:\x1b\[[\d;]*m)*(?:"
    rb"(?P<lane>Running (?:unit|process) tests \(\d+ files?\))"
    rb"|(?P<node>\xe2\x9c\x94|\xe2\x9c\x96) (?P<node_id>[^\r\n]+?) \([\d.]+ms\)"
    rb"|(?P<tap>not ok|ok) \d+ - (?P<tap_id>[^\r\n]+)"
    rb"|(?P<py_id>[^\r\n]+?) \.\.\. (?P<py>ok|FAIL|ERROR)"
    rb"|(?P<py_detail>FAIL|ERROR): (?P<py_detail_id>[^\r\n]+)"
    rb"|(?P<timeout>[^\r\n]*(?:testTimeoutFailure|test timed out|ERR_TEST_TIMEOUT)[^\r\n]*)"
    rb"|(?P<section>##\[(?:group|endgroup)\]))",
    re.MULTILINE,
)


class TestOutcomes(NamedTuple):
    failed: set[str]
    passed: set[str]
    process_timeouts: set[str]


class Classification(NamedTuple):
    cause: str
    test_id: str | None = None


def complete_log(log: bytes) -> bool:
    tail = log[-256:]
    if not (START.match(log) and END.search(tail) and b"\0" not in log
            and b"##[error]Log output has been truncated" not in log
            and log.count(b"\n") >= 3):
        return False
    try:
        log.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


def matching_lines(log: bytes, markers: tuple[bytes, ...]):
    positions = set()
    for marker in markers:
        cursor = 0
        while (hit := log.find(marker, cursor)) != -1:
            positions.add(max(cursor, log.rfind(b"\n", cursor, hit) + 1))
            cursor = log.find(b"\n", hit) + 1
            if not cursor:
                break
    for start in sorted(positions):
        end = log.find(b"\n", start)
        yield log[start:] if end == -1 else log[start:end]


def test_outcomes(log: bytes) -> TestOutcomes:
    outcomes = TestOutcomes(set(), set(), set())
    process_lane = False
    failed_test = None
    markers = (b"\xe2\x9c", b"ok ", b" ... ", b"FAIL:", b"ERROR:", b"Running ", b"##[",
               b"testTimeoutFailure", b"test timed out", b"ERR_TEST_TIMEOUT")
    for line in matching_lines(log, markers):
        match = RECORD.match(line)
        if match is None:
            continue
        lane = match["lane"]
        if lane or match["section"]:
            process_lane = bool(lane and lane.startswith(b"Running process"))
            failed_test = None
        elif match["timeout"]:
            if failed_test and (process_lane or ".process.test." in failed_test):
                outcomes.process_timeouts.add(failed_test)
        else:
            raw_id = match["node_id"] or match["tap_id"] or match["py_id"] or match["py_detail_id"]
            test_id = raw_id.decode("utf-8", errors="replace").strip()
            failed_test = None
            if not (test_id and len(test_id) <= 200 and test_id.isprintable() and "\ufffd" not in test_id):
                continue
            if match["tap"] and re.search(r"\s+#\s*(?:SKIP|TODO)\b", test_id, re.I):
                continue
            if match["node"] == "✔".encode() or match["tap"] == b"ok" or match["py"] == b"ok":
                outcomes.passed.add(test_id)
            else:
                outcomes.failed.add(test_id)
                failed_test = test_id
    return outcomes


def classify_logs(
    logs: Mapping[str, bytes], known_passes: Mapping[str, Collection[str]] | None = None,
) -> Classification:
    if not logs or not all(map(complete_log, logs.values())):
        return Classification(FUNCTIONAL)
    normalized = {job: log.lower() for job, log in logs.items()}
    for log in normalized.values():
        if any(signal in log for signal in INFRASTRUCTURE):
            return Classification("infrastructure")
        if any(map(INFRA_STATUS.search, matching_lines(log, (b"502", b"503", b"504", b"137")))):
            return Classification("infrastructure")
    for log in normalized.values():
        if any(map(SETUP_ERROR.search, matching_lines(log, (b"setup-node", b"pnpm", b"download", b"node version")))):
            return Classification("environment")
    flakes = set()
    for job, log in logs.items():
        if not (known_passes and job in known_passes) and not any(cue in normalized[job] for cue in TEST_CUES):
            continue
        outcomes = test_outcomes(log)
        flakes.update(outcomes.process_timeouts)
        if known_passes:
            flakes.update((outcomes.failed - outcomes.passed).intersection(known_passes.get(job, ())))
    if flakes:
        return Classification("intermittent-test", min(flakes))
    return Classification(FUNCTIONAL)
