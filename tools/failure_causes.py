# Provisional pending https://github.com/swarm-ax/swarmready/issues/278.
from __future__ import annotations

import re
from typing import NamedTuple

FUNCTIONAL = "functional-defect"
TIMESTAMP = rb"(?:\xef\xbb\xbf)?\d{4}-\d\d-\d\dT[\d:.]+Z "
START = re.compile(TIMESTAMP + rb"Current runner version:")
END = re.compile(TIMESTAMP + rb"Cleaning up orphan processes\r?\n\Z")
HEADER = re.compile(TIMESTAMP + rb"##\[group\]Run (.+)")
ERROR = re.compile(
    rb"(?:##\[error\])?(?:The runner has received a shutdown signal|"
    rb"(?:The )?runner lost communication with the server)|"
    rb"##\[error\](?:Process completed with exit code 137\.|No space left on device|OOMKilled)",
    re.I,
)
NETWORK = re.compile(
    rb"\b(?:ECONNRESET|ETIMEDOUT|connection reset|HTTP(?:/[\d.]+)? (?:502|503|504)|"
    rb"returned error: (?:502|503|504))\b", re.I,
)
INSTALL = re.compile(rb"(?:bash (?:\.\./)?scripts/worktree-setup\.sh|(?:npm|pnpm) (?:ci|install)\b.*)")
PACKAGE_ERROR = re.compile(rb"(?:Error: |##\[error\])?(?:ERR_PNPM_\w+|npm (?:ERR!|error) code \w+)")
FETCH = re.compile(rb"ERR_PNPM_(?:META_FETCH_FAIL|FETCH_5\d\d)\b|\b(?:EAI_AGAIN|ENOTFOUND|ERR_SOCKET_TIMEOUT)\b")
FAILURE = re.compile(rb"(?:\xe2\x9c\x96 (.+) \([\d.]+ms\)|not ok \d+ - (.+))$")
TIMEOUT = re.compile(
    rb"\s*(?:failureType: ['\"]testTimeoutFailure['\"]|(?:error: )?['\"]?test timed out after \d+ms['\"]?"
    rb"|code: ['\"]ERR_TEST_TIMEOUT['\"])\s*$"
)
LANE = re.compile(rb"Running (process|unit) tests \(\d+ files?\)\r?$", re.M)
STAMP = re.compile(TIMESTAMP)
PREFIX = re.compile(TIMESTAMP + rb"(?:\x1b\[[\d;]*m)*")


class Classification(NamedTuple):
    cause: str
    test_ids: tuple[str, ...] = ()


def lines_with(log, marker):
    cursor = 0
    while (hit := log.find(marker, cursor)) != -1:
        start = log.rfind(b"\n", cursor, hit) + 1
        end = log.find(b"\n", hit)
        if end == -1:
            return
        yield max(cursor, start), log[max(cursor, start):end].rstrip(b"\r")
        cursor = end + 1


def failed_steps(log, steps):
    if (not START.match(log) or not END.search(log[-256:]) or b"\0" in log
            or b"##[error]Log output has been truncated" in log):
        raise ValueError("incomplete log")
    log.decode("utf-8")
    executed = [s for s in steps if s["conclusion"] != "skipped" and
                not s["name"].startswith(("Post ", "Set up job", "Complete job"))]
    headers = [(offset, match[1]) for offset, line in lines_with(log, b"##[group]Run ")
               if (match := HEADER.fullmatch(line))]
    if (len(headers) != len(executed) or not headers
            or any(s["conclusion"] not in {"failure", "success"} for s in executed)
            or sum(s["conclusion"] == "failure" for s in steps)
            != sum(s["conclusion"] == "failure" for s in executed)):
        raise ValueError("ambiguous step boundaries")
    for index, step in enumerate(executed):
        if step["conclusion"] != "failure":
            continue
        start, command = headers[index]
        if step["name"].startswith("Run ") and not step["name"].encode().startswith(b"Run " + command):
            raise ValueError("step header mismatch")
        end = headers[index + 1][0] if index + 1 < len(headers) else len(log)
        group = log.find(b"##[endgroup]", start, end)
        if group == -1:
            raise ValueError("missing command boundary")
        output = log[log.index(b"\n", group, end) + 1:end]
        yield command, output.partition(b"Post job cleanup.")[0]


def process_timeouts(output):
    records = []
    for marker in (b"\xe2\x9c\x96 ", b"not ok "):
        for offset, line in lines_with(output, marker):
            prefix = PREFIX.match(line)
            if prefix and (match := FAILURE.fullmatch(line[prefix.end():])):
                records.append((offset, (match[1] or match[2]).decode().strip()))
    if not records:
        return Classification(FUNCTIONAL)
    records.sort()
    lanes = LANE.finditer(output)
    lane = next(lanes, None)
    process = False
    cursor = 0
    ids = set()
    pending = set()
    for i, (offset, name) in enumerate(records):
        end = records[i + 1][0] if i + 1 < len(records) else len(output)
        block = output[offset:min(end, offset + 4096)].splitlines()[1:]
        while lane and lane.start() < offset:
            start = output.rfind(b"\n", cursor, lane.start()) + 1
            if STAMP.fullmatch(output, start, lane.start()):
                process = lane[1] == b"process"
            cursor = lane.end()
            lane = next(lanes, None)
        if not name or not (process or name.endswith(".process.test.ts")):
            return Classification(FUNCTIONAL)
        if any(b"AssertionError" in line for line in block):
            return Classification(FUNCTIONAL)
        if not any(TIMEOUT.fullmatch(line[prefix.end():]) for line in block if (prefix := PREFIX.match(line))):
            if name in pending:
                return Classification(FUNCTIONAL)
            pending.add(name)
            continue
        pending.discard(name)
        previous = output[max(0, offset - 512):offset].splitlines()[-1:]
        location = previous and re.fullmatch(TIMESTAMP + rb"test at (.+\.process\.test\.ts):\d+:\d+", previous[0])
        ids.add(location[1].decode() if location else name)
    if pending or not ids:
        return Classification(FUNCTIONAL)
    return Classification("intermittent-test", tuple(sorted(ids)))


def classify_step(command, output):
    if command == b"pnpm test":
        return process_timeouts(output)
    install = INSTALL.fullmatch(command)
    if install and b"worktree-setup.sh" in command:
        _, retry, output = output.rpartition(b"Offline install failed. Retrying with --prefer-offline.")
        if not retry:
            return Classification(FUNCTIONAL)
    package_error = None
    setup = command.startswith((b"actions/setup-", b"pnpm/action-setup", b"actions/checkout", b"git ", b"curl "))
    markers = [b"##[error]", b"The runner has received a shutdown signal"]
    if setup:
        markers.extend((b"fatal:", b"curl:"))
    if install:
        markers.extend((b"ERR_PNPM_", b"npm ERR!", b"npm error"))
    candidates = {offset: line for marker in markers for offset, line in lines_with(output, marker)}
    for offset in sorted(candidates):
        raw = candidates[offset]
        prefix = PREFIX.match(raw)
        if not prefix:
            continue
        line = raw[prefix.end():]
        if ERROR.match(line):
            return Classification("infrastructure")
        if setup and line.startswith((b"##[error]", b"fatal:", b"curl:")):
            if NETWORK.search(line):
                return Classification("infrastructure")
            if line.startswith(b"##[error]") and b"Unable to find Node version" in line:
                return Classification("environment")
        if install and PACKAGE_ERROR.match(line):
            package_error = line
    if package_error:
        if NETWORK.search(package_error):
            return Classification("infrastructure")
        if FETCH.search(package_error):
            return Classification("environment")
    return Classification(FUNCTIONAL)


def classify_logs(samples):
    results = []
    try:
        for log, steps in samples:
            failed = list(failed_steps(log, steps))
            if not failed:
                return Classification(FUNCTIONAL)
            results.extend(classify_step(*step) for step in failed)
    except (ValueError, KeyError, TypeError, AttributeError):
        return Classification(FUNCTIONAL)
    causes = {result.cause for result in results}
    if len(causes) != 1:
        return Classification(FUNCTIONAL)
    return Classification(causes.pop(), tuple(sorted({name for result in results for name in result.test_ids})))
