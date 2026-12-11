"""Keep the original paid Flash reading with its own authenticated extraction."""

import hashlib
import json
import os
from pathlib import Path
import shutil
import tempfile

from report_extraction_source import resolve_extraction_source
from wechat_flash_receipt import MODEL, TITLE_SOURCE, is_flash_edition, load_receipt
from wechat_image_quality import source_chart_images


def _require(condition, code):
    if not condition:
        raise ValueError(code)


def retained_directory(report):
    return report / "paid-primary" / report.name


def primary_inputs(plan, root, client, bucket):
    from resume_frozen_wechat import restore_primary_sources
    sources = restore_primary_sources(plan, root, client, bucket)
    return {row["source_id"]: (row, sources[row["source_id"]]) for row in plan["sources"]
            if row["source_id"] in sources and is_flash_edition(sources[row["source_id"]])}


def checked_reading(report, source, *, screened):
    status = json.loads((report / "status.json").read_bytes())
    receipt = load_receipt(report, source_id=source["content_sha256"])
    _require(not status.get("error") and status.get("original_pdf_sha256") == source["content_sha256"]
             and Path(status.get("source_pdf", "")).name == source["staged_name"]
             and status.get("wechat_article") == "wechat_article.md"
             and status.get("wechat_title") == receipt["title"], "primary_flash_source_changed")
    binding = status.get("wechat_editorial_binding") or {}
    signed = {key: receipt[key] for key in ("source_id", "source_text_sha256", "markdown_sha256", "figures", "format", "model")}
    flash_digest = hashlib.sha256(json.dumps(signed, sort_keys=True, ensure_ascii=True).encode()).hexdigest()
    _require(status.get("wechat_title_source") == TITLE_SOURCE and status.get("wechat_editorial_model") == MODEL
             and binding.get("article_sha256") == receipt["markdown_sha256"]
             and binding.get("source_sha256") == receipt["source_text_sha256"]
             and binding.get("flash_receipt_sha256") == flash_digest, "primary_flash_binding_changed")
    article = report / "wechat_article.md"
    _require(not article.is_symlink() and article.read_bytes() == receipt["markdown"].encode()
             and resolve_extraction_source(report).sha256 == receipt["source_text_sha256"], "primary_flash_text_changed")
    inventory = {hashlib.sha256(path.read_bytes()).hexdigest() for path in source_chart_images(report, require_verified=True)}
    _require(all(row["source_sha256"] in inventory for row in receipt["figures"]), "primary_flash_figure_changed")
    if screened:
        from sensitive_content_guard import refresh_flash_advisory
        guard = refresh_flash_advisory(report, persist=False, status=status).get("wechat_flash_guard") or {}
        _require(guard.get("state") in {"passed", "blocked"}
                 and guard.get("markdown_sha256") == receipt["markdown_sha256"], "primary_flash_screen_incomplete")
    return {"source_id": receipt["source_id"], "source_text_sha256": receipt["source_text_sha256"],
            "markdown_sha256": receipt["markdown_sha256"], "flash_binding_sha256": flash_digest}


def sync_approved_article(report):
    """Expose only the approved copy to legacy text packagers."""
    native = retained_directory(report)
    status = json.loads((native / "status.json").read_bytes())
    output = report / "wechat_article.md"
    if status["wechat_flash_guard"]["state"] == "passed":
        shutil.copyfile(native / output.name, output)
    else:
        output.unlink(missing_ok=True)


def retain(report, source, primary):
    from sensitive_content_guard import build_arg_parser, guard_flash_article
    target = retained_directory(report)
    if target.is_dir():
        native = checked_reading(target, source, screened=False)
        if primary is not None:
            _require(native == checked_reading(primary, source, screened=False), "primary_flash_retry_changed")
        args = build_arg_parser().parse_args(["--output-dir", str(target)])
        _require(guard_flash_article(target / "wechat_article.md", args)["flash_guard"] in {"passed", "blocked"},
                 "primary_flash_screen_incomplete")
        return {**checked_reading(target, source, screened=True), "staged_name": source["staged_name"]}
    checked_reading(primary, source, screened=False)
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as temporary:
        stage = Path(temporary) / "edition"
        stage.mkdir()
        # Copy the original extraction and figure proofs together. The recovery
        # extraction may be a different rendering of this same PDF.
        names = {"status.json", "wechat_article.md", "wechat_flash.json", "source_mineru.md", "source_ocr.md",
                 "source_ocr_pages.json", "source_figure_map.json", "source_image_map.json", "source_original_figures.json"}
        for path in primary.iterdir():
            if path.name in names:
                _require(not path.is_symlink() and path.is_file(), "primary_flash_file_invalid")
                shutil.copyfile(path, stage / path.name)
        for name in ("assets", "figure_source_evidence"):
            path = primary / name
            if path.exists():
                _require(not path.is_symlink() and all(not p.is_symlink() for p in path.rglob("*")), "primary_flash_file_invalid")
                shutil.copytree(path, stage / name)
        args = build_arg_parser().parse_args(["--output-dir", str(stage)])
        result = guard_flash_article(stage / "wechat_article.md", args)
        _require(result["flash_guard"] in {"passed", "blocked"}, "primary_flash_screen_incomplete")
        record = {**checked_reading(stage, source, screened=True), "staged_name": source["staged_name"]}
        os.replace(stage, target)
    return record
