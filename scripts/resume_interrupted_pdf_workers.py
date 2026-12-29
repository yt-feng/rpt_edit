"""Resume interrupted PDF workers on their original commit and private plan."""
from datetime import datetime
import json
import os
from pathlib import Path
import re
import sys
from tempfile import TemporaryDirectory
import time
from zoneinfo import ZoneInfo

from github_latest_jobs import IncompleteJobs, jobs_from_checks, latest_jobs, named_jobs
from recover_neutral_runner_loss import GitHub, RecoveryError, RUNNER_LOSS, require


DAILY = ".github/workflows/dropbox-latest-pdf-to-xhs-sharded.yml"
REPLAY = ".github/workflows/replay-report-translation-shards.yml"
CONSULTING = ".github/workflows/consulting-latest-pdf-to-wechat.yml"
INSTITUTION = ".github/workflows/institution-latest-pdf-to-wechat.yml"
INSTITUTION_JOB = "translate-institution-report"
CONSULTING_JOB = "fetch-and-build"
CONSULTING_RENDER = "Build Portal translated report PDFs"
SAVE_TRANSLATIONS = "Save completed private report translations even on failure"
WORKERS = {
    DAILY: ("translate-report-shard", "Render planned reports with fixed global indices",
            SAVE_TRANSLATIONS),
    REPLAY: ("replay-shard", "Render failed PDF shard using original global indices",
             "Preserve completed translation segments even on failure"),
}
BUDGET = "PDF translation time budget exhausted"
MAX_ATTEMPTS = 8
CHECKPOINT = re.compile(
    r"^\S+Z (Downloaded|Uploaded) private handoff: "
    r"key=(_workflow-cache/report-translation/v1/[a-z0-9-]+/\d{6,8}\.tar\.gz), files=(\d+),",
    re.MULTILINE,
)
CONSULTING_TIMEOUT = re.compile(
    rf"^\S+Z ##\[error\]The action '(?:{re.escape(CONSULTING_RENDER)}|Build translated documents)' has timed out after [1-9]\d* minutes\.$",
    re.MULTILINE,
)


def checkpoint_advanced(log):
    """Compare the restored archive with its last save, ignoring periodic snapshots."""
    records = CHECKPOINT.findall(log)
    if len(records) < 2:
        return False
    action, key, initial = records[0]
    if action != "Downloaded" or any(op != "Uploaded" or target != key for op, target, _ in records[1:]):
        return False
    return int(records[-1][2]) > int(initial)


def failure_annotations(github, job):
    match = re.fullmatch(r"https://api.github.com/repos/" + re.escape(github.repository)
                         + r"/check-runs/([1-9]\d*)", job["check_run_url"])
    require(match, "unexpected check URL")
    annotations = github.api(f"check-runs/{match[1]}/annotations?per_page=100")
    return [item["message"] for item in annotations if item["annotation_level"] == "failure"]


def prefill_candidate(job):
    match = re.fullmatch(r"prefill-pdf \([1-9][0-9]*, (0|[1-9][0-9]*), ([1-9][0-9]*)\)", job["name"])
    return (match is not None and int(match[1]) < int(match[2]) <= 256
            and job["conclusion"] in {"failure", "timed_out"})


def interrupted_prefill(github, job):
    # A provider timeout is explicit. Ordinary failures need GitHub's runner
    # loss annotation, never a similar string printed by the translation code.
    return job["conclusion"] == "timed_out" or any(
        message.startswith(RUNNER_LOSS) for message in failure_annotations(github, job))


def interrupted(github, run, job):
    name, render, save = WORKERS[run["path"]]
    if not re.fullmatch(re.escape(name) + r" \(\d+\)", job["name"]):
        return False
    steps = {step["name"]: step for step in job["steps"]}
    if (steps.get("Prepare checkpointed PDF worker", {}).get("conclusion") != "success"
            or not steps.get(render, {}).get("started_at")):
        return False
    errors = failure_annotations(github, job)
    if any(message.startswith(RUNNER_LOSS) for message in errors):
        return run["run_attempt"] <= 2 and steps[render].get("conclusion") != "success"
    rendered = steps[render].get("conclusion")
    saved = steps.get(save, {}).get("conclusion")
    if BUDGET not in errors or rendered not in (None, "failure") or saved not in (None, "success"):
        return False
    if rendered == "failure" and saved == "success" and run["run_attempt"] <= 2:
        return True
    log = github.api(f"actions/jobs/{job['id']}/logs", raw=True)
    if rendered is None or saved is None:
        # GitHub can finalize the check while its last step conclusions remain null.
        # A periodic upload before the deadline cannot prove the final save.
        _, marker, after = log.rpartition(BUDGET)
        if not marker or not CHECKPOINT.search(after):
            return False
    advanced = checkpoint_advanced(log)
    print(f"{job['name']} checkpoint advanced: {advanced}")
    return advanced


def before_institution_handoff(jobs):
    # A scheduled producer can finish green even when a report was interrupted.
    # Both controllers need the same explicit proof that assembly never ran.
    expected = {"prepare-institution": "success", "fetch-and-build": "skipped",
                "upload-wechat-drafts": "skipped"}
    return all([job["conclusion"] for job in jobs if job["name"] == name] == [result]
               for name, result in expected.items())


def interrupted_institution(github, job):
    if not re.fullmatch(r"translate-institution-report \(\d+\)", job["name"]):
        return False
    steps = {step["name"]: step.get("conclusion") for step in job["steps"]}
    if (steps.get("Restore this report and its frozen source identity") != "success"
            or steps.get("Restore exact translation progress") != "success"
            or steps.get("Translate and render the selected report") != "failure"
            or steps.get("Save per-report translation checkpoint") != "success"
            or steps.get("Preserve the completed report and PDF privately") != "skipped"
            or BUDGET not in failure_annotations(github, job)):
        return False
    log = github.api(f"actions/jobs/{job['id']}/logs", raw=True)
    before, marker, after = log.partition(f"##[error]{BUDGET}")
    saved = CHECKPOINT.findall(after)
    if not marker or len(saved) != 1:
        return False
    action, key, count = saved[0]
    if action != "Uploaded" or not re.fullmatch(
            r"_workflow-cache/report-translation/v1/institution-[a-f0-9]{32}/\d{6}\.tar\.gz", key):
        return False
    restored = [int(files) for op, target, files in CHECKPOINT.findall(before)
                if op == "Downloaded" and target == key]
    # The worker restores the legacy shared memo first, then its own. Only
    # fresh content beyond either seed counts as progress on this report.
    initial = max((int(files) for op, _, files in CHECKPOINT.findall(before) if op == "Downloaded"), default=0)
    if len(restored) > 1:
        return False
    return int(count) > initial


def interrupted_consulting(github, job):
    steps = {step["name"]: step.get("conclusion") for step in job["steps"]}
    if (steps.get(CONSULTING_RENDER) != "failure" or steps.get(SAVE_TRANSLATIONS) != "success"
            or steps.get("Upload translated reports to private R2 handoff") != "skipped"):
        return False
    log = github.api(f"actions/jobs/{job['id']}/logs", raw=True)
    timeout = CONSULTING_TIMEOUT.search(log)
    if not timeout:
        return False
    date_folder = datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%y%m%d")
    key = f"_workflow-cache/report-translation/v1/consulting/{date_folder}.tar.gz"
    return any(action == "Uploaded" and target == key and int(files) > 0
               for action, target, files in CHECKPOINT.findall(log[timeout.end():]))


def recover(github, event, *, prefill_only=False):
    consulting = event["path"] == CONSULTING
    institution = event["path"] == INSTITUTION
    if prefill_only and (not institution or event.get("run_attempt", 0) < 2):
        return "Not a resumed Institution report"
    event_kind = "schedule" if consulting or institution else "workflow_dispatch"
    attempt_limit = 2 if consulting else MAX_ATTEMPTS
    prefill_allowed = event["path"] in WORKERS and 1 <= event.get("run_attempt", 0) <= 2
    conclusions = {"failure", "timed_out"} if prefill_allowed else {"failure"}
    if consulting or institution:
        conclusions.add("success")  # Job-level tolerance still exposes failed jobs and steps.
    if (event["path"] not in {*WORKERS, CONSULTING, INSTITUTION} or event["head_branch"] != "main"
            or event["event"] != event_kind or event["conclusion"] not in conclusions
            or not 1 <= event["run_attempt"] < attempt_limit
            or any((event.get(key) or {}).get("full_name") != github.repository
                   for key in ("repository", "head_repository"))):
        return "Outside automatic PDF recovery"
    path = f"actions/runs/{event['id']}"
    identity = ("id", "path", "head_sha", "head_branch", "run_attempt", "status", "conclusion")

    def current():
        live = github.api(path)
        return all(live[key] == event[key] for key in identity) and live["status"] == "completed"

    if not current():
        return "Attempt already changed"
    try:
        jobs = latest_jobs(github.api, path)["jobs"]
    except (RecoveryError, IncompleteJobs):
        print("Reading the original check suite and individual failed jobs")
        prefix = (CONSULTING_JOB if consulting else
                  INSTITUTION_JOB + " (" if institution else WORKERS[event["path"]][0] + " (")
        jobs = jobs_from_checks(github, github.api(path), hydrate=lambda job:
                                (job["conclusion"] == "failure" and job["name"].startswith(prefix))
                                or (prefill_allowed and prefill_candidate(job)))
    jobs = named_jobs(jobs, {
        'Build translated documents': 'Build Portal translated report PDFs',
        'Upload translated documents to private storage': 'Upload translated reports to private R2 handoff',
    })
    require(len(jobs) == len({job["id"] for job in jobs})
            and all(job["run_id"] == event["id"] and job["head_sha"] == event["head_sha"]
                    and job["status"] == "completed" for job in jobs), "unexpected job identity or state")
    blocked = {"build-portal-translated-reports", "push-portal-translated-wechat-drafts",
               "publish-customer-content", "merge-all-pdfs"}
    if any(job["name"].split(" / ")[0] in blocked and job["conclusion"] != "skipped" for job in jobs):
        return "Downstream work already started"
    failed = [job for job in jobs if job["conclusion"] not in {"success", "skipped"}]
    if consulting:
        if [job["conclusion"] for job in jobs if job["name"] == "upload-wechat-drafts"] != ["skipped"]:
            return "Consulting upload was not skipped"
        workers = [job for job in failed if job["name"] == CONSULTING_JOB and job["conclusion"] == "failure"
                   and interrupted_consulting(github, job)]
    elif institution:
        if not before_institution_handoff(jobs):
            return "Institution source or delivery state changed"
        workers = [job for job in failed if job["conclusion"] == "failure" and interrupted_institution(github, job)]
    else:
        render_name = WORKERS[event["path"]][0]
        render_started = any(job["name"].split(" (", 1)[0] == render_name
                             and job["conclusion"] != "skipped" for job in jobs)
        if prefill_allowed and not render_started:
            workers = [job for job in failed if prefill_candidate(job) and interrupted_prefill(github, job)]
        elif event["conclusion"] == "failure":
            workers = [job for job in failed if job["conclusion"] == "failure" and interrupted(github, event, job)]
        else:
            workers = []
    if not workers:
        return "No interrupted PDF workers"
    # Never replay unrelated extraction, publishing or delivery failures.
    allowed = {job["id"] for job in workers}
    downstream = {"source-health"} if institution else {"validate-report-delivery"}
    if event["conclusion"] != "success" and all(job["id"] in allowed or job["name"] in downstream for job in failed):
        endpoint = path + "/rerun-failed-jobs"
    else:
        endpoint = f"actions/jobs/{workers[0]['id']}/rerun"
    def latest_producer():
        workflow = event["path"].rsplit("/", 1)[-1]
        newest = github.api(f"actions/workflows/{workflow}/runs?branch=main&per_page=1")
        return [run["id"] for run in newest["workflow_runs"]] == [event["id"]]

    if prefill_only:
        import institution_translation_prefill as prefill
        for job in workers:
            if not current() or not latest_producer():
                return "Institution producer changed before merging translation parts"
            with TemporaryDirectory() as temp:
                prefill.merge(github, event, job, lambda: current() and latest_producer(), Path(temp))
        return "Checked Institution translation parts"
    if (consulting or institution) and not latest_producer():
        return "Producer run is no longer the latest"
    if not current():
        return "Attempt already changed"
    try:
        github.api(endpoint, "POST")
    except RecoveryError as error:
        if str(error).startswith("github_http_"):
            raise
        # A lost response may hide an accepted write. Confirm before reporting.
    for poll in range(6):
        if poll:
            time.sleep(3)
        live = github.api(path)
        if live["head_sha"] == event["head_sha"] and live["run_attempt"] > event["run_attempt"]:
            return f"Confirmed run {event['id']} attempt {live['run_attempt']}"
    raise RecoveryError("PDF rerun could not be confirmed")


if __name__ == "__main__":
    if sys.argv[1:] not in ([], ["--prefill-only"]):
        raise SystemExit("Invalid PDF recovery arguments")
    payload = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
    print(recover(GitHub(os.environ["GITHUB_REPOSITORY"]), payload["workflow_run"],
                  prefill_only=bool(sys.argv[1:])))
