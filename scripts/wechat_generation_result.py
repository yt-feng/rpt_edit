"""Verify the article-free terminal result of WeChat generation for one source."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from wechat_jefferies import SKIP_REASON, jefferies_wechat_report_reason, report_reason


def load_status(directory: Path) -> dict:
    path = directory / "status.json"
    try:
        value = json.loads(path.read_bytes()) if not path.is_symlink() else None
    except (OSError, ValueError):
        value = None
    return value if isinstance(value, dict) else {}


def valid_wechat_skip(directory: Path, status: dict | None = None) -> bool:
    """A missing article alone is never evidence of a policy decision."""
    status = load_status(directory) if status is None else status
    if (not isinstance(status, dict) or status.get("wechat_skip_reason") != SKIP_REASON
            or status.get("error") or status.get("wechat_editorial_binding") or status.get("wechat_article")):
        return False
    if any(path.exists() or path.is_symlink() for path in
           (directory / name for name in ("wechat_article.md", "wechat_article_en.md", "prompt_for_wechat.md"))):
        return False
    evidence = status.get("wechat_skip_evidence")
    if not isinstance(evidence, dict):
        return False
    field, match = evidence.get("field"), evidence.get("matched_text")
    if (field not in ("source", "generated_wechat_body", "generated_wechat_title", "wechat_commentary")
            or not isinstance(match, str) or len(match) > 256 or not jefferies_wechat_report_reason(match)):
        return False
    filename = status.get("source_markdown") or "source_mineru.md"
    if filename not in ("source_mineru.md", "source_ocr.md"):
        return False
    source = directory / filename
    if source.is_symlink() or not source.is_file():
        return False
    raw = source.read_bytes()
    if not raw.strip() or hashlib.sha256(raw).hexdigest() != evidence.get("source_sha256"):
        return False
    if field != "source":
        return True  # The authenticated producer retains a matched alias, never a draft body.
    return bool(jefferies_wechat_report_reason(raw.decode("utf-8", errors="replace"), directory.name,
        Path(str(status.get("source_pdf") or "")).name,
        *(status.get(key) for key in ("institution_name", "source_title", "source_url",
            "original_filename", "original_report_name", "source_report_original_name", "wechat_routing_source_name",
            "title", "wechat_title", "bank_name", "bank_code", "source_report_dir"))))


def eligible_existing_article(directory: Path, status: dict | None = None) -> bool:
    """Pre-policy articles must still satisfy the current rule before reuse."""
    path = directory / "wechat_article.md"
    if not path.is_file() or path.is_symlink() or path.stat().st_size == 0:
        return False
    return not report_reason(directory, status if status is not None else load_status(directory))
