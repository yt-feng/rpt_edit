"""Resume interrupted PDF workers on their original commit and private plan."""
import json
import os
from pathlib import Path
import re
import time

from recover_neutral_runner_loss import GitHub, RecoveryError, RUNNER_LOSS, require


DAILY = ".github/workflows/dropbox-latest-pdf-to-xhs-sharded.yml"
REPLAY = ".github/workflows/replay-report-translation-shards.yml"
WORKERS = {
    DAILY: ("translate-report-shard", "Render planned reports with fixed global indices",
            "Save completed private report translations even on failure"),
    REPLAY: ("replay-shard", "Render failed PDF shard using original global indices",
             "Preserve completed translation segments even on failure"),
}
BUDGET = "PDF translation time budget exhausted"


def latest_jobs(github, run):
    # A partial rerun retains successful siblings from earlier attempts.
    jobs = []
    total = None
    for page in range(1, 11):
        data = github.api(f"actions/runs/{run['id']}/jobs?filter=latest&per_page=100&page={page}")
        if total is None:
            total = data["total_count"]
        require(total == data["total_count"], "job inventory changed")
        jobs.extend(data["jobs"])
        if len(jobs) >= total:
            break
    require(len(jobs) == total == len({job["id"] for job in jobs}), "incomplete job inventory")
    require(all(job["run_id"] == run["id"] and job["head_sha"] == run["head_sha"]
                and job["status"] == "completed" for job in jobs), "unexpected job identity or state")
    return jobs


def interrupted(github, run, job):
    name, render, save = WORKERS[run["path"]]
    if not re.fullmatch(re.escape(name) + r" \(\d+\)", job["name"]):
        return False
    steps = {step["name"]: step for step in job["steps"]}
    if (steps.get("Prepare checkpointed PDF worker", {}).get("conclusion") != "success"
            or not steps.get(render, {}).get("started_at")):
        return False
    match = re.fullmatch(r"https://api.github.com/repos/" + re.escape(github.repository)
                         + r"/check-runs/([1-9]\d*)", job["check_run_url"])
    require(match, "unexpected check URL")
    annotations = github.api(f"check-runs/{match[1]}/annotations?per_page=100")
    errors = [item["message"] for item in annotations if item["annotation_level"] == "failure"]
    if any(message.startswith(RUNNER_LOSS) for message in errors):
        return steps[render].get("conclusion") != "success"
    return (BUDGET in errors and steps[render].get("conclusion") == "failure"
            and steps.get(save, {}).get("conclusion") == "success")


def recover(github, event):
    if (event["path"] not in WORKERS or event["head_branch"] != "main"
            or event["event"] != "workflow_dispatch" or event["conclusion"] != "failure"
            or not 1 <= event["run_attempt"] <= 2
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
    jobs = latest_jobs(github, event)
    blocked = {"build-portal-translated-reports", "push-portal-translated-wechat-drafts",
               "publish-customer-content", "merge-all-pdfs"}
    if any(job["name"].split(" / ")[0] in blocked and job["conclusion"] != "skipped" for job in jobs):
        return "Downstream work already started"
    failed = [job for job in jobs if job["conclusion"] not in {"success", "skipped"}]
    workers = [job for job in failed if job["conclusion"] == "failure" and interrupted(github, event, job)]
    if not workers:
        return "No interrupted PDF workers"
    # Never replay unrelated extraction, publishing or delivery failures.
    allowed = {job["id"] for job in workers}
    if all(job["id"] in allowed or job["name"] == "validate-report-delivery" for job in failed):
        endpoint = path + "/rerun-failed-jobs"
    else:
        endpoint = f"actions/jobs/{workers[0]['id']}/rerun"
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
    payload = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
    print(recover(GitHub(os.environ["GITHUB_REPOSITORY"]), payload["workflow_run"]))
