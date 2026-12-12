#!/usr/bin/env python3
"""Resume complete WeChat articles from authenticated recovered extraction bytes.

This stage has no MinerU submission or result-download path. Its output directory
is the resumable private checkpoint and becomes deliverable only after validation.
"""
from __future__ import annotations

import argparse
from datetime import datetime
import hashlib
import json
from pathlib import Path
import re
import shutil
import sys
import traceback
from urllib.parse import urlsplit

from requests import HTTPError

import pdf_to_xhs_batch as producer
from wechat_generation_result import valid_wechat_skip
from wechat_jefferies import SKIP_REASON, jefferies_wechat_report_reason
from wechat_editorial_binding import FIELD, read_bound_article
from wechat_article_quality import WECHAT_ARTICLE_BLOCKERS, audit_wechat_article_markdown

RECEIPT = "article_recovery_receipt.json"
PROVENANCE = "source_provenance.json"
POLICY = "verified-source-article-recovery-v1"
KINDS = {"mineru-recovery", "ocr-synthesis", "ocr-pages"}
SHA = re.compile(r"[a-f0-9]{64}")
MAX_FILE_BYTES = 128 * 1024 * 1024
MAX_FILES = 30000
MAX_PRIVATE_FAILURE_BYTES = 128 * 1024
# The consulting OCR fallback changes only the extraction CLI in the producer.
# Keep existing article checkpoints compatible with that exact producer revision.
EXTRACTION_ONLY_PRODUCER_HASHES = {
    "4eae98ddc2c6766f2d45ea3973a26b4714c6c7b5272fd66468c0bfc2e5e945fb":
        "e7181d79e089903742619adcfbd4f0d642a0a0abf417630b3327fcd57183814c",
}
PRIVATE_EXCEPTION_TYPES = {
    "ArticleRecoveryError", "ProgressError", "TimeoutError", "ConnectionError", "HTTPError",
    "ReadTimeout", "ConnectTimeout", "SSLError", "RequestException", "ChunkedEncodingError",
    "JSONDecodeError", "RuntimeError", "ValueError", "TypeError", "OSError", "KeyError",
    "AttributeError", "UnicodeDecodeError", "FileNotFoundError", "PermissionError",
}


class ArticleRecoveryError(ValueError):
    def __init__(self, category, source_ordinal=None):
        self.category, self.source_ordinal = category, source_ordinal
        super().__init__(category)


def require(condition, category):
    if not condition:
        raise ArticleRecoveryError(category)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def encoded(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode()


def read_json(path):
    require(path.is_file() and not path.is_symlink() and path.stat().st_size <= MAX_FILE_BYTES,
            "invalid_json_file")
    return json.loads(path.read_bytes())


def write_json(path, value):
    require(not path.is_symlink(), "output_symlink")
    temporary = path.with_name("." + path.name + ".tmp")
    require(not temporary.is_symlink(), "output_symlink")
    temporary.write_bytes(encoded(value) + b"\n")
    temporary.replace(path)


def public_failure_reason(category, status):
    """Only fixed labels leave the private log. A rejected candidate need not be the final title."""
    if category == "deepseek_payment_required":
        return "DeepSeek 返回 HTTP 402，补足余额后可从已保存的进度继续"
    if category != "generated_article_unbound":
        if category in ("article_progress_pending", "article_progress_request_pending"):
            return "模型请求结果待确认"
        return "生成失败，详见私有诊断"
    decision = (status or {}).get("wechat_title_decision")
    reasons = ["`generated_article_unbound`"]
    if isinstance(decision, dict):
        issues = decision.get("selected_quality_issues")
        rejected = decision.get("rejected_candidates")

        def missing_terms(values):
            return isinstance(values, list) and any(
                isinstance(value, str) and value.split("=", 1)[0] == "missing_required_terms" for value in values)

        if missing_terms(issues):
            reasons.append("所选标题缺少必需词")
        elif issues:
            reasons.append("所选标题未通过质量检查")
        if decision.get("repair_error"):
            reasons.append("标题修订失败")
        if decision.get("needs_model_repair"):
            reasons.append("标题仍需修订")
        if decision.get("faithful_candidate_missing_terms"):
            reasons.append("基于文件名的候选标题缺少必需词")
        if isinstance(rejected, list) and any(
                isinstance(row, dict) and missing_terms(row.get("reasons")) for row in rejected):
            reasons.append("有候选标题因缺少必需词被拒")
    if len(reasons) == 1:
        reasons.append("成稿或来源绑定未通过校验")
    return "，".join(reasons)


def write_failure_summary(path, total, passed, rows):
    try:
        with path.open("a", encoding="utf-8") as summary:
            print("### 研报生成未完成，本次未投递微信草稿", file=summary)
            print(f"\n共 {total} 篇，通过成稿校验 {passed} 篇，失败 {len(rows)} 篇。序号按原始材料顺序计算。\n", file=summary)
            unprocessed = total - passed - len(rows)
            if unprocessed:
                print(f"本轮尚未处理 {unprocessed} 篇。\n", file=summary)
            for ordinal, reason in rows:
                print(f"- 第 {ordinal} 篇，{reason}", file=summary)
    except OSError:
        # Preserve the original generation failure and its private traceback.
        print("Unable to append article failure summary", file=sys.stderr)


def private_failure_record(output, plan, ordinal, contract, error, category):
    """Keep bounded diagnostics outside the article/publishable handoff.

    A retained record describes one failure snapshot, not the current state:
    consumers must match its status/progress hashes before treating it as current.
    """
    chain, seen, current = [], set(), error
    while current is not None and id(current) not in seen and len(chain) < 32:
        seen.add(id(current))
        name = type(current).__name__
        chain.append(name if name in PRIVATE_EXCEPTION_TYPES else "UnknownException")
        current = current.__cause__ or (None if current.__suppress_context__ else current.__context__)
    trace = "".join(traceback.format_exception(error, limit=32)).encode("utf-8", errors="replace")
    directory = output.parent / "private-diagnostics"
    require(not directory.is_symlink(), "private_failure_directory_invalid")
    directory.mkdir(exist_ok=True)
    directory = directory / "article-failures"
    require(not directory.is_symlink(), "private_failure_directory_invalid")
    directory.mkdir(exist_ok=True)
    status_path = output / plan["directory"] / "status.json"
    progress_path = output.parent / "generation-progress" / plan["directory"] / "article_generation_progress.json"
    snapshots = {}
    for name, path in (("article_status_sha256", status_path), ("progress_receipt_sha256", progress_path)):
        require(not path.is_symlink(), "private_failure_snapshot_invalid")
        snapshots[name] = digest(path.read_bytes()) if path.is_file() else None
    record = {"schema_version": 1, "kind": "private_article_failure_snapshot", "source_ordinal": ordinal,
        "category": category, "typed_exception_chain": chain,
        "source_provenance_sha256": digest(encoded(plan["provenance"])),
        "source_markdown_sha256": digest(plan["source_bytes"]), "generation_contract_sha256": contract,
        **snapshots, "private_traceback": trace[-MAX_PRIVATE_FAILURE_BYTES:].decode("utf-8", errors="ignore"),
        "traceback_truncated": len(trace) > MAX_PRIVATE_FAILURE_BYTES}
    write_json(directory / f"ordinal_{ordinal:04d}.json", record)


def inventory(root, *, exclude=()):
    require(root.is_dir() and not root.is_symlink(), "invalid_directory")
    rows = []
    for path in sorted(root.rglob("*")):
        require(not path.is_symlink(), "tree_symlink")
        if path.is_dir():
            continue
        relative = path.relative_to(root).as_posix()
        require(path.is_file() and path.stat().st_size <= MAX_FILE_BYTES, "invalid_tree_file")
        if relative in exclude:
            continue
        data = path.read_bytes()
        rows.append({"path": relative, "bytes": len(data), "sha256": digest(data)})
        require(len(rows) <= MAX_FILES, "tree_file_count")
    return rows


def checked_context(expected_reports, date_folder):
    require(type(expected_reports) is int and 1 <= expected_reports <= 1000, "invalid_expected_reports")
    require(isinstance(date_folder, str) and re.fullmatch(r"(?:[0-9]{6}|[0-9]{8})", date_folder), "invalid_date")
    datetime.strptime(date_folder, "%y%m%d" if len(date_folder) == 6 else "%Y%m%d")


def _ocr_source(pages, page_count):
    from report_extraction_source import ocr_markdown_from_pages
    try:
        return ocr_markdown_from_pages(pages, page_count)
    except ValueError:
        raise ArticleRecoveryError("ocr_page_evidence") from None


def load_sources(source_dir, source_kind, expected_reports, date_folder, *, source_run_id=None,
                 source_execution_sha=None, source_handoff_run_id=None, source_handoff_execution_sha=None):
    """Validate the entire source batch before any paid generation occurs."""
    checked_context(expected_reports, date_folder)
    require(source_kind in KINDS, "invalid_source_kind")
    root = Path(source_dir)
    inventory(root)
    manifest_path = root / "selected_to_process_manifest.json"
    plans = []
    if source_kind == "mineru-recovery":
        from recover_durable_mineru_sources import RECEIPT as SOURCE_RECEIPT, validate_sources
        receipt = validate_sources(root, expected_reports, date_folder,
            expected_recovery_run_id=source_handoff_run_id, expected_execution_sha=source_handoff_execution_sha)
        require(source_run_id is None or receipt["source_run_id"] == source_run_id, "source_original_run")
        require(source_execution_sha is None or receipt["source_execution_sha"] == source_execution_sha, "source_original_sha")
        source_run_id, source_execution_sha = receipt["source_run_id"], receipt["source_execution_sha"]
        source_handoff_run_id, source_handoff_execution_sha = receipt["recovery_run_id"], receipt["recovery_execution_sha"]
        raw = (root / SOURCE_RECEIPT).read_bytes()
        for ordinal, report in enumerate(receipt["reports"], 1):
            binding = report["binding"]
            directory = root / report["directory"]
            plans.append({"directory": report["directory"], "source_pdf": binding["source_pdf"],
                "original_filename": binding["original_filename"], "content_sha256": binding["content_sha256"],
                "source_report_id": report["source_id"], "source_markdown": "source_mineru.md",
                "source_bytes": (directory / "source_mineru.md").read_bytes(),
                "status": read_json(directory / "status.json"), "copy_root": directory,
                "source_status_json": (directory / "status.json").read_text()})
    else:
        from market_views_publication import RECEIPT_NAME as SOURCE_RECEIPT, validate_ocr_synthesis_receipt
        validator = validate_ocr_synthesis_receipt
        if source_kind == 'ocr-pages':
            from ocr_page_sources import RECEIPT as SOURCE_RECEIPT, validate_pages_receipt
            validator = validate_pages_receipt
        initial = read_json(root / SOURCE_RECEIPT)
        require(isinstance(initial, dict), "invalid_ocr_receipt")
        source_run_id = source_run_id or initial.get("source_run_id")
        source_execution_sha = source_execution_sha or initial.get("execution_sha")
        receipt = validator(root, date_folder=date_folder, expected_reports=expected_reports,
            source_run_id=source_run_id, execution_sha=source_execution_sha,
            recovery_run_id=source_handoff_run_id, recovery_execution_sha=source_handoff_execution_sha)
        source_handoff_run_id = source_handoff_run_id or source_run_id
        source_handoff_execution_sha = source_handoff_execution_sha or source_execution_sha
        if source_kind == 'ocr-synthesis':
            require(receipt["skipped_reports"] == 0 and receipt["summarized_reports"] == expected_reports,
                    "ocr_article_sources_incomplete")
        raw = (root / SOURCE_RECEIPT).read_bytes()
        from extract_native_market_sources import read_manifest
        _, bindings = read_manifest(manifest_path, expected_reports)
        reports = {row["source_pdf"]: row for row in receipt["reports"]}
        files = {row["path"] for row in receipt["files"]}
        figures = read_json(root / "figure_candidates.json") if source_kind == 'ocr-synthesis' else []
        for ordinal, binding in enumerate(bindings, 1):
            report = reports[binding["source_pdf"]]
            rid = report["id"]
            require(isinstance(rid, str) and re.fullmatch(r"R[0-9]{3,4}", rid), "ocr_report_id")
            relative = f"ocr_sources/{rid}/pages.json"
            require(relative in files, "ocr_unbound_page_text")
            pages_path = root / relative
            source = _ocr_source(read_json(pages_path), report["page_count"])
            own_figures = [row for row in figures if row["report_id"] == rid]
            plans.append({"directory": f"report_{ordinal:04d}_{binding['content_sha256'][:12]}",
                "source_pdf": binding["source_pdf"], "original_filename": binding.get("original_filename", binding["source_pdf"]),
                "content_sha256": binding["content_sha256"], "source_report_id": rid,
                "source_markdown": "source_ocr.md", "source_bytes": source, "status": {},
                "source_pages_sha256": digest(pages_path.read_bytes()), "pages_path": pages_path,
                "figures": [(root / row["latex_path"], row) for row in own_figures]})
            if report.get('original_figures_path'):
                original_figures = root / report['original_figures_path']
                require(report['original_figures_path'] in files, 'ocr_unbound_original_figures')
                plans[-1].update(original_figures_path=original_figures,
                    original_figures=read_json(original_figures))
    require(len(plans) == expected_reports and len({row["directory"] for row in plans}) == expected_reports
            and len({row["source_pdf"] for row in plans}) == expected_reports, "source_count")
    source_hash = digest(raw)
    for plan in plans:
        plan["provenance"] = {"source_kind": source_kind, "source_pdf": plan["source_pdf"],
            "content_sha256": plan["content_sha256"], "source_receipt_sha256": source_hash,
            "source_report_id": plan["source_report_id"]}
        if source_kind in {"ocr-synthesis", "ocr-pages"}:
            plan["provenance"]["source_pages_sha256"] = plan["source_pages_sha256"]
    from market_views_publication import source_inventory_sha256
    metadata = {"schema_version": 1, "source_kind": source_kind, "date_folder": date_folder,
        "expected_reports": expected_reports, "source_run_id": source_run_id,
        "source_execution_sha": source_execution_sha, "source_receipt_sha256": source_hash,
        "source_handoff_run_id": source_handoff_run_id, "source_handoff_execution_sha": source_handoff_execution_sha,
        "source_inventory_sha256": source_inventory_sha256(plans),
        "source_receipt_json": raw.decode("utf-8"), "manifest_sha256": digest(manifest_path.read_bytes()),
        "sources": [{"directory": row["directory"], "source_markdown": row["source_markdown"],
            "source_markdown_sha256": digest(row["source_bytes"]), "provenance": row["provenance"],
            **({"source_status_json": row["source_status_json"]} if "source_status_json" in row else {})} for row in plans]}
    for source, plan in zip(metadata['sources'], plans):
        if 'original_figures_path' in plan:
            source['source_original_figures_json'] = plan['original_figures_path'].read_text()
    if source_kind == "ocr-synthesis":
        metadata["source_figures_json"] = (root / "figure_candidates.json").read_text()
    return metadata, plans


def generation_contract(args):
    files = ("wechat_jefferies.py", "wechat_generation_result.py", "pdf_to_xhs_batch.py", "wechat_editorial_binding.py", "wechat_article_quality.py",
             "wechat_title_optimizer.py", "title_source_claim_support.py", "sensitive_content_guard.py", "institution_names.py",
             "article_generation_progress.py", "legacy_article_title_resume.py")
    file_hashes = {name: digest((Path(__file__).parent / name).read_bytes()) for name in files}
    producer_hash = file_hashes["pdf_to_xhs_batch.py"]
    file_hashes["pdf_to_xhs_batch.py"] = EXTRACTION_ONLY_PRODUCER_HASHES.get(producer_hash, producer_hash)
    value = {"files": file_hashes,
        "prompt_sha256": digest(Path(args.wechat_prompt_template).read_bytes()),
        "options": {key: getattr(args, key) for key in
                    ("model", "deepseek_base_url", "wechat_length", "wechat_prompt_chars", "community_cta", "wechat_title_refine")}}
    return digest(encoded(value))


def sources_equivalent(previous, current):
    """New recovery bookkeeping cannot invalidate identical accepted source bytes.

    Keep the first complete package/receipt unchanged. Different provider lineage,
    segment evidence, originals, text or figure files never qualify for this reuse.
    """
    try:
        if previous == current:
            return True
        keys = ("source_kind", "date_folder", "expected_reports", "source_run_id", "source_execution_sha",
                "source_inventory_sha256", "manifest_sha256")
        if any(previous[key] != current[key] for key in keys) or current["source_kind"] != "mineru-recovery":
            return False
        receipts = []
        for value in (previous, current):
            raw = value["source_receipt_json"]
            if digest(raw.encode()) != value["source_receipt_sha256"]:
                return False
            receipt = json.loads(raw)
            receipts.append({key: item for key, item in receipt.items()
                             if key not in {"recovery_run_id", "recovery_execution_sha", "provider_posts"}})
        return receipts[0] == receipts[1]
    except (KeyError, TypeError, ValueError):
        return False


def usable_article(directory):
    bound = read_bound_article(directory)
    if bound is None:
        return None
    body = re.sub(r"(?m)^#{1,6}\s+.*$", "", bound.article)
    body = re.sub(r"!\[[^\]]*\]\([^)]*\)|<[^>]*>", "", body).strip()
    if (not body or re.search(r"(?:请复制.{0,80}prompt|DeepSeek.{0,100}(?:失败|failed)|Missing\s+DEEPSEEK_API_KEY)", body, re.I)
            or WECHAT_ARTICLE_BLOCKERS & set(audit_wechat_article_markdown(bound.article))):
        return None
    return bound


def _stage_source(plan, directory):
    directory.mkdir(parents=True, exist_ok=True)
    if plan.get("copy_root"):
        for path in plan["copy_root"].rglob("*"):
            if path.is_file() and path.name != "status.json":
                target = directory / path.relative_to(plan["copy_root"])
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(path, target)
    (directory / plan["source_markdown"]).write_bytes(plan["source_bytes"])
    status = dict(plan["status"])
    if "pages_path" in plan:
        shutil.copyfile(plan["pages_path"], directory / "source_ocr_pages.json")
        images, provenance = [], []
        for number, (path, row) in enumerate(plan["figures"] if 'original_figures' not in plan else [], 1):
            require(path.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"}, "ocr_figure_format")
            relative = f"assets/ocr_reconstructed_{number:02d}{path.suffix.lower()}"
            target = directory / relative
            target.parent.mkdir(exist_ok=True)
            shutil.copyfile(path, target)
            images.append(relative)
            provenance.append({"path": relative, "kind": "ocr_reconstructed_chart", "source_pages": row.get("source_pages", []),
                               "sha256": digest(target.read_bytes()), "source_figure_id": row.get("figure_id"),
                               "source_figure_path": row["latex_path"]})
        status.update(images=images, image_source_kind=("ocr_pages_text_only"
            if plan['provenance']['source_kind'] == 'ocr-pages' else "ocr_reconstructed_chart"), ocr_figures=provenance)
        if 'original_figures' in plan:
            from original_pdf_figures import write, SIDECAR
            evidence = plan['original_figures']
            files = {row['path']: (plan['original_figures_path'].parent / row['path']).read_bytes()
                     for row in evidence['assets']}
            write(directory, evidence, files)
            # Preserve the exact producer bytes bound by the outer source receipt.
            (directory / SIDECAR).write_bytes(plan['original_figures_path'].read_bytes())
            status.update(images=list(files), chart_source_only=True,
                chart_source_image_count=len(files), image_source_kind='ocr_original_figures',
                original_figures_sha256=digest((directory / SIDECAR).read_bytes()), ocr_figures=[])
    status.update(source_pdf=plan["source_pdf"], original_filename=plan["original_filename"],
        original_pdf_sha256=plan["content_sha256"], source_markdown=plan["source_markdown"],
        source_method="ocr" if "pages_path" in plan else "mineru",
        wechat_source_provenance=plan["provenance"])
    return status


def validate_source_evidence(root, metadata):
    """Bind copied text and figures back to the authenticated producer receipt."""
    raw = metadata.get("source_receipt_json")
    require(isinstance(raw, str) and digest(raw.encode()) == metadata["source_receipt_sha256"],
            "source_receipt_bytes")
    receipt = json.loads(raw)
    source_files = {row["path"]: row for row in receipt["files"]}
    originals = receipt["reports"]
    sources = metadata["sources"]
    require(len(sources) == len(originals) == metadata["expected_reports"], "source_receipt_count")
    if metadata["source_kind"] == "mineru-recovery":
        require(receipt["date_folder"] == metadata["date_folder"] and receipt["source_run_id"] == metadata["source_run_id"]
                and receipt["source_execution_sha"] == metadata["source_execution_sha"]
                and receipt["recovery_run_id"] == metadata["source_handoff_run_id"]
                and receipt["recovery_execution_sha"] == metadata["source_handoff_execution_sha"], "source_receipt_identity")
        for source, original in zip(sources, originals):
            name = source["directory"]
            require(name == original["directory"] and re.fullmatch(r"report_[0-9]{4}_[a-f0-9]{12}", name),
                    "source_directory_binding")
            expected = {"source_kind": "mineru-recovery", "source_pdf": original["binding"]["source_pdf"],
                "content_sha256": original["binding"]["content_sha256"],
                "source_receipt_sha256": metadata["source_receipt_sha256"], "source_report_id": original["source_id"]}
            require(source["provenance"] == expected and source["source_markdown"] == "source_mineru.md"
                    and source["source_markdown_sha256"] == original["source_markdown_sha256"], "source_text_binding")
            original_status = source.get("source_status_json", "")
            require(digest(original_status.encode()) == source_files[name + "/status.json"]["sha256"], "source_status_binding")
            status = read_json(root / name / "status.json")
            require(status.get("images") == json.loads(original_status)["images"], "source_images_binding")
            for path, item in source_files.items():
                if path.startswith(name + "/") and path != name + "/status.json":
                    target = root / path
                    require(target.is_file() and target.stat().st_size == item["bytes"]
                            and digest(target.read_bytes()) == item["sha256"], "source_evidence_hash")
    else:
        pages_only = metadata['source_kind'] == 'ocr-pages'
        require(receipt.get('source_kind') == metadata['source_kind'] and receipt.get('complete') is True
                and receipt["date_folder"] == metadata["date_folder"] and receipt["source_run_id"] == metadata["source_run_id"]
                and receipt["execution_sha"] == metadata["source_execution_sha"]
                and receipt["selected_manifest_sha256"] == metadata["manifest_sha256"], "source_receipt_identity")
        if pages_only:
            from ocr_page_sources import POLICY as PAGES_POLICY, LEGACY_POLICY, EXTRACTION, validate_pages_lineage
            require(receipt.get('policy') in {PAGES_POLICY, LEGACY_POLICY} and receipt.get('extraction') == EXTRACTION
                    and receipt.get('expected_reports') == receipt.get('report_count') == metadata['expected_reports']
                    and 'source_figures_json' not in metadata,
                    'ocr_pages_article_contract_invalid')
            validate_pages_lineage(receipt, source_run_id=metadata['source_run_id'],
                source_execution_sha=metadata['source_execution_sha'], recovery_run_id=metadata['source_handoff_run_id'],
                recovery_execution_sha=metadata['source_handoff_execution_sha'], manifest_sha256=metadata['manifest_sha256'])
        else:
            require(receipt['skipped_reports'] == 0, 'source_receipt_identity')
        if not pages_only and ("cache_recovery" in receipt or metadata["source_run_id"] != metadata["source_handoff_run_id"]):
            from market_views_publication import validate_ocr_cache_recovery_lineage
            validate_ocr_cache_recovery_lineage(receipt, source_run_id=metadata["source_run_id"],
                source_execution_sha=metadata["source_execution_sha"], recovery_run_id=metadata["source_handoff_run_id"],
                recovery_execution_sha=metadata["source_handoff_execution_sha"], manifest_sha256=metadata["manifest_sha256"])
        elif not pages_only:
            require(metadata["source_execution_sha"] == metadata["source_handoff_execution_sha"],
                    "source_receipt_identity")
        figures = []
        if not pages_only:
            figure_raw = metadata.get("source_figures_json", "")
            require(digest(figure_raw.encode()) == source_files["figure_candidates.json"]["sha256"], "source_figures_binding")
            figures = json.loads(figure_raw)
        by_id = {row["id"]: row for row in originals}
        for source in sources:
            provenance = source["provenance"]
            rid = provenance["source_report_id"]
            original = by_id[rid]
            require(provenance == {"source_kind": metadata['source_kind'], "source_pdf": original["source_pdf"],
                "content_sha256": original["content_sha256"], "source_receipt_sha256": metadata["source_receipt_sha256"],
                "source_report_id": rid, "source_pages_sha256": source_files[f"ocr_sources/{rid}/pages.json"]["sha256"]},
                "ocr_source_binding")
            directory = root / source["directory"]
            pages = directory / "source_ocr_pages.json"
            require(digest(pages.read_bytes()) == provenance["source_pages_sha256"], "ocr_page_binding")
            text = _ocr_source(read_json(pages), original["page_count"])
            require(source["source_markdown"] == "source_ocr.md" and digest(text) == source["source_markdown_sha256"]
                    and (directory / "source_ocr.md").read_bytes() == text, "ocr_source_text_binding")
            status = read_json(directory / "status.json")
            if original.get('original_figures_path'):
                from original_pdf_figures import SIDECAR, admitted
                raw_figures = source.get('source_original_figures_json', '').encode()
                sidecar_path = original['original_figures_path']
                require(digest(raw_figures) == source_files[sidecar_path]['sha256']
                        and (directory / SIDECAR).read_bytes() == raw_figures,
                        'ocr_original_figure_binding')
                evidence = json.loads(raw_figures)
                refs = [row['path'] for row in evidence['assets']]
                for ref in refs:
                    require(digest((directory / ref).read_bytes()) == source_files[
                        str(Path(sidecar_path).parent / ref)]['sha256'], 'ocr_original_figure_hash')
                require(status.get('image_source_kind') == 'ocr_original_figures'
                        and status.get('ocr_figures') == []
                        and admitted(directory) == [directory / ref for ref in refs],
                        'ocr_original_figure_binding')
                continue
            expected_images, expected_proofs = [], []
            for number, figure in enumerate((row for row in figures if row["report_id"] == rid), 1):
                path = f"assets/ocr_reconstructed_{number:02d}{Path(figure['latex_path']).suffix.lower()}"
                data = (directory / path).read_bytes()
                require(digest(data) == source_files[figure["latex_path"]]["sha256"], "ocr_figure_hash")
                expected_images.append(path)
                expected_proofs.append({"path": path, "kind": "ocr_reconstructed_chart", "source_pages": figure.get("source_pages", []),
                    "sha256": digest(data), "source_figure_id": figure.get("figure_id"), "source_figure_path": figure["latex_path"]})
            require(status.get("images") == expected_images and status.get("ocr_figures") == expected_proofs
                    and status.get("image_source_kind") == ("ocr_pages_text_only" if pages_only else "ocr_reconstructed_chart"),
                    "ocr_figure_binding")


def validate_articles(output_dir, expected_reports, date_folder, *, source_kind=None, source_receipt_sha256=None):
    checked_context(expected_reports, date_folder)
    root = Path(output_dir)
    receipt = read_json(root / RECEIPT)
    keys = {"schema_version", "policy", "complete", "source_kind", "date_folder", "expected_reports", "report_count",
            "source_run_id", "source_execution_sha", "source_handoff_run_id", "source_handoff_execution_sha",
            "source_receipt_sha256", "source_inventory_sha256", "reports", "files"}
    require(isinstance(receipt, dict) and set(receipt) == keys and type(receipt["schema_version"]) is int
            and receipt["schema_version"] == 1 and receipt["policy"] == POLICY and receipt["complete"] is True
            and receipt["source_kind"] in KINDS and (source_kind is None or receipt["source_kind"] == source_kind)
            and receipt["date_folder"] == date_folder and type(receipt["expected_reports"]) is int
            and receipt["expected_reports"] == expected_reports and type(receipt["report_count"]) is int
            and receipt["report_count"] == expected_reports, "article_receipt_contract")
    require(source_receipt_sha256 is None or receipt["source_receipt_sha256"] == source_receipt_sha256,
            "article_source_receipt_mismatch")
    require(receipt["files"] == inventory(root, exclude=(RECEIPT,)), "article_file_inventory")
    source = read_json(root / PROVENANCE)
    require(isinstance(source, dict) and isinstance(source.get("sources"), list)
            and len(source["sources"]) == expected_reports, "article_source_provenance")
    require(all(isinstance(row, dict) and re.fullmatch(r"report_[0-9]{4}_[a-f0-9]{12}", str(row.get("directory")))
                for row in source["sources"]), "article_source_directory")
    for key in ("source_kind", "date_folder", "expected_reports", "source_run_id", "source_execution_sha",
                "source_handoff_run_id", "source_handoff_execution_sha", "source_receipt_sha256", "source_inventory_sha256"):
        require(source.get(key) == receipt[key], "article_provenance_mismatch")
    validate_source_evidence(root, source)
    require(isinstance(receipt["source_run_id"], str) and re.fullmatch(r"[1-9][0-9]*", receipt["source_run_id"])
            and re.fullmatch(r"[a-f0-9]{40}", str(receipt["source_execution_sha"]))
            and isinstance(receipt["source_handoff_run_id"], str) and re.fullmatch(r"[1-9][0-9]*", receipt["source_handoff_run_id"])
            and re.fullmatch(r"[a-f0-9]{40}", str(receipt["source_handoff_execution_sha"]))
            and all(SHA.fullmatch(str(receipt[key])) for key in ("source_receipt_sha256", "source_inventory_sha256")),
            "article_producer_identity")
    reports = receipt["reports"]
    require(isinstance(reports, list) and len(reports) == expected_reports
            and isinstance(source.get("sources"), list) and len(source["sources"]) == expected_reports,
            "article_report_count")
    directories = set()
    for ordinal, (row, original) in enumerate(zip(reports, source["sources"]), 1):
        try:
            common = {"directory", "source_pdf", "content_sha256", "source_markdown", "source_markdown_sha256"}
            require(isinstance(row, dict) and (set(row) == common | {"article_sha256", "editorial_binding"}
                    or set(row) == common | {"paid_primary_flash"}
                    or set(row) == common | {"wechat_skip_reason", "wechat_skip_evidence"}), "article_report_contract")
            name = row["directory"]
            require(isinstance(name, str) and re.fullmatch(r"report_[0-9]{4}_[a-f0-9]{12}", name)
                    and name not in directories and name == original["directory"], "article_report_directory")
            directories.add(name)
            directory = root / name
            status = read_json(directory / "status.json")
            require(status.get("wechat_source_provenance") == original["provenance"]
                    and row["source_markdown_sha256"] == original["source_markdown_sha256"]
                    and row["source_markdown"] == original["source_markdown"]
                    and row["source_pdf"] == original["provenance"]["source_pdf"]
                    and row["content_sha256"] == original["provenance"]["content_sha256"], "article_binding")
            if "paid_primary_flash" in row:
                from recovery_paid_wechat import retained_directory, checked_reading
                paid = row["paid_primary_flash"]
                require(paid == status.get("paid_primary_flash") and paid["source_id"] == row["content_sha256"]
                        and Path(paid["staged_name"]).name == paid["staged_name"], "primary_flash_receipt_changed")
                checked = checked_reading(retained_directory(directory), {
                    "content_sha256": row["content_sha256"], "staged_name": paid["staged_name"]}, screened=True)
                require({**checked, "staged_name": paid["staged_name"]} == paid, "primary_flash_receipt_changed")
                native = retained_directory(directory)
                screened = read_json(native / "status.json")["wechat_flash_guard"]["state"]
                copy = directory / "wechat_article.md"
                require((copy.is_file() and digest(copy.read_bytes()) == paid["markdown_sha256"]) if screened == "passed"
                        else not copy.exists(), "primary_flash_public_copy_changed")
            elif "wechat_skip_reason" in row:
                require(valid_wechat_skip(directory, status) and row["wechat_skip_reason"] == SKIP_REASON
                        and row["wechat_skip_evidence"] == status["wechat_skip_evidence"]
                        and row["source_markdown_sha256"] == status["wechat_skip_evidence"]["source_sha256"],
                        "article_skip_evidence_invalid")
            else:
                bound = usable_article(directory)
                require(bound is not None and row["editorial_binding"] == bound.binding
                        and row["article_sha256"] == bound.binding["article_sha256"]
                        and row["source_markdown_sha256"] == bound.binding["source_sha256"]
                        and row["source_markdown"] == bound.binding["source_markdown"], "article_binding")
        except ArticleRecoveryError as error:
            error.source_ordinal = ordinal
            raise
    require({p.name for p in root.iterdir() if p.is_dir()} == directories, "article_directory_inventory")
    from market_views_publication import source_inventory_sha256 as inventory_hash
    require(inventory_hash(reports) == receipt["source_inventory_sha256"], "article_source_inventory")
    return receipt


def recover_articles(source_dir, source_kind, output_dir, expected_reports, date_folder, args, *,
                     source_run_id=None, source_execution_sha=None, source_handoff_run_id=None,
                     source_handoff_execution_sha=None, checkpoint_progress=False,
                     persist_progress=None, delivery_context=None, failure_summary=None, primary_editions=None):
    source_dir, output = Path(source_dir), Path(output_dir)
    require(not checkpoint_progress or callable(persist_progress), "progress_durable_callback_required")
    require(not output.resolve().is_relative_to(source_dir.resolve())
            and not source_dir.resolve().is_relative_to(output.resolve()), "overlapping_source_output")
    metadata, plans = load_sources(source_dir, source_kind, expected_reports, date_folder,
        source_run_id=source_run_id, source_execution_sha=source_execution_sha,
        source_handoff_run_id=source_handoff_run_id, source_handoff_execution_sha=source_handoff_execution_sha)
    contract = generation_contract(args)
    output.mkdir(parents=True, exist_ok=True)
    inventory(output)
    if (output / PROVENANCE).exists():
        previous = read_json(output / PROVENANCE)
        require(sources_equivalent(previous, metadata), "checkpoint_source_mismatch")
        metadata = previous
        for plan, source in zip(plans, metadata["sources"]):
            plan["provenance"] = source["provenance"]
    else:
        require(not list(output.iterdir()), "unbound_output_directory")
        write_json(output / PROVENANCE, metadata)
    expected_dirs = {row["directory"] for row in plans}
    require(all(path.name in expected_dirs or path.name in {PROVENANCE, RECEIPT}
                for path in output.iterdir()), "checkpoint_inventory")
    if (output / RECEIPT).exists():
        return validate_articles(output, expected_reports, date_folder, source_kind=source_kind,
                                 source_receipt_sha256=metadata["source_receipt_sha256"])
    (output / RECEIPT).unlink(missing_ok=True)
    reports, failures, summary_rows = [], [], []
    for ordinal, plan in enumerate(plans, 1):
        directory = output / plan["directory"]
        context = {"policy": POLICY, "generation_contract_sha256": contract}
        status = None
        try:
            existing = read_json(directory / "status.json") if (directory / "status.json").exists() else {}
            bound = usable_article(directory)
            excluded_source = jefferies_wechat_report_reason(plan["original_filename"], plan["source_pdf"],
                plan["source_bytes"].decode("utf-8"), plan["status"].get("institution_name"))
            identity = digest((plan["source_pdf"] + "\0" + plan["content_sha256"]).encode())
            retained = (primary_editions or {}).get(identity)
            if retained and not excluded_source and (retained[1] is not None or (directory / "paid-primary" / directory.name).is_dir()):
                from recovery_paid_wechat import retain, sync_approved_article
                source, primary = retained
                require(source["content_sha256"] == plan["content_sha256"] and source["source_pdf"] == plan["source_pdf"],
                        "primary_flash_pdf_mismatch")
                status = _stage_source(plan, directory)
                status["article_recovery"] = context
                paid = retain(directory, source, primary)
                sync_approved_article(directory)
                status["paid_primary_flash"] = paid
                write_json(directory / "status.json", status)
                print(f"RECOVERED_ARTICLE ordinal={ordinal} reused=true origin=primary-flash", flush=True)
            elif ((valid_wechat_skip(directory, existing) or (bound is not None and not excluded_source
                    and bound.binding["source_sha256"] == digest(plan["source_bytes"])))
                    and existing.get("wechat_source_provenance") == plan["provenance"]
                    and existing.get("article_recovery", {}).get("policy") == POLICY):
                status = existing
                print(f"RECOVERED_ARTICLE ordinal={ordinal} reused=true", flush=True)
            else:
                progress, previous_decision = None, None
                if checkpoint_progress and not excluded_source:
                    from article_generation_progress import Progress
                    identity = {key:metadata[key] for key in ("source_run_id","source_execution_sha","source_handoff_run_id",
                        "source_handoff_execution_sha","source_kind","manifest_sha256","source_receipt_sha256")}
                    identity.update(directory=plan['directory'],source_sha256=digest(plan['source_bytes']),
                        provenance_sha256=digest(encoded(plan['provenance'])),generation_contract_sha256=contract)
                    progress_dir = output.parent/'generation-progress'/plan['directory']
                    had_progress = (progress_dir/'article_generation_progress.json').is_file()
                    progress = Progress(progress_dir,identity=identity,persist=persist_progress)
                    from legacy_article_title_resume import seed
                    previous_decision = seed(progress,output,directory,plan,delivery_context or {})
                    if previous_decision is not None:
                        require(args.model == 'deepseek-flash' and args.deepseek_base_url.rstrip('/') == 'https://api.deepseek.com',
                            'legacy_title_model_contract_mismatch')
                    if not had_progress and previous_decision is None:
                        require(not (directory/'wechat_article.md').exists() and not (directory/'prompt_for_wechat.md').exists(),
                            'unresolved_legacy_generation')
                status = _stage_source(plan, directory)
                status["article_recovery"] = context
                if checkpoint_progress:
                    write_json(directory / "status.json", status)
                producer.generate_wechat_article(directory, plan["original_filename"],
                    plan["source_bytes"].decode("utf-8"), args, status,
                    **({"progress":progress,"previous_decision":previous_decision} if checkpoint_progress else {}))
                write_json(directory / "status.json", status)
                bound = usable_article(directory)
                require(bound is not None or valid_wechat_skip(directory, status), "generated_article_unbound")
                print(f"RECOVERED_ARTICLE ordinal={ordinal} reused=false", flush=True)
            outcome = ({"paid_primary_flash": status["paid_primary_flash"]} if status.get("paid_primary_flash")
                       else {"article_sha256": bound.binding["article_sha256"], "editorial_binding": bound.binding}
                       if bound is not None else {"wechat_skip_reason": status["wechat_skip_reason"],
                                                  "wechat_skip_evidence": status["wechat_skip_evidence"]})
            reports.append({"directory": plan["directory"], "source_pdf": plan["source_pdf"],
                "content_sha256": plan["content_sha256"], "source_markdown": plan["source_markdown"],
                "source_markdown_sha256": digest(plan["source_bytes"]), **outcome})
        except Exception as error:
            if checkpoint_progress:
                # Independent reports may finish; the batch cannot be delivered until every report binds.
                from article_generation_progress import ProgressError
                category = error.category if isinstance(error,(ArticleRecoveryError,ProgressError)) else "article_generation_failed"
                if (isinstance(error, HTTPError) and error.response is not None
                        and error.response.status_code == 402
                        and urlsplit(error.response.url or "").hostname == "api.deepseek.com"):
                    category = "deepseek_payment_required"
                failure = ArticleRecoveryError(category, ordinal)
                # The batch raises after finishing other independent reports. Keep
                # the original private cause explicitly across that loop boundary.
                failure.__cause__, failure.__suppress_context__ = error, True
                try:
                    # The producer may have updated diagnostics before raising.
                    # Never copy status from a previous report or rebind an article.
                    if status is not None:
                        write_json(directory / "status.json", status)
                    private_failure_record(output, plan, ordinal, contract, error, category)
                except Exception as diagnostic_error:
                    stopped = ArticleRecoveryError("article_failure_diagnostics_unavailable", ordinal)
                    name = type(diagnostic_error).__name__
                    stopped.add_note("Private diagnostics exception type: " +
                        (name if name in PRIVATE_EXCEPTION_TYPES else "UnknownException"))
                    raise stopped from failure
                try:
                    require(persist_progress() is not False, "article_failure_checkpoint_unavailable")
                except Exception as persistence_error:
                    stopped = ArticleRecoveryError("article_failure_checkpoint_unavailable", ordinal)
                    name = type(persistence_error).__name__
                    stopped.add_note("Private checkpoint exception type: " +
                        (name if name in PRIVATE_EXCEPTION_TYPES else "UnknownException"))
                    raise stopped from failure
                if failure_summary is not None:
                    summary_rows.append((ordinal, public_failure_reason(category, status)))
                failures.append(failure)
                if category == "deepseek_payment_required":
                    break
                continue
            if isinstance(error, ArticleRecoveryError):
                error.source_ordinal = ordinal
                raise
            raise ArticleRecoveryError("article_generation_failed", ordinal) from error
    if failures:
        if failure_summary is not None:
            write_failure_summary(failure_summary, len(plans), len(reports), summary_rows)
        raise failures[0]
    receipt = {key: metadata[key] for key in ("source_kind", "date_folder", "expected_reports", "source_run_id",
               "source_execution_sha", "source_handoff_run_id", "source_handoff_execution_sha",
               "source_receipt_sha256", "source_inventory_sha256")}
    receipt.update(schema_version=1, policy=POLICY, complete=True, report_count=len(reports), reports=reports,
                   files=inventory(output, exclude=(RECEIPT,)))
    write_json(output / RECEIPT, receipt)
    try:
        return validate_articles(output, expected_reports, date_folder, source_kind=source_kind,
                                 source_receipt_sha256=metadata["source_receipt_sha256"])
    except Exception:
        (output / RECEIPT).unlink(missing_ok=True)
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-dir", required=True, type=Path)
    parser.add_argument("--source-kind", required=True, choices=sorted(KINDS))
    parser.add_argument("--output-dir", required=True, type=Path)
    parser.add_argument("--expected-reports", required=True, type=int)
    parser.add_argument("--date-folder", required=True)
    parser.add_argument("--source-run-id")
    parser.add_argument("--source-execution-sha")
    parser.add_argument("--source-handoff-run-id")
    parser.add_argument("--source-handoff-execution-sha")
    parser.add_argument("--model", default=producer.build_arg_parser().get_default("model"))
    parser.add_argument("--deepseek-base-url", default=producer.build_arg_parser().get_default("deepseek_base_url"))
    parser.add_argument("--checkpoint-workspace", type=Path,
                        help="Durably save body/title request progress in the prepared private workspace")
    parser.add_argument("--failure-summary", type=Path, help="Append content-free checkpoint failure counts to a job summary")
    parser.add_argument("--private-diagnostics", action="store_true",
                        help="Write exception tracebacks to stderr; use only with private log storage")
    options = parser.parse_args()
    args = producer.build_arg_parser().parse_args([])
    args.model, args.deepseek_base_url = options.model, options.deepseek_base_url
    args.wechat_prompt_template = str(Path(__file__).resolve().parents[1] / args.wechat_prompt_template)
    try:
        persist_progress, delivery_context, primary_editions = None, None, None
        if options.checkpoint_workspace is not None:
            workspace = options.checkpoint_workspace.resolve()
            require(options.output_dir.resolve() == workspace/'checkpoint/articles'
                    and options.source_dir.resolve() == workspace/'source', 'progress_workspace_mismatch')
            from recovered_article_delivery import save_generation, state
            from private_workflow_handoff import build_r2_client, r2_bucket
            delivery_context = state(workspace)
            client, bucket = build_r2_client(), r2_bucket()
            persist_progress = lambda: save_generation(workspace,client,bucket)
            from wechat_flash_producer import enabled
            if enabled() and delivery_context.get("progressive_plan_sha256") and not (options.output_dir / RECEIPT).exists():
                from recovered_article_delivery import progressive_plan_for_context
                plan = progressive_plan_for_context(workspace, delivery_context)
                index = read_json(workspace / "paid-primary-index.json")
                require(index["plan_sha256"] == plan["plan_sha256"], "primary_flash_plan_changed")
                source_ids = set(index["source_ids"])
                primary_editions = {row["source_id"]: (row, workspace / "paid-primary-inputs" / row["report_relative"]
                                                       if row["source_id"] in source_ids else None)
                                    for row in plan["sources"]}
                require(source_ids <= set(primary_editions), "primary_flash_inventory_changed")
        receipt = recover_articles(options.source_dir, options.source_kind, options.output_dir,
            options.expected_reports, options.date_folder, args, source_run_id=options.source_run_id,
            source_execution_sha=options.source_execution_sha, source_handoff_run_id=options.source_handoff_run_id,
            source_handoff_execution_sha=options.source_handoff_execution_sha,
            checkpoint_progress=options.checkpoint_workspace is not None, persist_progress=persist_progress,
            delivery_context=delivery_context, failure_summary=options.failure_summary, primary_editions=primary_editions)
    except Exception as error:
        if options.private_diagnostics:
            traceback.print_exc(file=sys.stderr)
        category = error.category if isinstance(error, ArticleRecoveryError) else "article_source_validation_failed"
        ordinal = getattr(error, "source_ordinal", None)
        suffix = f" source_ordinal={ordinal}" if type(ordinal) is int else ""
        print(f"Report article recovery stopped: {category}{suffix}", file=sys.stderr)
        return 2
    print(json.dumps({"complete": True, "report_count": receipt["report_count"],
                      "source_kind": receipt["source_kind"]}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
