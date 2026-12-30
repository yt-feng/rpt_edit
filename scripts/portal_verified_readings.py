#!/usr/bin/env python3
"""Materialize accepted, source-bound readings in a disposable catalog checkout.

The delivery system remains read-only. Never extract a receipt or publish a
checkpoint. Only the site's sanitized archive schema crosses this boundary.
"""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import date, datetime, timedelta, timezone
import gzip
import io
import json
from pathlib import Path
import re
import tarfile
import tempfile

import build_portal_suite_site as site
from portal_report_visibility import retirement_floor, retired_report_ids
import progressive_wechat_delivery as delivery
from progressive_wechat_delivery import digest, encoded, require, validate_plan
from push_portal_translated_to_wechat_drafts import draft_group_key
from push_xhs_notes_to_wechat_drafts import hard_blocked_xhs_title_record
from update_blog_archive_from_wechat_drafts import assert_public_archive_identity, split_hard_blocked_blog_articles

ROOT = "_verified-readings/v1/"
WORKFLOW = "dropbox-latest-pdf-to-xhs-sharded.yml"
LOCAL = timezone(timedelta(hours=8))
MAX_BYTES = 8 * 1024 * 1024
START = site.parse_blog_start_date(site.BLOG_START_DATE)
PROOFS = ("ok", "matches_editorial_contract", "matches_expected_article_count",
          "matches_expected_titles", "matches_media_contract")
POLICY = ("skip_reason", "hard_block_reason", "matched_title", "matched_title_field")
FILES = re.compile(r"(?:progressive_(?:group|prepared|sources|figures)|wechat_draft_summary|draft_payload_[\w.-]+)\.json")


def read_receipt(raw):
    """Read an allowlist of flat JSON entries with a bounded gzip expansion."""
    require(0 < len(raw) <= MAX_BYTES, "input_size")
    with gzip.GzipFile(fileobj=io.BytesIO(raw)) as compressed:
        decoded = compressed.read(MAX_BYTES + 1)
    require(len(decoded) <= MAX_BYTES, "expanded_size")
    result = {}
    with tarfile.open(fileobj=io.BytesIO(decoded), mode="r:") as archive:
        for i, item in enumerate(archive):
            require(i < 96 and item.isfile() and Path(item.name).name == item.name, "input_path")
            if FILES.fullmatch(item.name):
                require(item.name not in result and 0 < item.size <= 2 * 1024 * 1024, "input_entry")
                result[item.name] = json.load(archive.extractfile(item))
    return result


def proof_for(source, proof):
    require(proof["source_id"] == source["source_id"] and proof["content_sha256"] == source["content_sha256"]
            and proof["audit_sha256"] == digest(encoded({k: v for k, v in proof.items() if k != "audit_sha256"})),
            "source_proof")
    return proof


def accepted_payload(plan, group, files):
    """Return only a fully acknowledged group. Do not infer approval from a file."""
    validate_plan(plan)
    require(group in plan["groups"] and 1 <= len(group["source_ids"]) <= 8, "group_owner")
    mark = files["progressive_group.json"]
    require(mark["plan_sha256"] == plan["plan_sha256"] and mark["group_id"] == group["group_id"]
            and mark["complete"] is True, "incomplete")
    summary = files["wechat_draft_summary.json"]
    rows, skipped = summary["articles"], summary.get("skipped_title_policy", [])
    require(summary["status"] == "verified" and summary["dry_run"] is False and summary["publish"] is False
            and summary["skipped_generation_failure_count"] == 0
            and summary["expected_source_count"] == summary["source_report_count"] == summary["input_selected_count"]
            == len(group["source_ids"]) == len(rows) + len(skipped)
            and summary["skipped_title_policy_count"] == len(skipped)
            and summary["selected_count"] == len(rows) > 0
            and summary["draft_count"] == len(summary["drafts"]) == 1, "group_counts")
    draft = summary["drafts"][0]
    check = draft["draft_get"]
    require(draft["status"] == "verified" and str(draft["media_id"] or "").strip()
            and all(check.get(flag) is True for flag in PROOFS)
            and draft["article_count"] == check["article_count"] == check["expected_article_count"] == len(rows)
            and draft["report_dirs"] == [r["report_dir"] for r in rows], "acceptance")
    filename = Path(draft["payload"]).name
    require(filename.startswith("draft_payload_") and FILES.fullmatch(filename), "payload_name")
    payload = files[filename]
    account = group["account"]
    require(payload.get("account") == draft.get("account") == account
            and len(payload["articles"]) == len(payload["source_reports"]) == len(rows)
            and draft_group_key(payload["articles"], account=account) == draft["group_key"], "payload_integrity")
    prepared = files["progressive_prepared.json"]
    bindings = files["progressive_sources.json"]
    sources = {item["source_id"]: item for item in plan["sources"]}
    ids = [bindings[Path(row["report_dir"]).name] for row in rows + skipped]
    require(len(ids) == len(set(ids)) and set(ids) == set(group["source_ids"])
            and ids[:len(rows)] == [s for s in group["source_ids"] if s not in ids[len(rows):]], "source_order")
    for i, (sid, row) in enumerate(zip(ids, rows + skipped)):
        source = sources[sid]
        require(Path(source["report_relative"]).name == Path(row["report_dir"]).name, "source_directory")
        metadata = proof_for(source, prepared["metadata"][sid])["metadata"]
        block = hard_blocked_xhs_title_record(metadata)
        if i >= len(rows):
            require(block and all(row.get(k) == block.get(k) for k in POLICY), "unproven_exclusion")
            continue
        item = prepared["articles"][sid]
        article = payload["articles"][i]
        name = payload["source_reports"][i]
        require(not block and not metadata.get("wechat_skip_reason")
                and not any(delivery.draft_article_reason(value) for value in (metadata, item, article)), "policy")
        require(item["article"] == article and item["source_metadata"] == name
                and name == {"source_report_name": source["staged_name"]}
                and row.get("account") == account and row["wechat_title"] == item["wechat_title"] == article["title"]
                and row["source_report_name"] == item["source_report_name"] == metadata["source_report_name"]
                and article["title"].strip() and article["content"].strip(), "article_integrity")
        audit = proof_for(source, prepared["audits"][sid])
        hashes = audit["source_image_sha256"]
        require(files["progressive_figures.json"][sid] == audit and isinstance(hashes, list)
                and item["source_image_sha256"] == row["source_image_sha256"] == hashes
                and all(re.fullmatch(r"[0-9a-f]{64}", h) for h in hashes)
                and item["source_image_count"] == row["source_image_count"] == len(hashes), "figure_integrity")
    return {key: payload[key] for key in ("articles", "source_reports")}


def validated_record(record):
    fp = record["fingerprint"]
    path = Path(record["date"].replace("-", "")) / (fp + ".json")
    row = site.validate_blog_archive_record(record, path, START)
    require(site.blog_archive_record(row) == record and row["source"] == "xhs_notes"
            and row["source_binding"] == site.ISSUE_BINDING and row.get("source_report_name")
            and len(site.blog_html_text(row["content"])) >= 120, "archive_contract")
    assert_public_archive_identity([row])
    return row


def group_records(plan, group, files):
    payload = accepted_payload(plan, group, files)
    folder = plan["date_folder"]
    require(site.parse_blog_date(folder), "date_invalid")
    with tempfile.TemporaryDirectory() as work:
        root = Path(work)
        directory = root / "xhs_notes" / folder
        directory.mkdir(parents=True)
        (directory / "draft_payload_verified.json").write_bytes(encoded(payload))
        rows = site.merge_blog_articles([], site.load_blog_draft_articles(root, START))
    require(len(rows) == len(payload["articles"]), "payload_shape")
    # A generated fallback excerpt can end on the space at its length limit.
    # Normalize it exactly as load_blog_archive will on the next generation.
    for row in rows:
        row["digest"] = site.compact_space(row.get("digest") or "")[:300].strip()
    return [validated_record(site.blog_archive_record(item)) for item in rows]


def recent_plans(client, bucket, first, today, stats):
    runs = delivery.github_json(f"actions/workflows/{WORKFLOW}/runs?branch=main&per_page=20")["workflow_runs"]
    for run in runs:
        if (run["status"] != "completed" or run["conclusion"] not in {"failure", "success"}
                or run["head_branch"] != "main" or run["path"] != ".github/workflows/" + WORKFLOW
                or run["event"] not in {"schedule", "workflow_dispatch", "repository_dispatch"}
                or run["head_repository"]["id"] != run["repository"]["id"]):
            continue
        created = datetime.fromisoformat(run["created_at"].replace("Z", "+00:00")).astimezone(LOCAL).date()
        if created < first or created > today:
            continue
        # Use the source date, not the calendar day on which recovery finishes.
        for n in range(min(3, (today - first).days + 1)):
            folder = (today - timedelta(days=n + 1)).strftime("%y%m%d")
            try:
                plan = delivery.load_plan(client, bucket, str(run["id"]), folder, run["head_sha"])
                if plan:
                    require(0 < len(plan["groups"]) <= 64, "bounded_groups")
                    yield plan
            except Exception:
                stats["plans_deferred"] += 1


def candidates(client, bucket, first, today, stats):
    try:
        for plan in recent_plans(client, bucket, first, today, stats):
            prefix = delivery.progressive_prefix(plan["source_run_id"], plan["date_folder"])
            for group in plan["groups"]:
                try:
                    key = prefix + "/groups/" + group["group_id"] + ".tar.gz"
                    response = client.get_object(Bucket=bucket, Key=key)
                    with response["Body"] as body:
                        raw = body.read(MAX_BYTES + 1)
                    if response.get("Metadata", {}).get("sha256"):
                        require(response["Metadata"]["sha256"] == digest(raw), "receipt_checksum")
                    files = read_receipt(raw)
                    if files["progressive_group.json"].get("complete") is not True:
                        stats["pending_groups"] += 1
                        continue
                    rows = group_records(plan, group, files)
                    stats["accepted_groups"] += 1
                    stats["exclusions"] += len(group["source_ids"]) - len(rows)
                    yield from rows
                except Exception:
                    # Never log paths, raw inputs, private receipts or credentials.
                    stats["groups_deferred"] += 1
    except Exception:
        stats["inventory_deferred"] += 1


def put_verified(client, bucket, key, value, version=None):
    guard = {"IfMatch": version} if version else {"IfNoneMatch": "*"}
    try:
        client.put_object(Bucket=bucket, Key=key, Body=encoded(value), ContentType="application/json", **guard)
    except Exception:
        # A lost ACK is safe only if storage now contains precisely our value.
        pass
    actual, _ = delivery.read_object(client, bucket, key)
    require(actual == value, "storage_readback")


def cached_row(client, bucket, fp, ref):
    sha = ref["digest"]
    require(re.fullmatch("[0-9a-f]{64}", sha), "object_name")
    record, _ = delivery.read_object(client, bucket, ROOT + "records/" + sha + ".json")
    require(record and digest(encoded(record)) == sha and record["fingerprint"] == fp, "record_integrity")
    return validated_record(record)


def eligible(rows, catalog, prior):
    # Resolve from the name again, without forcing a previously chosen ID.
    allowed, _ = split_hard_blocked_blog_articles(list(rows))
    withheld = set(prior.get("member_only_blog_slugs", [])) | set(catalog.get("member_only_blog_slugs", []))
    retired = retirement_floor() | retired_report_ids(prior) | retired_report_ids(catalog)
    if not allowed:
        return {}
    checked = site.prepare_blog_discovery(allowed, catalog["items"], withheld, retired)
    return {row["fingerprint"]: row["_source_report"]["id"] for row in checked
            if row["_source_status"] == "matched" and row["_source_report"].get("available") is True
            and not row["_source_report"].get("pdf_archived")}


def materialize(client, bucket, archive, catalog, prior, today, *, commit=False):
    """Retain only sanitized records missing from the primary archive.

    Index writes are conditional and performed after immutable record readback.
    A failed refresh may defer new work but cannot silently erase a prior page.
    """
    stats = Counter()
    key = ROOT + "index.json"
    state, version = delivery.read_object(client, bucket, key)
    if state is None:
        state = {"schema": 1, "first": today.isoformat(), "entries": {}, "withdrawn": []}
    require(state["schema"] == 1 and isinstance(state["entries"], dict)
            and isinstance(state["withdrawn"], list), "index_shape")
    first = max(date.fromisoformat(state["first"]), today - timedelta(days=2))
    official = {p.stem for p in archive.glob("????????/*.json")}
    occupied = {p.parent.name + "-" + p.stem[:16] for p in archive.glob("????????/*.json")}
    withdrawn = set(state["withdrawn"])
    entries = dict(state["entries"])
    rows = {}
    for fp, ref in state["entries"].items():
        if fp in official:
            # The ordinary record takes over. Do not revive a later deletion.
            entries.pop(fp)
            if date.fromisoformat(ref["date"]) >= first:
                withdrawn.add(fp)
            stats["absorbed"] += 1
        elif fp not in withdrawn:
            rows[fp] = cached_row(client, bucket, fp, ref)
    for row in candidates(client, bucket, first, today, stats):
        fp = row["fingerprint"]
        if fp in official or fp in withdrawn or fp in rows:
            continue
        if not first.isoformat() <= row["date"] <= today.isoformat():
            continue
        rows[fp] = row
    sources = eligible(rows.values(), catalog, prior)
    accepted = []
    for fp, row in rows.items():
        source_id = sources.get(fp)
        if (not source_id or row["slug"] in occupied or
                (fp in entries and entries[fp]["source_id"] != source_id)):
            stats["withheld"] += 1
            continue
        if fp not in entries:
            record = site.blog_archive_record(row)
            sha = digest(encoded(record))
            if commit:
                put_verified(client, bucket, ROOT + "records/" + sha + ".json", record)
            entries[fp] = {"digest": sha, "source_id": source_id, "date": row["date"]}
            stats["new"] += 1
        else:
            stats["retained"] += 1
        occupied.add(row["slug"])
        accepted.append(row)
    updated = {**state, "entries": entries, "withdrawn": sorted(withdrawn)}
    if commit and (version is None or state != updated):
        put_verified(client, bucket, key, updated, version)
    if accepted:
        site.persist_blog_archive(archive, accepted, START)
    stats["ready"] = len(accepted)
    return stats


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--catalog", type=Path, required=True)
    parser.add_argument("--prior", type=Path, required=True)
    parser.add_argument("--commit", action="store_true")
    args = parser.parse_args()
    try:
        stats = materialize(delivery.build_r2_client(), delivery.r2_bucket(), args.archive,
                            json.loads(args.catalog.read_bytes()), json.loads(args.prior.read_bytes()),
                            datetime.now(LOCAL).date(), commit=args.commit)
    except Exception:
        print("::error::Unable to verify retained public records. No activation.")
        return 1
    print("Verified reading counts " + json.dumps(dict(stats), sort_keys=True))
    if any(key.endswith("_deferred") and count for key, count in stats.items()):
        print("::warning::Some new records await a separate receipt check.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
