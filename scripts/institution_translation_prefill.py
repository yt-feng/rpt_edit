"""Prepare offline memo parts while an interrupted Institution report resumes.

Only the existing recovery controller can merge them, after another verified
deadline and final save. No part worker writes a renderer checkpoint.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import sys
import tarfile
from tempfile import TemporaryDirectory

from github_latest_jobs import latest_jobs
import pdf_line_prefill
import pdf_part_cache as cache
import plan_pdf_prefill as bundles
import portal_translation_shards as shards
from private_translation_checkpoint import checkpoint_key
import private_workflow_handoff as handoff
from recover_neutral_runner_loss import GitHub, require
import resume_interrupted_pdf_workers as recovery

PARTS = 12
POLICY = ("hymt_translation_model_manifest.json", "hymt_offline_translation.py",
          "compare_hymt_translation.py", "financial_quantity_integrity.py",
          "offline_translation.py", "report_extraction_source.py",
          "build_portal_translated_reports.py", "pdf_line_prefill.py")


def policy(github=None, revision=None):
    # Git blob identities bind the pinned model, parser and validators to
    # the revision actually checked out by the interrupted worker.
    blobs = {}
    for name in POLICY:
        body = Path(__file__).with_name(name).read_bytes()
        blobs[name] = hashlib.sha1(f"blob {len(body)}\0".encode() + body).hexdigest()
    if github is not None:
        root = github.api(f"git/trees/{revision}")
        scripts, = [r["sha"] for r in root["tree"] if r["path"] == "scripts" and r["type"] == "tree"]
        tree = github.api(f"git/trees/{scripts}")
        require(not tree["truncated"] and blobs == {
            r["path"]: r["sha"] for r in tree["tree"] if r["path"] in POLICY and r["type"] == "blob"
        }, "institution_prefill_policy_changed")
    return hashlib.sha256(json.dumps(blobs, sort_keys=True).encode()).hexdigest()


def source(github, run, job, temp):
    index = int(re.fullmatch(r"translate-institution-report \((\d+)\)", job["name"])[1])
    log = github.api(f"actions/jobs/{job['id']}/logs", raw=True)
    # On a runtime cache miss, the subsequent model setup checks out a
    # different 40-character llama.cpp revision in the same job.
    checkout = log.split("Downloaded private handoff:", 1)[0]
    revision, = re.findall(r"^\S+Z\s+ref: ([a-f0-9]{40})\s*$", checkout, re.MULTILINE)
    require(revision == run["head_sha"] == job["head_sha"] and run["id"] == job["run_id"],
            "institution_prefill_revision_mismatch")
    _, key, count = recovery.CHECKPOINT.findall(log.partition(f"##[error]{recovery.BUDGET}")[2])[0]
    date = key.rsplit("/", 1)[-1][:6]
    prefix = f"_private-workflow-handoff/institutions/{run['id']}/{date}"
    for item in ("translation-plan", f"source_{index}"):
        require(f"Downloaded private handoff: key={prefix}/{item}.tar.gz," in log,
                "unexpected_institution_prefill_source")
    handoff.download_directory(f"{prefix}/translation-plan.tar.gz", temp / "state")
    plan = shards.load_plan(temp / "state/plan.json", institution=True)
    record, = shards.shard_records(plan, index)
    require(plan["date_folder"] == date and plan["reports_per_shard"] == 1
            and key == checkpoint_key("institution-" + record["source_sha256"][:32], date),
            "institution_prefill_checkpoint_mismatch")
    return plan, record, prefix, key, int(count)


def part_keys(run_id, plan, record):
    prefix = (f"_workflow-cache/report-translation-parts/institution-v1/{run_id}/"
              f"{plan['plan_sha256']}/{policy()}/zh/{record['global_index']}/{PARTS}")
    return [f"{prefix}/{part}.tar.gz" for part in range(PARTS)]


def completed_part(memo, key):
    """Verify a previously written part independently of the seed and other parts."""
    try:
        with TemporaryDirectory() as temp:
            return cache.collect(Path(temp), memo, [key], require_complete=False)
    except (ValueError, FileNotFoundError, tarfile.ReadError, EOFError):
        pass
    except RuntimeError as error:
        if not str(error).startswith("R2 checksum verification failed for "):
            raise
    print("::warning::Invalid private part receipt. Recomputing this part from the verified source.")
    return False


def candidate(github, run_id):
    require(re.fullmatch("[1-9][0-9]{0,19}", run_id), "invalid_institution_prefill_run")
    path = f"actions/runs/{run_id}"
    run = github.api(path)
    require(run["id"] == int(run_id) and run["path"] == recovery.INSTITUTION
            and run["head_branch"] == "main" and run["event"] == "schedule"
            and all(run[k]["full_name"] == github.repository for k in ("repository", "head_repository")),
            "unexpected_institution_prefill_producer")
    latest = github.api("actions/workflows/institution-latest-pdf-to-wechat.yml/runs?branch=main&per_page=1")
    if [r["id"] for r in latest["workflow_runs"]] != [run["id"]]:
        return None
    if not ((run["run_attempt"] == 1 and run["status"] == "completed"
             and run["conclusion"] in {"failure", "success"})
            or (run["run_attempt"] == 2 and run["status"] in ("queued", "in_progress"))):
        return None
    jobs = latest_jobs(github.api, path + "/attempts/1")["jobs"]
    if not recovery.before_institution_handoff(jobs):
        return None
    workers = [j for j in jobs if j["conclusion"] == "failure" and j["run_attempt"] == 1
               and recovery.interrupted_institution(github, j)]
    if len(workers) != 1:
        return None
    if run["run_attempt"] == 2 and run["status"] == "in_progress":
        live = latest_jobs(github.api, path)["jobs"]
        if not any(j["name"] == workers[0]["name"] and j["run_attempt"] == 2
                   and j["status"] in ("in_progress", "queued") for j in live):
            return None
    return run, workers[0]


def prepare(github, run_id, temp):
    selected = candidate(github, run_id)
    if not selected:
        print("No eligible interrupted Institution report.")
        return
    run, job = selected
    policy(github, run["head_sha"])
    plan, record, prefix, _, _ = source(github, run, job, temp)
    keys = part_keys(run_id, plan, record)
    available = set(handoff.list_keys(keys[0].rsplit("/", 1)[0]))
    pending = [index for index, key in enumerate(keys)
               if key not in available or not completed_part(cache.memo_root(record), key)]
    if not pending:
        print("Verified all existing offline parts for this source and model.")
        return
    number = record["global_index"]
    date_dir = temp / "xhs_notes/institutions" / plan["date_folder"]
    report = date_dir / record["relative_dir"]
    handoff.download_directory(f"{prefix}/source_{number - 1}.tar.gz", report)
    shards.selected_report(plan, record, date_dir)
    if pdf_line_prefill.estimate_parts(report) <= 1:
        return
    bundles.publish_bundle(plan, number, report, handoff.build_r2_client(), handoff.r2_bucket())
    with open(os.environ["GITHUB_OUTPUT"], "a") as output:
        print(f"plan={plan['plan_sha256']}", file=output)
        print(f"report={number}", file=output)
        print(f"parts={json.dumps(pending)}", file=output)


def prefill(temp, run_id, digest, number, part):
    require(re.fullmatch("[1-9][0-9]{0,19}", run_id) and 0 <= part < PARTS, "invalid_prefill_part")
    root = temp / "bundle"
    handoff.download_directory(bundles.bundle_key(digest, number), root)
    plan = shards.load_plan(root / "plan.json", institution=True)
    require(plan["plan_sha256"] == digest and 1 <= number <= plan["selected_count"], "unexpected_prefill_plan")
    record = plan["reports"][number - 1]
    require(re.fullmatch(r"[0-9]{6}", plan["date_folder"]), "invalid_prefill_date")
    date_dir = temp / plan["date_folder"]
    date_dir.mkdir()
    report = date_dir / record["relative_dir"]
    (root / "report").rename(report)
    shards.selected_report(plan, record, date_dir)
    clean = report / "prefill_clean.md"
    require(shards.digest(clean) == (report / "prefill_clean.sha256").read_text().strip(),
            "institution_prefill_source_changed")
    directory, memo = temp / "cache", cache.memo_root(record)
    key = part_keys(run_id, plan, record)[part]
    if completed_part(memo, key):
        print("Verified completed Institution part. Skipping translation.")
        return
    directory.mkdir()
    seed = checkpoint_key("institution-" + record["source_sha256"][:32], plan["date_folder"])
    handoff.download_directory(seed, temp / "seed")
    cache.install(directory, cache.memos(temp / "seed", memo))
    stats = pdf_line_prefill.prefill(clean.read_text(), directory / memo, part, PARTS)
    cache.save(directory, memo, key, complete=True)
    print(json.dumps(stats))


def merge(github, run, job, current, temp):
    plan, record, _, key, count = source(github, run, job, temp)
    keys = part_keys(run["id"], plan, record)
    if set(handoff.list_keys(keys[0].rsplit("/", 1)[0])) != set(keys):
        print("No complete Institution part set. Keeping the original translation checkpoint.")
        return
    policy(github, run["head_sha"])
    client, bucket = handoff.build_r2_client(), handoff.r2_bucket()
    before = client.head_object(Bucket=bucket, Key=key)
    directory = temp / "checkpoint"
    require(handoff.download_directory(key, directory, client=client, bucket=bucket) == count,
            "institution_prefill_final_save_changed")
    cache.collect(directory, cache.memo_root(record), keys, require_complete=True)
    archive = temp / "merged.tar.gz"
    merged, _, digest = handoff.create_archive(directory, archive)
    if merged == count:
        return
    require(merged > count and current(), "institution_prefill_attempt_changed")
    with archive.open("rb") as data:
        client.put_object(Bucket=bucket, Key=key, Body=data, IfMatch=before["ETag"],
                          ContentType="application/gzip", Metadata={"sha256": digest})
    require(client.head_object(Bucket=bucket, Key=key)["Metadata"]["sha256"] == digest,
            "institution_prefill_merge_unconfirmed")
    print(f"Verified {len(keys)} offline parts. Preserved {count} files and added {merged-count} memos.")


if __name__ == "__main__":
    with TemporaryDirectory() as temporary:
        env = os.environ
        if sys.argv[1] == "check":
            # No third-party packages or storage credentials needed for normal completions.
            if candidate(GitHub(env["GITHUB_REPOSITORY"]), env["SOURCE_RUN_ID"]):
                with open(env["GITHUB_OUTPUT"], "a") as output:
                    print("eligible=true", file=output)
        elif sys.argv[1] == "plan":
            prepare(GitHub(env["GITHUB_REPOSITORY"]), env["SOURCE_RUN_ID"], Path(temporary))
        elif sys.argv[1] == "part":
            prefill(Path(temporary), env["SOURCE_RUN_ID"], env["PLAN"], int(env["REPORT"]), int(env["PART"]))
        else:
            raise SystemExit("Unexpected operation")
