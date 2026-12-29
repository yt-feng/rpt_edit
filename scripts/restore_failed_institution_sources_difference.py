"""Recover only originals omitted from a subsequent verified Institution delivery."""
from __future__ import annotations

from github_latest_jobs import named_jobs
from base64 import b64decode
from datetime import datetime, timezone
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
import tempfile
import time
from zipfile import ZipFile

import requests

from adb_pending_intake import AdbIntake
from portal_translation_shards import digest, load_plan, selected_report, write_json
from private_workflow_handoff import download_directory, upload_directory
from validate_wechat_image_receipt_source import ReceiptSourceError
from restore_failed_institution_sources import (
    FEEDS, MANIFEST, WORKFLOW, github_json, handoff_already_recorded, read_manifest,
    record_handoff, require, selection, short_hash, step_conclusion, verify_failed_run,
)


def difference(originals, later):
    """Treat a changed edition, filename collision or relabelled PDF as ambiguous."""
    for batch in (originals, later):
        for field in ("sha256", "local_filename"):
            require(len({r[field] for r in batch}) == len(batch), "duplicate publication")
    matched, missing = [], []
    for row in originals:
        candidates = [r for r in later if any(row[k] == r[k] for k in
                      ("sha256", "local_filename", "source_page_url"))]
        if not candidates:
            missing.append(row)
            continue
        require(len(candidates) == 1 and all(row[k] == candidates[0][k] for k in
                ("institution", "source_page_url", "published", "local_filename", "sha256", "bytes")),
                "ambiguous publication overlap")
        matched.append(row)
    require(matched and missing, "expected a partial overlap")
    return matched, missing


def retry_read(read):
    for attempt in range(3):
        try:
            return read()
        except ReceiptSourceError as exc:
            if str(exc) not in {"github_network_stop", "github_http_429", "github_http_500",
                                "github_http_502", "github_http_503", "github_http_504"}:
                raise
        except (OSError, requests.RequestException):
            pass
        if attempt < 2:
            time.sleep(2 ** attempt)
    raise ValueError("Institution replay evidence unavailable")


def archive_bytes(url, size):
    # Do not forward the Actions token to the signed artifact URL.
    with requests.get(url, headers={"Authorization": "Bearer " + os.environ["GH_TOKEN"]},
                      timeout=30, allow_redirects=False) as response:
        location = response.headers.get("Location", "")
        response.raise_for_status()
        require(response.status_code == 302 and location.startswith("https://"), "invalid artifact redirect")
    with requests.get(location, stream=True, timeout=90) as response:
        response.raise_for_status()
        require(response.status_code == 200, "could not read producer artifact")
        data = bytearray()
        for block in response.iter_content(chunk_size=65536):
            data.extend(block)
            require(len(data) <= size, "oversized producer artifact")
        return data


def artifact_file(api, repo, run, name, path):
    data = api(f"actions/runs/{run}/artifacts?name={name}")
    items = data["artifacts"]
    require(len(items) == data["total_count"] == 1 and items[0]["name"] == name
            and items[0]["expired"] is False and items[0]["workflow_run"]["id"] == int(run),
            "missing or ambiguous producer artifact")
    artifact = items[0]
    require(0 < artifact["size_in_bytes"] <= 128 * 1024**2, "unexpected producer artifact size")
    url = f"https://api.github.com/repos/{repo}/actions/artifacts/{artifact['id']}/zip"
    raw = retry_read(lambda: archive_bytes(url, artifact["size_in_bytes"]))
    require(len(raw) == artifact["size_in_bytes"] and
            artifact["digest"] == "sha256:" + sha256(raw).hexdigest(), "producer artifact changed")
    with ZipFile(BytesIO(raw)) as archive:
        require(archive.namelist().count(path) == 1 and 0 < archive.getinfo(path).file_size <= 1024**2,
                "invalid producer receipt")
        return archive.read(path)


def check_coverage(receipt, count):
    require(receipt.get("delivery_complete") is True and receipt.get("wechat_verified") is True
            and receipt.get("ok") is True and receipt.get("dry_run") is False
            and receipt.get("status") == "verified" and receipt.get("verified_draft_count", 0) > 0
            and receipt.get("expected_count") == receipt.get("expected_article_count")
            == receipt.get("verified_article_count") == count
            and receipt.get("unverified_article_count", 0) == 0, "later WeChat delivery is incomplete")


def reconcile(repo, api, request, current_id):
    original, separator, covered = request.partition(":after:")
    require(separator, "expected two producer identities")
    run, date, sha = selection(original)
    other, edition, other_sha = selection(covered)
    require(int(run) < int(other) < int(current_id) and date < edition, "invalid recovery order")
    recent = api("actions/workflows/institution-latest-pdf-to-wechat.yml/runs?branch=main&per_page=3")
    require([str(r["id"]) for r in recent["workflow_runs"]] == [current_id, other, run],
            "institution delivery queue changed")
    old_name = verify_failed_run(repo, run, date, api)
    old = api(f"actions/runs/{run}")
    new = api(f"actions/runs/{other}")
    for info, expected in ((old, run), (new, other)):
        require(info["id"] == int(expected) and info["path"] == WORKFLOW and info["event"] == "schedule"
                and info["head_branch"] == "main" and info["status"] == "completed"
                and all(info[k]["full_name"] == repo for k in ("repository", "head_repository")),
                "untrusted Institution run")
    results = {}
    for info in (old, new):
        data = api(f"actions/runs/{info['id']}/attempts/{info['run_attempt']}/jobs?per_page=100")
        records = named_jobs(data["jobs"], {
            'Verify complete current delivery': 'Verify complete current WeChat delivery',
        })
        jobs = {j["name"]: j for j in records}
        require(len(jobs) == data["total_count"] and jobs["prepare-institution"]["conclusion"] == "success",
                "unverified Institution job history")
        results[info["id"]] = jobs
    upload = results[int(other)]["upload-wechat-drafts"]
    require(results[int(other)]["fetch-and-build"]["conclusion"] == "success"
            and upload["conclusion"] == "success"
            and step_conclusion(upload["steps"], "Verify complete current WeChat delivery") == "success",
            "later delivery was not checked")
    with tempfile.TemporaryDirectory() as temp:
        file = Path(temp) / MANIFEST
        def read(which, name, day, checksum):
            file.write_bytes(artifact_file(api, repo, which, name, "_institution_latest_pdfs/" + MANIFEST))
            return read_manifest(file, day, checksum)
        raw, originals, _, keys = read(run, old_name, date, sha)
        _, later, _, _ = read(other, f"institution-pdf-run-{edition}-{other}", edition, other_sha)
    receipt_name = f"institution-wechat-drafts-{edition}-{other}-attempt-{new['run_attempt']}"
    receipt = json.loads(artifact_file(api, repo, other, receipt_name,
                                     f"wechat_drafts/institutions/{edition}/delivery_verification.json"))
    check_coverage(receipt, len(later))
    overlap, pending = difference(originals, later)
    pending_names = {row["local_filename"] for row in pending}
    selected = {key: name for key, name in keys.items() if name in pending_names}
    require(len(selected) == len(pending), "residual source identity unavailable")
    jobs = results[int(run)]
    completed = [i for i in range(len(originals))
                 if jobs[f"translate-institution-report ({i})"]["conclusion"] == "success"]
    proof = dict(request=request, original_count=len(originals), delivery_run=int(other),
                 delivered_sha256=[r["sha256"] for r in overlap],
                 recovered_sha256=[r["sha256"] for r in pending], completed_indices=completed)
    data = json.loads(raw)
    data.update(downloaded=pending, downloaded_count=len(pending), recovery_difference=proof)
    return data, selected


def source_prefix(proof):
    run, date, _ = selection(proof["request"].split(":after:")[0])
    return f"_private-workflow-handoff/institutions/{run}/{date}"


def restore_sources(data, destination, state):
    proof = data["recovery_difference"]
    prefix = source_prefix(proof)
    download_directory(f"{prefix}/translation-plan.tar.gz", state)
    _, date, original_sha = selection(proof["request"].split(":after:")[0])
    plan = load_plan(state / "plan.json", institution=True)
    require(digest(state / MANIFEST) == original_sha and plan["date_folder"] == date
            and plan["reports_per_shard"] == 1 and plan["selected_count"] == proof["original_count"],
            "frozen source plan changed")
    records = {r["relative_dir"][5:] + ".pdf": r for r in plan["reports"]}
    require(len(records) == len(plan["reports"]), "ambiguous source directories")
    for row in data["downloaded"]:
        record = records[row["local_filename"]]
        number = record["global_index"]
        directory = destination / record["relative_dir"]
        download_directory(f"{prefix}/source_{number - 1}.tar.gz", directory)
        selected_report(plan, record, destination)
        status = json.loads((directory / "status.json").read_bytes())
        require(status["original_pdf_sha256"] == row["sha256"]
                and status["source_pdf"] == record["relative_dir"] + ".pdf", "frozen original changed")
    return plan


def checked_status(directory, row):
    name = Path(row["output_dir"]).name
    require(name.startswith(f"{row['global_index']:02d}-"), "invalid report directory")
    report = directory / name
    status = json.loads((report / "translation_status.json").read_bytes())
    require(row["source_report_dir"] == status["source_report_dir"]
            and row["global_index"] == status["global_index"]
            and row["translated_pdf_sha256"] == status["translated_pdf_sha256"]
            == digest(report / f"portal_translated_report_{row['global_index']:02d}.pdf")
            and row["wechat_edition_files"] == status["wechat_edition_files"]
            and all(digest(report / name) == status["wechat_edition_files"][name]
                    for name in ("source_clean.md", "translated.md", "wechat_article.md")),
            "translation or article changed")
    return status


def rebind_shard(root, old, plan, index):
    """Carry a finished report only if its exact source and global index remain unchanged."""
    record = old["reports"][index]
    require(record == plan["reports"][index] and old["date_folder"] == plan["date_folder"],
            "cannot reuse a changed report slot")
    directory = root / "portal_translated_reports" / plan["date_folder"]
    path = directory / f"translation_shard_{index}.json"
    summary = json.loads(path.read_bytes())
    require(summary["plan_sha256"] == old["plan_sha256"] and summary["translation_shard_index"] == index
            and summary["successful_count"] == 1 and not summary["failures"], "invalid prior report receipt")
    row, = summary["reports"]
    status = checked_status(directory, row)
    require(Path(status["source_report_dir"]).name == record["relative_dir"]
            and all(row[k] == status[k] == record[k] for k in (
                "global_index", "source_method", "source_markdown", "source_sha256", "source_provenance_sha256")),
            "prior translation source changed")
    summary.update(original_plan_sha256=old["plan_sha256"], plan_sha256=plan["plan_sha256"])
    write_json(path, summary)


def reuse(state, prefix):
    proof = json.loads((state / MANIFEST).read_bytes())["recovery_difference"]
    require(proof["request"] == os.environ["FAILED_INSTITUTION_REPLAY"], "recovery request changed")
    old = load_plan(Path(os.environ["RUNNER_TEMP"]) / "prior-institution-plan/plan.json", institution=True)
    plan = load_plan(state / "plan.json", institution=True)
    needed = []
    for index, record in enumerate(plan["reports"]):
        require(record == old["reports"][index], "cannot reuse a changed report slot")
        if index not in proof["completed_indices"]:
            needed.append(index)
            continue
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "old"
            key = f"translated_{index}.tar.gz"
            download_directory(f"{source_prefix(proof)}/{key}", root)
            rebind_shard(root, old, plan, index)
            upload_directory(root, f"{prefix}/{key}", include_translated_pdfs=True)
        print(f"Reused verified original PDF and WeChat article for report {index+1}")
    require(needed, "no interrupted reports left to generate")
    return needed


def verify_staged(api, current_id, data, root):
    ledger = api(f"contents/institution_feeds/recovered_intakes/{current_id}.json?ref=main")
    require(ledger["encoding"] == "base64"
            and json.loads(b64decode(ledger["content"])) == data["recovery_difference"],
            "committed difference does not match the current queue")
    summary = json.loads((root / "translation_summary.json").read_bytes())
    expected = {row["local_filename"] for row in data["downloaded"]}
    require(not summary["failures"] and summary["successful_count"] == len(expected) == len(summary["reports"])
            and {Path(r["source_report_dir"]).name[5:] + ".pdf" for r in summary["reports"]} == expected,
            "staged difference no longer matches the verified delivery")
    for row in summary["reports"]:
        checked_status(root, row)


def handoff_keys(feeds, rows, keys):
    # A recovered-publication key prevents rediscovery, but a rate-limited
    # ADB item retires only when its original RSS GUID has a durable receipt.
    seen = json.loads((feeds / "seen_state.json").read_bytes())["items"]
    selected = dict(keys)
    queue = AdbIntake(feeds / "pending_intake/adb.json", {}, datetime.now(timezone.utc))
    for row in rows:
        if row["institution"] != "adb":
            continue
        page = row["source_page_url"]
        require(f"copublished:{row['published']}:{page}" not in seen, "already delivered by a copublisher")
        matches = [(guid, item) for guid, item in queue.items.items()
                   if item["source_url"] == page or row["local_filename"].endswith("_" + short_hash("adb:" + guid) + ".pdf")]
        if not matches:
            continue
        require(len(matches) == 1, "ambiguous ADB queue identity")
        guid, item = matches[0]
        key = "adb:" + guid
        require(item["source_url"] == page and item["title"] == row["title"] and item["published"] == row["published"]
                and row["local_filename"].endswith(f"_{short_hash(key)}.pdf"),
                "queued ADB publication changed")
        selected[key] = row["local_filename"]
    require(not set(selected).intersection(seen) and not handoff_already_recorded(rows, selected, seen),
            "a remaining source has an existing receipt or unresolved state")
    return selected


def main(operation):
    repo = os.environ["GITHUB_REPOSITORY"]
    require(os.environ["GITHUB_EVENT_NAME"] == "workflow_dispatch"
            and os.environ["GITHUB_WORKFLOW_REF"] == f"{repo}/{WORKFLOW}@refs/heads/main",
            "manual main producer required")
    current_id = os.environ["GITHUB_RUN_ID"]
    def api(path):
        return retry_read(lambda: github_json(repo, path, os.environ["GH_TOKEN"]))
    data, keys = reconcile(repo, api, os.environ["FAILED_INSTITUTION_REPLAY"], current_id)
    date, rows = data["date"], data["downloaded"]
    manifest = Path("_institution_latest_pdfs") / MANIFEST
    if operation == "verify":
        verify_staged(api, current_id, data, Path("portal_translated_reports/institutions") / date)
    else:
        keys = handoff_keys(FEEDS, rows, keys)
        if operation == "restore":
            destination = Path("xhs_notes/institutions") / date
            require(not destination.exists(), "recovery directory must be empty")
            restore_sources(data, destination, Path(os.environ["RUNNER_TEMP"]) / "prior-institution-plan")
            write_json(manifest, data)
            with open(os.environ["GITHUB_OUTPUT"], "a") as output:
                print(f"date_folder={date}\npdf_count={len(rows)}\nsource_health=accepted_source_recovery", file=output)
        elif operation == "record":
            require(json.loads(manifest.read_bytes()) == data, "recovery selection changed before recording")
            record_handoff(FEEDS, date, rows, keys)
            write_json(FEEDS / "recovered_intakes" / f"{os.environ['GITHUB_RUN_ID']}.json", data["recovery_difference"])
        else:
            raise ValueError("Unknown recovery action")
    print(f"Verified {len(data['recovery_difference']['delivered_sha256'])} delivered and {len(rows)} remaining reports")


if __name__ == "__main__":
    import sys
    main(sys.argv[1])
