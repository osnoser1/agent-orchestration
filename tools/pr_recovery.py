# Provisional pending https://github.com/swarm-ax/swarmready/issues/278.
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import unittest
from pathlib import Path
from urllib.parse import quote

from .failure_causes import FUNCTIONAL, Classification, classify_logs

SAFE_ID = re.compile(r"[A-Za-z0-9_./:()\[\] -]{1,200}")
SHA = re.compile(r"[a-f0-9]{40}")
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


def eligible(run, run_id):
    return (positive_id(run["id"]) and run["id"] == run_id and positive_id(run["workflow_id"])
            and SHA.fullmatch(run["head_sha"]) and run["event"] == "pull_request"
            and run["head_repository"]["full_name"] == os.environ["GITHUB_REPOSITORY"]
            and positive_id(run["run_attempt"]) and run["run_attempt"] == 1)


def completed_failure(run_id):
    endpoint = f"actions/runs/{run_id}"
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        run = api(endpoint)
        if not eligible(run, run_id):
            return None
        if run["status"] == "completed":
            return run if run["conclusion"] == "failure" else None
        if run["status"] != "in_progress":
            return None
        time.sleep(5)
    return None


def validation_summary(job):
    return job["name"] == "validate" and [
        step["name"] for step in job["steps"] if step["conclusion"] == "failure"
    ] == ["Require the checks for this event"]


def current_run(run):
    pulls = run["pull_requests"]
    branch = run["head_branch"]
    if len(pulls) != 1 or not positive_id(pulls[0]["number"]) or not isinstance(branch, str) or not branch:
        return False
    pull = api(f"pulls/{pulls[0]['number']}")
    if pull["state"] != "open" or pull["head"]["sha"] != run["head_sha"] or pull["head"]["ref"] != branch:
        return False
    runs = api(f"actions/workflows/{run['workflow_id']}/runs"
               f"?event=pull_request&branch={quote(branch, safe='')}&per_page=1")["workflow_runs"]
    return len(runs) == 1 and runs[0]["id"] == run["id"]


def decide_recovery(run_id):
    run = completed_failure(run_id)
    if not run:
        return Classification(FUNCTIONAL)
    failed = [job for job in jobs(run) if job["conclusion"] in FAILED_JOBS]
    result = classify_logs((job_log(job), job["steps"]) for job in failed if not validation_summary(job))
    if result.cause != FUNCTIONAL:
        live = api(f"actions/runs/{run_id}")
        if (not eligible(live, run_id) or live["status"] != "completed" or live["conclusion"] != "failure"
                or any(live[key] != run[key] for key in ("workflow_id", "head_sha"))):
            return Classification(FUNCTIONAL)
        if not current_run(live):
            return None
    return result


def discovered_ids(suite):
    for test in suite:
        if isinstance(test, unittest.TestSuite):
            yield from discovered_ids(test)
        else:
            yield test.id()


def inventory(test_ids):
    engine = Path("engine")
    names = set()
    for path in engine.rglob("*.test.ts"):
        if "node_modules" not in path.parts and path.is_file():
            names.update((path.name, str(path), str(path.relative_to(engine))))
    if any(name.startswith("tests.") for name in test_ids):
        loader = unittest.TestLoader()
        suite = loader.discover("tests", top_level_dir=".")
        if not loader.errors:
            names.update(discovered_ids(suite))
    return names


def reports(test_ids, summary):
    names = inventory(test_ids)
    rows = []
    for name in test_ids:
        if not SAFE_ID.fullmatch(name) or "://" in name or name not in names:
            summary.write("Skipped issue for an unsafe or unknown test ID.\n")
        elif len(rows) == 3:
            summary.write("Skipped issue beyond the three-test limit.\n")
        else:
            rows.append({"test_id": name, "test_key": hashlib.sha256(name.encode()).hexdigest()})
    return rows


def report_flake(test_id, run_id, summary):
    if not reports([test_id], summary):
        return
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
    with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a", encoding="utf-8") as summary:
        try:
            raw = os.environ["RUN_ID"]
            if not re.fullmatch(r"[1-9][0-9]{0,19}", raw):
                raise InvalidSample("invalid run ID")
            run_id = int(raw)
            if sys.argv[1:] == ["report"]:
                test_id = os.environ["TEST_ID"]
                report_flake(test_id, run_id, summary)
                return
            result = decide_recovery(run_id)
        except (KeyError, ValueError, TypeError, OSError, subprocess.SubprocessError):
            if sys.argv[1:] == ["report"]:
                raise
            result = Classification(FUNCTIONAL)
        if result is None:
            summary.write("Skipped rerun: could not confirm the latest run for the current PR head.\n")
            return
        summary.write(f"CI recovery cause: `{result.cause}`.\n")
        if result.cause == FUNCTIONAL:
            return
        gh("run", "rerun", raw, "--failed", "--repo", os.environ["GITHUB_REPOSITORY"])
        if result.test_ids and (rows := reports(result.test_ids, summary)):
            with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
                output.write(f"reports={json.dumps(rows)}\n")


if __name__ == "__main__":
    main()
