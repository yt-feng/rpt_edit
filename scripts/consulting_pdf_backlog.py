#!/usr/bin/env python3
"""Keep discovered consulting originals retryable when the search results change."""

from github_latest_jobs import named_jobs
import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile

import requests

from fetch_institution_latest_pdfs import (
    INSTITUTIONS, append_archive, download_pdf, short_hash, slug, source_request_headers,
    write_github_output,
)


MANIFEST = "institution_run_manifest.json"
QUEUE = Path("institution_feeds/consulting_pending_pdfs.json")
ARCHIVE = Path("institution_feeds/consulting_pdf_archive.jsonl")
SEEN = Path("institution_feeds/consulting_seen_state.json")


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def save(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def source_key(row):
    return row["institution"] + ":" + row["source_page_url"]


def identity(row):
    key = source_key(row)
    cfg = INSTITUTIONS[row["institution"]]
    name = f"{cfg['token']}_{slug(row['title'])}_{short_hash(key)}.pdf"
    if (row["local_filename"] != name or not re.fullmatch(r"[0-9a-f]{64}", row["sha256"])
            or not row["pdf_url"].startswith("https://") or not 0 < row["bytes"] <= 60 * 1024 * 1024):
        raise ValueError("Invalid pending consulting PDF identity")
    return (name, row["sha256"])


def pending_rows(queue):
    return {identity(row): row for row in read_json(queue)}


def stage(root, queue):
    pending = pending_rows(queue)
    for row in read_json(root / MANIFEST)["downloaded"]:
        pending.setdefault(identity(row), row)
    save(queue, list(pending.values()))


def restore(root, queue, archive, seen_path, fetch=download_pdf, discovery_exit=0, expected=None):
    manifest = read_json(root / MANIFEST)
    current = manifest["downloaded"]
    live = {identity(row) for row in current}
    archived = set()
    with archive.open(encoding="utf-8") as history:
        for line in history:
            row = json.loads(line)
            archived.add((row.get("local_filename"), row.get("sha256")))
    seen = read_json(seen_path)
    pending = pending_rows(queue)
    if expected is not None:
        if not expected or not expected.keys() <= pending.keys() or current:
            raise ValueError("The requested consulting originals are no longer pending")
        pending = expected
    failures = []
    with requests.Session() as session:
        session.headers.update(source_request_headers())
        for key, row in pending.items():
            if row["institution"] not in manifest["institutions"] or key in live:
                continue
            name, expected_sha = key
            dest = root / name
            if dest.exists():
                # A new edition can use the same name. Never replace the live PDF.
                failures.append(name)
                continue
            cfg = INSTITUTIONS[row["institution"]]
            used, status = fetch(session, [row["pdf_url"]], dest, 60, row["bytes"],
                                 impersonate=cfg.get("impersonate", False),
                                 profile=cfg.get("impersonate_profile"))
            if (status != "ok" or used != row["pdf_url"] or not dest.is_file()
                    or dest.stat().st_size != row["bytes"]
                    or hashlib.sha256(dest.read_bytes()).hexdigest() != expected_sha):
                dest.unlink(missing_ok=True)
                failures.append(name)
                continue
            current.append(row)
            if key not in archived:
                append_archive(archive, row)
            seen["items"][source_key(row)] = {
                "first_seen": datetime.now(timezone.utc).date().isoformat(), "status": "downloaded"}
            print(f"Restored pending consulting original {name} ({row['bytes']} bytes)")
    if expected is not None and (failures or len(current) != len(expected)):
        raise RuntimeError("Could not restore every original from the failed consulting batch")
    save(seen_path, seen)
    manifest["downloaded_count"] = len(current)
    manifest["pending_restore_failures"] = failures
    save(root / MANIFEST, manifest)
    write_github_output("pdf_count", str(len(current)))
    if failures:
        print(f"::warning::{len(failures)} pending consulting original(s) could not be verified")
        if not current:
            raise RuntimeError("Pending consulting originals remain unprocessed")
    if discovery_exit and not current:
        raise RuntimeError("Source discovery could not verify zero new consulting PDFs")


def failed_artifact(github, run_id, date):
    run = github.api(f"actions/runs/{run_id}")
    quiet = run.get("event") == "schedule" and run.get("conclusion") == "success"
    if (run.get("id") != int(run_id) or run.get("path") != ".github/workflows/consulting-latest-pdf-to-wechat.yml"
            or run.get("head_branch") != "main" or (run.get("conclusion") != "failure" and not quiet)
            or type(run.get("run_attempt")) is not int or run["run_attempt"] < 1
            or run.get("status") != "completed" or run["head_repository"]["full_name"] != github.repository):
        raise ValueError("Expected a failed main consulting producer")
    for attempt in range(1, run["run_attempt"] + 1):
        data = github.api(f"actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100")
        records = named_jobs(data["jobs"], {
            'Build translated documents': 'Build Portal translated report PDFs',
            'Upload translated documents to private storage': 'Upload translated reports to private R2 handoff',
        })
        jobs = {job["name"]: job for job in records}
        build = jobs["fetch-and-build"]
        steps = {step["name"]: step["conclusion"] for step in build["steps"]}
        markers = [s["conclusion"] for s in build["steps"] if s["name"] == "Record incomplete scheduled work"]
        if quiet and (build.get("conclusion") != "failure" or markers != ["success"]):
            raise ValueError("Scheduled consulting failure was not recorded")
        if (len(jobs) != data["total_count"] or jobs["upload-wechat-drafts"]["conclusion"] != "skipped"
                or steps.get("Upload translated reports to private R2 handoff") != "skipped"
                or steps.get("Build Portal translated report PDFs") != "failure"
                or steps.get("Save completed private report translations even on failure") != "success"):
            raise ValueError("An attempt lacks its saved checkpoint or may have reached delivery")
    return f"consulting-pdf-run-{date}-{run_id}-attempt-{run['run_attempt']}"


def replay_manifest(root, raw, date, checksum, queue, archive, seen, fetch=download_pdf):
    if hashlib.sha256(raw).hexdigest() != checksum:
        raise ValueError("The failed consulting manifest checksum changed")
    manifest = json.loads(raw)
    rows = manifest["downloaded"]
    expected = {identity(row): row for row in rows}
    if (manifest["date"] != date or not 1 <= len(rows) == manifest["downloaded_count"] == len(expected)
            or any(row["institution"] not in {"bcg", "mckinsey"} for row in rows)):
        raise ValueError("Invalid failed consulting intake")
    root.mkdir(parents=True, exist_ok=False)
    manifest.update(downloaded=[], downloaded_count=0)
    save(root / MANIFEST, manifest)
    restore(root, queue, archive, seen, fetch=fetch, expected=expected)
    write_github_output("date_folder", date)


def replay(root, request):
    from recover_neutral_runner_loss import GitHub
    from restore_failed_institution_sources import selection
    run_id, date, checksum = selection(request)
    github = GitHub(os.environ["GITHUB_REPOSITORY"])
    name = failed_artifact(github, run_id, date)
    with tempfile.TemporaryDirectory() as directory:
        subprocess.run(["gh", "run", "download", run_id, "--repo", github.repository, "--name", name,
                        "--dir", directory], timeout=90, check=True)
        manifest = Path(directory) / root.name / MANIFEST
        if manifest.is_symlink() or not 0 < manifest.stat().st_size <= 1024 * 1024:
            raise ValueError("Invalid failed consulting artifact")
        replay_manifest(root, manifest.read_bytes(), date, checksum, QUEUE, ARCHIVE, SEEN)


def acknowledge(root, queue, translations):
    inventory = {identity(row) for row in read_json(root / MANIFEST)["downloaded"]}
    if not inventory:
        return
    summary = read_json(translations / "translation_summary.json")
    accepted = set()
    for report in summary["reports"]:
        # The extraction receipt binds the exact input bytes to the translated
        # source directory. Display titles and translation ordinals can change.
        source = read_json(Path(report["source_report_dir"]) / "status.json")
        filename = re.fullmatch(r"[0-9]{4}-(.+\.pdf)", source["source_pdf"])
        key = (filename.group(1), source["original_pdf_sha256"]) if filename else None
        if key not in inventory or key in accepted:
            raise ValueError("Translated consulting PDF does not match the fetched originals")
        accepted.add(key)
    if not accepted or len(accepted) != summary["successful_count"] or summary["failures"]:
        raise ValueError("Consulting handoff contains incomplete translation receipts")
    pending = pending_rows(queue)
    for key in accepted:
        del pending[key]
    save(queue, list(pending.values()))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("stage", "restore", "acknowledge", "replay"))
    parser.add_argument("--root", type=Path, default=Path("_consulting_latest_pdfs"))
    parser.add_argument("--discovery-exit", type=int, choices=(0, 2), default=0)
    parser.add_argument("--translations", type=Path)
    parser.add_argument("--request", default="")
    args = parser.parse_args()
    if args.operation == "replay":
        replay(args.root, args.request)
    elif args.operation == "stage":
        stage(args.root, QUEUE)
    elif args.operation == "restore":
        restore(args.root, QUEUE, ARCHIVE, SEEN, discovery_exit=args.discovery_exit)
    else:
        if args.translations is None:
            parser.error("acknowledge requires --translations")
        acknowledge(args.root, QUEUE, args.translations)


if __name__ == "__main__":
    main()
