#!/usr/bin/env python3
"""Push generated xhs_notes WeChat articles into Official Account drafts."""
from __future__ import annotations

from portal_discovery_quality import report_source_metadata

import argparse
import hashlib
import json
import os
import re
import sys
from functools import partial
from pathlib import Path
from typing import Any

import requests

from wechat_account_routing import wechat_publication_date
from wechat_draft_grouping import account_group_sizes

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))

from push_portal_translated_to_wechat_drafts import (  # noqa: E402
    AUTHOR,
    BOTTOM_DISCLAIMER,
    BRAND,
    TRANSLATION_VOLUNTEER_NAMES,
    DEFAULT_ARTICLES_PER_DRAFT,
    DEFAULT_BODY_HOOK,
    DEFAULT_BODY_VISIBLE_CHARS,
    DEFAULT_MAX_CONTENT_BYTES,
    DEFAULT_MAX_CONTENT_CHARS,
    DEFAULT_MIN_INLINE_IMAGES,
    DEFAULT_TRAILING_IMAGE,
    DEFAULT_WECHAT_ARTICLE_DELAY_SECONDS,
    DEFAULT_WECHAT_DRAFT_DELAY_SECONDS,
    DEFAULT_WECHAT_DRAFT_VERIFY_DELAY_SECONDS,
    DEFAULT_WECHAT_IMAGE_UPLOAD_DELAY_SECONDS,
    DISPLAY_TITLE_MAX_CHARS,
    MD_IMAGE_RE,
    WECHAT_AUTHOR_MAX_BYTES,
    WECHAT_COVER_CROP_1_1,
    WECHAT_COVER_CROP_235_1,
    WECHAT_SAFE_COVER_CROP_1_1,
    WECHAT_SAFE_COVER_CROP_235_1,
    WECHAT_TITLE_MAX_CHARS,
    DraftDestination,
    WeChatError,
    add_draft,
    add_draft_with_checkpoint,
    article_payload,
    build_flash_article,
    flash_guard_skip_record,
    flash_title_metadata,
    has_flash_reading,
    content_within_limits,
    checkpoint_wechat_drafts,
    checkpoint_draft_submission,
    draft_group_key,
    saved_draft_receipt,
    saved_draft_prefix_length,
    digest_from_markdown,
    download_pollinations_image,
    choose_cover_image as choose_report_cover_image,
    illustration_metadata,
    fake_static_image_url,
    prepare_draft_destinations,
    get_stable_access_token,
    find_recent_draft_by_titles,
    is_article_size_error,
    is_cover_crop_error,
    is_article_image_candidate,
    clear_cover_crop_fields,
    normalize_group_cover_media,
    sync_article_media_fields,
    log,
    neutralize_markdown_headings,
    pacing_sleep,
    parse_selection_limit,
    materialize_private_article_payload,
    pollinations_context_snippets,
    payload_article_titles,
    pollinations_prompt,
    prepare_article_upload_image,
    prepare_cover_upload_image,
    render_fitted_wechat_html,
    replacement_cover_media_id,
    resolve_asset_path,
    resolve_repo_asset_path,
    sharpen_wechat_title,
    source_report_name_from_xhs_dir,
    submit_publish,
    summarize_draft_get_response,
    dry_run_draft_response,
    translation_volunteer_for_article,
    truncate_chars,
    truncate_utf8_bytes,
    upload_article_image,
    upload_cover_material,
    utf8_byte_count,
    verify_draft_get,
    write_json,
    write_wechat_title_log,
    write_fallback_cover,
)

from wechat_generation_result import valid_wechat_skip
from wechat_jefferies import (SKIP_REASON as JEFFERIES_SKIP, report_reason as jefferies_report_reason,
                             skip_record as jefferies_skip_record)
from institution_names import ensure_title_has_institution, infer_institution_name  # noqa: E402
from sensitive_content_guard import (  # noqa: E402
    hard_blocked_wechat_title_reason,
    nomura_sensitive_wechat_report_reason,
    nomura_sensitive_wechat_report_reasons,
    sanitize_wechat_stock_language,
)
from wechat_article_quality import sanitize_wechat_article_markdown  # noqa: E402
from wechat_title_optimizer import ensure_publishable_neutral_title  # noqa: E402
from wechat_image_quality import source_chart_images  # noqa: E402

DATE_DIR_RE = re.compile(r"^\d{6,8}$")
IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp"}
TRAILING_IMAGE_MARKERS = {
    "prompts/zsxq_img.jpg",
    "github.com/source/example/blob/main/prompts/zsxq_img.jpg",
}
GENERATION_FAILURE_RE = re.compile(
    r"(?:DeepSeek\s*生成[^\n]{0,80}失败|请复制对应\s*prompt|Missing\s+DEEPSEEK_API_KEY|Insufficient\s+Balance)",
    re.I,
)


def latest_date_dir(root: Path) -> Path:
    if not root.exists():
        raise RuntimeError(f"Dropbox output root not found: {root}")
    candidates = [p for p in root.iterdir() if p.is_dir() and DATE_DIR_RE.match(p.name)]
    if not candidates:
        raise RuntimeError(f"No date-named folders found under {root}")
    return max(candidates, key=lambda p: int(p.name))


def shard_sort_key(path: Path) -> tuple[int, str]:
    match = re.search(r"(\d+)$", path.name)
    return (int(match.group(1)) if match else 10**9, path.name)


def has_wechat_selection(item: Path) -> bool:
    return (item / "wechat_article.md").is_file() or valid_wechat_skip(item)


def find_report_dirs(date_dir: Path) -> list[Path]:
    report_dirs: list[Path] = []
    for shard in sorted(date_dir.glob("shard_*"), key=shard_sort_key):
        if not shard.is_dir():
            continue
        for item in sorted(shard.iterdir(), key=lambda p: p.name):
            if item.is_dir() and has_wechat_selection(item):
                report_dirs.append(item)
    for item in sorted(date_dir.iterdir(), key=lambda p: p.name):
        if item.is_dir() and has_wechat_selection(item):
            report_dirs.append(item)

    seen: set[str] = set()
    unique: list[Path] = []
    for path in report_dirs:
        key = str(path.resolve())
        if key not in seen:
            seen.add(key)
            unique.append(path)
    return unique


def clean_xhs_markdown(markdown: str) -> str:
    cleaned: list[str] = []
    for raw in markdown.splitlines():
        line = raw.strip()
        lowered = line.lower()
        if any(marker in line for marker in TRAILING_IMAGE_MARKERS):
            continue
        if line.startswith("<p") and ("not investment advice" in lowered or "personal reading notes" in lowered):
            continue
        cleaned.append(raw)
    text, _stock_changes = sanitize_wechat_stock_language(
        "\n".join(cleaned).strip(),
        strict_h1_wording=False,
    )
    text, _editorial_changes = sanitize_wechat_article_markdown(text)
    return text


def generation_failure_skip_reason(markdown: str) -> str:
    if GENERATION_FAILURE_RE.search(markdown or ""):
        return "deepseek_generation_failed_placeholder"
    body = re.sub(r"(?m)^#{1,6}\s+.*$", "", markdown or "")
    body = MD_IMAGE_RE.sub("", body)
    body = re.sub(r"<[^>]+>", "", body)
    if not body.strip():
        return "empty_wechat_article_body"
    return ""


def write_early_delivery_summary(output_dir: Path, summary: dict[str, Any]) -> None:
    """Record a failed/empty selection without losing previously accepted IDs."""
    path = output_dir / "wechat_draft_summary.json"
    if path.exists():
        try:
            previous = json.loads(path.read_text(encoding="utf-8"))
            if (not isinstance(previous, dict) or previous.get("date_folder") != output_dir.name
                    or not isinstance(previous.get("drafts", []), list)
                    or any(not isinstance(row, dict) for row in previous.get("drafts", []))):
                raise ValueError("Previous receipt does not match this date")
        except (OSError, ValueError):
            write_json(output_dir / "wechat_delivery_failure.json", summary)
            raise RuntimeError("Cannot replace an unreadable or mismatched prior WeChat receipt") from None
        accepted = [row for row in previous.get("drafts", [])
                    if isinstance(row.get("media_id"), str) and row["media_id"].strip()
                    and not row["media_id"].startswith("DRY_RUN_")]
        if accepted and previous.get("dry_run") is False:
            if summary.get("dry_run") is not False:
                write_json(output_dir / "wechat_delivery_failure.json", summary)
                raise RuntimeError("Cannot replace accepted WeChat receipts with an empty dry-run summary")
            summary.update(
                drafts=[{**row, "readback_from_previous_attempt": True} for row in accepted],
                draft_count=len(accepted), preserved_previous_draft_count=len(accepted),
                current_run_verified_draft_count=0, current_run_verified_article_count=0,
            )
    temporary = path.with_suffix(".json.tmp")
    write_json(temporary, summary)
    temporary.replace(path)


def read_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8", errors="ignore"))
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def xhs_raw_article_title(markdown: str, fallback: str) -> str:
    for raw in markdown.splitlines():
        line = raw.strip()
        if line.startswith("#"):
            title = re.sub(r"^#{1,6}\s*", "", line).strip()
            if title:
                return title
    return fallback


def xhs_article_title(markdown: str, fallback: str, institution_name: str) -> str:
    raw_title = xhs_raw_article_title(markdown, fallback)
    sharpened = sharpen_wechat_title(ensure_title_has_institution(raw_title, institution_name), institution_name)
    neutralized, _changes = ensure_publishable_neutral_title(
        sharpened,
        institution_name,
        fallback,
        WECHAT_TITLE_MAX_CHARS,
        evidence_text=markdown,
    )
    return neutralized


def xhs_article_title_metadata(report_dir: Path) -> dict[str, Any]:
    markdown_path = report_dir / "wechat_article.md"
    status = read_json(report_dir / "status.json")
    if not markdown_path.is_file() and not valid_wechat_skip(report_dir, status):
        raise ValueError(f"Missing WeChat article or verified exclusion for {report_dir.name}")
    if jefferies_report_reason(report_dir, status):
        source_name = source_report_name_from_xhs_dir(report_dir)
        return {"report_dir": str(report_dir), "wechat_markdown": str(markdown_path),
                "source_report_name": source_name, "title": source_name,
                "wechat_title": source_name, "institution_name": status.get("institution_name") or infer_institution_name(source_name),
                "wechat_skip_reason": JEFFERIES_SKIP}
    if has_flash_reading(report_dir):
        article = markdown_path.read_bytes().decode()
        return flash_title_metadata(report_dir, article, status, source_report_name_from_xhs_dir(report_dir),
                                    infer_institution_name(report_dir.name, status.get("source_pdf"), article[:1200]))
    markdown, stock_changes = sanitize_wechat_stock_language(
        clean_xhs_markdown(markdown_path.read_text(encoding="utf-8", errors="ignore")),
        strict_h1_wording=False,
    )
    if stock_changes:
        log(f"Sanitized stock wording for {report_dir.name}: {len(stock_changes)} change(s).")
    institution_name = infer_institution_name(
        report_dir.name,
        status.get("source_pdf"),
        markdown[:1200],
    )
    source_report_name = source_report_name_from_xhs_dir(report_dir)
    raw_title = xhs_raw_article_title(markdown, report_dir.name)
    title_before_neutralization = sharpen_wechat_title(
        ensure_title_has_institution(raw_title, institution_name),
        institution_name,
    )
    title, title_neutralization_changes = ensure_publishable_neutral_title(
        title_before_neutralization,
        institution_name,
        source_report_name,
        WECHAT_TITLE_MAX_CHARS,
        evidence_text=markdown,
    )
    raw_title_decision = status.get("wechat_title_decision", {})
    title_decision = dict(raw_title_decision) if isinstance(raw_title_decision, dict) else {}
    if title_neutralization_changes:
        title_decision["pre_upload_neutralization_title"] = title_before_neutralization
        title_decision["neutralization_changes"] = list(dict.fromkeys([
            *(title_decision.get("neutralization_changes") or []),
            *title_neutralization_changes,
        ]))
        title_decision["selection_reason"] = "deterministic_neutralization"
        title_decision["selected_title"] = title
    metadata = {
        "report_dir": str(report_dir),
        "wechat_markdown": str(markdown_path),
        "title": title,
        "wechat_title": title,
        "raw_title": raw_title,
        "institution_name": institution_name,
        "source_report_name": source_report_name,
        "title_decision": title_decision,
        "generation_failure_reason": generation_failure_skip_reason(markdown),
    }
    metadata["sensitive_title_reasons"] = nomura_sensitive_wechat_report_reasons(
        metadata,
        markdown,
    )
    return metadata


def hard_blocked_xhs_title_record(metadata: dict[str, Any]) -> dict[str, Any] | None:
    """Return an auditable skip record for any original or final XHS title."""
    if record := flash_guard_skip_record(metadata):
        return record
    if record := jefferies_skip_record(metadata):
        return record
    seen: set[str] = set()
    for field in ("raw_title", "source_report_name", "wechat_title"):
        candidate = re.sub(r"\s+", " ", str(metadata.get(field) or "")).strip()
        if not candidate or candidate in seen:
            continue
        seen.add(candidate)
        reason = hard_blocked_wechat_title_reason(candidate)
        if not reason:
            continue
        record = dict(metadata)
        record.update({
            "blocked_title": candidate,
            "skip_reason": reason,
            "hard_block_reason": reason,
            "matched_title": candidate,
            "matched_title_field": field,
        })
        return record

    reason = nomura_sensitive_wechat_report_reason(metadata)
    if reason:
        record = dict(metadata)
        matched_title = str(metadata.get("wechat_title") or metadata.get("raw_title") or "")
        record.update({
            "blocked_title": matched_title,
            "skip_reason": reason,
            "hard_block_reason": reason,
            "matched_title": matched_title,
            "matched_title_field": "nomura_sensitive_policy",
        })
        return record
    return None


def markdown_local_image_refs(markdown: str) -> list[str]:
    refs: list[str] = []
    for _alt, raw_ref in MD_IMAGE_RE.findall(markdown):
        ref = raw_ref.strip().strip("<>").split("#", 1)[0].split("?", 1)[0]
        if not ref or ref.startswith(("http://", "https://")):
            continue
        if ref not in refs:
            refs.append(ref)
    return refs


def image_stem(value: str | Path) -> str:
    return Path(str(value).split("#", 1)[0].split("?", 1)[0]).stem.lower()


def is_xhs_cover_or_card(path: str | Path) -> bool:
    stem = image_stem(path)
    return stem == "cover" or re.fullmatch(r"xhs_card_\d+", stem) is not None


def xhs_card_number(path: Path) -> int:
    match = re.search(r"xhs_card_(\d+)", path.stem.lower())
    return int(match.group(1)) if match else 10**9


def extra_asset_images(report_dir: Path, already: set[Path]) -> list[tuple[str, Path]]:
    extras: list[tuple[str, Path]] = []
    for path in source_chart_images(report_dir, require_verified=True):
        resolved = path.resolve()
        if resolved in already:
            continue
        already.add(resolved)
        ref = path.relative_to(report_dir).as_posix()
        extras.append((ref, path))
    return extras


def xhs_card_fallback_images(report_dir: Path, already: set[Path]) -> list[tuple[str, Path]]:
    assets_dir = report_dir / "assets"
    if not assets_dir.exists():
        return []
    cards = sorted(assets_dir.glob("xhs_card_*"), key=lambda p: (xhs_card_number(p), p.name))
    fallbacks: list[tuple[str, Path]] = []
    for path in cards:
        if path.suffix.lower() not in IMAGE_SUFFIXES or not is_article_image_candidate(path):
            continue
        if xhs_card_number(path) < 2:
            continue
        resolved = path.resolve()
        if resolved in already:
            continue
        already.add(resolved)
        ref = path.relative_to(report_dir).as_posix()
        fallbacks.append((ref, path))
    return fallbacks


def choose_cover_image(report_dir: Path, uploaded_paths: list[Path], fallback_dir: Path,
                       *, session=None, title: str = "", timeout: int = 15) -> Path:
    return choose_report_cover_image(report_dir, {}, fallback_dir, uploaded_paths,
                                     session=session, title=title, timeout=timeout)


def upload_or_fake_article_image(
    report_dir: Path,
    ref: str,
    path: Path,
    index: int,
    args: argparse.Namespace,
    session: requests.Session | None,
    access_token: str | None,
    output_dir: Path,
) -> tuple[str, str]:
    if args.dry_run:
        return str(path), fake_static_image_url(f"{report_dir.name}/{ref}")
    if session is None or access_token is None:
        raise RuntimeError("session and access_token are required outside dry-run")
    upload_path = prepare_article_upload_image(path, output_dir, f"article_{index:02d}_{path.stem}")
    return str(upload_path), upload_article_image(session, access_token, upload_path, args.timeout)


def build_article(
    report_dir: Path,
    index: int,
    args: argparse.Namespace,
    session: requests.Session | None,
    access_token: str | None,
    output_dir: Path,
    trailing_image_url: str,
    mid_image_url: str = "",
) -> dict[str, Any]:
    markdown_path = report_dir / "wechat_article.md"
    if has_flash_reading(report_dir):
        return build_flash_article(report_dir, index, args, session, access_token, output_dir,
                                   trailing_image_url, mid_image_url, markdown_path.read_bytes().decode(),
                                   read_json(report_dir / "status.json"), xhs_article_title_metadata(report_dir))
    markdown = clean_xhs_markdown(markdown_path.read_text(encoding="utf-8", errors="ignore"))
    placeholder_reason = generation_failure_skip_reason(markdown)
    if placeholder_reason:
        raise RuntimeError(f"Refusing to upload placeholder WeChat article for {report_dir.name}: {placeholder_reason}")
    status = read_json(report_dir / "status.json")
    institution_name = infer_institution_name(
        report_dir.name,
        status.get("source_pdf"),
        markdown[:1200],
    )
    source_report_name = source_report_name_from_xhs_dir(report_dir)
    translator_name = translation_volunteer_for_article(institution_name, source_report_name or report_dir.name)
    raw_title = xhs_raw_article_title(markdown, report_dir.name)
    title_before_neutralization = sharpen_wechat_title(
        ensure_title_has_institution(raw_title, institution_name),
        institution_name,
    )
    title, title_neutralization_changes = ensure_publishable_neutral_title(
        title_before_neutralization,
        institution_name,
        source_report_name,
        WECHAT_TITLE_MAX_CHARS,
        evidence_text=markdown,
    )
    wechat_title = title
    raw_title_decision = status.get("wechat_title_decision", {})
    title_decision = dict(raw_title_decision) if isinstance(raw_title_decision, dict) else {}
    if title_neutralization_changes:
        title_decision["pre_upload_neutralization_title"] = title_before_neutralization
        title_decision["neutralization_changes"] = list(dict.fromkeys([
            *(title_decision.get("neutralization_changes") or []),
            *title_neutralization_changes,
        ]))
        title_decision["selection_reason"] = "deterministic_neutralization"
        title_decision["selected_title"] = wechat_title
    markdown, heading_neutralization_changes = neutralize_markdown_headings(markdown, wechat_title)
    if heading_neutralization_changes:
        title_decision["body_heading_neutralization_changes"] = heading_neutralization_changes

    image_urls: dict[str, str] = {}
    uploaded_images: list[dict[str, str]] = []
    uploaded_paths: list[Path] = []
    seen_paths: set[Path] = set()
    image_metadata: dict[str, dict[str, str]] = {}

    refs = [ref for ref in markdown_local_image_refs(markdown) if not is_xhs_cover_or_card(ref)]
    image_items = extra_asset_images(report_dir, seen_paths)[:args.max_inline_images]
    original_image_hashes = [hashlib.sha256(path.read_bytes()).hexdigest() for _, path in image_items]
    source_hashes = {hashlib.sha256(path.read_bytes()).hexdigest() for _, path in image_items}
    for ref in refs:
        if len(image_items) >= args.max_inline_images:
            break
        path = resolve_asset_path(report_dir, ref)
        if not path or path.suffix.lower() not in IMAGE_SUFFIXES:
            continue
        if is_xhs_cover_or_card(path) or not is_article_image_candidate(path):
            continue
        resolved = path.resolve()
        if resolved in seen_paths:
            continue
        if any((report_dir / name).exists() for name in ("source_image_map.json", "source_figure_map.json")) and path.name.startswith("source_image_"):
            # Mapped exhibits were already considered above. Do not bypass a
            # stale/invalid map through a direct Markdown reference.
            continue
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        if digest in source_hashes:
            continue
        source_hashes.add(digest)
        seen_paths.add(resolved)
        image_items.append((ref, path))
        if len(image_items) >= args.max_inline_images:
            break

    # The minimum applies only to reports without source figures. Do not pad
    # a genuine one-chart report with unrelated stock pictures just to reach 3.
    target_image_count = len(image_items) if image_items else min(args.min_inline_images, args.max_inline_images)

    ai_image_index = 1
    while len(image_items) < target_image_count and len(image_items) < args.max_inline_images:
        ai_token = f"PORTAL_AI_IMAGE_{ai_image_index:03d}"
        ai_path_obj = output_dir / "_assets" / f"article_{index:02d}_{ai_token.lower()}.jpg"
        if args.dry_run:
            image_items.append((ai_token, ai_path_obj))
            image_metadata[ai_token] = {"source": "editorial_dry_run"}
        else:
            if session is None or access_token is None:
                raise RuntimeError("session and access_token are required outside dry-run")
            ai_path_obj, _source_url, status_name, _reason = download_pollinations_image(
                session, "", ai_path_obj, min(args.timeout, 15), title,
            )
            image_items.append((ai_token, ai_path_obj))
            image_metadata[ai_token] = {**illustration_metadata(ai_path_obj), "source": status_name}
        ai_image_index += 1

    if len(image_items) < target_image_count:
        image_items.extend(xhs_card_fallback_images(report_dir, seen_paths)[: target_image_count - len(image_items)])
        for ref, _path in image_items:
            if image_stem(ref).startswith("xhs_card_"):
                image_metadata.setdefault(ref, {"source": "xhs_card_fallback"})

    for ref, path in image_items[: args.max_inline_images]:
        upload_path, image_url = upload_or_fake_article_image(
            report_dir, ref, path, index, args, session, access_token, output_dir
        )
        image_urls[ref] = image_url
        image_urls[path.name] = image_url
        try:
            image_urls[path.relative_to(report_dir).as_posix()] = image_url
        except ValueError:
            image_urls[path.as_posix()] = image_url
        uploaded_paths.append(Path(upload_path))
        metadata = image_metadata.get(ref, {})
        image_record = {
            "token": ref,
            "path": upload_path,
            "url": image_url,
            "source": metadata.get("source", "xhs_notes"),
        }
        for key in ["author", "source_url", "license", "license_url", "caption", "attribution", "topic", "sha256", "reason"]:
            if metadata.get(key):
                image_record[key] = metadata[key]
        uploaded_images.append(image_record)
        pacing_sleep(
            f"After uploading inline image {index}:{ref}",
            args.image_upload_delay_seconds,
            args.dry_run,
        )

    cover_source = choose_cover_image(
        report_dir,
        [p for p in uploaded_paths if p.exists()],
        output_dir / "_assets",
        session=None if args.dry_run else session, title=title, timeout=args.timeout,
    )
    cover_image = prepare_cover_upload_image(cover_source, output_dir, f"article_{index:02d}")
    if args.dry_run:
        thumb_media_id = f"DRY_RUN_THUMB_{index:02d}"
    else:
        if session is None or access_token is None:
            raise RuntimeError("session and access_token are required outside dry-run")
        thumb_media_id = upload_cover_material(session, access_token, cover_image, args.timeout)
        pacing_sleep(
            f"After uploading cover image {index}",
            args.image_upload_delay_seconds,
            args.dry_run,
        )

    content, visible_text_chars, body_image_count, fitted_image_count = render_fitted_wechat_html(
        markdown,
        title,
        args.brand,
        image_urls,
        uploaded_images,
        args.body_hook,
        args.disclaimer,
        trailing_image_url,
        source_report_name,
        args.max_body_chars,
        args.max_content_chars,
        args.max_content_bytes,
        translator_name=translator_name,
        complete_comments=bool(status.get("kc_commentary_edition")),
    )
    if not content_within_limits(content, args.max_content_chars, args.max_content_bytes):
        raise RuntimeError(
            f"WeChat HTML for {report_dir.name} is {len(content)} chars / {utf8_byte_count(content)} bytes, "
            f"above --max-content-chars={args.max_content_chars} or --max-content-bytes={args.max_content_bytes}"
        )
    if fitted_image_count < len(uploaded_images):
        log(
            f"Compressed article {index}: kept {fitted_image_count}/{len(uploaded_images)} body images "
            f"to fit WeChat content limit."
        )

    article: dict[str, Any] = {
        "article_type": "news",
        "title": wechat_title,
        "author": truncate_utf8_bytes(args.author, WECHAT_AUTHOR_MAX_BYTES),
        "digest": "",
        "content": content,
        "thumb_media_id": thumb_media_id,
        "need_open_comment": 0,
        "only_fans_can_comment": 0,
        "pic_crop_235_1": WECHAT_COVER_CROP_235_1,
        "pic_crop_1_1": WECHAT_COVER_CROP_1_1,
    }
    if args.content_source_url:
        article["content_source_url"] = args.content_source_url

    return {
        "report_dir": str(report_dir),
        "wechat_markdown": str(markdown_path),
        "title": truncate_chars(title, DISPLAY_TITLE_MAX_CHARS),
        "wechat_title": wechat_title,
        "raw_title": raw_title,
        "digest": digest_from_markdown(markdown),
        "institution_name": institution_name,
        "source_report_name": source_report_name,
        "source_metadata": report_source_metadata(status),
        "translator_name": translator_name,
        "title_decision": title_decision,
        "article": article,
        "cover_image": str(cover_image),
        "inline_images": uploaded_images,
        "content_chars": len(content),
        "content_bytes": utf8_byte_count(content),
        "visible_text_chars": visible_text_chars,
        "body_image_count": body_image_count,
        "source_image_count": min(len(original_image_hashes), fitted_image_count),
        "source_image_sha256": original_image_hashes[:fitted_image_count],
    }


def main(*, submit_draft=None, selected_reports=None, planned_routes=None, fixed_group=False, preserve_verified=False) -> int:
    parser = argparse.ArgumentParser(description="Create WeChat drafts from xhs_notes/dropbox report articles.")
    parser.add_argument("--dropbox-output-root", default="xhs_notes/dropbox")
    parser.add_argument("--date-folder", default="latest")
    parser.add_argument("--output-root", default="wechat_drafts/xhs_notes")
    parser.add_argument("--max-articles", default="all")
    parser.add_argument("--article-offset", type=int, default=0)
    parser.add_argument("--articles-per-draft", type=int, default=DEFAULT_ARTICLES_PER_DRAFT)
    parser.add_argument("--expected-source-count", type=int,
                        help="Required full source report count before applying max-articles and article-offset")
    parser.add_argument("--max-inline-images", type=int, default=DEFAULT_MIN_INLINE_IMAGES)
    parser.add_argument("--min-inline-images", type=int, default=DEFAULT_MIN_INLINE_IMAGES)
    parser.add_argument("--max-body-chars", type=int, default=DEFAULT_BODY_VISIBLE_CHARS)
    parser.add_argument("--max-content-chars", type=int, default=DEFAULT_MAX_CONTENT_CHARS)
    parser.add_argument("--max-content-bytes", type=int, default=DEFAULT_MAX_CONTENT_BYTES)
    parser.add_argument(
        "--image-upload-delay-seconds",
        type=float,
        default=DEFAULT_WECHAT_IMAGE_UPLOAD_DELAY_SECONDS,
    )
    parser.add_argument(
        "--article-delay-seconds",
        type=float,
        default=DEFAULT_WECHAT_ARTICLE_DELAY_SECONDS,
    )
    parser.add_argument(
        "--draft-delay-seconds",
        type=float,
        default=DEFAULT_WECHAT_DRAFT_DELAY_SECONDS,
    )
    parser.add_argument(
        "--draft-verify-delay-seconds",
        type=float,
        default=DEFAULT_WECHAT_DRAFT_VERIFY_DELAY_SECONDS,
    )
    parser.add_argument("--brand", default=BRAND)
    parser.add_argument("--author", default=AUTHOR)
    parser.add_argument("--disclaimer", default=BOTTOM_DISCLAIMER)
    parser.add_argument("--body-hook", default=DEFAULT_BODY_HOOK)
    parser.add_argument("--trailing-image", default=DEFAULT_TRAILING_IMAGE)
    parser.add_argument("--content-source-url", default="")
    parser.add_argument("--site-url", default=os.getenv("PORTAL_SITE_URL", ""), help=argparse.SUPPRESS)
    parser.add_argument("--wechat-appid", default=os.getenv("WECHAT_MP_APPID", ""))
    parser.add_argument("--wechat-secret", default=os.getenv("WECHAT_MP_APPSECRET", ""))
    parser.add_argument("--timeout", type=int, default=120)
    parser.add_argument("--publish", action="store_true", help="Submit each created draft for publishing.")
    parser.add_argument("--dry-run", action="store_true", help="Build payloads without calling WeChat APIs.")
    parser.add_argument(
        "--force-safe-cover",
        action="store_true",
        help="Use automatic WeChat cropping while preserving each article cover.",
    )
    args = parser.parse_args()

    max_articles = parse_selection_limit(args.max_articles, "--max-articles")
    if args.article_offset < 0:
        raise ValueError("--article-offset must be non-negative")
    if args.expected_source_count is not None and args.expected_source_count < 0:
        raise ValueError("--expected-source-count must be non-negative")
    if not 1 <= args.articles_per_draft <= 9:
        raise ValueError("--articles-per-draft must be between 1 and 9")
    if args.max_inline_images < 0:
        raise ValueError("--max-inline-images must be non-negative")
    if args.min_inline_images < 0:
        raise ValueError("--min-inline-images must be non-negative")
    if args.max_body_chars < 200:
        raise ValueError("--max-body-chars must be at least 200")
    for option in (
        "image_upload_delay_seconds",
        "article_delay_seconds",
        "draft_delay_seconds",
        "draft_verify_delay_seconds",
    ):
        if getattr(args, option) < 0:
            raise ValueError(f"--{option.replace('_', '-')} must be non-negative")
    if args.site_url:
        materialize_private_article_payload([], args.site_url)
    if not args.dry_run and (not args.wechat_appid or not args.wechat_secret):
        raise ValueError("WECHAT_MP_APPID and WECHAT_MP_APPSECRET are required unless --dry-run is set")
    if not args.dry_run and not args.site_url:
        raise ValueError("PORTAL_SITE_URL is required unless --dry-run is set")

    root = Path(args.dropbox_output_root)
    date_dir = latest_date_dir(root) if args.date_folder == "latest" else root / args.date_folder
    if not date_dir.exists():
        raise RuntimeError(f"Date folder not found: {date_dir}")

    report_dirs = find_report_dirs(date_dir) if selected_reports is None else list(selected_reports)
    if max_articles is None:
        selected = report_dirs[args.article_offset :]
    else:
        selected = report_dirs[args.article_offset : args.article_offset + max_articles]

    output_dir = Path(args.output_root) / date_dir.name
    output_dir.mkdir(parents=True, exist_ok=True)
    if args.expected_source_count is not None and len(report_dirs) != args.expected_source_count:
        summary_path = output_dir / "wechat_draft_summary.json"
        write_early_delivery_summary(output_dir, {
            "date_folder": date_dir.name, "source": "xhs_notes/dropbox",
            "dry_run": args.dry_run, "publish": args.publish,
            "status": "failed_source_count_mismatch",
            "expected_source_count": args.expected_source_count, "source_report_count": len(report_dirs),
            "input_selected_count": len(selected), "selected_count": 0, "draft_count": 0,
            "drafts": [], "articles": [],
        })
        log(f"Source report count mismatch: expected {args.expected_source_count}, found {len(report_dirs)}; wrote {summary_path}")
        return 1
    if not selected:
        summary_path = output_dir / "wechat_draft_summary.json"
        title_log_path = write_wechat_title_log(
            output_dir,
            date_dir.name,
            "xhs_notes/dropbox",
            [],
        )
        summary = {
            "date_folder": date_dir.name,
            "source": "xhs_notes/dropbox",
            "dry_run": args.dry_run,
            "publish": args.publish,
            "max_articles": "all" if max_articles is None else max_articles,
            "input_selected_count": 0,
            "expected_source_count": args.expected_source_count,
            "source_report_count": len(report_dirs),
            "selected_count": 0,
            "skipped_title_policy_count": 0,
            "skipped_title_policy": [],
            "draft_count": 0,
            "status": "failed_no_xhs_wechat_articles",
            "message": f"No xhs report articles selected from {date_dir}",
            "title_log": str(title_log_path),
            "drafts": [],
            "articles": [],
        }
        write_early_delivery_summary(output_dir, summary)
        log(f"No xhs report articles selected from {date_dir}; wrote skip summary: {summary_path}")
        return 1

    input_selected_count = len(selected)
    skipped_title_policy: list[dict[str, Any]] = []
    skipped_generation_failures: list[dict[str, Any]] = []
    allowed_selected: list[Path] = []
    for report_dir in selected:
        metadata = xhs_article_title_metadata(report_dir)
        blocked_record = hard_blocked_xhs_title_record(metadata)
        if blocked_record:
            skipped_title_policy.append(blocked_record)
            log(
                "Skipped WeChat draft article by hard title policy before upload: "
                f"{blocked_record['matched_title']} "
                f"({blocked_record['skip_reason']}, field={blocked_record['matched_title_field']})"
            )
            continue

        # Other contentious titles are deterministically rewritten and retained.
        # Only an explicit upload-policy match or a missing/failed body is skipped.
        reason = metadata.get("generation_failure_reason")
        if reason:
            record = dict(metadata)
            record["skip_reason"] = reason
            skipped_generation_failures.append(record)
            log(
                "Skipped WeChat draft article before upload: "
                f"{metadata['wechat_title']} ({reason})"
            )
        else:
            allowed_selected.append(report_dir)
    selected = allowed_selected

    if not selected:
        summary_path = output_dir / "wechat_draft_summary.json"
        title_log_path = write_wechat_title_log(
            output_dir,
            date_dir.name,
            "xhs_notes/dropbox",
            [],
            [*skipped_title_policy, *skipped_generation_failures],
        )
        if skipped_title_policy and skipped_generation_failures:
            status = "failed_title_policy_and_generation_failure"
            message = f"All selected xhs articles were blocked by title policy or failed generation under {date_dir}"
        elif skipped_title_policy:
            status = "skipped_title_policy"
            message = f"All selected xhs articles were blocked by title policy under {date_dir}"
        else:
            status = "failed_generation_failure"
            message = f"All selected xhs report article bodies were missing or failed generation under {date_dir}"
        summary = {
            "date_folder": date_dir.name,
            "source": "xhs_notes/dropbox",
            "dry_run": args.dry_run,
            "publish": args.publish,
            "max_articles": "all" if max_articles is None else max_articles,
            "input_selected_count": input_selected_count,
            "expected_source_count": args.expected_source_count,
            "source_report_count": len(report_dirs),
            "selected_count": 0,
            "skipped_title_policy_count": len(skipped_title_policy),
            "skipped_title_policy": skipped_title_policy,
            "skipped_generation_failure_count": len(skipped_generation_failures),
            "skipped_generation_failures": skipped_generation_failures,
            "draft_count": 0,
            "status": status,
            "message": message,
            "title_log": str(title_log_path),
            "drafts": [],
            "articles": [],
        }
        write_early_delivery_summary(output_dir, summary)
        log(f"{message}; wrote skip summary: {summary_path}")
        return 1 if skipped_generation_failures else 0

    log(
        f"Selected {len(selected)} xhs WeChat articles from {date_dir} "
        f"(skipped_title_policy={len(skipped_title_policy)}, "
        f"skipped_generation_failures={len(skipped_generation_failures)}/{input_selected_count}; "
        "non-hard-blocked title issues are rewritten without reducing article count)"
    )

    session = requests.Session() if selected and not args.dry_run else None
    routes, destinations, trailing_image_path = prepare_draft_destinations(
        args, date_dir, selected, session, fetch_token=get_stable_access_token,
        resolve_asset=resolve_repo_asset_path, upload_image=upload_article_image,
        planned_routes={report: planned_routes[report] for report in selected} if planned_routes is not None else None,
    )

    drafts: list[dict[str, Any]] = []
    use_safe_cover_for_future = args.force_safe_cover

    def create_draft(group: list[dict[str, Any]], target: DraftDestination) -> None:
        nonlocal use_safe_cover_for_future
        access_token = target.token
        submit = partial(submit_draft, account=target.account) if submit_draft else add_draft
        public_articles = article_payload(group)
        articles = materialize_private_article_payload(public_articles, args.site_url)
        receipt = {} if args.dry_run else saved_draft_receipt(output_dir, public_articles, account_id=target.appid, account=target.account)
        if not args.dry_run and not receipt:
            saved_prefix = saved_draft_prefix_length(output_dir, public_articles, account_id=target.appid, account=target.account)
            if saved_prefix:
                create_draft(group[:saved_prefix], target)
                create_draft(group[saved_prefix:], target)
                return
        publish_id = str(receipt.get("publish_id") or "")
        draft_get = {"ok": False, "status": "pending_verification"}
        payload_bytes = utf8_byte_count(json.dumps({"articles": articles}, ensure_ascii=False, separators=(",", ":")))
        draft_index = len(drafts) + 1
        log(
            f"Preparing WeChat draft {draft_index}: articles={len(articles)} "
            f"payload_bytes={payload_bytes}"
        )
        if args.dry_run:
            media_id = f"DRY_RUN_DRAFT_{draft_index:02d}"
            publish_id = f"DRY_RUN_PUBLISH_{draft_index:02d}" if args.publish else ""
            reused_existing = False
            draft_get = summarize_draft_get_response(
                dry_run_draft_response(articles),
                len(articles),
                articles,
            )
            draft_get["dry_run"] = True
        else:
            if session is None or access_token is None:
                raise RuntimeError("session and access_token are required outside dry-run")
            log(f"Checking recent drafts before creating WeChat draft {draft_index}")
            existing_media_id = str(receipt.get("media_id") or "") or find_recent_draft_by_titles(
                session,
                access_token,
                payload_article_titles(articles),
                args.timeout,
                expected_articles=articles,
            )
            if existing_media_id:
                media_id = existing_media_id
                reused_existing = True
                log(f"Reusing existing WeChat draft with the same article titles: media_id={media_id}")
            else:
                reused_existing = False
                if use_safe_cover_for_future:
                    clear_cover_crop_fields(articles)
                try:
                    log(f"Creating WeChat draft {draft_index}")
                    pacing_sleep(
                        f"Before creating WeChat draft {draft_index}",
                        args.draft_delay_seconds,
                        args.dry_run,
                    )
                    media_id = add_draft_with_checkpoint(session, access_token, articles, args.timeout, output_dir,
                                                         public_articles, account_id=target.appid, account=target.account, submit=submit)
                except WeChatError as exc:
                    if is_cover_crop_error(exc):
                        use_safe_cover_for_future = True
                        log("WeChat rejected explicit cover crop fields; keeping each cover and retrying without those fields.")
                        clear_cover_crop_fields(articles)
                        pacing_sleep(f"Before retrying WeChat draft {draft_index}", args.draft_delay_seconds, args.dry_run)
                        try:
                            media_id = add_draft_with_checkpoint(session, access_token, articles, args.timeout, output_dir,
                                                                 public_articles, account_id=target.appid, account=target.account, submit=submit)
                        except WeChatError as retry_exc:
                            if not is_cover_crop_error(retry_exc):
                                raise
                            log("Normalizing each article's existing cover for one final crop recovery attempt.")
                            normalize_group_cover_media(session, access_token, group, articles, output_dir, draft_index, args.timeout)
                            pacing_sleep(f"Before retrying WeChat draft {draft_index} with normalized covers", args.draft_delay_seconds, args.dry_run)
                            media_id = add_draft_with_checkpoint(session, access_token, articles, args.timeout, output_dir,
                                                                 public_articles, account_id=target.appid, account=target.account, submit=submit)
                    elif is_article_size_error(exc) and len(group) > 1:
                        split_at = max(1, len(group) // 2)
                        log(
                            "WeChat rejected draft group as too large; "
                            f"splitting {len(group)} articles into {split_at}+{len(group) - split_at} and retrying."
                        )
                        create_draft(group[:split_at], target)
                        create_draft(group[split_at:], target)
                        return
                    else:
                        raise

        if not args.dry_run:
            checkpoint_draft_submission(output_dir, public_articles, "accepted", account_id=target.appid, account=target.account, media_id=media_id)
        sync_article_media_fields(public_articles, articles)
        payload_path = output_dir / f"draft_payload_{draft_index:02d}.json"
        # Keep the deployment hostname out of public Blog archive inputs.
        write_json(payload_path, {
            "articles": public_articles,
            "source_reports": [item.get("source_metadata", {}) for item in group],
            **({"account": target.account} if target.account is not None else {}),
        })
        drafts.append(
            {
                "draft_index": draft_index,
                "group_key": draft_group_key(public_articles, account=target.account),
                **target.receipt_fields(group),
                "status": "dry_run" if args.dry_run else "pending_verification",
                "media_id": media_id,
                "publish_id": publish_id,
                "published": bool(publish_id),
                "reused_existing": reused_existing,
                "article_count": len(articles),
                "payload_bytes": payload_bytes,
                "payload": str(payload_path),
                "titles": [item["title"] for item in group],
                "wechat_titles": [item["wechat_title"] for item in group],
                "translator_names": [item.get("translator_name", "") for item in group],
                "draft_get": draft_get,
            }
        )
        checkpoint_wechat_drafts(output_dir, drafts, dry_run=args.dry_run)
        if not args.dry_run:
            log(f"Verifying WeChat draft {draft_index}: media_id={media_id}")
            pacing_sleep(f"Before verifying WeChat draft {draft_index}", args.draft_verify_delay_seconds, False)
            saved_verification = receipt.get('draft_get', {})
            if preserve_verified and saved_verification.get('ok') is True and saved_verification.get('matches_editorial_contract') is True:
                draft_get = saved_verification
            else:
                draft_get = verify_draft_get(session, access_token, media_id, args.timeout, len(articles), articles, True)
            drafts[-1]["draft_get"] = draft_get
            drafts[-1]["status"] = "verified" if draft_get.get("ok") else "verification_failed"
            checkpoint_wechat_drafts(output_dir, drafts, dry_run=False)
            if not draft_get.get("ok"):
                raise WeChatError(f"draft/get verification failed for media_id={media_id}; receipt saved in {output_dir / 'wechat_draft_summary.json'}")
            if args.publish and not publish_id:
                publish_id = submit_publish(session, access_token, media_id, args.timeout)
                drafts[-1].update(publish_id=publish_id, published=True)
                checkpoint_wechat_drafts(output_dir, drafts, dry_run=False)
        if publish_id:
            log(f"Draft {draft_index}: articles={len(articles)} media_id={media_id} publish_id={publish_id}")
        else:
            log(f"Draft {draft_index}: articles={len(articles)} media_id={media_id}")

    built_articles: list[dict[str, Any]] = []
    pending_groups: dict[str | None, list[dict[str, Any]]] = {account: [] for account in destinations}
    publication_day = (wechat_publication_date(date_dir.name, os.getenv("WECHAT_ROUTING_SCOPE"))
                       if any(routes.values()) else None)
    group_sizes = ({account: [sum(route == account for route in routes.values())] for account in destinations}
                   if fixed_group else account_group_sizes(selected, routes, output_dir, args.articles_per_draft, publication_day))
    if fixed_group and (len(destinations) > 1 or len(selected) > args.articles_per_draft):
        raise ValueError("A fixed draft group must stay within one account and the configured size limit")
    group_indices = dict.fromkeys(destinations, 0)
    for idx, report_dir in enumerate(selected, 1):
        log(f"Building WeChat article {idx}/{len(selected)}: {report_dir.name}")
        target = destinations[routes[report_dir]]
        article = build_article(report_dir, idx, args, session, target.token, output_dir, *target.image_args())
        if target.account is not None:
            article["account"] = target.account
        built_articles.append(article)
        group = pending_groups[target.account]
        group.append(article)
        if len(group) == group_sizes[target.account][group_indices[target.account]]:
            create_draft(group, target)
            group.clear()
            group_indices[target.account] += 1
        if idx < len(selected):
            pacing_sleep(
                f"After building WeChat article {idx}/{len(selected)}",
                args.article_delay_seconds,
                args.dry_run,
            )
    for account, group in pending_groups.items():
        if group:
            create_draft(group, destinations[account])

    title_log_path = write_wechat_title_log(
        output_dir,
        date_dir.name,
        "xhs_notes/dropbox",
        built_articles,
        [*skipped_title_policy, *skipped_generation_failures],
    )
    summary = {
        "date_folder": date_dir.name,
        "source": "xhs_notes/dropbox",
        "dry_run": args.dry_run,
        "publish": args.publish,
        "max_articles": "all" if max_articles is None else max_articles,
        "input_selected_count": input_selected_count,
        "expected_source_count": args.expected_source_count,
        "source_report_count": len(report_dirs),
        "selected_count": len(selected),
        "skipped_title_policy_count": len(skipped_title_policy),
        "skipped_title_policy": skipped_title_policy,
        "skipped_generation_failure_count": len(skipped_generation_failures),
        "skipped_generation_failures": skipped_generation_failures,
        "articles_per_draft": args.articles_per_draft,
        "draft_count": len(drafts),
        "max_body_chars": args.max_body_chars,
        "max_content_chars": args.max_content_chars,
        "max_content_bytes": args.max_content_bytes,
        "image_upload_delay_seconds": args.image_upload_delay_seconds,
        "article_delay_seconds": args.article_delay_seconds,
        "draft_delay_seconds": args.draft_delay_seconds,
        "draft_verify_delay_seconds": args.draft_verify_delay_seconds,
        "min_inline_images": args.min_inline_images,
        "max_inline_images": args.max_inline_images,
        "body_hook": args.body_hook,
        "trailing_image": str(trailing_image_path) if trailing_image_path else "",
        "title_log": str(title_log_path),
        "drafts": drafts,
        "articles": [
            {
                "title": item["title"],
                "wechat_title": item["wechat_title"],
                "institution_name": item["institution_name"],
                "source_report_name": item["source_report_name"],
                "translator_name": item.get("translator_name", ""),
                "report_dir": item["report_dir"],
                **({"account": item["account"]} if "account" in item else {}),
                "content_chars": item["content_chars"],
                "content_bytes": item["content_bytes"],
                "visible_text_chars": item["visible_text_chars"],
                "inline_image_count": len(item["inline_images"]),
                "body_image_count": item["body_image_count"],
                "source_image_count": item.get("source_image_count"),
                "source_image_sha256": item.get("source_image_sha256"),
                "cover_image": item["cover_image"],
            }
            for item in built_articles
        ],
    }
    summary["status"] = "partial_generation_failure" if skipped_generation_failures else ("dry_run" if args.dry_run else "verified")
    summary_path = output_dir / "wechat_draft_summary.json"
    write_json(summary_path, summary)
    log(f"Wrote summary: {summary_path}")
    return 1 if skipped_generation_failures else 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        raise
