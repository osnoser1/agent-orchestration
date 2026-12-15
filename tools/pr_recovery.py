# Provisional pending https://github.com/swarm-ax/swarmready/issues/278.
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlencode

from .failure_causes import (
    FUNCTIONAL,
    TIMESTAMP,
    Classification,
    classify_logs,
    complete_log,
    test_outcomes,
)

CHECKOUT = re.compile(rb"--format=%H\r?\n" + TIMESTAMP + rb"([a-f0-9]{40})\r?\n")
SHA = re.compile(r"[a-f0-9]{40}")
ALLOWED_EVENTS = {"pull_request", "merge_group", "push", "schedule", "workflow_dispatch"}
FAILED_JOBS = {"failure", "timed_out", "startup_failure"}
JOB_CONCLUSIONS = FAILED_JOBS | {"success", "skipped", "neutral", "cancelled", "action_required", "stale"}


class InvalidSample(ValueError):
    pass


def gh(*args, payload=None):
    result = subprocess.run(
        ["gh", *args], input=json.dumps(payload).encode() if payload is not None else None,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True, timeout=45,
    )
    return result.stdout


def api(path, *options):
    return json.loads(gh("api", *options, f"repos/{os.environ['GITHUB_REPOSITORY']}/{path}"))


def positive_id(value):
    return type(value) is int and value > 0


def unique_ids(rows):
    ids = [row["id"] for row in rows]
    return all(map(positive_id, ids)) and len(ids) == len(set(ids))


def jobs(run):
    pages = api(f"actions/runs/{run['id']}/attempts/{run['run_attempt']}/jobs?per_page=100", "--paginate", "--slurp")
    rows = [job for page in pages for job in page["jobs"]]
    names = [job["name"] for job in rows]
    if (not rows or not unique_ids(rows) or any(page["total_count"] != len(rows) for page in pages)
            or any(not isinstance(name, str) or not name.strip() for name in names) or len(set(names)) != len(names)
            or any(job["status"] != "completed" or job["conclusion"] not in JOB_CONCLUSIONS or job["run_id"] != run["id"]
                   or job["head_sha"] != run["head_sha"] for job in rows)):
        raise InvalidSample("invalid or incomplete job listing")
    return rows


def job_log(job):
    repo = os.environ["GITHUB_REPOSITORY"]
    return gh("api", "--allow-escape-sequences", f"repos/{repo}/actions/jobs/{job['id']}/logs")


def eligible(run):
    return (positive_id(run["id"]) and positive_id(run["workflow_id"]) and SHA.fullmatch(run["head_sha"])
            and run["event"] in ALLOWED_EVENTS and run["status"] == "completed"
            and run["conclusion"] == "failure" and positive_id(run["run_attempt"]) and run["run_attempt"] == 1)


def still_eligible(event_run, live):
    return eligible(live) and all(
        event_run[key] == live[key] for key in ("id", "workflow_id", "head_sha", "event")
    )


def checked_out_sha(log):
    match = CHECKOUT.search(log)
    return match[1] if match else None


def known_passes(run, logs):
    failures = {name: test_outcomes(log).failed for name, log in logs.items()}
    pending = {name for name in failures if failures[name]}
    if not pending:
        return {}
    query = urlencode({"head_sha": run["head_sha"], "event": run["event"], "status": "completed", "per_page": 5})
    prior_runs = api(f"actions/workflows/{run['workflow_id']}/runs?{query}")["workflow_runs"]
    if not unique_ids(prior_runs):
        return {}
    passes = {}
    for prior in prior_runs:
        if (prior["id"] == run["id"] or prior["status"] != "completed"
                or not positive_id(prior["run_attempt"])
                or any(prior[key] != run[key] for key in ("head_sha", "event", "workflow_id"))):
            continue
        for job in jobs(prior):
            name = job["name"]
            if name not in pending or job["conclusion"] != "success":
                continue
            previous = job_log(job)
            if not complete_log(previous):
                continue
            actual_sha = checked_out_sha(logs[name])
            if not actual_sha or actual_sha != checked_out_sha(previous):
                continue
            outcomes = test_outcomes(previous)
            matches = failures[name] & (outcomes.passed - outcomes.failed)
            if matches:
                passes[name] = matches
                pending.remove(name)
        if not pending:
            break
    return passes


def decide_recovery(event_run):
    if not eligible(event_run):
        return Classification(FUNCTIONAL)
    endpoint = f"actions/runs/{event_run['id']}"
    run = api(endpoint)
    if not still_eligible(event_run, run):
        return Classification(FUNCTIONAL)
    logs = {job["name"]: job_log(job) for job in jobs(run) if job["conclusion"] in FAILED_JOBS}
    result = classify_logs(logs)
    if result.cause == FUNCTIONAL and logs and all(map(complete_log, logs.values())):
        result = classify_logs(logs, known_passes(run, logs))
    if result.cause != FUNCTIONAL and not still_eligible(event_run, api(endpoint)):
        return Classification(FUNCTIONAL)
    return result


def report_flake(test_id, run_id):
    title = f"Flaky test: {test_id}"
    pages = api("issues?state=open&per_page=100", "--paginate", "--slurp")
    rows = [row for page in pages for row in page]
    if not pages or not unique_ids(rows) or any(not row["title"].strip() or row["state"] != "open" for row in rows):
        raise InvalidSample("invalid open issue listing")
    matches = [row for row in rows if row["title"] == title and "pull_request" not in row]
    body = f"Observed in [CI run {run_id}]({os.environ['GITHUB_SERVER_URL']}/{os.environ['GITHUB_REPOSITORY']}/actions/runs/{run_id})."
    path = f"repos/{os.environ['GITHUB_REPOSITORY']}/issues"
    if matches:
        path += f"/{min(row['number'] for row in matches)}/comments"
        payload = {"body": body}
    else:
        payload = {"title": title, "body": body}
    gh("api", "--method", "POST", path, "--input", "-", payload=payload)


def main():
    if sys.argv[1:] == ["report"]:
        report_flake(os.environ["TEST_ID"], int(os.environ["RUN_ID"]))
        return
    try:
        run = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_bytes())["workflow_run"]
        result = decide_recovery(run)
    except (KeyError, ValueError, TypeError, OSError, subprocess.SubprocessError):
        result = Classification(FUNCTIONAL)
    with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a", encoding="utf-8") as summary:
        summary.write(f"CI recovery cause: `{result.cause}`.\n")
    if result.cause == FUNCTIONAL:
        return
    gh("run", "rerun", str(run["id"]), "--failed", "--repo", os.environ["GITHUB_REPOSITORY"])
    if result.test_id:
        key = hashlib.sha256(result.test_id.encode()).hexdigest()
        with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
            output.write(f"test_key={key}\ntest_id={result.test_id}\n")


if __name__ == "__main__":
    main()
