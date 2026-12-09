#!/usr/bin/env python3
"""Read production index coverage; emit counts only, never text, IDs or object keys."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path

from summarize_portal_growth_range import r2_client


def chart_coverage(stream, catalog_ids):
    # Chart descriptions and image data grow continuously. Parse the index
    # once and retain only the counters and the current report ID.
    import ijson

    counts = dict(measured_reports=0, measured_images=0, reports_with_report_id=0,
                  reports_matching_catalog=0, reports_missing_report_id=0, images_with_id=0)
    fields = {"updated_at_bjt": "updated_at", "report_count": "declared_reports", "item_count": "declared_images"}
    report_id = None
    saw_reports = False
    for path, event, value in ijson.parse(stream):
        if path in fields and event in {"string", "number", "null"}:
            counts[fields[path]] = value
        elif path == "reports" and event == "start_array":
            saw_reports = True
        elif path == "reports.item" and event == "start_map":
            report_id = None
        elif path == "reports.item.report_id" and event in {"string", "number"}:
            report_id = str(value) if value else None
        elif path == "reports.item" and event == "end_map":
            counts["measured_reports"] += 1
            counts["reports_with_report_id"] += bool(report_id)
            counts["reports_missing_report_id"] += not report_id
            counts["reports_matching_catalog"] += report_id in catalog_ids
        elif path == "reports.item.charts.item" and event == "start_map":
            counts["measured_images"] += 1
        elif path == "reports.item.charts.item.id" and event in {"string", "number"}:
            counts["images_with_id"] += bool(value)
    if not saw_reports:
        raise ValueError("Invalid chart index")
    return counts


def coverage_summary(catalog_ids, research, charts):
    if research.get("index_kind") != "report-research-random-access":
        raise ValueError("Unexpected research manifest kind")
    return {
        "observed_at": datetime.now(timezone.utc).isoformat(),
        "catalog_reports": len(catalog_ids),
        "research": {
            "reports": research.get("item_count"),
            "full_text_reports": research.get("full_text_item_count"),
            "partial_excerpt_reports": research.get("partial_excerpt_item_count"),
            "evidence_chunks": research.get("chunk_count"),
            "min_full_text_chars": research.get("chunking", {}).get("min_full_text_chars"),
            "per_query_report_limit": research.get("report_limit"),
        },
        "charts": charts,
        "scope_note": "Catalog, research text corpus and chart corpus are separate inventories; counts do not establish full-text or chart coverage for every source.",
    }


def read_json(client, bucket, key, max_bytes):
    response = client.get_object(Bucket=bucket, Key=key)
    with response["Body"] as body:
        data = body.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError("Coverage input exceeds bounded read size")
    return json.loads(data)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--catalog", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    client = r2_client()
    bucket = os.environ["R2_BUCKET"]
    catalog = json.loads(args.catalog.read_text())
    catalog_ids = {str(row["id"]) for row in catalog["items"] if row.get("id")}
    research = read_json(client, bucket, "_report-research/v1/manifest.json", 1024 * 1024)
    with client.get_object(Bucket=bucket, Key="_chart-search/v1/index.json")["Body"] as stream:
        result = coverage_summary(catalog_ids, research, chart_coverage(stream, catalog_ids))
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
