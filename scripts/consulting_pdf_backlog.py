#!/usr/bin/env python3
"""Keep discovered consulting originals retryable when the search results change."""

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re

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


def restore(root, queue, archive, seen_path, fetch=download_pdf, discovery_exit=0):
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
    failures = []
    with requests.Session() as session:
        session.headers.update(source_request_headers())
        for key, row in pending.items():
            if row["institution"] not in manifest["institutions"] or key in live:
                continue
            name, expected = key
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
                    or hashlib.sha256(dest.read_bytes()).hexdigest() != expected):
                dest.unlink(missing_ok=True)
                failures.append(name)
                continue
            current.append(row)
            if key not in archived:
                append_archive(archive, row)
            seen["items"][source_key(row)] = {
                "first_seen": datetime.now(timezone.utc).date().isoformat(), "status": "downloaded"}
            print(f"Restored pending consulting original {name} ({row['bytes']} bytes)")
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
    parser.add_argument("operation", choices=("stage", "restore", "acknowledge"))
    parser.add_argument("--root", type=Path, default=Path("_consulting_latest_pdfs"))
    parser.add_argument("--discovery-exit", type=int, choices=(0, 2), default=0)
    parser.add_argument("--translations", type=Path)
    args = parser.parse_args()
    if args.operation == "stage":
        stage(args.root, QUEUE)
    elif args.operation == "restore":
        restore(args.root, QUEUE, ARCHIVE, SEEN, discovery_exit=args.discovery_exit)
    else:
        if args.translations is None:
            parser.error("acknowledge requires --translations")
        acknowledge(args.root, QUEUE, args.translations)


if __name__ == "__main__":
    main()
