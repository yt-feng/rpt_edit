"""Bind synthesized editions to their complete attempted source inventory."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re

RECEIPT_NAME = "ocr_synthesis_receipt.json"
DAILY_RECEIPT_NAME = "daily_delivery_receipt.json"
OCR_CACHE_RECOVERY_WORKFLOW = ".github/workflows/recover-ocr-cache-sources.yml"
SHA256 = re.compile(r"[a-f0-9]{64}")
NORMAL_KINDS = {"xhs", "native-pdf", "mineru-recovery", "legacy-daily"}


def _require(condition, category):
    if not condition:
        raise ValueError(category)


def _check_private_omissions(summary, skipped, category):
    """Match the audit field directly. Reader text cannot substitute for an omission record."""
    expected = {row["source_pdf"]: row["reason"] for row in skipped}
    actual = summary.get("skipped_reports", [])
    _require(isinstance(actual, list) and len(actual) == len(expected)
             and all(isinstance(row, dict) and isinstance(row.get("source_pdf"), str) for row in actual)
             and {row["source_pdf"]: row.get("reason") for row in actual} == expected, category)


def source_inventory_sha256(reports):
    """Hash every attempted original, including explicitly skipped reports."""
    _require(isinstance(reports, list) and reports, "empty_source_inventory")
    inventory = []
    for row in reports:
        _require(isinstance(row, dict), "invalid_source_inventory")
        name, digest = row.get("source_pdf"), row.get("content_sha256")
        _require(isinstance(name, str) and name.strip() and isinstance(digest, str)
                 and SHA256.fullmatch(digest), "invalid_source_inventory")
        inventory.append((name, digest))
    _require(len({name for name, _ in inventory}) == len(inventory), "duplicate_source_inventory")
    raw = json.dumps(sorted(inventory), ensure_ascii=False, separators=(",", ":")).encode()
    return hashlib.sha256(raw).hexdigest()


def validate_daily_delivery_record(value, *, date_folder):
    """Validate the source inventory retained in a private publication receipt."""
    from upload_market_view_to_r2 import parse_issue_date
    date = parse_issue_date(str(date_folder))[1]
    _require(isinstance(value, dict) and type(value.get("schema_version")) is int and value["schema_version"] == 1
             and value.get("source_kind") == "daily-digest" and value.get("date_folder") == date,
             "invalid_daily_delivery_receipt")
    _require(re.fullmatch(r"[1-9][0-9]*", str(value.get("source_run_id", "")))
             and re.fullmatch(r"[a-f0-9]{40}", str(value.get("source_execution_sha", ""))),
             "invalid_daily_delivery_producer")
    rows = value.get("reports")
    inventory = source_inventory_sha256(rows)
    expected, included, skipped = (value.get(key) for key in ("expected_reports", "included_reports", "skipped_reports"))
    _require(all(type(number) is int for number in (expected, included, skipped))
             and expected > 0 and included > 0 and skipped >= 0
             and included + skipped == expected == len(rows)
             and sum(row.get("status") == "included" for row in rows) == included
             and sum(row.get("status") == "skipped" for row in rows) == skipped,
             "invalid_daily_delivery_counts")
    _require(value.get("source_inventory_sha256") == inventory
             and SHA256.fullmatch(str(value.get("manifest_sha256", ""))), "daily_delivery_inventory_mismatch")
    unavailable = value.get("unavailable_originals", [])
    _require(isinstance(unavailable, list) and all(isinstance(row, dict)
             and isinstance(row.get("source_pdf"), str) and Path(row["source_pdf"]).name == row["source_pdf"]
             and "\\" not in row["source_pdf"] and Path(row["source_pdf"]).suffix.lower() == ".pdf"
             and re.fullmatch(r"[a-z][a-z0-9_]{0,79}", str(row.get("reason", ""))) for row in unavailable),
             "daily_delivery_unavailable_originals_invalid")
    _require(len({row["source_pdf"] for row in unavailable}) == len(unavailable)
             and not {row["source_pdf"] for row in unavailable}.intersection(row["source_pdf"] for row in rows)
             and value.get("expected_source_reports", expected) == expected + len(unavailable),
             "daily_delivery_expected_source_count_mismatch")
    _require(value.get("complete_source_inventory") is (skipped == 0 and not unavailable),
             "daily_delivery_completeness_mismatch")
    for row in rows:
        if row["status"] == "skipped":
            _require(re.fullmatch(r"[a-z][a-z0-9_]{0,79}", str(row.get("reason", ""))),
                     "missing_daily_delivery_skip_reason")
        else:
            _require(isinstance(row.get("report_id"), str) and row["report_id"]
                     and re.fullmatch(r"[a-z][a-z0-9_-]{0,79}", str(row.get("source_method", ""))),
                     "invalid_daily_delivery_included_source")
    return value


def validate_daily_delivery_receipt(root, *, date_folder, source_run_id=None, source_execution_sha=None):
    """Verify every copied source byte before allowing the deadline edition."""
    root = Path(root)
    raw = (root / DAILY_RECEIPT_NAME).read_bytes()
    value = validate_daily_delivery_record(json.loads(raw), date_folder=date_folder)
    if source_run_id is not None:
        _require(value["source_run_id"] == str(source_run_id), "daily_delivery_producer_mismatch")
    if source_execution_sha is not None:
        _require(value["source_execution_sha"] == source_execution_sha, "daily_delivery_producer_mismatch")
    from market_views_partial_sources import verify_delivery
    verify_delivery(root, date_folder=date_folder, source_run_id=value["source_run_id"],
                    source_execution_sha=value["source_execution_sha"])
    for row in value["reports"]:
        if row["status"] != "included" or row["source_method"] != "source-digest":
            continue
        evidence = json.loads((root / row["report_id"] / "source_excerpt_evidence.json").read_bytes())
        count = evidence.get("page_count")
        _require(evidence.get("source_pdf") == row["source_pdf"]
                 and evidence.get("content_sha256") == row["content_sha256"]
                 and type(count) is int and count > 0
                 and [page.get("page") for page in evidence.get("examined_pages", [])] == list(range(1, count + 1)),
                 "daily_delivery_excerpt_source_mismatch")
        excerpts = evidence.get("excerpts")
        _require(isinstance(excerpts, list) and excerpts and all(isinstance(item, dict)
                 and type(item.get("page")) is int and 1 <= item["page"] <= count
                 and isinstance(item.get("text"), str) and len(item["text"]) >= 40 for item in excerpts),
                 "daily_delivery_excerpt_evidence_invalid")
        for figure in evidence.get("figures", []):
            box, size = figure.get("crop_bbox", []), figure.get("page_size", [])
            _require(len(box) == 4 and len(size) == 2 and all(type(number) in (int, float) for number in box + size)
                     and size[0] > 0 and size[1] > 0 and box[2] > box[0] and box[3] > box[1]
                     and (box[2] - box[0]) * (box[3] - box[1]) / (size[0] * size[1]) <= .70,
                     "daily_delivery_full_page_figure_rejected")
    return {**value, "source_receipt_sha256": hashlib.sha256(raw).hexdigest()}


def validate_daily_delivery_pdf(pdf_path, receipt):
    """Bind rendered PDF bytes to the checked source inventory and coverage."""
    path = Path(pdf_path)
    summary_path = path.parent / "market_views_structured.json"
    summary_raw = summary_path.read_bytes()
    summary = json.loads(summary_raw)
    _require(summary.get("source_kind") == "daily-digest", "daily_delivery_pdf_kind_mismatch")
    context = summary.get("delivery_receipt") or {}
    _require(all(context.get(key) == receipt[key] for key in
                 ("date_folder", "source_run_id", "source_execution_sha", "source_inventory_sha256")),
             "daily_delivery_pdf_source_mismatch")
    _require(summary.get("delivery_coverage") == {key: receipt[key] for key in
                 ("expected_reports", "included_reports", "skipped_reports")}, "daily_delivery_pdf_coverage_mismatch")
    _check_private_omissions(summary, (row for row in receipt["reports"] if row["status"] == "skipped"),
                             "daily_delivery_pdf_omissions_missing")
    _require(summary.get("unavailable_originals", []) == receipt.get("unavailable_originals", [])
             and summary.get("expected_source_reports", receipt["expected_reports"]) ==
                 receipt.get("expected_source_reports", receipt["expected_reports"]),
             "daily_delivery_pdf_unavailable_originals_missing")
    stats = json.loads((path.parent / "market_views_render_stats.json").read_bytes())
    _require(stats.get("pdf_sha256") == hashlib.sha256(path.read_bytes()).hexdigest()
             and stats.get("summary_sha256") == hashlib.sha256(summary_raw).hexdigest(),
             "daily_delivery_pdf_render_binding_mismatch")
    import fitz
    with fitz.open(path) as document:
        _require(1 <= len(document) <= 70 and stats.get("page_count") == len(document)
                 and type(stats.get("module_count")) is int and 1 <= stats["module_count"] <= 10
                 and any(page.get_text().strip() for page in document), "daily_delivery_pdf_limits_invalid")
    return summary


def validate_ocr_cache_recovery_lineage(receipt, *, source_run_id, source_execution_sha,
                                      recovery_run_id, recovery_execution_sha, manifest_sha256,
                                      source_dir=None):
    """Bind a cache-only handoff to independently authenticated producer IDs."""
    value = receipt.get("cache_recovery") if isinstance(receipt, dict) else None
    keys = {"schema_version", "workflow", "recovery_run_id", "recovery_execution_sha",
            "source_run_id", "source_execution_sha", "manifest_sha256", "checkpoint_identity",
            "archive_sha256", "archive_size_bytes", "cache_only", "ocr_calls", "provider_posts"}
    _require(isinstance(value, dict) and set(value) == keys
             and type(value["schema_version"]) is int and value["schema_version"] == 1
             and value["workflow"] == OCR_CACHE_RECOVERY_WORKFLOW
             and value["cache_only"] is True
             and type(value["ocr_calls"]) is int and value["ocr_calls"] == 0
             and type(value["provider_posts"]) is int and value["provider_posts"] == 0,
             "invalid_ocr_cache_recovery_contract")
    _require(all(isinstance(item, str) and re.fullmatch(r"[1-9][0-9]{0,19}", item)
                 for item in (source_run_id, recovery_run_id))
             and recovery_run_id != source_run_id
             and all(isinstance(item, str) and re.fullmatch(r"[a-f0-9]{40}", item)
                     for item in (source_execution_sha, recovery_execution_sha))
             and value["source_run_id"] == receipt.get("source_run_id") == source_run_id
             and value["source_execution_sha"] == receipt.get("execution_sha") == source_execution_sha
             and value["recovery_run_id"] == recovery_run_id
             and value["recovery_execution_sha"] == recovery_execution_sha,
             "ocr_cache_recovery_identity_mismatch")
    _require(all(isinstance(value[key], str) and SHA256.fullmatch(value[key])
                 for key in ("manifest_sha256", "checkpoint_identity", "archive_sha256"))
             and value["manifest_sha256"] == receipt.get("selected_manifest_sha256") == manifest_sha256
             and type(value["archive_size_bytes"]) is int and value["archive_size_bytes"] > 0,
             "ocr_cache_recovery_checkpoint_mismatch")
    if source_dir is not None:
        from private_market_ocr_checkpoint import checkpoint_key
        manifest = Path(source_dir) / "selected_to_process_manifest.json"
        identity = Path(checkpoint_key(manifest, receipt["date_folder"], receipt["expected_reports"])).name[:-7]
        _require(hashlib.sha256(manifest.read_bytes()).hexdigest() == manifest_sha256
                 and value["checkpoint_identity"] == identity, "ocr_cache_recovery_checkpoint_mismatch")
    return value


def validate_ocr_synthesis_receipt(root, *, date_folder, expected_reports, source_run_id, execution_sha,
                                   recovery_run_id=None, recovery_execution_sha=None):
    """Validate exact handoff identity, per-report outcomes and all output bytes.

    Complete means every selected original was attempted, with at least one
    actual summary. Skipped inputs stay in the private inventory and summary metadata.
    """
    from upload_market_view_to_r2 import parse_issue_date
    root = Path(root)
    raw = (root / RECEIPT_NAME).read_bytes()
    value = json.loads(raw)
    date = parse_issue_date(str(date_folder))[1]
    _require(isinstance(value, dict) and type(value.get("schema_version")) is int and value["schema_version"] == 1
             and value.get("source_kind") == "ocr-synthesis" and value.get("complete") is True,
             "invalid_ocr_synthesis_receipt")
    _require(value.get("date_folder") == date
             and value.get("source_run_id") == str(source_run_id)
             and value.get("execution_sha") == execution_sha
             and re.fullmatch(r"[a-f0-9]{40}", str(execution_sha))
             and re.fullmatch(r"[1-9][0-9]*", str(source_run_id)), "ocr_producer_identity_mismatch")
    expected = value.get("expected_reports")
    summarized, skipped = value.get("summarized_reports"), value.get("skipped_reports")
    _require(type(expected_reports) is int and expected_reports > 0
             and type(expected) is int and expected == expected_reports
             and type(value.get("attempted_reports")) is int and value["attempted_reports"] == expected
             and type(summarized) is int and summarized > 0
             and type(skipped) is int and skipped >= 0 and summarized + skipped == expected
             and type(value.get("report_count")) is int and value["report_count"] == summarized,
             "incomplete_attempted_source_coverage")
    _require(SHA256.fullmatch(str(value.get("selected_manifest_sha256", ""))), "invalid_selected_manifest_hash")
    rows = value.get("reports")
    inventory_sha = source_inventory_sha256(rows)
    _require(len(rows) == expected, "source_inventory_count_mismatch")
    from extract_native_market_sources import read_manifest
    manifest_raw, manifest_rows = read_manifest(root / "selected_to_process_manifest.json", expected)
    _require(hashlib.sha256(manifest_raw).hexdigest() == value["selected_manifest_sha256"]
             and source_inventory_sha256(manifest_rows) == inventory_sha, "selected_manifest_identity_mismatch")
    if "cache_recovery" in value or (recovery_run_id is not None and str(recovery_run_id) != str(source_run_id)):
        validate_ocr_cache_recovery_lineage(value, source_run_id=str(source_run_id),
            source_execution_sha=execution_sha, recovery_run_id=recovery_run_id,
            recovery_execution_sha=recovery_execution_sha, manifest_sha256=value["selected_manifest_sha256"],
            source_dir=root)
    else:
        _require((recovery_run_id is None or str(recovery_run_id) == str(source_run_id))
                 and (recovery_execution_sha is None or recovery_execution_sha == execution_sha),
                 "ocr_handoff_identity_mismatch")
    successful = [row for row in rows if row.get("status") == "summarized"]
    failed = [row for row in rows if row.get("status") == "skipped"]
    _require(len(successful) == summarized and len(failed) == skipped, "source_outcome_count_mismatch")
    for row in successful:
        pages, chunks = row.get("page_count"), row.get("chunk_count")
        _require(type(pages) is int and pages > 0
                 and row.get("pages_covered") == list(range(1, pages + 1))
                 and type(chunks) is int and chunks > 0
                 and type(row.get("chunks_completed")) is int and row["chunks_completed"] == chunks,
                 "incomplete_summarized_report")
    for row in failed:
        _require(isinstance(row.get("reason"), str) and re.fullmatch(r"[a-z][a-z0-9_]{0,79}", row["reason"]),
                 "missing_skipped_report_reason")
    files = value.get("files")
    _require(isinstance(files, list) and files, "missing_synthesis_files")
    checked = {}
    for item in files:
        _require(isinstance(item, dict) and isinstance(item.get("path"), str), "invalid_synthesis_file")
        relative = Path(item["path"])
        _require(not relative.is_absolute() and ".." not in relative.parts and relative.parts
                 and item["path"] not in checked, "invalid_synthesis_path")
        path = root / relative
        _require(path.resolve().is_relative_to(root.resolve()) and not path.is_symlink()
                 and path.is_file(), "missing_synthesis_file")
        data = path.read_bytes()
        _require(type(item.get("bytes")) is int and item["bytes"] > 0 and len(data) == item["bytes"]
                 and hashlib.sha256(data).hexdigest() == item.get("sha256"), "synthesis_file_hash_mismatch")
        checked[item["path"]] = data
    required = {"report_inputs.json", "figure_candidates.json", "market_views_structured.json"}
    for row in successful:
        required.update(f"ocr_sources/{row.get('id')}/{name}.json" for name in ("pages", "chunks", "summaries"))
    _require(required.issubset(checked), "missing_synthesis_document")
    inputs = json.loads(checked["report_inputs.json"])
    figures = json.loads(checked["figure_candidates.json"])
    summary = json.loads(checked["market_views_structured.json"])
    successful_ids = {row.get("id") for row in successful}
    _require(len(successful_ids) == summarized and all(isinstance(rid, str) and rid for rid in successful_ids),
             "invalid_summarized_report_identity")
    _require(isinstance(inputs, list) and len(inputs) == summarized
             and {row.get("id") for row in inputs if isinstance(row, dict)} == successful_ids
             and all(isinstance(row.get("digest"), str) and row["digest"].strip() for row in inputs),
             "missing_summarized_report_content")
    _require(isinstance(figures, list) and figures and all(
        isinstance(figure, dict) and figure.get("report_id") in successful_ids
        and figure.get("latex_path") in checked for figure in figures), "missing_synthesis_chart_content")
    for report in successful:
        if not report.get('original_figures_path'):
            continue
        from original_pdf_figures import SIDECAR, validate as validate_original_figures
        from report_extraction_source import ocr_markdown_from_pages
        visual_root = f"ocr_sources/{report['id']}/original_figures"
        sidecar = f'{visual_root}/{SIDECAR}'
        _require(report['original_figures_path'] == sidecar and sidecar in checked,
                 'missing_original_figure_evidence')
        evidence = json.loads(checked[sidecar])
        pages = json.loads(checked[f"ocr_sources/{report['id']}/pages.json"])
        validate_original_figures(evidence, lambda name: checked[f'{visual_root}/{name}'],
            original_pdf_sha256=report['content_sha256'],
            source_sha256=hashlib.sha256(ocr_markdown_from_pages(pages, report['page_count'])).hexdigest())
    _require(isinstance(summary, dict) and isinstance(summary.get("bank_roundup"), dict)
             and isinstance(summary["bank_roundup"].get("sections"), list)
             and summary["bank_roundup"]["sections"],
             "missing_synthesized_sections")
    sections = summary["bank_roundup"]["sections"]
    if summary.get("synthesis_mode") == "cross-report-v1":
        _require(len(sections) <= 10 and all(isinstance(section, dict) for section in sections),
                 "invalid_cross_report_module_count")
        references = [rid for section in sections for rid in section.get("references", [])]
        _require(len(references) == len(successful_ids) and set(references) == successful_ids,
                 "incomplete_cross_report_source_coverage")
        limits = summary.get("publication_limits") or {}
        _require(limits.get("max_modules") == 10 and limits.get("max_pages") == 70,
                 "missing_cross_report_publication_limits")
        _require("cross_report_evidence.json" in checked, "missing_cross_report_evidence")
        page_counts = {row["id"]: row["page_count"] for row in successful}
        figure_ids = {figure.get("figure_id") for figure in figures}
        figure_sources = {figure.get("figure_id"): figure.get("report_id") for figure in figures}
        for section in sections:
            refs = set(section["references"])
            selected = section.get("figure_ids") or []
            _require(len(selected) <= 3 and set(selected).issubset(figure_ids)
                     and all(figure_sources[fid] in refs for fid in selected), "invalid_cross_report_figures")
            views = section.get("bank_views") or []
            _require(isinstance(views, list) and 1 <= len(views) <= 4, "missing_cross_report_views")
            covered = set()
            for view in views:
                _require(isinstance(view, dict) and isinstance(view.get("view"), str) and view["view"].strip()
                         and isinstance(view.get("report_ids"), list) and view["report_ids"]
                         and len(set(view["report_ids"])) == len(view["report_ids"])
                         and set(view["report_ids"]).issubset(refs),
                         "invalid_cross_report_view_source")
                sources = view.get("sources") or []
                _require(isinstance(sources, list) and sources, "missing_cross_report_view_evidence")
                for source in sources:
                    _require(isinstance(source, dict) and source.get("report_id") in refs,
                             "invalid_cross_report_evidence_source")
                    _require(isinstance(source.get("pages"), list) and source["pages"]
                             and all(type(page) is int and 1 <= page <= page_counts[source["report_id"]]
                                 for page in source.get("pages") or []), "invalid_cross_report_evidence_page")
                _require({source["report_id"] for source in sources} == set(view["report_ids"]),
                         "cross_report_attribution_mismatch")
                covered.update(view["report_ids"])
            _require(covered == refs, "incomplete_cross_report_content_coverage")
    else:
        _require(len(sections) == summarized, "missing_synthesized_sections")
    _check_private_omissions(summary, failed, "missing_skipped_report_disclosure")
    return {**value, "source_inventory_sha256": inventory_sha,
            "source_receipt_sha256": hashlib.sha256(raw).hexdigest()}


def publication_plan(pdf_path, date_value, *, source_kind, force_rebuild=False,
                     acceptance_only=False, source_inventory=None, client=None, bucket=None):
    """Only reuse a readable matching edition; lower editions are rebuilt."""
    from market_views_source_preview import readable_pdf, degraded_pdf
    from upload_market_view_to_r2 import private_publication_complete
    _require(source_kind in NORMAL_KINDS | {"ocr-synthesis", "daily-digest"}, "unsupported_publication_source_kind")
    edition = source_kind if source_kind in {"ocr-synthesis", "daily-digest"} else "standard"
    if force_rebuild or acceptance_only:
        return {"should_build": True, "edition": edition, "reason": "explicit_rebuild"}
    path = Path(pdf_path)
    if not readable_pdf(path) or degraded_pdf(path):
        return {"should_build": True, "edition": edition, "reason": "missing_or_source_pages_pdf"}
    if edition in {"ocr-synthesis", "daily-digest"} and not source_inventory:
        return {"should_build": True, "edition": edition, "reason": "unbound_source_inventory"}
    complete = private_publication_complete(
        date_value, expected_edition=edition, allow_edition_upgrade=True,
        expected_source_inventory_sha256=source_inventory, client=client, bucket=bucket)
    return {"should_build": not complete, "edition": edition,
            "reason": "verified_existing_edition" if complete else "edition_or_source_upgrade"}
