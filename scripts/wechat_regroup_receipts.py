"""Bind same-day regrouping to exact production upload attempts and diagnostic artifacts."""
from datetime import date, timedelta
import json
import os
from pathlib import Path
import re

from wechat_attempt_history import GitHubHistory, require


PRODUCERS = {
    ".github/workflows/dropbox-latest-pdf-to-xhs-sharded.yml":
        ("push-xhs-notes-wechat-drafts", "Upload generated xhs notes to WeChat drafts", "xhs-notes", 1),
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


def bind_upload(repository, run_id, publication_date, history):
    run = history.get()
    require(run.get("id") == int(run_id) and run.get("head_repository", {}).get("full_name") == repository
            and run.get("repository", {}).get("full_name") == repository and run.get("head_branch") == "main"
            and run.get("event") in {"workflow_dispatch", "schedule"} and run.get("path") in PRODUCERS
            and run.get("status") == "completed" and run.get("conclusion") in {"success", "failure"},
            "unrecognized_production_regroup_upload")
    attempt = run["run_attempt"]
    job_name, submit, prefix, day_offset = PRODUCERS[run["path"]]
    jobs = [job for job in history.jobs(attempt) if job["name"] == job_name]
    require(len(jobs) == 1 and jobs[0].get("run_id") == int(run_id) and jobs[0].get("run_attempt") == attempt
            and jobs[0].get("status") == "completed", "regroup_upload_job_binding_failed")
    for name in (submit, "Archive WeChat draft diagnostics"):
        steps = [s for s in jobs[0].get("steps", []) if s.get("name") == name]
        require(len(steps) == 1 and steps[0].get("status") == "completed" and steps[0].get("conclusion") == "success",
                "regroup_upload_or_archive_step_not_verified")
    day = (publication_date - timedelta(days=day_offset)).strftime("%y%m%d")
    name = f"{prefix}-wechat-drafts-{day}-{run_id}-attempt-{attempt}"
    artifacts = [row for row in history.artifacts() if row.get("name") == name]
    require(len(artifacts) == 1 and artifacts[0].get("expired") is False, "exact_regroup_artifact_unavailable")
    artifact = artifacts[0]
    owner = artifact.get("workflow_run", {})
    require(type(artifact.get("id")) is int and artifact["id"] > 0 and owner.get("id") == int(run_id)
            and owner.get("head_sha") == run.get("head_sha") and bool(run.get("head_sha")),
            "regroup_artifact_run_mismatch")
    return dict(run_id=run_id, attempt=attempt, artifact_id=artifact["id"], artifact_name=name,
                workflow=run["path"], head_sha=run["head_sha"])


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
