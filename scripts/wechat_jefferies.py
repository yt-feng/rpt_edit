"""Identify Jefferies material at the WeChat generation and delivery boundaries."""
from __future__ import annotations

import html
from pathlib import Path
import re
import unicodedata

SKIP_REASON = "jefferies_report"
# ASCII boundaries also work next to Chinese text, underscores and PDF separators.
# The short Hong Kong name needs context: 富瑞特装, for example, is a different company.
NAME = re.compile(
    r"(?<![a-z0-9])(?:jefferies|jef)(?![a-z0-9])|[杰傑]富瑞"
    r"|富瑞(?:集[团團]|金融|[证證]券|投行|研究|分析[师師]|[认認][为為]|指出|表示|[发發]布|[预預][计計]|[报報]告|[给給]予|[评評][级級]|[维維]持|[调調][高低]|上[调調]|下[调調])"
    r"|富瑞(?=持[仓倉]|[将將称稱料指估看]|[对對](?:此|[该該])|的(?:[预預][测測]|[报報]告|研究|分析|估算))"
    r"|(?<![^\s,|/【(《、与與及据據])富瑞(?=$|[\s,:|】)》。、])",
    re.I | re.ASCII,
)
INLINE_TAG = re.compile(r"</?(?:span|strong|b|em|i|a|sup|sub|font)\b[^>]*>", re.I)
INVISIBLE = str.maketrans("", "", "\u200b\u200c\u200d\ufeff\u00ad")


def jefferies_wechat_match(*values):
    """Return the matched label only, so skip receipts never contain report text."""
    for value in values:
        if isinstance(value, (dict, list, tuple, set)):
            match = jefferies_wechat_match(*(value.values() if isinstance(value, dict) else value))
            if match:
                return match
        elif isinstance(value, str):
            text = unicodedata.normalize("NFKC", html.unescape(value)).translate(INVISIBLE)
            match = NAME.search(text)
            if not match and "<" in text:
                match = NAME.search(INLINE_TAG.sub("", text))
            if match:
                return match.group()
    return None


def jefferies_wechat_report_reason(*values):
    return SKIP_REASON if jefferies_wechat_match(*values) else None


def report_reason(directory: Path, status: dict, *texts):
    """Use original identifiers and available full text even for pre-policy artifacts."""
    if status.get("wechat_skip_reason") == SKIP_REASON:
        return SKIP_REASON
    fields = ("institution_name", "source_title", "title", "wechat_title", "bank_name", "bank_code",
              "source_report_original_name", "original_report_name", "source_report_name", "original_filename", "source_pdf",
              "wechat_routing_source_name", "source_report_dir")
    identifiers = [Path(str(status.get(key) or "")).name if key in {"source_report_dir", "source_pdf", "original_filename"}
                   else status.get(key) for key in fields]
    if jefferies_wechat_report_reason(directory.name, status.get("source_url"), identifiers, *texts):
        return SKIP_REASON
    for name in ("source_mineru.md", "source_ocr.md", "source_clean.md", "translated.md", "wechat_article.md"):
        path = directory / name
        if path.is_file() and jefferies_wechat_report_reason(path.read_text(encoding="utf-8", errors="replace")):
            return SKIP_REASON
    return None


def draft_article_reason(article):
    """Only inspect editorial fields; opaque image/media IDs do not identify a broker."""
    return jefferies_wechat_report_reason(*(article.get(key) for key in (
        "title", "digest", "author", "content", "content_source_url",
        "institution_name", "source_report_name", "original_title", "raw_title",
    )))


def skip_record(metadata):
    """Return the standard uploader policy receipt without retaining article body text."""
    fields = ("raw_title", "original_title", "source_report_name", "wechat_title", "header_title",
              "institution_name", "title")
    field = next((key for key in fields if jefferies_wechat_report_reason(metadata.get(key))), None)
    if not field and metadata.get("wechat_skip_reason") != SKIP_REASON:
        return None
    title = str(metadata.get(field or "wechat_title") or metadata.get("source_report_name") or "")
    return dict(metadata, blocked_title=title, matched_title=title, matched_title_field=field or "report_content",
                skip_reason=SKIP_REASON, hard_block_reason=SKIP_REASON)
