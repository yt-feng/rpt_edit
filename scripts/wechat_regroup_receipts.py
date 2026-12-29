"""Bind same-day regrouping to exact production upload attempts and diagnostic artifacts."""
from github_latest_jobs import named_jobs
from datetime import date, timedelta
import json
import os
from pathlib import Path
import re

from wechat_attempt_history import GitHubHistory, require


PRODUCERS = {
    ".github/workflows/dropbox-latest-pdf-to-xhs-sharded.yml":
        ("push-xhs-notes-wechat-drafts", "Upload generated xhs notes to WeChat drafts", "xhs-notes", 1),
    ".github/workflows/ark-invest-feed-to-wechat.yml":
        ("upload-wechat-drafts", "Build and upload WeChat drafts", "ark-invest", 0),
    ".github/workflows/institution-latest-pdf-to-wechat.yml":
        ("upload-wechat-drafts", "Build and upload WeChat drafts", "institution", 0),
    ".github/workflows/consulting-latest-pdf-to-wechat.yml":
        ("upload-wechat-drafts", "Build and upload WeChat drafts", "consulting", 0),
}
ID = re.compile(r"[1-9][0-9]{0,19}")


def run_ids(primary, extras):
    ids = [primary, *(part.strip() for part in extras.split(","))]
    require(2 <= len(ids) <= 4 and len(set(ids)) == len(ids) and all(ID.fullmatch(i) for i in ids),
            "expected_one_to_three_distinct_extra_production_runs")
    return ids


DAILY_WORKFLOW = ".github/workflows/dropbox-latest-pdf-to-xhs-sharded.yml"
RECOVERY_WORKFLOW = ".github/workflows/recover-private-wechat-handoff.yml"
PORTAL_UPLOAD = ("push-portal-translated-wechat-drafts", "Upload Portal translated reports to WeChat drafts",
                 "portal-translated", 1)
RECOVERY_UPLOAD = ("recover", "Upload and read back recovered drafts", "recovered", 0)


def attempt_artifact_name(prefix, day, run_id, attempt):
    folder = "" if prefix == "recovered" else day + "-"
    return f"{prefix}-wechat-drafts-{folder}{run_id}-attempt-{attempt}"


def bind_upload(repository, run_id, publication_date, history, *, artifact=None):
    run = history.get()
    auto = artifact is not None
    supported = set(PRODUCERS) | ({RECOVERY_WORKFLOW} if auto else set())
    require(run.get("id") == int(run_id) and run.get("head_repository", {}).get("full_name") == repository
            and run.get("repository", {}).get("full_name") == repository and run.get("head_branch") == "main"
            and run.get("event") in {"workflow_dispatch", "schedule"} and run.get("path") in supported,
            "unrecognized_production_regroup_upload")
    # Daily translations may continue for hours after the upload job completed.
    require((run.get("status") == "completed" and run.get("conclusion") in {"success", "failure"})
            or (auto and run.get("status") in {"queued", "in_progress", "waiting", "pending", "completed"}),
            "production_regroup_run_incomplete")
    workflow = run["path"]
    spec = RECOVERY_UPLOAD if workflow == RECOVERY_WORKFLOW else PRODUCERS[workflow]
    if auto and workflow == DAILY_WORKFLOW and artifact["name"].startswith("portal-translated-wechat-drafts-"):
        spec = PORTAL_UPLOAD
    job_name, submit, prefix, day_offset = spec
    day = (publication_date - timedelta(days=day_offset)).strftime("%y%m%d")
    attempt = run["run_attempt"]
    if auto:
        suffix = re.search(r"-attempt-([1-9][0-9]*)(-retry)?$", artifact["name"])
        require(suffix and 1 <= int(suffix[1]) <= attempt, "regroup_upload_attempt_invalid")
        attempt = int(suffix[1])
    name = attempt_artifact_name(prefix, day, run_id, attempt)
    artifacts = history.artifacts()
    variants = [row for row in artifacts if row.get("name") in {name, name + "-retry"} and row.get("expired") is False]
    require(variants and len(variants) == len({row["name"] for row in variants}), "exact_regroup_artifact_unavailable")
    if auto:
        variants = [row for row in variants if row["id"] == artifact["id"] and row["name"] == artifact["name"]]
        require(len(variants) == 1, "exact_regroup_artifact_unavailable")
    receipt = sorted(variants, key=lambda row: row["name"] != name)[0]
    owner = receipt.get("workflow_run", {})
    require(type(receipt.get("id")) is int and receipt["id"] > 0 and owner.get("id") == int(run_id)
            and owner.get("head_sha") == run.get("head_sha") and bool(run.get("head_sha")),
            "regroup_artifact_run_mismatch")
    records = named_jobs(history.jobs(attempt), {
        'Upload generated notes as drafts': 'Upload generated xhs notes to WeChat drafts',
        'Build and upload drafts': 'Build and upload WeChat drafts',
        'Upload translated documents as drafts': 'Upload Portal translated reports to WeChat drafts',
        'Archive draft diagnostics': 'Archive WeChat draft diagnostics',
    })
    jobs = [job for job in records if job["name"] == job_name]
    require(len(jobs) == 1 and jobs[0].get("run_id") == int(run_id) and jobs[0].get("run_attempt") == attempt
            and jobs[0].get("status") == "completed", "regroup_upload_job_binding_failed")
    for step_name in (submit, "Archive WeChat draft diagnostics"):
        steps = [s for s in jobs[0].get("steps", []) if s.get("name") == step_name]
        require(len(steps) == 1 and steps[0].get("status") == "completed" and steps[0].get("conclusion") == "success",
                "regroup_upload_or_archive_step_not_verified")
    result = dict(run_id=run_id, attempt=attempt, artifact_id=receipt["id"], artifact_name=receipt["name"],
                  workflow=workflow, head_sha=run["head_sha"])
    if auto:
        result["day_offset"] = day_offset
    return result


def main():
    env = os.environ
    require(env.get("REGROUP_MATCH_CURRENT") == "true" and env.get("AUDIT_PRESENCE") != "true"
            and env.get("RESTORE_MISSING") != "true", "receipt_bundle_requires_exclusive_live_regroup")
    day = date.fromisoformat(env["REGROUP_DATE"])
    repo = env["GITHUB_REPOSITORY"]
    receipts = [bind_upload(repo, i, day, GitHubHistory(repo, i, env["GH_TOKEN"]))
                for i in run_ids(env["SOURCE_RUN_ID"], env["REGROUP_EXTRA_RUNS"])]
    require(receipts[0]["artifact_name"] == env["ARTIFACT_NAME"], "primary_regroup_artifact_name_mismatch")
    Path("_wechat_regroup_bundle.json").write_text(json.dumps(receipts))
    with open(env["GITHUB_OUTPUT"], "a") as output:
        for i, row in enumerate(receipts):
            print(f"run{i}={row['run_id']}", file=output)
            print(f"artifact{i}={row['artifact_id']}", file=output)


if __name__ == "__main__":
    main()
