"""Adapt a daily extraction and its authenticated source figures to one Flash edition."""
import hashlib
import json
import os
import re
from datetime import datetime
from zoneinfo import ZoneInfo

from wechat_editorial_output import edition_for_report
from wechat_image_quality import source_chart_images


def enabled():
    return os.getenv("WECHAT_FLASH_READING") == "1"


def source_figures(directory, text):
    paths = source_chart_images(directory, require_verified=True)
    if not paths:
        return []
    captions = {}
    sidecar = directory / "source_figure_map.json"
    if sidecar.is_file():
        mapping = json.loads(sidecar.read_bytes())
        records = {row["index"]: row for row in mapping["metadata"]["records"]}
        for asset in mapping["assets"]:
            record = records.get(asset["index"], {})
            labels = [*record.get("content_captions", []), *(r["text"] for r in record.get("captions", []))]
            captions[asset["path"]] = " ".join(dict.fromkeys(s for s in labels if s))

    nearby = {}
    aliases_file = directory / "source_image_map.json"
    if aliases_file.is_file():
        aliases = json.loads(aliases_file.read_bytes())["images"]
        for match in re.finditer(r'!\[[^\]\n]*\]\(<?([^\s)>]+)|<img\b[^>]*?\bsrc=["\']([^"\']+)', text, re.I):
            ref = (match[1] or match[2]).removeprefix("./")
            target = aliases.get(ref, ref)
            nearby.setdefault(target, text[max(0, match.start()-200):match.start()] + "\n" +
                              text[match.end():match.end()+200].lstrip(">)"))
    return [dict(path=path.resolve(), context="\n".join(filter(None, (
        captions.get(path.relative_to(directory).as_posix()), nearby.get(path.relative_to(directory).as_posix()),
    )))) for path in paths]


def reading(source_dir, out_dir, source_text, source_title, institution, status, *, offline=False, cache_dir=None):
    from wechat_flash_reading import generate_reading, materialize_reading
    if status.get("paid_primary_flash"):
        from recovery_paid_wechat import checked_reading, retained_directory
        paid = status["paid_primary_flash"]
        native = retained_directory(source_dir)
        bound = checked_reading(native, {"content_sha256": status["original_pdf_sha256"],
                                        "staged_name": paid["staged_name"]}, screened=True)
        if {**bound, "staged_name": paid["staged_name"]} != paid:
            raise ValueError("Primary reading differs from the recovered receipt")
        from sensitive_content_guard import refresh_flash_advisory
        if refresh_flash_advisory(native, persist=False)["wechat_flash_guard"]["state"] != "passed":
            raise ValueError("Upstream WeChat article has an unresolved screening result")
        return materialize_reading(native, out_dir, source_id=status["original_pdf_sha256"])
    if status.get("wechat_flash_guard"):
        from sensitive_content_guard import refresh_flash_advisory
        status = refresh_flash_advisory(source_dir, persist=False, status=status)
    if status.get("wechat_flash_guard", {}).get("state") in {"blocked", "unavailable"}:
        raise ValueError("Upstream WeChat article has an unresolved screening result")
    identity = status.get("original_pdf_sha256") or hashlib.sha256(source_text.encode()).hexdigest()
    if source_dir != out_dir and (source_dir / "wechat_flash.json").is_file():
        return materialize_reading(source_dir, out_dir, source_id=identity)
    if offline:
        return materialize_reading(out_dir, out_dir, source_id=identity)
    edition = edition_for_report(source_dir) or datetime.now(ZoneInfo("Asia/Shanghai")).date()
    return generate_reading(
        source_text=source_text, source_title=source_title, institution=institution or "",
        as_of=edition.isoformat(), figures=source_figures(source_dir, source_text), report_dir=out_dir,
        api_key=os.getenv("DEEPSEEK_API_KEY", ""), source_id=identity, cache_dir=cache_dir,
    )


def title_metadata(result):
    return dict(wechat_flash_format=result["format"], wechat_title=result["title"],
                wechat_title_source="deepseek_flash_reading", wechat_editorial_model=result["model"],
                wechat_title_decision=dict(selected_title=result["title"], final_title_after_wording_guard=result["title"],
                                           selection_reason="deepseek_flash_reading"))
